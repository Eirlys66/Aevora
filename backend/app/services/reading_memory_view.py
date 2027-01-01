"""书籍记忆观察与上下文预览。复用 reading_get_context 核心组装，仅向界面投影用户可见字段。"""

from __future__ import annotations

import json
from contextlib import closing
from typing import Any

from ..config import Settings
from ..db import connect
from ..errors import Forbidden
from . import (
    reading_bookmarks, reading_facts, reading_journal,
    reading_resume_settings, reading_summaries, reading_tools,
)
from .reading_permissions import assert_space_access, list_opened_chapters_conn, owner_reader

Row = dict[str, Any]


def _inventory(settings: Settings, space: Row, opened: set[int]) -> dict[str, list[Row]]:
    args = (settings, space["space_id"], owner_reader(settings.owner_id))
    rnd = space["current_round"]
    shared = space["space_kind"] == "coread"

    def visible(ch: int | None) -> bool:
        return not shared or ch is None or ch in opened

    digests = reading_summaries.list_annotation_digests(*args, round_number=rnd)
    if shared and digests:
        with closing(connect(settings.db_path)) as conn:
            allowed = {row["id"] for row in conn.execute(
                "SELECT id, chapter_index FROM reading_highlights WHERE space_id=? AND version_id=? "
                "AND round_number=? AND deleted_at IS NULL AND visibility='space'",
                (space["space_id"], space["current_version_id"], rnd),
            ) if visible(row["chapter_index"])}
        digests = [d for d in digests if visible(d["chapter_index"]) and all(
            source["id"] in allowed for source in d.get("sources", []) if source.get("kind") == "highlight"
        )]

    return {
        "recent_chapter_summaries": [
            r for r in reading_summaries.list_chapter_summaries(*args, round_number=rnd)
            if visible(r["chapter_index"])
        ],
        "stage_summaries": reading_summaries.list_stage_summaries(*args, round_number=rnd),
        "facts": [
            r for r in reading_facts.list_facts_as_of(*args, round_number=rnd)
            if visible(r["known_at_chapter"])
        ],
        "annotation_digests": digests,
        "latest_journals": [
            r for r in reading_journal.list_journals(*args, round_number=rnd)
            if r.get("version_id") == space["current_version_id"]
        ],
    }


def _describe(kind: str, r: Row) -> tuple[str, str]:
    if kind == "facts":
        return f'{r["entity_name"]} · {r["fact_key"]} · v{r["fact_version"]}', r["fact_value"]
    if kind == "latest_journals":
        author = "我" if r["author_kind"] == "user" else "共读伙伴"
        return f'{author} · {r["title"] or "未题名手记"}', r["body"]
    if kind == "stage_summaries":
        return f'第 {r["stage_start_chapter"]+1}–{r["stage_end_chapter"]+1} 章', r["summary_text"]
    if kind == "annotation_digests":
        ch = r["chapter_index"]
        return ("全书讨论" if ch is None else f"第 {ch+1} 章讨论"), r["digest_text"]
    return r["chapter_title"] or f'第 {r["chapter_index"]+1} 章', r["summary_text"]


def _compare(kind: str, rows: list[Row], preview: Row, candidates: set[str]) -> list[Row]:
    selected = {r["id"]: r for r in preview.get(kind, [])}
    result = []
    for row in rows:
        title, body = _describe(kind, row)
        item = None if row.get("visibility") == "private" else selected.get(row["id"])
        excerpt = _describe(kind, item)[1] if item else None
        result.append({
            "id": row["id"], "title": title, "body": body,
            "stale": bool(row.get("is_stale")), "private": row.get("visibility") == "private",
            "manual": bool(row.get("is_manual_override")),
            "chapter": row.get("chapter_index", row.get("known_at_chapter")),
            "candidate": row["id"] in candidates, "excerpt": excerpt,
        })
    return result


def _detect_hidden_in_budget(resume: Row, library: dict[str, list[Row]], visible_bms: set[str], opened: set[int]) -> bool:
    for key in ("recent_chapter_summaries", "stage_summaries", "facts", "annotation_digests", "latest_journals"):
        vis_ids = {r["id"] for r in library.get(key, []) if r.get("visibility") != "private"}
        if any(r["id"] not in vis_ids for r in resume.get(key) or []):
            return True
    if any(r["id"] not in visible_bms for r in resume.get("bookmarks") or []):
        return True
    if any(r.get("chapter_index") not in opened for r in resume.get("pending_questions") or []):
        return True
    if any(r.get("chapter_index") not in opened for r in resume.get("fallback_excerpts") or []):
        return True
    return False


def _compact_size(obj: Any) -> int:
    return len(json.dumps(obj, ensure_ascii=False, separators=(",", ":")))


def inspect_memory(settings: Settings, space_id: str) -> Row:
    with closing(connect(settings.db_path)) as conn:
        space = assert_space_access(conn, space_id, owner_reader(settings.owner_id))
        opened = set(list_opened_chapters_conn(conn, space_id, space["current_version_id"], space["current_round"]))
        pid = space["persona_id"]
        person = conn.execute("SELECT label FROM daily_personas WHERE id=?", (pid,)).fetchone()

    resume_cfg = reading_resume_settings.get_resume_settings(settings)
    library = _inventory(settings, space, opened)
    candidates: set[str] = set()
    resume_stats: dict[str, Any] = {}
    tool_payload: Row = {}
    budget_meta: Row = {}
    reason = ""
    if not person:
        reason = "这是独读空间。进入与伙伴的共读空间后可预览前情。"
    else:
        try:
            tool_payload, budget_meta = reading_tools.build_get_context_payload(
                settings, pid, space_id,
                log_skimmed=False, candidate_ids=candidates, stats_out=resume_stats,
            )
        except Forbidden as exc:
            reason = str(exc)

    resume = tool_payload.get("resume") or {}
    # Never serialize the raw persona payload. Only match visible records and project safe fields.
    groups = {key: _compare(key, rows, resume, candidates) for key, rows in library.items()}
    result: Row = {
        "title": space["title"], "round": space["current_round"], "persona": person["label"] if person else "",
        "groups": groups, "reason": reason, "settings": resume_cfg, "preview": None,
    }
    if resume:
        visible_bms = {r["id"] for r in reading_bookmarks.list_bookmarks(settings, space_id, owner_reader(settings.owner_id))}
        prog_self = (tool_payload.get("progress") or {}).get("self") or {}
        result["preview"] = {
            "configured_budget": int(budget_meta.get("configured_budget") or resume_cfg["resume_max_chars"]),
            "budget": int(budget_meta.get("effective_budget") or resume_cfg["resume_max_chars"]),
            "capped_by_model_window": bool(budget_meta.get("capped_by_model_window")),
            "model_max_input_tokens": budget_meta.get("model_max_input_tokens"),
            "size": _compact_size(resume),
            "tool_size": _compact_size(tool_payload),
            "trimmed": bool(resume.get("budget_trimmed")),
            "overall_status": str(resume_stats.get("overall_status") or "无可用记忆"),
            "categories": list(resume_stats.get("categories") or []),
            "has_hidden_in_budget": _detect_hidden_in_budget(resume, library, visible_bms, opened),
            "chapter": prog_self.get("chapter_index"),
            "opened": len(opened),
            "ahead": space["boundary_mode"] == "independent" and bool(space["allow_ahead"]),
            "bookmarks": [r.get("message") or "无留言书签" for r in resume["bookmarks"] if r["id"] in visible_bms],
            "pending": [r["body"] for r in resume["pending_questions"] if r["chapter_index"] in opened],
            "fallback": [r["text"] for r in resume["fallback_excerpts"] if r["chapter_index"] in opened],
        }
    return result
