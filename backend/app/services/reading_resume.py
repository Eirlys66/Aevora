"""列车读书室第三期：隔日/长期续读上下文恢复、预算裁剪与无整理模型回退。"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from typing import Any

from ..config import Settings
from ..db import connect, tx
from . import reading_bookmarks, reading_facts, reading_journal, reading_summaries
from .reading_filter import ReadableMaterialFilter
from .reading_organizer import get_engagement_counts, get_organizer_status, record_engagement
from .reading_resume_budget import apply_layered_resume_budget
from .reading_permissions import ReaderIdentity, assert_space_access


def _load_pending_questions(conn: sqlite3.Connection, space: dict[str, Any], reader: ReaderIdentity, flt: ReadableMaterialFilter | None) -> list[dict[str, Any]]:
    params: list[Any] = [str(space["space_id"]), int(space["current_round"]), int(space["current_round"]), str(space.get("current_version_id") or "")]
    extra = ""
    if reader.kind == "persona":
        extra = " AND a.pending_for_persona_id = ? AND (h.visibility = 'space' OR (h.author_kind = 'persona' AND h.author_id = ?))"
        params.extend([reader.reader_id, reader.reader_id])
    rows = [
        dict(r)
        for r in conn.execute(
            f"""
            SELECT a.id, a.highlight_id, a.body, a.round_number, a.created_at,
                   h.chapter_index, h.start_para_index, h.start_char_offset,
                   h.end_para_index, h.end_char_offset
            FROM reading_annotations a
            JOIN reading_highlights h ON h.id = a.highlight_id
            WHERE a.space_id = ? AND a.round_number = ? AND h.round_number = ? AND h.version_id = ?
              AND a.reply_state = 'pending_partner'
              AND a.deleted_at IS NULL AND h.deleted_at IS NULL AND h.anchor_status!='unmatched'{extra}
            ORDER BY a.created_at ASC LIMIT 30
            """,
            params,
        ).fetchall()
    ]
    return flt.filter_pending_questions(rows)[:20] if flt is not None else rows[:20]


def _load_fallback_excerpts(conn: sqlite3.Connection, space: dict[str, Any], reader: ReaderIdentity, flt: ReadableMaterialFilter | None) -> list[dict[str, Any]]:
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
            clipped, s_cp, e_cp, _ = flt.clip_paragraph(int(r["para_index"]), txt)
            if not clipped:
                continue
            out.append({"chapter_index": int(r["chapter_index"]), "para_index": int(r["para_index"]), "slice_start_cp": s_cp, "text": clipped[:320]})
        elif txt:
            out.append({"chapter_index": int(r["chapter_index"]), "para_index": int(r["para_index"]), "slice_start_cp": 0, "text": txt[:320]})
    return out


PERSONA_RESUME_CHARS = 3000


def build_resume_context(
    settings: Settings,
    space_id: str,
    reader: ReaderIdentity,
    *,
    max_chars: int = 4000,
    log_skimmed: bool = True,
    candidate_ids: set[str] | None = None,
) -> dict[str, Any]:
    """按提案顺序组装续读上下文：轮次、书签、待回复、手记、近5章摘要、阶段摘要、事实、批注摘要及回退原文。"""
    with closing(connect(settings.db_path)) as conn:
        space = assert_space_access(conn, space_id, reader)
        cur_round = int(space["current_round"])
        total_rounds = int(conn.execute("SELECT COUNT(*) FROM reading_rounds WHERE space_id = ?", (space_id,)).fetchone()[0] or 1)
        flt = ReadableMaterialFilter.for_persona(conn, space_id, reader.reader_id) if reader.kind == "persona" else None
        pending = _load_pending_questions(conn, space, reader, flt)
        counts = get_engagement_counts(conn, space_id, round_number=cur_round)
        fallback = []
        ch_sums = reading_summaries.list_chapter_summaries(settings, space_id, reader, round_number=cur_round)
        stage_sums = reading_summaries.list_stage_summaries(settings, space_id, reader, round_number=cur_round)
        digests = reading_summaries.list_annotation_digests(settings, space_id, reader, round_number=cur_round)
        journals = reading_journal.list_journals(settings, space_id, reader, round_number=cur_round)[:3]
        facts = reading_facts.list_facts_as_of(settings, space_id, reader, round_number=cur_round)
        bms = reading_bookmarks.list_bookmarks(settings, space_id, reader)
        active_bms = [b for b in bms if b.get("status") in {"active", "partner_arrived", "both_arrived"}]
        if not ch_sums and not stage_sums:
            fallback = _load_fallback_excerpts(conn, space, reader, flt)

    recent_chs = ch_sums[-5:]
    earlier_limit = recent_chs[0]["chapter_index"] if recent_chs else 10**9
    earlier_stages = [s for s in stage_sums if int(s["stage_end_chapter"]) < int(earlier_limit)] or stage_sums

    payload: dict[str, Any] = {
        "space_id": space_id,
        "round": {"current_round": cur_round, "total_rounds": max(total_rounds, cur_round)},
        "organizer": {"configured": (st := get_organizer_status(settings, space_id))["configured"], "model": st["model"], "disclosure_acknowledged": st["disclosure_acknowledged"]},
        "engagement_counts": counts,
        "used_fallback": bool(fallback),
        "bookmarks": active_bms,
        "pending_questions": pending,
        "latest_journals": [
            {"id": j["id"], "author_kind": j["author_kind"], "title": j["title"], "body": j["body"][:400], "round_number": j["round_number"], "created_at": j["created_at"]}
            for j in journals
        ],
        "recent_chapter_summaries": [
            {"id": s["id"], "chapter_index": s["chapter_index"], "chapter_title": s["chapter_title"], "summary_text": s["summary_text"][:500], "is_manual_override": s["is_manual_override"]}
            for s in recent_chs
        ],
        "stage_summaries": [
            {"id": s["id"], "stage_start_chapter": s["stage_start_chapter"], "stage_end_chapter": s["stage_end_chapter"], "summary_text": s["summary_text"][:600]}
            for s in earlier_stages
        ],
        "facts": [
            {"id": f["id"], "entity_kind": f["entity_kind"], "entity_name": f["entity_name"], "fact_key": f["fact_key"], "fact_value": f["fact_value"], "known_at_chapter": f["known_at_chapter"], "fact_version": f["fact_version"]}
            for f in facts[:30]
        ],
        "annotation_digests": [
            {"id": d["id"], "scope_kind": d["scope_kind"], "chapter_index": d["chapter_index"], "digest_text": d["digest_text"][:500], "is_stale": d["is_stale"]}
            for d in digests[:3]
        ],
        "fallback_excerpts": fallback,
    }
    if candidate_ids is not None:
        for rows in payload.values():
            if isinstance(rows, list):
                candidate_ids.update(row["id"] for row in rows if "id" in row)
    trimmed = apply_layered_resume_budget(payload, max_chars)

    if reader.kind == "persona" and log_skimmed and space.get("current_version_id"):
        with closing(connect(settings.db_path)) as conn, tx(conn):
            record_engagement(
                conn, space_id=space_id, book_id=str(space["book_id"]), version_id=str(space["current_version_id"]),
                round_number=cur_round, actor_kind="persona", actor_id=reader.reader_id,
                engagement_kind="skimmed", target_kind="resume_context", target_id=space_id,
                detail={"used_fallback": bool(fallback), "chapter_summaries": len(trimmed["recent_chapter_summaries"])},
            )
            trimmed["engagement_counts"] = get_engagement_counts(conn, space_id, round_number=cur_round)
    return trimmed
