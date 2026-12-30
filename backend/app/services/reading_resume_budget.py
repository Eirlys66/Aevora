"""列车读书室第三期收尾：分层续读预算裁剪与来源记录严格同步（P3-05）。"""

from __future__ import annotations

import json
from typing import Any


def _estimate_chars(payload: dict[str, Any]) -> int:
    return len(json.dumps(payload, ensure_ascii=False))


def _clip(text: str, limit: int) -> str:
    s = str(text or "")
    return s if len(s) <= limit else s[: max(0, limit - 1)] + "…"


def rebuild_resume_sources(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """严格根据当前仍保留在 payload 中的条目重建 sources，绝不遗留孤儿来源。"""
    sources: list[dict[str, Any]] = []
    for s in payload.get("stage_summaries") or []:
        sources.append({"kind": "stage_summary", "id": s["id"], "range": [s["stage_start_chapter"], s["stage_end_chapter"]]})
    for c in payload.get("recent_chapter_summaries") or []:
        sources.append({"kind": "chapter_summary", "id": c["id"], "chapter_index": c["chapter_index"]})
    for d in payload.get("annotation_digests") or []:
        sources.append({"kind": "annotation_digest", "id": d["id"], "is_stale": d.get("is_stale", False)})
    for j in payload.get("latest_journals") or []:
        sources.append({"kind": "journal", "id": j["id"], "author_kind": j["author_kind"]})
    for f in payload.get("facts") or []:
        sources.append({"kind": "fact", "id": f["id"], "known_at_chapter": f["known_at_chapter"]})
    for ex in payload.get("fallback_excerpts") or []:
        sources.append({"kind": "original_excerpt", "chapter_index": ex["chapter_index"], "para_index": ex["para_index"]})
    return sources


def _compact_tier(
    payload: dict[str, Any],
    *,
    stage_chars: int,
    ch_chars: int,
    max_chapters: int,
    journal_chars: int,
    max_journals: int,
    digest_chars: int,
    max_digests: int,
    max_facts: int,
) -> None:
    payload["stage_summaries"] = [
        {**s, "summary_text": _clip(s["summary_text"], stage_chars)}
        for s in payload["stage_summaries"][-1:]
    ] if payload["stage_summaries"] else []
    payload["recent_chapter_summaries"] = [
        {**c, "summary_text": _clip(c["summary_text"], ch_chars)}
        for c in payload["recent_chapter_summaries"][-max_chapters:]
    ] if payload["recent_chapter_summaries"] else []
    payload["latest_journals"] = [
        {**j, "body": _clip(j["body"], journal_chars)}
        for j in payload["latest_journals"][:max_journals]
    ] if payload["latest_journals"] else []
    payload["annotation_digests"] = [
        {**d, "digest_text": _clip(d["digest_text"], digest_chars)}
        for d in payload["annotation_digests"][:max_digests]
    ] if payload["annotation_digests"] else []
    payload["facts"] = payload["facts"][:max_facts]
    payload["sources"] = rebuild_resume_sources(payload)


def apply_layered_resume_budget(payload: dict[str, Any], max_chars: int) -> dict[str, Any]:
    """分层压缩续读包：先压缩单条文本并同步 sources，尽量同时保留阶段脉络、近期多章、手记、书签与待回复。"""
    budget = max(400, int(max_chars))
    payload["sources"] = rebuild_resume_sources(payload)
    if _estimate_chars(payload) <= budget:
        payload["budget_trimmed"] = False
        return payload

    tiers = (
        dict(stage_chars=260, ch_chars=220, max_chapters=5, journal_chars=200, max_journals=2, digest_chars=200, max_digests=2, max_facts=10),
        dict(stage_chars=160, ch_chars=130, max_chapters=4, journal_chars=130, max_journals=1, digest_chars=130, max_digests=1, max_facts=5),
        dict(stage_chars=110, ch_chars=95, max_chapters=3, journal_chars=95, max_journals=1, digest_chars=95, max_digests=1, max_facts=3),
        dict(stage_chars=80, ch_chars=65, max_chapters=3, journal_chars=70, max_journals=1, digest_chars=70, max_digests=1, max_facts=0),
    )
    for tier in tiers:
        _compact_tier(payload, **tier)
        if _estimate_chars(payload) <= budget:
            payload["budget_trimmed"] = True
            return payload

    while _estimate_chars(payload) > budget:
        if payload["fallback_excerpts"]:
            payload["fallback_excerpts"].pop()
        elif payload["facts"]:
            payload["facts"].pop()
        elif len(payload["recent_chapter_summaries"]) > 1:
            payload["recent_chapter_summaries"].pop(0)
        elif payload["annotation_digests"]:
            payload["annotation_digests"].pop()
        elif payload["latest_journals"]:
            payload["latest_journals"].pop()
        elif payload["stage_summaries"]:
            payload["stage_summaries"].pop(0)
        elif payload["recent_chapter_summaries"]:
            payload["recent_chapter_summaries"].pop(0)
        else:
            break
        payload["sources"] = rebuild_resume_sources(payload)

    payload["budget_trimmed"] = True
    return payload
