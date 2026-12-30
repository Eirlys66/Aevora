"""列车读书室第三期收尾：派生材料完整来源区间校验、依赖失效与在途指纹守卫（P3-02 / P3-03）。"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from typing import Any, Sequence

from ..clock import utcnow_iso
from ..errors import Conflict
from .reading_filter import ReadableMaterialFilter
from .reading_spans import merge_read_spans


def spans_from_paragraphs(paragraphs: Sequence[dict[str, Any]]) -> list[list[int]]:
    raw: list[list[int]] = []
    for p in paragraphs:
        p_idx = int(p["para_index"])
        s_cp = int(p.get("slice_start_cp", 0))
        if "slice_end_cp" in p:
            e_cp = int(p["slice_end_cp"])
        else:
            e_cp = s_cp + len(str(p.get("text") or ""))
        if e_cp > s_cp:
            raw.append([p_idx, s_cp, p_idx, e_cp])
    return merge_read_spans([], raw) if raw else []


def spans_from_highlights(highlights: Sequence[dict[str, Any]]) -> list[list[int]]:
    raw = [
        [int(h["start_para_index"]), int(h["start_char_offset"]), int(h["end_para_index"]), int(h["end_char_offset"])]
        for h in highlights
    ]
    return merge_read_spans([], raw) if raw else []


def _collect_source_spans(
    paragraphs: Sequence[dict[str, Any]],
    highlights: Sequence[dict[str, Any]],
    chapter_summaries: Sequence[dict[str, Any]],
    journals: Sequence[dict[str, Any]],
) -> list[list[int]]:
    raw: list[list[int]] = []
    raw.extend(spans_from_paragraphs(paragraphs))
    raw.extend(spans_from_highlights(highlights))
    for item in (*chapter_summaries, *journals):
        for s in item.get("sources") or []:
            if isinstance(s, dict) and s.get("kind") == "span":
                raw.append([int(s["start_para"]), int(s["start_char"]), int(s["end_para"]), int(s["end_char"])])
    return merge_read_spans([], raw) if raw else []


def build_derived_sources(
    *,
    paragraphs: Sequence[dict[str, Any]] = (),
    highlights: Sequence[dict[str, Any]] = (),
    annotations: Sequence[dict[str, Any]] = (),
    chapter_summaries: Sequence[dict[str, Any]] = (),
    journals: Sequence[dict[str, Any]] = (),
    coverage_complete: bool = True,
    coverage_ratio: float = 1.0,
    chunks_sent: int = 1,
    chunks_total: int = 1,
    missing_chapters: Sequence[int] = (),
    partial_chapters: Sequence[int] = (),
) -> list[dict[str, Any]]:
    """记录完整依赖区间、依赖 ID 与覆盖度元数据，供阅读边界缩紧与依赖失效精确核验。"""
    sources: list[dict[str, Any]] = []
    for sp, so, ep, eo in _collect_source_spans(paragraphs, highlights, chapter_summaries, journals):
        sources.append({"kind": "span", "start_para": sp, "start_char": so, "end_para": ep, "end_char": eo})
    cov_entry: dict[str, Any] = {
        "kind": "coverage",
        "complete": bool(coverage_complete),
        "ratio": round(max(0.0, min(1.0, float(coverage_ratio))), 4),
        "chunks_sent": int(chunks_sent),
        "chunks_total": int(chunks_total),
    }
    if missing_chapters:
        cov_entry["missing_chapters"] = [int(i) for i in missing_chapters]
    if partial_chapters:
        cov_entry["partial_chapters"] = [int(i) for i in partial_chapters]
    sources.append(cov_entry)
    if paragraphs:
        first, last = paragraphs[0], paragraphs[-1]
        sources.append({
            "kind": "paragraph_range",
            "chapter_index": int(first["chapter_index"]),
            "start_para": int(first["para_index"]),
            "end_para": int(last["para_index"]),
            "book_id": str(first.get("book_id") or ""),
            "version_id": str(first.get("version_id") or ""),
        })
    for h in highlights:
        sources.append({"kind": "highlight", "id": str(h["id"]), "para_index": int(h["start_para_index"])})
    for a in annotations:
        sources.append({"kind": "annotation", "id": str(a["id"]), "highlight_id": str(a["highlight_id"])})
    for cs in chapter_summaries:
        sha = _chapter_summary_content_sha(cs)
        sources.append({"kind": "chapter_summary", "id": str(cs["id"]), "chapter_index": int(cs["chapter_index"]), "content_sha": sha})
    for j in journals:
        sources.append({"kind": "journal", "id": str(j["id"]), "round_number": int(j["round_number"])})
    return sources


def extract_coverage_meta(sources: Sequence[dict[str, Any]]) -> dict[str, Any]:
    for s in sources:
        if isinstance(s, dict) and s.get("kind") == "coverage":
            return {
                "coverage_complete": bool(s.get("complete", True)),
                "coverage_ratio": float(s.get("ratio", 1.0)),
                "chunks_sent": int(s.get("chunks_sent", 1)),
                "chunks_total": int(s.get("chunks_total", 1)),
                "missing_chapters": [int(i) for i in (s.get("missing_chapters") or [])],
                "partial_chapters": [int(i) for i in (s.get("partial_chapters") or [])],
            }
    return {
        "coverage_complete": True,
        "coverage_ratio": 1.0,
        "chunks_sent": 1,
        "chunks_total": 1,
        "missing_chapters": [],
        "partial_chapters": [],
    }


def compute_materials_fingerprint(
    *,
    paragraphs: Sequence[dict[str, Any]] = (),
    highlights: Sequence[dict[str, Any]] = (),
    annotations: Sequence[dict[str, Any]] = (),
) -> str:
    payload = {
        "spans": spans_from_paragraphs(paragraphs),
        "highlights": sorted(
            [
                [str(h["id"]), str(h.get("visibility") or ""), str(h.get("deleted_at") or ""),
                 h.get("start_para_index"), h.get("start_char_offset"), h.get("end_para_index"),
                 h.get("end_char_offset"), h.get("quote_text"), str(h.get("note_text") or "")]
                for h in highlights
            ]
        ),
        "annotations": sorted(
            [
                [str(a["id"]), str(a.get("visibility") or ""), str(a.get("deleted_at") or ""),
                 str(a.get("updated_at") or ""), str(a.get("body") or "")]
                for a in annotations
            ]
        ),
    }
    raw = json.dumps(payload, separators=(",", ":"), sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def verify_materials_unchanged(
    conn: sqlite3.Connection,
    space_id: str,
    persona_id: str | None,
    expected_fp: str,
    *,
    chapter_indices: Sequence[int] | None = None,
    filter_chapter_for_highlights: int | None = None,
    include_paragraphs: bool = True,
    include_notes: bool = True,
    shared_only: bool = False,
    for_user_sharing: bool = False,
) -> None:
    """在途整理写回前重核依赖材料指纹；若期间发生划线转私密/编辑/删除或边界收缩则拒写。"""
    if not expected_fp:
        return
    if persona_id:
        mat = ReadableMaterialFilter.load_summary_materials(
            conn, space_id, persona_id, chapter_indices=chapter_indices, for_user_sharing=for_user_sharing,
        )
        paras = mat["paragraphs"] if include_paragraphs else ()
        hls = [h for h in mat["highlights"] if filter_chapter_for_highlights is None or int(h["chapter_index"]) == int(filter_chapter_for_highlights)] if include_notes else ()
        allowed_ids = {str(h["id"]) for h in hls}
        anns = [a for a in mat["annotations"] if str(a["highlight_id"]) in allowed_ids] if include_notes else ()

    else:
        sp = conn.execute(
            "SELECT s.book_id, b.current_version_id, s.current_round "
            "FROM reading_spaces s JOIN reading_books b ON b.id = s.book_id WHERE s.id = ?",
            (space_id,),
        ).fetchone()
        if sp is None:
            raise Conflict("请求期间阅读空间已不存在，本次结果未写入")
        paras = []
        if include_paragraphs:
            if chapter_indices is not None and len(chapter_indices) > 0:
                idxs = [int(i) for i in chapter_indices]
                ph = ",".join("?" for _ in idxs)
                paras = [dict(r) for r in conn.execute(
                    f"SELECT para_index, text, char_count FROM reading_paragraphs WHERE book_id = ? AND version_id = ? AND chapter_index IN ({ph}) ORDER BY para_index ASC",
                    [sp["book_id"], sp["current_version_id"], *idxs],
                ).fetchall()]
            else:
                paras = [dict(r) for r in conn.execute(
                    "SELECT para_index, text, char_count FROM reading_paragraphs WHERE book_id = ? AND version_id = ? ORDER BY para_index ASC",
                    (sp["book_id"], sp["current_version_id"]),
                ).fetchall()]
        hls = [dict(r) for r in conn.execute(
            "SELECT * FROM reading_highlights WHERE space_id = ? AND book_id = ? AND version_id = ? AND round_number = ? AND deleted_at IS NULL",
            (space_id, sp["book_id"], sp["current_version_id"], int(sp["current_round"])),
        ).fetchall()] if include_notes else []
        if include_notes and filter_chapter_for_highlights is not None:
            hls = [h for h in hls if int(h["chapter_index"]) == int(filter_chapter_for_highlights)]
        allowed_ids = {str(h["id"]) for h in hls}
        anns = [dict(r) for r in conn.execute(
            "SELECT * FROM reading_annotations WHERE space_id = ? AND book_id = ? AND round_number = ? AND deleted_at IS NULL",
            (space_id, sp["book_id"], int(sp["current_round"])),
        ).fetchall() if str(r["highlight_id"]) in allowed_ids] if include_notes else []
    if shared_only:
        hls = [h for h in hls if h["visibility"] == "space"]
        shared_ids = {h["id"] for h in hls}
        anns = [a for a in anns if a["visibility"] == "space" and a["highlight_id"] in shared_ids]
    cur_fp = compute_materials_fingerprint(paragraphs=paras, highlights=hls, annotations=anns)
    if cur_fp != expected_fp:
        raise Conflict("请求期间依赖的正文、划线或批注已变更或转为私密，本次整理结果未写入")


def _parse_sources(item: dict[str, Any]) -> list[dict[str, Any]]:
    raw = item.get("sources")
    if isinstance(raw, list):
        return [s for s in raw if isinstance(s, dict)]
    txt = item.get("sources_json")
    if isinstance(txt, str) and txt:
        try:
            loaded = json.loads(txt)
            return [s for s in loaded if isinstance(s, dict)] if isinstance(loaded, list) else []
        except json.JSONDecodeError:
            return []
    return []


def _check_dependencies_live(
    conn: sqlite3.Connection,
    flt: ReadableMaterialFilter,
    sources: list[dict[str, Any]],
    *,
    allow_prior_round: bool,
    depth: int,
) -> bool:
    for s in sources:
        skind = s.get("kind")
        if skind == "highlight":
            row = conn.execute("SELECT * FROM reading_highlights WHERE id = ?", (str(s.get("id") or ""),)).fetchone()
            if row is None or not flt.is_highlight_allowed(dict(row), require_scope=True):
                return False
        elif skind == "annotation":
            row = conn.execute("SELECT * FROM reading_annotations WHERE id = ?", (str(s.get("id") or ""),)).fetchone()
            if row is None or row["deleted_at"] is not None:
                return False
            ann = dict(row)
            hl = conn.execute("SELECT * FROM reading_highlights WHERE id = ?", (str(ann["highlight_id"]),)).fetchone()
            if hl is None or not flt.is_highlight_allowed(dict(hl), require_scope=True):
                return False
            if not flt.is_annotation_allowed(ann, {str(hl["id"])}, require_scope=True):
                return False
        elif skind == "chapter_summary" and depth < 3:
            row = conn.execute("SELECT * FROM reading_chapter_summaries WHERE id = ?", (str(s.get("id") or ""),)).fetchone()
            if row is None:
                return False
            row_d = dict(row)
            if s.get("content_sha") and _chapter_summary_content_sha(row_d) != str(s["content_sha"]):
                return False
            if not is_derived_readable_for_persona(conn, flt, row_d, kind="chapter_summary", allow_prior_round=allow_prior_round, _depth=depth + 1):
                return False
        elif skind == "journal":
            row = conn.execute("SELECT * FROM reading_journals WHERE id = ?", (str(s.get("id") or ""),)).fetchone()
            if row is None or row["deleted_at"] is not None:
                return False
            j = dict(row)
            if not allow_prior_round and int(j["round_number"]) != flt.round_number:
                return False
            if str(j.get("visibility")) == "private" and not (j.get("author_kind") == "persona" and str(j.get("author_id")) == flt.persona_id):
                return False
    return True


def _extract_source_chapters(
    conn: sqlite3.Connection,
    flt: ReadableMaterialFilter,
    item: dict[str, Any],
    sources: list[dict[str, Any]],
    kind: str,
) -> set[int]:
    chapters: set[int] = set()
    if kind == "chapter_summary" and item.get("chapter_index") is not None:
        chapters.add(int(item["chapter_index"]))
    if kind == "stage_summary" and item.get("stage_start_chapter") is not None and item.get("stage_end_chapter") is not None:
        chapters.update(range(int(item["stage_start_chapter"]), int(item["stage_end_chapter"]) + 1))
    if kind == "annotation_digest" and item.get("chapter_index") is not None:
        chapters.add(int(item["chapter_index"]))
    if kind == "journal" and item.get("anchor_chapter_index") is not None:
        chapters.add(int(item["anchor_chapter_index"]))
    for s in sources:
        if s.get("chapter_index") is not None:
            chapters.add(int(s["chapter_index"]))
        elif s.get("kind") == "span" and flt.version_id:
            rows = conn.execute(
                "SELECT DISTINCT chapter_index FROM reading_paragraphs WHERE version_id = ? AND para_index BETWEEN ? AND ?",
                (flt.version_id, int(s["start_para"]), int(s["end_para"])),
            ).fetchall()
            chapters.update(int(r["chapter_index"]) for r in rows)
    return chapters


def is_derived_readable_for_persona(
    conn: sqlite3.Connection,
    flt: ReadableMaterialFilter,
    item: dict[str, Any],
    *,
    kind: str,
    allow_prior_round: bool = False,
    _depth: int = 0,
) -> bool:
    """第四期章节级简化校验：失效、作用域、来源章节全开放、等待书签上限与实时依赖存活。"""
    if item.get("is_stale"):
        return False
    if str(item.get("space_id") or "") != flt.space_id:
        return False
    if flt.book_id and str(item.get("book_id") or "") != flt.book_id:
        return False
    if flt.version_id and str(item.get("version_id") or "") != flt.version_id:
        return False
    if not allow_prior_round and int(item.get("round_number") or 0) != flt.round_number:
        return False

    if flt.for_user_sharing and kind == "journal" and str(item.get("visibility") or "space") != "space":
        return False
    sources = _parse_sources(item)
    src_chapters = _extract_source_chapters(conn, flt, item, sources, kind)
    is_ahead_space = flt.boundary.get("boundary_mode") == "independent" and bool(flt.boundary.get("allow_ahead"))
    require_sources = kind in ("chapter_summary", "stage_summary", "annotation_digest") or (
        kind == "journal" and (bool(item.get("is_generated")) or (flt.for_user_sharing and is_ahead_space))
    )
    if require_sources and not src_chapters:
        return False
    if any(not flt.is_chapter_opened(ch_idx) for ch_idx in src_chapters):
        return False

    if flt.cap_pos is not None:
        for s in sources:
            if s.get("kind") == "span" and (int(s["end_para"]), int(s["end_char"])) > flt.cap_pos:
                return False
        if item.get("covered_end_para") is not None and (int(item["covered_end_para"]), int(item.get("covered_end_char") or 0)) > flt.cap_pos:
            return False
        if kind == "journal" and item.get("anchor_para_index") is not None:
            if (int(item["anchor_para_index"]), int(item.get("anchor_char_offset") or 0)) > flt.cap_pos:
                return False
    return _check_dependencies_live(conn, flt, sources, allow_prior_round=allow_prior_round, depth=_depth)


def is_fact_readable_for_persona(conn: sqlite3.Connection, flt: ReadableMaterialFilter, fact: dict[str, Any]) -> bool:
    if str(fact.get("space_id") or "") != flt.space_id:
        return False
    if flt.version_id and str(fact.get("version_id") or "") != flt.version_id:
        return False
    if int(fact.get("round_number") or 0) != flt.round_number:
        return False
    if not flt.is_chapter_opened(int(fact["known_at_chapter"])):
        return False
    if flt.cap_pos is not None and (int(fact["known_at_para"]), int(fact["known_at_char"])) > flt.cap_pos:
        return False
    src_sum_id = fact.get("source_summary_id")
    if src_sum_id:
        srow = conn.execute("SELECT * FROM reading_chapter_summaries WHERE id = ?", (str(src_sum_id),)).fetchone()
        if srow is None or not is_derived_readable_for_persona(conn, flt, dict(srow), kind="chapter_summary"):
            return False
    return True


def invalidate_derived_for_space_tx(
    conn: sqlite3.Connection,
    space_id: str,
    *,
    chapter_index: int | None = None,
    invalidate_digests: bool = True,
    invalidate_stages: bool = False,
    invalidate_chapters: bool = False,
) -> None:
    """在划线变更、撤权、收紧边界或章节摘要修改时批量标记派生材料失效。"""
    now = utcnow_iso()
    if invalidate_digests:
        if chapter_index is None:
            conn.execute("UPDATE reading_annotation_digests SET is_stale = 1, updated_at = ? WHERE space_id = ?", (now, space_id))
        else:
            conn.execute(
                "UPDATE reading_annotation_digests SET is_stale = 1, updated_at = ? "
                "WHERE space_id = ? AND (scope_kind = 'space' OR chapter_index = ?)",
                (now, space_id, int(chapter_index)),
            )
    if invalidate_stages:
        if chapter_index is None:
            conn.execute("UPDATE reading_stage_summaries SET is_stale = 1, updated_at = ? WHERE space_id = ?", (now, space_id))
        else:
            conn.execute(
                "UPDATE reading_stage_summaries SET is_stale = 1, updated_at = ? "
                "WHERE space_id = ? AND stage_start_chapter <= ? AND stage_end_chapter >= ?",
                (now, space_id, int(chapter_index), int(chapter_index)),
            )
    if invalidate_chapters:
        if chapter_index is None:
            conn.execute("UPDATE reading_chapter_summaries SET is_stale = 1, updated_at = ? WHERE space_id = ?", (now, space_id))
        else:
            conn.execute(
                "UPDATE reading_chapter_summaries SET is_stale = 1, updated_at = ? WHERE space_id = ? AND chapter_index = ?",
                (now, space_id, int(chapter_index)),
            )

def _chapter_summary_content_sha(cs: dict[str, Any]) -> str:
    raw = json.dumps(
        [str(cs.get("id") or ""), str(cs.get("summary_text") or ""), str(cs.get("updated_at") or "")],
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def compute_chapter_summaries_fingerprint(chapter_summaries: Sequence[dict[str, Any]]) -> str:
    """P3-08: 冻结阶段摘要所依赖章节摘要的 ID、修订时间、失效状态、覆盖度及正文指纹。"""
    items = []
    for cs in chapter_summaries:
        kp = cs.get("key_points") if isinstance(cs.get("key_points"), list) else json.loads(str(cs.get("key_points_json") or "[]"))
        srcs = cs.get("sources") if isinstance(cs.get("sources"), list) else json.loads(str(cs.get("sources_json") or "[]"))
        items.append([
            str(cs.get("id") or ""),
            int(cs.get("chapter_index", 0)),
            str(cs.get("updated_at") or ""),
            bool(cs.get("is_stale")),
            bool(cs.get("is_manual_override")),
            str(cs.get("summary_text") or ""),
            kp,
            srcs,
        ])
    items.sort(key=lambda x: (x[1], x[0]))
    raw = json.dumps(items, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def verify_stage_dependencies_unchanged(
    conn: sqlite3.Connection,
    *,
    space_id: str,
    version_id: str,
    round_number: int,
    start_chapter: int,
    end_chapter: int,
    persona_id: str | None,
    expected_ids: Sequence[str],
    expected_fp: str,
    existing_stage_state: tuple[str, str, int] | None,
) -> None:
    """P3-08: 事务内复核阶段摘要来源章节摘要及目标阶段记录未发生变更或失效。"""
    cur_stage = conn.execute(
        "SELECT id, updated_at, is_stale FROM reading_stage_summaries "
        "WHERE space_id = ? AND version_id = ? AND round_number = ? "
        "AND stage_start_chapter = ? AND stage_end_chapter = ?",
        (space_id, version_id, int(round_number), int(start_chapter), int(end_chapter)),
    ).fetchone()
    cur_state = (str(cur_stage["id"]), str(cur_stage["updated_at"]), int(cur_stage["is_stale"])) if cur_stage else None
    if cur_state != existing_stage_state:
        raise Conflict("请求期间来源章节摘要或阶段记忆已变更或失效，本次阶段摘要结果未写入")

    raw_rows = [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM reading_chapter_summaries "
            "WHERE space_id = ? AND version_id = ? AND round_number = ? "
            "AND chapter_index BETWEEN ? AND ? ORDER BY chapter_index ASC",
            (space_id, version_id, int(round_number), int(start_chapter), int(end_chapter)),
        ).fetchall()
    ]
    flt = ReadableMaterialFilter.for_persona(conn, space_id, persona_id) if persona_id else None
    live_rows: list[dict[str, Any]] = []
    for r in raw_rows:
        if r.get("is_stale"):
            continue
        if flt is not None and not is_derived_readable_for_persona(conn, flt, r, kind="chapter_summary"):
            continue
        live_rows.append(r)

    live_ids = [str(r["id"]) for r in live_rows]
    if live_ids != [str(i) for i in expected_ids]:
        raise Conflict("请求期间来源章节摘要或阶段记忆已变更或失效，本次阶段摘要结果未写入")
    if compute_chapter_summaries_fingerprint(live_rows) != expected_fp:
        raise Conflict("请求期间来源章节摘要或阶段记忆已变更或失效，本次阶段摘要结果未写入")
