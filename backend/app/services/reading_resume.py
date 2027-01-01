"""列车读书室 R1：隔日/长期续读上下文恢复、轻量模型投影与候选排序优化。"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from typing import Any

from ..config import Settings
from ..db import connect, tx
from . import reading_bookmarks, reading_facts, reading_journal, reading_resume_settings, reading_summaries
from .reading_filter import ReadableMaterialFilter
from .reading_organizer import get_engagement_counts, get_organizer_status, record_engagement
from .reading_permissions import ReaderIdentity, assert_space_access
from .reading_resume_budget import apply_layered_resume_budget

PERSONA_RESUME_CHARS = reading_resume_settings.DEFAULT_RESUME_BUDGET
MAX_RECENT_CHAPTERS = 8
CHAPTER_SUMMARY_MAX_CHARS = 800
STAGE_SUMMARY_MAX_CHARS = 1500
MAX_LATEST_JOURNALS = 3
JOURNAL_BODY_MAX_CHARS = 800
MAX_ANNOTATION_DIGESTS = 3
DIGEST_TEXT_MAX_CHARS = 800
MAX_FACTS = 30
MAX_PENDING_QUESTIONS = 20


def project_bookmark(bm: dict[str, Any]) -> dict[str, Any]:
    """轻量书签投影：仅保留后续操作与位置所需字段，移除重复 ID/幂等键/通知内部字段。"""
    out: dict[str, Any] = {
        "id": bm["id"],
        "kind": bm["kind"],
        "status": bm["status"],
        "proposer_kind": bm["proposer_kind"],
        "waiting_for_kind": bm["waiting_for_kind"],
        "chapter_index": bm["chapter_index"],
        "para_index": bm["para_index"],
        "char_offset": bm["char_offset"],
    }
    msg = str(bm.get("message") or "").strip()
    if msg:
        out["message"] = msg
    preview = str(bm.get("quote_preview") or "").strip()
    if preview:
        out["quote_preview"] = preview
    return out


def project_pending_question(row: dict[str, Any]) -> dict[str, Any]:
    """轻量待回复问题投影：保留回复与原句定位标识，移除冗余时间戳与字符坐标。"""
    out: dict[str, Any] = {
        "id": row["id"],
        "highlight_id": row["highlight_id"],
        "chapter_index": row["chapter_index"],
        "start_para_index": row["start_para_index"],
        "body": str(row.get("body") or ""),
    }
    quote = str(row.get("quote_text") or "").strip()
    if quote:
        out["quote_text"] = quote[:120]
    return out


def _load_pending_questions(
    conn: sqlite3.Connection,
    space: dict[str, Any],
    reader: ReaderIdentity,
    flt: ReadableMaterialFilter | None,
) -> tuple[list[dict[str, Any]], int]:
    """先按权限与可见性过滤全部待回复，再截取有限续读候选并记录超出数量。"""
    params: list[Any] = [str(space["space_id"]), int(space["current_round"]), int(space["current_round"]), str(space.get("current_version_id") or "")]
    extra = ""
    if reader.kind == "persona":
        extra = " AND a.pending_for_persona_id = ? AND h.visibility = 'space' AND a.visibility = 'space'"
        params.append(reader.reader_id)
    rows = [
        dict(r)
        for r in conn.execute(
            f"""
            SELECT a.id, a.highlight_id, a.body, a.round_number, a.created_at,
                   h.chapter_index, h.start_para_index, h.start_char_offset,
                   h.end_para_index, h.end_char_offset, h.quote_text
            FROM reading_annotations a
            JOIN reading_highlights h ON h.id = a.highlight_id
            WHERE a.space_id = ? AND a.round_number = ? AND h.round_number = ? AND h.version_id = ?
              AND a.reply_state = 'pending_partner'
              AND a.deleted_at IS NULL AND h.deleted_at IS NULL AND h.anchor_status!='unmatched'{extra}
            ORDER BY a.created_at ASC, a.id ASC
            """,
            params,
        ).fetchall()
    ]
    filtered = flt.filter_pending_questions(rows) if flt is not None else rows
    extra_count = max(0, len(filtered) - MAX_PENDING_QUESTIONS)
    return [project_pending_question(r) for r in filtered[:MAX_PENDING_QUESTIONS]], extra_count


def _load_fallback_excerpts(
    conn: sqlite3.Connection,
    space: dict[str, Any],
    reader: ReaderIdentity,
    flt: ReadableMaterialFilter | None,
) -> list[dict[str, Any]]:
    ver_id = str(space.get("current_version_id") or "")
    if not ver_id:
        return []
    prog = conn.execute(
        "SELECT chapter_index, para_index FROM reading_progress WHERE space_id = ? AND reader_kind = ? AND reader_id = ?",
        (space["space_id"], reader.kind, reader.reader_id),
    ).fetchone()
    anchor_p = int(prog["para_index"]) if prog else 0
    rows = [
        dict(r)
        for r in conn.execute(
            "SELECT chapter_index, para_index, text FROM reading_paragraphs "
            "WHERE version_id = ? AND para_index BETWEEN ? AND ? ORDER BY para_index ASC LIMIT 8",
            (ver_id, max(0, anchor_p - 3), anchor_p + 2),
        ).fetchall()
    ]
    out: list[dict[str, Any]] = []
    for r in rows:
        txt = str(r.get("text") or "")
        if flt is not None:
            clipped, s_cp, _e_cp, _ = flt.clip_paragraph(int(r["para_index"]), txt)
            if not clipped:
                continue
            out.append({"chapter_index": int(r["chapter_index"]), "para_index": int(r["para_index"]), "slice_start_cp": s_cp, "text": clipped[:320]})
        elif txt:
            out.append({"chapter_index": int(r["chapter_index"]), "para_index": int(r["para_index"]), "slice_start_cp": 0, "text": txt[:320]})
    return out


def _select_digests(digests: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """优先保留全书讨论摘要 + 最新章节批注摘要，避免只取最早 3 章。"""
    whole = [d for d in digests if d.get("chapter_index") is None]
    per_ch = sorted(
        (d for d in digests if d.get("chapter_index") is not None),
        key=lambda d: (int(d["chapter_index"]), str(d.get("updated_at") or "")),
        reverse=True,
    )
    return (whole[:1] + per_ch)[:MAX_ANNOTATION_DIGESTS]


def _select_recent_facts(facts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """按出现章节/段落/版本降序选取最新 30 条，确保裁剪时先淘汰较远事实。"""
    ordered = sorted(
        facts,
        key=lambda f: (
            int(f.get("known_at_chapter") or 0),
            int(f.get("known_at_para") or 0),
            int(f.get("fact_version") or 0),
            str(f.get("id") or ""),
        ),
        reverse=True,
    )
    return ordered[:MAX_FACTS]


def _select_journals(journals: list[dict[str, Any]], version_id: str) -> list[dict[str, Any]]:
    cur = [j for j in journals if not version_id or str(j.get("version_id") or "") == version_id]
    return sorted(cur, key=lambda j: str(j.get("created_at") or ""), reverse=True)[:MAX_LATEST_JOURNALS]


def build_resume_context(
    settings: Settings,
    space_id: str,
    reader: ReaderIdentity,
    *,
    max_chars: int | None = None,
    log_skimmed: bool = True,
    candidate_ids: set[str] | None = None,
    for_model: bool = False,
    stats_out: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """组装续读上下文：轻量投影、近期优先候选上限、渐进式预算裁剪与可选统计输出。"""
    effective_budget = reading_resume_settings.get_resume_max_chars(settings) if max_chars is None else int(max_chars)
    with closing(connect(settings.db_path)) as conn:
        space = assert_space_access(conn, space_id, reader)
        cur_round = int(space["current_round"])
        ver_id = str(space.get("current_version_id") or "")
        total_rounds = int(conn.execute("SELECT COUNT(*) FROM reading_rounds WHERE space_id = ?", (space_id,)).fetchone()[0] or 1)
        flt = ReadableMaterialFilter.for_persona(conn, space_id, reader.reader_id) if reader.kind == "persona" else None
        pending, extra_pending = _load_pending_questions(conn, space, reader, flt)
        counts = None if for_model else get_engagement_counts(conn, space_id, round_number=cur_round)
        fallback: list[dict[str, Any]] = []
        ch_sums = reading_summaries.list_chapter_summaries(settings, space_id, reader, round_number=cur_round)
        stage_sums = reading_summaries.list_stage_summaries(settings, space_id, reader, round_number=cur_round)
        digests = reading_summaries.list_annotation_digests(settings, space_id, reader, round_number=cur_round)
        journals = reading_journal.list_journals(settings, space_id, reader, round_number=cur_round)
        facts = reading_facts.list_facts_as_of(settings, space_id, reader, round_number=cur_round)
        bms = reading_bookmarks.list_bookmarks(settings, space_id, reader)
        active_bms = [project_bookmark(b) for b in bms if b.get("status") in {"active", "partner_arrived", "both_arrived"}]
        if not ch_sums and not stage_sums:
            fallback = _load_fallback_excerpts(conn, space, reader, flt)

    recent_chs = ch_sums[-MAX_RECENT_CHAPTERS:]
    earlier_limit = recent_chs[0]["chapter_index"] if recent_chs else 10**9
    earlier_stages = [s for s in stage_sums if int(s["stage_end_chapter"]) < int(earlier_limit)] or stage_sums
    chosen_journals = _select_journals(journals, ver_id)
    chosen_digests = _select_digests(digests)
    chosen_facts = _select_recent_facts(facts)

    payload: dict[str, Any] = {
        "round": {"current_round": cur_round, "total_rounds": max(total_rounds, cur_round)},
        "used_fallback": bool(fallback),
        "bookmarks": active_bms,
        "pending_questions": pending,
        "latest_journals": [
            {"id": j["id"], "author_kind": j["author_kind"], "title": j["title"], "body": j["body"][:JOURNAL_BODY_MAX_CHARS], "round_number": j["round_number"]}
            for j in chosen_journals
        ],
        "recent_chapter_summaries": [
            {"id": s["id"], "chapter_index": s["chapter_index"], "chapter_title": s["chapter_title"], "summary_text": s["summary_text"][:CHAPTER_SUMMARY_MAX_CHARS], "is_manual_override": s["is_manual_override"]}
            for s in recent_chs
        ],
        "stage_summaries": [
            {"id": s["id"], "stage_start_chapter": s["stage_start_chapter"], "stage_end_chapter": s["stage_end_chapter"], "summary_text": s["summary_text"][:STAGE_SUMMARY_MAX_CHARS]}
            for s in earlier_stages
        ],
        "facts": [
            {"id": f["id"], "entity_kind": f["entity_kind"], "entity_name": f["entity_name"], "fact_key": f["fact_key"], "fact_value": f["fact_value"], "known_at_chapter": f["known_at_chapter"], "fact_version": f["fact_version"]}
            for f in chosen_facts
        ],
        "annotation_digests": [
            {"id": d["id"], "scope_kind": d["scope_kind"], "chapter_index": d["chapter_index"], "digest_text": d["digest_text"][:DIGEST_TEXT_MAX_CHARS], **({"is_stale": True} if d.get("is_stale") else {})}
            for d in chosen_digests
        ],
        "fallback_excerpts": fallback,
    }
    if not for_model:
        st = get_organizer_status(settings, space_id)
        payload["space_id"] = space_id
        payload["organizer"] = {"configured": st["configured"], "model": st["model"], "disclosure_acknowledged": st["disclosure_acknowledged"]}
        payload["engagement_counts"] = counts
    if candidate_ids is not None:
        for rows in payload.values():
            if isinstance(rows, list):
                candidate_ids.update(row["id"] for row in rows if isinstance(row, dict) and "id" in row)
    extra_omitted = {"pending_questions": extra_pending} if extra_pending else None
    trimmed = apply_layered_resume_budget(payload, effective_budget, stats_out=stats_out, extra_omitted=extra_omitted)

    if reader.kind == "persona" and log_skimmed and ver_id:
        with closing(connect(settings.db_path)) as conn, tx(conn):
            record_engagement(
                conn, space_id=space_id, book_id=str(space["book_id"]), version_id=ver_id,
                round_number=cur_round, actor_kind="persona", actor_id=reader.reader_id,
                engagement_kind="skimmed", target_kind="resume_context", target_id=space_id,
                detail={"used_fallback": bool(fallback), "chapter_summaries": len(trimmed["recent_chapter_summaries"])},
            )
            if not for_model:
                trimmed["engagement_counts"] = get_engagement_counts(conn, space_id, round_number=cur_round)
    return trimmed
