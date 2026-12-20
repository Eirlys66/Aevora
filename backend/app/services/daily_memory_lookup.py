"""Model-facing atomic memory browsing/search with paging and revision fencing."""
from __future__ import annotations

import asyncio
import hashlib
from typing import Any, Callable

from ..config import Settings
from ..db import connect
from ..errors import InvalidRequest, NotFound
from . import daily_recall_rank as ranking
from . import daily_recall_retrieval as retrieval

SUMMARY_CHARS = 240

# 原子单来源目录；读前、精排后均复核人格、状态、版本和哈希。
# tier=T1 是保留的工具结果字段值；实际来源以 kind=atomic_memory 标识。
_DIRECTORY = """
SELECT m.id, '[' || d.name || ']' AS title, 'T1' AS tier, m.updated_at,
       r.id AS revision_id, 'atomic_memory' AS kind, 'atomic' AS memory_kind,
       r.content AS summary, r.content_sha256 AS body_sha256, NULL AS relative_path
FROM daily_atomic_memories m
JOIN daily_domains d ON d.id=m.domain_id AND d.persona_id=m.persona_id
JOIN daily_atomic_memory_revisions r ON r.id=m.current_revision_id
    AND r.atomic_memory_id=m.id AND r.persona_id=m.persona_id
WHERE m.persona_id=? AND m.status='active' AND r.state='current'
    AND COALESCE(d.system_key,'')<>'private'
"""


def _rows(settings: Settings, persona_id: str, *, offset=0, limit=None) -> list[dict]:
    conn = connect(settings.db_path)
    try:
        if conn.execute("SELECT 1 FROM daily_personas WHERE id=? AND status='active'",
                        (persona_id,)).fetchone() is None:
            raise NotFound("当前人格不存在或不可用")
        sql = "SELECT * FROM (" + _DIRECTORY + ") ORDER BY updated_at DESC,id DESC"
        args: tuple = (persona_id,)
        if limit is not None:
            sql += " LIMIT ? OFFSET ?"
            args += (limit, offset)
        return [dict(row) for row in conn.execute(sql, args).fetchall()]
    finally:
        conn.close()


def _entry(row: dict, summary: str | None = None) -> dict[str, Any]:
    return {**{key: row[key] for key in ("id", "title", "tier", "updated_at", "revision_id", "kind")},
            "summary": str(row["summary"] if summary is None else summary)[:SUMMARY_CHARS]}


def _source(settings: Settings, row: dict) -> dict | None:
    body = str(row["summary"])
    if hashlib.sha256(body.encode()).hexdigest() != row["body_sha256"]:
        return None
    return {"source_kind": retrieval.SOURCE_ATOMIC, "entity_id": row["id"],
            "atomic_memory_id": row["id"], "revision_id": row["revision_id"],
            "title": row["title"], "body": body, "body_sha256": row["body_sha256"]}


def lookup(
    settings: Settings, persona_id: str, arguments: dict,
    request_model: Callable[..., dict],
) -> dict[str, Any]:
    offset, limit = arguments.get("offset", 0), arguments.get("limit", 10)
    query = arguments.get("query")
    if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 10:
        raise InvalidRequest("记忆浏览范围无效；每次最多 10 条")
    if query is not None and (not isinstance(query, str) or not query.strip() or len(query) > 500):
        raise InvalidRequest("记忆搜索问题须为 1 至 500 字符；浏览目录时省略 query")
    if query is None:
        rows = _rows(settings, persona_id, offset=offset, limit=limit + 1)
        page = [_entry(row) for row in rows[:limit]]
        more = len(rows) > limit
        return {"memories": page, "offset": offset, "limit": limit, "has_more": more,
                "next_offset": offset + len(page) if more else None, "mode": "browse"}

    rows = _rows(settings, persona_id)
    sources = [source for row in rows if (source := _source(settings, row)) is not None]
    query = query.strip()
    probe = retrieval.resolve_query_vector(settings, query) if sources else None
    found = retrieval.retrieve(
        settings, persona_id=persona_id, query=query, sources=sources,
        probe=probe)
    ranked = asyncio.run(ranking.rank(request_model, settings, message=query, retrieval=found,
                                      max_units=ranking.MAX_RERANK_CANDIDATES))
    # Providers can take seconds. Recheck current ownership/status/revision before
    # returning a result; do not send an old excerpt after a concurrent edit.
    current = {row["id"]: row for row in _rows(settings, persona_id)}
    results: list[dict] = []
    seen: set[str] = set()
    for candidate in ranked["selected"]:
        src = candidate["source"]
        row = current.get(src["entity_id"])
        if row is None or row["id"] in seen or row["revision_id"] != src["revision_id"]:
            continue
        verified = _source(settings, row)
        if verified is None or verified["body_sha256"] != src["body_sha256"]:
            continue
        seen.add(row["id"])
        results.append(_entry(row, candidate["content"]))
    page = results[offset:offset + limit]
    more = offset + len(page) < len(results)
    return {"memories": page, "offset": offset, "limit": limit, "has_more": more,
            "next_offset": offset + len(page) if more else None,
            "mode": ranked["mode"], "vector_mode": found["vector_mode"],
            "rerank_mode": ranked["rerank_mode"],
            "candidate_limit": ranking.MAX_RERANK_CANDIDATES,
            "message": (
                "这是原子记忆的有界列表（不含主题摘要），不代表全部匹配；需要正文请用 read_memory，主题摘要请用 list_topic_digests（可传 query 搜索）。"
                if results else
                "未在原子记忆中找到相关条目（本工具仅搜索原子记忆）；若线索可能在主题摘要中，请调用 list_topic_digests 传 query 搜索，或省略 query 翻看目录，并用 read_topic_digest 读取正文。"
            )}
