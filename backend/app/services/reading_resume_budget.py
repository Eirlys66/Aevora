"""列车读书室 R1：渐进式续读预算裁剪、防饿死软上限与来源索引严格同步。"""

from __future__ import annotations

import json
from typing import Any

CATEGORY_LABELS: dict[str, str] = {
    "bookmarks": "书签",
    "pending_questions": "待回复留言",
    "stage_summaries": "阶段摘要",
    "recent_chapter_summaries": "章节摘要",
    "facts": "人物与事件",
    "annotation_digests": "批注摘要",
    "latest_journals": "阅读手记",
    "fallback_excerpts": "附近原文",
}
_ORDERED_CATEGORIES = tuple(CATEGORY_LABELS.keys())
_MEMORY_CATEGORIES = (
    "stage_summaries",
    "recent_chapter_summaries",
    "facts",
    "annotation_digests",
    "latest_journals",
    "fallback_excerpts",
)
_TEXT_FIELD: dict[str, str] = {
    "bookmarks": "message",
    "pending_questions": "body",
    "stage_summaries": "summary_text",
    "recent_chapter_summaries": "summary_text",
    "facts": "fact_value",
    "annotation_digests": "digest_text",
    "latest_journals": "body",
    "fallback_excerpts": "text",
}


def estimate_chars(payload: dict[str, Any]) -> int:
    return len(json.dumps(payload, ensure_ascii=False, separators=(",", ":")))


def _clip(text: str, limit: int) -> str:
    s = str(text or "")
    return s if len(s) <= limit else s[: max(0, limit - 1)] + "…"


def _shorten_field(item: dict[str, Any], field: str, limit: int) -> bool:
    raw = item.get(field)
    if not isinstance(raw, str) or len(raw) <= limit:
        return False
    item[field] = _clip(raw, limit)
    return True


def _shorten_list(rows: list[dict[str, Any]], field: str, limit: int) -> bool:
    changed = False
    for row in rows:
        if _shorten_field(row, field, limit):
            changed = True
    return changed


def rebuild_resume_sources(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """严格根据当前仍保留在 payload 中的条目重建精简 sources，绝不遗留孤儿来源。"""
    sources: list[dict[str, Any]] = []
    for s in payload.get("stage_summaries") or []:
        sources.append({"kind": "stage_summary", "id": s["id"], "range": [s["stage_start_chapter"], s["stage_end_chapter"]]})
    for c in payload.get("recent_chapter_summaries") or []:
        sources.append({"kind": "chapter_summary", "id": c["id"], "chapter_index": c["chapter_index"]})
    for d in payload.get("annotation_digests") or []:
        entry: dict[str, Any] = {"kind": "annotation_digest", "id": d["id"]}
        if d.get("is_stale"):
            entry["is_stale"] = True
        sources.append(entry)
    for j in payload.get("latest_journals") or []:
        sources.append({"kind": "journal", "id": j["id"]})
    for f in payload.get("facts") or []:
        sources.append({"kind": "fact", "id": f["id"], "ch": f["known_at_chapter"]})
    for ex in payload.get("fallback_excerpts") or []:
        sources.append({"kind": "original_excerpt", "chapter_index": ex["chapter_index"], "para_index": ex["para_index"]})
    return sources


def _snapshot_initial(payload: dict[str, Any]) -> dict[str, dict[str, Any]]:
    snap: dict[str, dict[str, Any]] = {}
    for key in _ORDERED_CATEGORIES:
        rows = payload.get(key) or []
        field = _TEXT_FIELD[key]
        lengths: dict[str, int] = {}
        for idx, row in enumerate(rows):
            ident = str(row.get("id") or f"{idx}:{row.get('chapter_index', '')}:{row.get('para_index', '')}")
            lengths[ident] = len(str(row.get(field) or ""))
        snap[key] = {"count": len(rows), "lengths": lengths}
    return snap


def _build_more_available(
    payload: dict[str, Any],
    initial: dict[str, dict[str, Any]],
    extra_omitted: dict[str, int] | None = None,
) -> dict[str, Any] | None:
    dropped: dict[str, int] = {}
    extras = extra_omitted or {}
    for key in _ORDERED_CATEGORIES:
        diff = max(0, initial[key]["count"] - len(payload.get(key) or [])) + max(0, int(extras.get(key) or 0))
        if diff > 0:
            dropped[key] = diff
    if not dropped:
        return None
    parts: list[str] = []
    if dropped.get("bookmarks"):
        parts.append('可用 reading_get_context(kind="bookmarks") 分页查阅其余书签')
    if dropped.get("pending_questions"):
        parts.append('可用 reading_get_context(kind="pending_questions") 分页查阅其余待回复留言')
    if any(dropped.get(k) for k in ("facts", "recent_chapter_summaries", "stage_summaries", "annotation_digests", "latest_journals")):
        parts.append("可用 reading_get_context 传入章节范围/person/keyword 翻查其余记忆")
    return {**dropped, "hint": "；".join(parts) if parts else "如需查看更多内容，可按条件查阅"}


def _sync_derived(
    payload: dict[str, Any],
    initial: dict[str, dict[str, Any]],
    *,
    include_more: bool = True,
    extra_omitted: dict[str, int] | None = None,
) -> int:
    payload["sources"] = rebuild_resume_sources(payload)
    if include_more:
        more = _build_more_available(payload, initial, extra_omitted)
        if more is not None:
            payload["more_available"] = more
        else:
            payload.pop("more_available", None)
    else:
        payload.pop("more_available", None)
    return estimate_chars(payload)


def _fill_stats(
    payload: dict[str, Any],
    initial: dict[str, dict[str, Any]],
    stats_out: dict[str, Any] | None,
    extra_omitted: dict[str, int] | None = None,
) -> None:
    if stats_out is None:
        return
    categories: list[dict[str, Any]] = []
    extras = extra_omitted or {}
    any_dropped = False
    any_shortened = False
    any_candidate = False
    for key in _ORDERED_CATEGORIES:
        rows = payload.get(key) or []
        field = _TEXT_FIELD[key]
        init_count = initial[key]["count"] + max(0, int(extras.get(key) or 0))
        init_lens = initial[key]["lengths"]
        included = len(rows)
        dropped = max(0, init_count - included)
        shortened = 0
        for idx, row in enumerate(rows):
            ident = str(row.get("id") or f"{idx}:{row.get('chapter_index', '')}:{row.get('para_index', '')}")
            if ident in init_lens and len(str(row.get(field) or "")) < init_lens[ident]:
                shortened += 1
        if init_count > 0:
            any_candidate = True
        if dropped > 0:
            status = "部分未带入"
            any_dropped = True
        elif shortened > 0:
            status = "部分缩短"
            any_shortened = True
        elif init_count == 0:
            status = "无可用记忆"
        else:
            status = "完整保留"
        categories.append({
            "key": key,
            "label": CATEGORY_LABELS[key],
            "candidate_count": init_count,
            "included_count": included,
            "shortened_count": shortened,
            "dropped_count": dropped,
            "status": status,
        })
    if not any_candidate:
        overall = "无可用记忆"
    elif any_dropped:
        overall = "部分未带入"
    elif any_shortened:
        overall = "部分缩短"
    else:
        overall = "完整保留"
    stats_out.clear()
    stats_out.update({"overall_status": overall, "categories": categories})


def _cap_bookmarks_and_pending(payload: dict[str, Any], budget: int, initial: dict[str, dict[str, Any]], extra_omitted: dict[str, int] | None = None) -> None:
    """防饿死软上限：存在阅读记忆材料时，书签与待回复合计最多占用 45% 预算。"""
    has_memory = any(payload.get(k) for k in _MEMORY_CATEGORIES)
    if not has_memory:
        return
    soft_cap = int(budget * 0.45)

    def _bp_size() -> int:
        return len(json.dumps({"b": payload["bookmarks"], "p": payload["pending_questions"]}, ensure_ascii=False, separators=(",", ":")))

    if _bp_size() <= soft_cap:
        return
    _shorten_list(payload["bookmarks"], "message", 120)
    _shorten_list(payload["bookmarks"], "quote_preview", 60)
    _shorten_list(payload["pending_questions"], "body", 160)
    _shorten_list(payload["pending_questions"], "quote_text", 80)
    if _bp_size() <= soft_cap:
        return

    bms = payload["bookmarks"]
    waits = [b for b in bms if b.get("kind") == "wait"]
    notes = [b for b in bms if b.get("kind") != "wait"]
    # 保留最早的活跃等待书签（最多 3 条）和少量最新留言书签
    keep_waits = waits[:3]
    keep_notes = notes[:3]
    payload["bookmarks"] = keep_waits + keep_notes
    while _bp_size() > soft_cap and len(payload["pending_questions"]) > 2:
        payload["pending_questions"].pop()
    while _bp_size() > soft_cap and keep_notes:
        keep_notes.pop()
        payload["bookmarks"] = keep_waits + keep_notes
    while _bp_size() > soft_cap and len(keep_waits) > 1:
        keep_waits.pop()
        payload["bookmarks"] = keep_waits + keep_notes
    _sync_derived(payload, initial, extra_omitted=extra_omitted)


def _trim_stage_a(payload: dict[str, Any], budget: int, initial: dict[str, dict[str, Any]], extra_omitted: dict[str, int] | None = None) -> bool:
    """阶段 A：保护最近 1–2 章摘要全文，先温和缩短较远材料。"""
    steps = (
        lambda: _shorten_list(payload["stage_summaries"], "summary_text", 900),
        lambda: _shorten_list(payload["recent_chapter_summaries"][:-2], "summary_text", 450),
        lambda: _shorten_list(payload["annotation_digests"], "digest_text", 480),
        lambda: _shorten_list(payload["latest_journals"], "body", 480),
        lambda: _shorten_list(payload["stage_summaries"], "summary_text", 600),
        lambda: _shorten_list(payload["recent_chapter_summaries"][:-2], "summary_text", 300),
        lambda: _shorten_list(payload["annotation_digests"], "digest_text", 320),
        lambda: _shorten_list(payload["latest_journals"], "body", 320),
    )
    for step in steps:
        if step() and _sync_derived(payload, initial, extra_omitted=extra_omitted) <= budget:
            return True
    return _sync_derived(payload, initial, extra_omitted=extra_omitted) <= budget


def _trim_stage_b(payload: dict[str, Any], budget: int, initial: dict[str, dict[str, Any]], extra_omitted: dict[str, int] | None = None) -> bool:
    """阶段 B：逐项淘汰较远事实/阶段/较早章节，充分利用剩余预算。"""
    while len(payload["facts"]) > 15 and _sync_derived(payload, initial, extra_omitted=extra_omitted) > budget:
        payload["facts"].pop()
    if _sync_derived(payload, initial, extra_omitted=extra_omitted) <= budget:
        return True
    while len(payload["facts"]) > 8 and _sync_derived(payload, initial, extra_omitted=extra_omitted) > budget:
        payload["facts"].pop()
    if _sync_derived(payload, initial, extra_omitted=extra_omitted) <= budget:
        return True
    while len(payload["stage_summaries"]) > 1 and _sync_derived(payload, initial, extra_omitted=extra_omitted) > budget:
        payload["stage_summaries"].pop(0)
    if _sync_derived(payload, initial, extra_omitted=extra_omitted) <= budget:
        return True
    while len(payload["recent_chapter_summaries"]) > 2 and _sync_derived(payload, initial, extra_omitted=extra_omitted) > budget:
        payload["recent_chapter_summaries"].pop(0)
    if _sync_derived(payload, initial, extra_omitted=extra_omitted) <= budget:
        return True

    shrink_steps = (
        lambda: _shorten_list(payload["latest_journals"], "body", 240),
        lambda: _shorten_list(payload["annotation_digests"], "digest_text", 240),
        lambda: _shorten_list(payload["stage_summaries"], "summary_text", 300),
        lambda: _shorten_list(payload["recent_chapter_summaries"][:-1], "summary_text", 240),
        lambda: _shorten_list(payload["recent_chapter_summaries"][-1:], "summary_text", 420),
        lambda: _shorten_list(payload["recent_chapter_summaries"][-1:], "summary_text", 280),
        lambda: _shorten_list(payload["facts"], "fact_value", 60),
    )
    for step in shrink_steps:
        if step() and _sync_derived(payload, initial, extra_omitted=extra_omitted) <= budget:
            return True

    while len(payload["annotation_digests"]) > 1 and _sync_derived(payload, initial, extra_omitted=extra_omitted) > budget:
        payload["annotation_digests"].pop()
    while len(payload["latest_journals"]) > 1 and _sync_derived(payload, initial, extra_omitted=extra_omitted) > budget:
        payload["latest_journals"].pop()
    while len(payload["facts"]) > 3 and _sync_derived(payload, initial, extra_omitted=extra_omitted) > budget:
        payload["facts"].pop()
    while payload["fallback_excerpts"] and _sync_derived(payload, initial, extra_omitted=extra_omitted) > budget:
        payload["fallback_excerpts"].pop()
    return _sync_derived(payload, initial, extra_omitted=extra_omitted) <= budget


def _trim_stage_c(payload: dict[str, Any], budget: int, initial: dict[str, dict[str, Any]], extra_omitted: dict[str, int] | None = None) -> None:
    """阶段 C：极端超量兜底，优先保留最早等待书签与一条待回复，确保总字符数贴合预算。"""
    include_more = True
    while _sync_derived(payload, initial, include_more=include_more, extra_omitted=extra_omitted) > budget:
        if payload["facts"]:
            payload["facts"].pop()
        elif len(payload["recent_chapter_summaries"]) > 1:
            payload["recent_chapter_summaries"].pop(0)
        elif payload["annotation_digests"]:
            payload["annotation_digests"].pop()
        elif payload["latest_journals"]:
            payload["latest_journals"].pop()
        elif payload["stage_summaries"]:
            payload["stage_summaries"].pop(0)
        elif len(payload["bookmarks"]) > 1:
            payload["bookmarks"].pop()
        elif len(payload["pending_questions"]) > 1:
            payload["pending_questions"].pop()
        elif payload["pending_questions"] and _shorten_field(payload["pending_questions"][0], "body", 60):
            pass
        elif payload["bookmarks"] and _shorten_field(payload["bookmarks"][0], "message", 60):
            pass
        elif payload["recent_chapter_summaries"] and _shorten_field(payload["recent_chapter_summaries"][0], "summary_text", 120):
            pass
        elif payload["recent_chapter_summaries"]:
            payload["recent_chapter_summaries"].pop(0)
        elif include_more:
            include_more = False
        elif payload["pending_questions"]:
            payload["pending_questions"].pop()
        elif payload["bookmarks"]:
            payload["bookmarks"].pop()
        else:
            break

def apply_layered_resume_budget(
    payload: dict[str, Any],
    max_chars: int,
    *,
    stats_out: dict[str, Any] | None = None,
    extra_omitted: dict[str, int] | None = None,
) -> dict[str, Any]:
    """渐进式压缩续读包：先核实是否能完整容纳，超限再逐步瘦身并保持 sources 严格同步。"""
    budget = max(400, int(max_chars))
    initial = _snapshot_initial(payload)
    payload["budget_trimmed"] = False
    has_extra = bool(extra_omitted and any(v > 0 for v in extra_omitted.values()))
    if _sync_derived(payload, initial, include_more=has_extra, extra_omitted=extra_omitted) <= budget:
        _fill_stats(payload, initial, stats_out, extra_omitted)
        return payload

    payload["budget_trimmed"] = True
    _cap_bookmarks_and_pending(payload, budget, initial, extra_omitted)
    if _sync_derived(payload, initial, extra_omitted=extra_omitted) <= budget:
        _fill_stats(payload, initial, stats_out, extra_omitted)
        return payload

    if _trim_stage_a(payload, budget, initial, extra_omitted):
        _fill_stats(payload, initial, stats_out, extra_omitted)
        return payload
    if _trim_stage_b(payload, budget, initial, extra_omitted):
        _fill_stats(payload, initial, stats_out, extra_omitted)
        return payload
    _trim_stage_c(payload, budget, initial, extra_omitted)
    _fill_stats(payload, initial, stats_out, extra_omitted)
    return payload
