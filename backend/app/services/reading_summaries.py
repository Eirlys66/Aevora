"""列车读书室第三期：章节摘要、分层阶段摘要（默认 30 章）与批注摘要。"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from typing import Any, Callable, Sequence

from . import daily_persona_activity as activity_gate
from ..clock import utcnow_iso
from ..config import Settings
from ..db import connect, tx
from ..errors import Conflict, Forbidden, InvalidRequest, NotFound
from ..ids import new_id
from . import reading_digest_materials
from . import reading_chunker, reading_facts, reading_organize_jobs as jobs
from .reading_derived_guard import (
    build_derived_sources,
    compute_chapter_summaries_fingerprint,
    compute_materials_fingerprint,
    extract_coverage_meta,
    invalidate_derived_for_space_tx,
    is_derived_readable_for_persona,
    verify_materials_unchanged,
    verify_stage_dependencies_unchanged,
)
from .reading_door import capture_write_guard, verify_write_guard
from .reading_filter import ReadableMaterialFilter
from .reading_organizer import (
    ORGANIZER_ROLE,
    call_organizer_json,
    load_authoritative_materials,
    record_engagement,
    require_organizer_ready,
)
from .reading_permissions import ReaderIdentity, assert_space_access, owner_opened, require_opened_jobs

DEFAULT_STAGE_WINDOW = 30


def _decode_summary_row(row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
    d = dict(row)
    for k in ("key_points_json", "sources_json", "open_threads_json"):
        if k in d:
            d[k[:-5]] = json.loads(d.pop(k) or "[]")
    d["is_manual_override"] = bool(d.get("is_manual_override"))
    d["is_stale"] = bool(d.get("is_stale"))
    d.update(extract_coverage_meta(d.get("sources") or []))
    return d


def _covered_end_from_paragraphs(paragraphs: Sequence[dict[str, Any]]) -> tuple[int, int]:
    if not paragraphs:
        return (0, 0)
    last = max(paragraphs, key=lambda p: (int(p["para_index"]), int(p.get("slice_end_cp", p.get("char_count", 0)))))
    p_idx = int(last["para_index"])
    end_cp = int(last.get("slice_end_cp", last.get("char_count", len(str(last.get("text") or "")))))
    return (p_idx, end_cp)


def _capture_summary_guard(conn: sqlite3.Connection, space: dict[str, Any], flt: ReadableMaterialFilter | None):
    persona_id = str(space.get("persona_id") or "") if space.get("space_kind") == "coread" else None
    return capture_write_guard(
        conn,
        str(space["space_id"]),
        persona_id or None,
        boundary=flt,
    )


def _verify_source(conn, guard, version_id, round_number):
    verify_write_guard(conn, guard, require_persona_access=bool(guard.persona_id))
    current = conn.execute(
        "SELECT b.current_version_id, s.current_round FROM reading_spaces s "
        "JOIN reading_books b ON b.id=s.book_id WHERE s.id=?", (guard.space_id,),
    ).fetchone()
    if not current or tuple(current) != (version_id, round_number):
        raise Conflict("整理期间书籍版本或阅读轮次已变化")


@activity_gate.guarded("reading", "space_id")
def generate_chapter_summary(
    settings: Settings,
    space_id: str,
    chapter_index: int,
    reader: ReaderIdentity,
    *,
    force: bool = False,
    organize_job: dict[str, Any] | None = None,
    model_fn: Callable[[dict[str, Any], list[dict[str, Any]]], dict[str, Any]] | None = None,
    max_chunk_chars: int = reading_chunker.DEFAULT_CHUNK_CHARS,
    max_chunks: int = reading_chunker.DEFAULT_MAX_CHUNKS,
) -> dict[str, Any]:
    if reader.kind != "user":
        raise Forbidden("只有用户可以触发章节摘要整理")
    profile = require_organizer_ready(settings, space_id, require_disclosure=True, model_fn=model_fn)
    with closing(connect(settings.db_path)) as conn:
        conn.execute("BEGIN")
        mat = load_authoritative_materials(conn, space_id, reader, chapter_indices=[int(chapter_index)])
        space = mat["space"]
        if organize_job is None:
            require_opened_jobs(conn, space, chapter_index, chapter_index)
        if organize_job is not None and (
            organize_job["space_id"] != space_id or organize_job["chapter_index"] != chapter_index
            or organize_job["version_id"] != mat["version_id"] or organize_job["round_number"] != mat["round_number"]
        ):
            raise Conflict("任务对应的章节、版本或轮次已变化")
        if organize_job and mat["filter"] and mat["filter"].cap_pos is not None:
            last = conn.execute(
                "SELECT para_index, char_count FROM reading_paragraphs WHERE version_id=? AND chapter_index=? "
                "AND char_count>0 ORDER BY para_index DESC LIMIT 1", (mat["version_id"], chapter_index),
            ).fetchone()
            if last and tuple(last) > mat["filter"].cap_pos:
                raise Forbidden("等待书签限制了本章范围，解除后可重试")
        if not mat["paragraphs"]:
            raise InvalidRequest("该章节在当前可读范围内没有可整理的正文")
        existing = conn.execute(
            "SELECT * FROM reading_chapter_summaries WHERE space_id = ? AND version_id = ? AND round_number = ? AND chapter_index = ?",
            (space_id, mat["version_id"], mat["round_number"], int(chapter_index)),
        ).fetchone()
        if existing and int(existing["is_manual_override"]) == 1 and not force:
            return {"summary": _decode_summary_row(existing), "skipped_manual_override": True, "facts_added": []}
        if organize_job and existing and not existing["is_stale"]:
            conn.execute("ROLLBACK")
            with tx(conn):
                current = conn.execute(
                    "SELECT * FROM reading_chapter_summaries WHERE id=? AND is_stale=0", (existing["id"],),
                ).fetchone()
                if not current:
                    raise Conflict("已有摘要发生变化，请重试")
                existing = current
                jobs.finish_tx(conn, organize_job, "succeeded", summary_id=current["id"])
            return {"summary": _decode_summary_row(existing), "skipped_manual_override": False, "facts_added": []}
        guard = _capture_summary_guard(conn, space, mat["filter"])
        expected_fp = compute_materials_fingerprint(paragraphs=mat["paragraphs"])

    ch_title = str(mat["chapters"][0].get("title") or "") if mat["chapters"] else f"第 {int(chapter_index) + 1} 章"

    def before_send():
        with closing(connect(settings.db_path)) as conn:
            if organize_job is not None:
                with tx(conn):
                    jobs.renew_tx(conn, organize_job)
                    _verify_source(conn, guard, mat["version_id"], mat["round_number"])
            else:
                conn.execute("BEGIN")
                _verify_source(conn, guard, mat["version_id"], mat["round_number"])

    res = reading_chunker.summarize_chapter_chunked(
        settings, profile, int(chapter_index), ch_title, mat["paragraphs"],
        before_send=before_send, model_fn=model_fn, max_chunk_chars=max_chunk_chars, max_chunks=max_chunks,
    )
    return _publish_chapter_summary(
        settings, mat, guard, expected_fp, chapter_index, ch_title, reader, res, force, organize_job,
    )


def _publish_chapter_summary(settings, mat, guard, expected_fp, chapter_index, ch_title, reader, res, force, organize_job):
    """在一次事务中复核来源、发布衍生记录，并提交对应的队列结果。"""
    space_id = guard.space_id
    covered_paras = res["covered_paragraphs"]
    end_para, end_char = _covered_end_from_paragraphs(covered_paras)
    sources = build_derived_sources(
        paragraphs=covered_paras,
        coverage_complete=res["coverage_complete"],
        coverage_ratio=res["coverage_ratio"],
        chunks_sent=res["chunks_sent"],
        chunks_total=res["chunks_total"],
    )
    now = utcnow_iso()
    with closing(connect(settings.db_path)) as conn, tx(conn):
        _verify_source(conn, guard, mat["version_id"], mat["round_number"])
        verify_materials_unchanged(
            conn, space_id, guard.persona_id, expected_fp,
            chapter_indices=[int(chapter_index)], include_paragraphs=True, include_notes=False,
        )
        cur = conn.execute(
            "SELECT * FROM reading_chapter_summaries WHERE space_id = ? AND version_id = ? AND round_number = ? AND chapter_index = ?",
            (space_id, mat["version_id"], mat["round_number"], int(chapter_index)),
        ).fetchone()
        if cur and int(cur["is_manual_override"]) == 1 and not force:
            return {"summary": _decode_summary_row(cur), "skipped_manual_override": True, "facts_added": []}
        sid = str(cur["id"]) if cur else new_id("rchs")
        conn.execute(
            """
            INSERT INTO reading_chapter_summaries
                (id, space_id, book_id, version_id, round_number, chapter_index, chapter_title,
                 covered_end_para, covered_end_char, summary_text, key_points_json, sources_json,
                 model_role, model_name, is_manual_override, is_stale, generated_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, ?, ?)
            ON CONFLICT(space_id, version_id, round_number, chapter_index) DO UPDATE SET
                chapter_title=excluded.chapter_title, covered_end_para=excluded.covered_end_para,
                covered_end_char=excluded.covered_end_char, summary_text=excluded.summary_text,
                key_points_json=excluded.key_points_json, sources_json=excluded.sources_json,
                model_role=excluded.model_role, model_name=excluded.model_name,
                is_manual_override=0, is_stale=0, generated_at=excluded.generated_at, updated_at=excluded.updated_at
            """,
            (
                sid, space_id, mat["book_id"], mat["version_id"], mat["round_number"], int(chapter_index),
                ch_title, end_para, end_char, res["summary_text"],
                json.dumps(res["key_points"], ensure_ascii=False),
                json.dumps(sources, ensure_ascii=False),
                ORGANIZER_ROLE, res["model_name"], now, now,
            ),
        )
        invalidate_derived_for_space_tx(
            conn, space_id, chapter_index=int(chapter_index), invalidate_digests=False, invalidate_stages=True,
        )
        facts_added = reading_facts.append_fact_versions_tx(
            conn, space_id=space_id, book_id=mat["book_id"], version_id=mat["version_id"],
            round_number=mat["round_number"], facts=res["facts_raw"],
            default_chapter=int(chapter_index), default_para=end_para, default_char=end_char, source_summary_id=sid,
        )
        record_engagement(
            conn, space_id=space_id, book_id=mat["book_id"], version_id=mat["version_id"],
            round_number=mat["round_number"], actor_kind="user", actor_id=reader.reader_id,
            engagement_kind="organized", target_kind="chapter_summary", target_id=sid,
            chapter_index=int(chapter_index),
            detail={"model": res["model_name"], "facts_added": len(facts_added), "coverage_complete": res["coverage_complete"]},
        )
        if organize_job is not None:
            # 旧执行者即使晚到，也必须连同摘要、事实和处理记录一起回滚。
            jobs.finish_tx(conn, organize_job, "succeeded", summary_id=sid)
        row = conn.execute("SELECT * FROM reading_chapter_summaries WHERE id = ?", (sid,)).fetchone()
        return {"summary": _decode_summary_row(row), "skipped_manual_override": False, "facts_added": facts_added}


def list_chapter_summaries(
    settings: Settings,
    space_id: str,
    reader: ReaderIdentity,
    *,
    round_number: int | None = None,
) -> list[dict[str, Any]]:
    with closing(connect(settings.db_path)) as conn:
        space = assert_space_access(conn, space_id, reader)
        target_round = int(round_number) if round_number is not None else int(space["current_round"])
        rows = [
            _decode_summary_row(r)
            for r in conn.execute(
                "SELECT * FROM reading_chapter_summaries WHERE space_id = ? AND version_id = ? AND round_number = ? "
                "ORDER BY chapter_index ASC",
                (space_id, str(space.get("current_version_id") or ""), target_round),
            ).fetchall()
        ]
        if reader.kind != "persona":
            opened = owner_opened(conn, space, target_round)
            return [r for r in rows if opened is None or r["chapter_index"] in opened]
        flt = ReadableMaterialFilter.for_persona(conn, space_id, reader.reader_id)
        return [r for r in rows if is_derived_readable_for_persona(conn, flt, r, kind="chapter_summary")]


def update_chapter_summary(settings: Settings, summary_id: str, reader: ReaderIdentity, payload: dict[str, Any]) -> dict[str, Any]:
    if reader.kind != "user":
        raise Forbidden("只有用户可以人工修正章节摘要")
    text = str(payload.get("summary_text") or "").strip()[:4000]
    if not text:
        raise InvalidRequest("摘要内容不能为空")
    now = utcnow_iso()
    with closing(connect(settings.db_path)) as conn, tx(conn):
        row = conn.execute("SELECT * FROM reading_chapter_summaries WHERE id = ?", (summary_id,)).fetchone()
        if row is None:
            raise NotFound("章节摘要不存在")
        space = assert_space_access(conn, str(row["space_id"]), reader)
        require_opened_jobs(conn, space, row["chapter_index"], row["chapter_index"])
        kp = payload.get("key_points")
        kp_json = json.dumps([str(x).strip()[:200] for x in kp if str(x).strip()][:12], ensure_ascii=False) if isinstance(kp, list) else row["key_points_json"]
        conn.execute(
            "UPDATE reading_chapter_summaries SET summary_text = ?, key_points_json = ?, is_manual_override = 1, is_stale = 0, updated_at = ? WHERE id = ?",
            (text, kp_json, now, summary_id),
        )
        invalidate_derived_for_space_tx(
            conn, str(row["space_id"]), chapter_index=int(row["chapter_index"]), invalidate_digests=False, invalidate_stages=True,
        )
        return _decode_summary_row(conn.execute("SELECT * FROM reading_chapter_summaries WHERE id = ?", (summary_id,)).fetchone())


def _compute_stage_coverage(
    actual_chapters: Sequence[int],
    covered_summaries: Sequence[dict[str, Any]],
    chunks_complete: bool,
) -> tuple[bool, float, list[int], list[int]]:
    covered_set = {int(c["chapter_index"]) for c in covered_summaries}
    missing = [int(idx) for idx in actual_chapters if int(idx) not in covered_set]
    partial = [int(c["chapter_index"]) for c in covered_summaries if not bool(c.get("coverage_complete", True))]
    ratio = round(
        sum(max(0.0, min(1.0, float(c.get("coverage_ratio", 1.0)))) for c in covered_summaries)
        / max(1, len(actual_chapters)),
        4,
    )
    complete = bool(chunks_complete) and (not missing) and (not partial) and (ratio >= 0.9999)
    return complete, ratio, missing, partial


def _load_stage_inputs_conn(
    conn: sqlite3.Connection, space_id: str, reader: ReaderIdentity, s_ch: int, e_ch: int, *, force: bool,
) -> dict[str, Any]:
    space = assert_space_access(conn, space_id, reader)
    ver_id, round_no = str(space.get("current_version_id") or ""), int(space["current_round"])
    actual_chapters = [
        int(r["chapter_index"]) for r in conn.execute(
            "SELECT chapter_index FROM reading_chapters WHERE book_id = ? AND version_id = ? "
            "AND chapter_index BETWEEN ? AND ? ORDER BY chapter_index ASC",
            (str(space["book_id"]), ver_id, s_ch, e_ch),
        ).fetchall()
    ]
    if not actual_chapters:
        raise InvalidRequest("该章节范围内不存在有效章节")
    ch_sums = [
        _decode_summary_row(r) for r in conn.execute(
            "SELECT * FROM reading_chapter_summaries WHERE space_id = ? AND version_id = ? AND round_number = ? "
            "AND chapter_index BETWEEN ? AND ? AND is_stale = 0 ORDER BY chapter_index ASC",
            (space_id, ver_id, round_no, s_ch, e_ch),
        ).fetchall()
    ]
    if not ch_sums:
        raise InvalidRequest("该章节范围内尚未生成有效章节摘要")
    existing = conn.execute(
        "SELECT * FROM reading_stage_summaries WHERE space_id = ? AND version_id = ? AND round_number = ? "
        "AND stage_start_chapter = ? AND stage_end_chapter = ?",
        (space_id, ver_id, round_no, s_ch, e_ch),
    ).fetchone()
    if existing and int(existing["is_manual_override"]) == 1 and not force:
        return {"skipped": _decode_summary_row(existing)}
    flt = ReadableMaterialFilter.for_persona(conn, space_id, str(space["persona_id"])) if space.get("space_kind") == "coread" and space.get("persona_id") else None
    if flt is not None:
        ch_sums = [c for c in ch_sums if is_derived_readable_for_persona(conn, flt, c, kind="chapter_summary")]
        if not ch_sums:
            raise Forbidden("所选章节摘要超出当前共读边界或已失效")
    return {
        "space": space, "ver_id": ver_id, "round_no": round_no, "actual_chapters": actual_chapters,
        "ch_sums": ch_sums, "guard": _capture_summary_guard(conn, space, flt),
        "expected_ids": [str(c["id"]) for c in ch_sums],
        "expected_fp": compute_chapter_summaries_fingerprint(ch_sums),
        "existing_state": (str(existing["id"]), str(existing["updated_at"]), int(existing["is_stale"])) if existing else None,
    }


@activity_gate.guarded("reading", "space_id")
def generate_stage_summary(
    settings: Settings,
    space_id: str,
    start_chapter: int,
    end_chapter: int,
    reader: ReaderIdentity,
    *,
    window_size: int = DEFAULT_STAGE_WINDOW,
    claim=None,
    force: bool = False,
    model_fn: Callable[[dict[str, Any], list[dict[str, Any]]], dict[str, Any]] | None = None,
    max_chunk_chars: int = reading_chunker.DEFAULT_CHUNK_CHARS,
    max_chunks: int = reading_chunker.DEFAULT_MAX_CHUNKS,
) -> dict[str, Any]:
    if reader.kind != "user":
        raise Forbidden("只有用户可以生成阶段摘要")
    s_ch, e_ch = int(start_chapter), int(end_chapter)
    if s_ch < 0 or e_ch < s_ch or (e_ch - s_ch + 1) > max(1, int(window_size)):
        raise InvalidRequest(f"阶段摘要章节范围须合法且不超过 {window_size} 章")
    profile = require_organizer_ready(settings, space_id, require_disclosure=True, model_fn=model_fn)
    with closing(connect(settings.db_path)) as conn:
        conn.execute("BEGIN")
        if claim is None:
            require_opened_jobs(conn, assert_space_access(conn, space_id, reader), s_ch, e_ch)
        ctx = _load_stage_inputs_conn(conn, space_id, reader, s_ch, e_ch, force=force)
    if claim and ("skipped" in ctx or (ctx["existing_state"] and not ctx["existing_state"][2])
                  or len(ctx["ch_sums"]) != DEFAULT_STAGE_WINDOW
                  or not all(c["coverage_complete"] for c in ctx["ch_sums"])):
        raise Conflict("本阶段已整理或缺少连续有效摘要")
    if "skipped" in ctx:
        return {"summary": ctx["skipped"], "skipped_manual_override": True}
    space, ver_id, round_no = ctx["space"], ctx["ver_id"], ctx["round_no"]
    actual_chapters, ch_sums, guard = ctx["actual_chapters"], ctx["ch_sums"], ctx["guard"]
    expected_ids, expected_fp, existing_state = ctx["expected_ids"], ctx["expected_fp"], ctx["existing_state"]

    def verify_stage(conn):
        _verify_source(conn, guard, ver_id, round_no)
        verify_stage_dependencies_unchanged(
            conn, space_id=space_id, version_id=ver_id, round_number=round_no,
            start_chapter=s_ch, end_chapter=e_ch, persona_id=guard.persona_id,
            expected_ids=expected_ids, expected_fp=expected_fp, existing_stage_state=existing_state,
        )

    def before_send():
        with closing(connect(settings.db_path)) as conn:
            if claim:
                with tx(conn):
                    claim.check(conn)
                    verify_stage(conn)
            else:
                conn.execute("BEGIN")
                verify_stage(conn)

    res = reading_chunker.summarize_stage_chunked(
        settings, profile, s_ch, e_ch, ch_sums,
        before_send=before_send, model_fn=model_fn, max_chunk_chars=max_chunk_chars, max_chunks=max_chunks,
    )
    covered = res["covered_summaries"]
    stage_complete, stage_ratio, missing_chs, partial_chs = _compute_stage_coverage(
        actual_chapters, covered, bool(res["coverage_complete"]),
    )
    end_para = max(int(c["covered_end_para"]) for c in covered)
    end_char = max(int(c["covered_end_char"]) for c in covered if int(c["covered_end_para"]) == end_para)
    sources = build_derived_sources(
        chapter_summaries=covered,
        coverage_complete=stage_complete,
        coverage_ratio=stage_ratio,
        chunks_sent=res["chunks_sent"],
        chunks_total=res["chunks_total"],
        missing_chapters=missing_chs,
        partial_chapters=partial_chs,
    )
    now = utcnow_iso()
    with closing(connect(settings.db_path)) as conn, tx(conn):
        verify_stage(conn)
        if claim:
            claim.check(conn, finish=True)
        cur = conn.execute(
            "SELECT * FROM reading_stage_summaries WHERE space_id = ? AND version_id = ? AND round_number = ? "
            "AND stage_start_chapter = ? AND stage_end_chapter = ?",
            (space_id, ver_id, round_no, s_ch, e_ch),
        ).fetchone()
        if cur and int(cur["is_manual_override"]) == 1 and not force:
            return {"summary": _decode_summary_row(cur), "skipped_manual_override": True}
        sid = str(cur["id"]) if cur else new_id("rsts")
        conn.execute(
            """
            INSERT INTO reading_stage_summaries
                (id, space_id, book_id, version_id, round_number, stage_start_chapter, stage_end_chapter,
                 covered_end_para, covered_end_char, summary_text, sources_json, model_role, model_name,
                 is_manual_override, is_stale, generated_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, ?, ?)
            ON CONFLICT(space_id, version_id, round_number, stage_start_chapter, stage_end_chapter) DO UPDATE SET
                covered_end_para=excluded.covered_end_para, covered_end_char=excluded.covered_end_char,
                summary_text=excluded.summary_text, sources_json=excluded.sources_json,
                model_role=excluded.model_role, model_name=excluded.model_name,
                is_manual_override=0, is_stale=0, generated_at=excluded.generated_at, updated_at=excluded.updated_at
            """,
            (
                sid, space_id, str(space["book_id"]), ver_id, round_no, s_ch, e_ch,
                end_para, end_char, res["summary_text"], json.dumps(sources, ensure_ascii=False),
                ORGANIZER_ROLE, res["model_name"], now, now,
            ),
        )
        record_engagement(
            conn, space_id=space_id, book_id=str(space["book_id"]), version_id=ver_id,
            round_number=round_no, actor_kind="user", actor_id=reader.reader_id,
            engagement_kind="organized", target_kind="stage_summary", target_id=sid,
            chapter_index=e_ch, detail={"start": s_ch, "end": e_ch, "model": res["model_name"], "coverage_complete": stage_complete, "coverage_ratio": stage_ratio},
        )
        return {"summary": _decode_summary_row(conn.execute("SELECT * FROM reading_stage_summaries WHERE id = ?", (sid,)).fetchone()), "skipped_manual_override": False}


def _owner_can_view_stage(row, opened):
    """阶段窗口可能长于全书。仅按实际取材章放行，旧版缺来源时仍核对整个窗口。"""
    if opened is None:
        return True
    chapters = {s.get("chapter_index") for s in row["sources"] if s.get("kind") == "chapter_summary"}
    if chapters:
        return chapters <= opened
    return all(i in opened for i in range(row["stage_start_chapter"], row["stage_end_chapter"] + 1))


def list_stage_summaries(settings: Settings, space_id: str, reader: ReaderIdentity, *, round_number: int | None = None) -> list[dict[str, Any]]:
    with closing(connect(settings.db_path)) as conn:
        space = assert_space_access(conn, space_id, reader)
        target_round = int(round_number) if round_number is not None else int(space["current_round"])
        rows = [
            _decode_summary_row(r)
            for r in conn.execute(
                "SELECT * FROM reading_stage_summaries WHERE space_id = ? AND version_id = ? AND round_number = ? "
                "ORDER BY stage_start_chapter ASC",
                (space_id, str(space.get("current_version_id") or ""), target_round),
            ).fetchall()
        ]
        if reader.kind != "persona":
            opened = owner_opened(conn, space, target_round)
            return [r for r in rows if _owner_can_view_stage(r, opened)]
        flt = ReadableMaterialFilter.for_persona(conn, space_id, reader.reader_id)
        return [r for r in rows if is_derived_readable_for_persona(conn, flt, r, kind="stage_summary")]


def update_stage_summary(settings: Settings, summary_id: str, reader: ReaderIdentity, payload: dict[str, Any]) -> dict[str, Any]:
    if reader.kind != "user":
        raise Forbidden("只有用户可以修正阶段摘要")
    text = str(payload.get("summary_text") or "").strip()[:4000]
    if not text:
        raise InvalidRequest("摘要内容不能为空")
    with closing(connect(settings.db_path)) as conn, tx(conn):
        row = conn.execute("SELECT * FROM reading_stage_summaries WHERE id = ?", (summary_id,)).fetchone()
        if row is None:
            raise NotFound("阶段摘要不存在")
        space = assert_space_access(conn, str(row["space_id"]), reader)
        if row["version_id"] != space["current_version_id"] or not _owner_can_view_stage(
            _decode_summary_row(row), owner_opened(conn, space, row["round_number"])
        ):
            raise Forbidden("请先打开阶段摘要涉及的章节")
        conn.execute("UPDATE reading_stage_summaries SET summary_text = ?, is_manual_override = 1, is_stale = 0, updated_at = ? WHERE id = ?", (text, utcnow_iso(), summary_id))
        return _decode_summary_row(conn.execute("SELECT * FROM reading_stage_summaries WHERE id = ?", (summary_id,)).fetchone())


@activity_gate.guarded("reading", "space_id")
def generate_annotation_digest(
    settings: Settings,
    space_id: str,
    reader: ReaderIdentity,
    *,
    chapter_index: int | None = None,
    claim=None,
    force: bool = False,
    model_fn: Callable[[dict[str, Any], list[dict[str, Any]]], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    if reader.kind != "user":
        raise Forbidden("只有用户可以生成批注摘要")
    profile = require_organizer_ready(settings, space_id, require_disclosure=True, model_fn=model_fn)
    scope_kind = "chapter" if chapter_index is not None else "space"
    ch_val = int(chapter_index) if chapter_index is not None else None
    with closing(connect(settings.db_path)) as conn:
        conn.execute("BEGIN")
        mat = load_authoritative_materials(conn, space_id, reader, chapter_indices=[ch_val] if ch_val is not None else None)
        space = mat["space"]
        hls, anns = reading_digest_materials.shared_notes(mat, ch_val)
        existing = conn.execute(
            "SELECT * FROM reading_annotation_digests WHERE space_id = ? AND version_id = ? AND round_number = ? "
            "AND scope_kind = ? AND COALESCE(chapter_index, -1) = ?",
            (space_id, mat["version_id"], mat["round_number"], scope_kind, ch_val if ch_val is not None else -1),
        ).fetchone()
        if claim and existing and (existing["is_manual_override"] or not existing["is_stale"]):
            raise Conflict("该讨论已有有效摘要或手动修订")
        if existing and int(existing["is_manual_override"]) == 1 and not force:
            return {"digest": _decode_summary_row(existing), "skipped_manual_override": True}
        guard = _capture_summary_guard(conn, space, mat["filter"])
        expected_fp = compute_materials_fingerprint(paragraphs=mat["paragraphs"] if guard.persona_id else (), highlights=hls, annotations=anns)

    end_para = max(int(h["end_para_index"]) for h in hls)
    end_char = max(int(h["end_char_offset"]) for h in hls if int(h["end_para_index"]) == end_para)
    open_threads = [
        {"highlight_id": str(a["highlight_id"]), "annotation_id": str(a["id"]), "body": str(a["body"])[:200]}
        for a in anns if a.get("reply_state") == "pending_partner"
    ]
    def verify_discussion(conn, finish):
        _verify_source(conn, guard, mat["version_id"], mat["round_number"])
        if claim:
            claim.check(conn, finish=finish)
        verify_materials_unchanged(
            conn, space_id, guard.persona_id, expected_fp,
            chapter_indices=[ch_val] if ch_val is not None else None, filter_chapter_for_highlights=ch_val,
            include_paragraphs=bool(guard.persona_id), include_notes=True, shared_only=True,
        )

    messages = reading_digest_materials.messages(hls, anns)
    with closing(connect(settings.db_path)) as conn, tx(conn):
        verify_discussion(conn, False)
    parsed, model_name = call_organizer_json(settings, profile, messages, model_fn=model_fn)
    digest_text = str(parsed.get("digest") or parsed.get("summary") or "").strip()[:3000]
    if not digest_text:
        raise InvalidRequest("批注摘要生成为空")
    sources = build_derived_sources(highlights=hls, annotations=anns)
    now = utcnow_iso()
    with closing(connect(settings.db_path)) as conn, tx(conn):
        verify_discussion(conn, True)
        cur = conn.execute(
            "SELECT * FROM reading_annotation_digests WHERE space_id = ? AND version_id = ? AND round_number = ? "
            "AND scope_kind = ? AND COALESCE(chapter_index, -1) = ?",
            (space_id, mat["version_id"], mat["round_number"], scope_kind, ch_val if ch_val is not None else -1),
        ).fetchone()
        if cur and int(cur["is_manual_override"]) == 1 and not force:
            return {"digest": _decode_summary_row(cur), "skipped_manual_override": True}
        did = reading_digest_materials.upsert_tx(
            conn, cur, space_id=space_id, book_id=mat["book_id"], version_id=mat["version_id"],
            round_number=mat["round_number"], scope_kind=scope_kind, chapter_index=ch_val,
            end_para=end_para, end_char=end_char, digest_text=digest_text,
            open_threads=open_threads, sources=sources, model_name=model_name, now=now,
        )
        record_engagement(
            conn, space_id=space_id, book_id=mat["book_id"], version_id=mat["version_id"],
            round_number=mat["round_number"], actor_kind="user", actor_id=reader.reader_id,
            engagement_kind="organized", target_kind="annotation_digest", target_id=did,
            chapter_index=ch_val, detail={"model": model_name, "open_threads": len(open_threads)},
        )
        return {"digest": _decode_summary_row(conn.execute("SELECT * FROM reading_annotation_digests WHERE id = ?", (did,)).fetchone()), "skipped_manual_override": False}


def list_annotation_digests(settings: Settings, space_id: str, reader: ReaderIdentity, *, round_number: int | None = None) -> list[dict[str, Any]]:
    with closing(connect(settings.db_path)) as conn:
        space = assert_space_access(conn, space_id, reader)
        target_round = int(round_number) if round_number is not None else int(space["current_round"])
        rows = [
            _decode_summary_row(r)
            for r in conn.execute(
                "SELECT * FROM reading_annotation_digests WHERE space_id = ? AND version_id = ? AND round_number = ? "
                "ORDER BY scope_kind ASC, COALESCE(chapter_index, -1) ASC",
                (space_id, str(space.get("current_version_id") or ""), target_round),
            ).fetchall()
        ]
        if reader.kind != "persona":
            return rows
        flt = ReadableMaterialFilter.for_persona(conn, space_id, reader.reader_id)
        return [r for r in rows if is_derived_readable_for_persona(conn, flt, r, kind="annotation_digest")]


def update_annotation_digest(settings: Settings, digest_id: str, reader: ReaderIdentity, payload: dict[str, Any]) -> dict[str, Any]:
    if reader.kind != "user":
        raise Forbidden("只有用户可以修正批注摘要")
    text = str(payload.get("digest_text") or "").strip()[:3000]
    if not text:
        raise InvalidRequest("批注摘要不能为空")
    with closing(connect(settings.db_path)) as conn, tx(conn):
        row = conn.execute("SELECT * FROM reading_annotation_digests WHERE id = ?", (digest_id,)).fetchone()
        if row is None:
            raise NotFound("批注摘要不存在")
        assert_space_access(conn, str(row["space_id"]), reader)
        conn.execute("UPDATE reading_annotation_digests SET digest_text = ?, is_manual_override = 1, is_stale = 0, updated_at = ? WHERE id = ?", (text, utcnow_iso(), digest_id))
        return _decode_summary_row(conn.execute("SELECT * FROM reading_annotation_digests WHERE id = ?", (digest_id,)).fetchone())
