"""主题摘要的目录、版本、正文与冻结来源读取。"""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from typing import Any, Callable

from ..config import Settings
from ..db import connect
from ..errors import Conflict, NotFound, ServiceUnavailable
from .daily_digest_store import _read_digest_file
from .daily_memory_imports import file_sources
from . import daily_background_settings


def topics_overview(settings: Settings, persona_id: str) -> dict[str, Any]:
    """Current topics only; configuration and observed worker state are distinct."""
    from . import worker_heartbeat
    conn = connect(settings.db_path)
    try:
        if not conn.execute("SELECT 1 FROM daily_personas WHERE id=? AND status='active'",
                            (persona_id,)).fetchone():
            raise NotFound("人格不存在")
        active = [dict(row) for row in conn.execute(
            "SELECT t.id,t.name,t.created_at,t.nightly_locked,d.id AS digest_id,d.current_revision_id,"
            "r.title AS digest_title,COALESCE(r.body_chars,0) AS digest_chars,"
            "r.created_at AS digest_created_at FROM daily_topics t "
            "LEFT JOIN daily_topic_digests d ON d.topic_id=t.id AND d.persona_id=t.persona_id "
            "LEFT JOIN daily_topic_digest_revisions r "
            "ON r.id=d.current_revision_id AND r.digest_id=d.id AND r.persona_id=t.persona_id "
            "AND r.state='current' WHERE t.persona_id=? AND t.status='active' "
            "ORDER BY t.created_at DESC,t.id", (persona_id,),
        ).fetchall()]
    finally:
        conn.close()
    return {"persona_id": persona_id, "active": active,
            "nightly_enabled_setting": daily_background_settings.get(settings)["nightly_consolidation_enabled"],
            "worker": worker_heartbeat.read(settings)}


def read_digest(settings: Settings, persona_id: str, topic_id: str) -> dict[str, Any]:
    """只读当前摘要正文与冻结的原子来源。"""
    conn = connect(settings.db_path)
    try:
        topic = conn.execute(
            "SELECT id,name,status,created_at,nightly_locked FROM daily_topics WHERE id=? AND persona_id=?",
            (topic_id, persona_id),
        ).fetchone()
        if topic is None:
            raise NotFound("主题不存在或不属于该人格")
        digest = conn.execute(
            "SELECT * FROM daily_topic_digests WHERE topic_id=?", (topic_id,)
        ).fetchone()
        if digest is None or digest["current_revision_id"] is None:
            return {"topic": dict(topic), "digest": None, "revision": None,
                    "body": None, "sources": [], "file_sources": []}
        revision = conn.execute(
            "SELECT * FROM daily_topic_digest_revisions WHERE id=?",
            (str(digest["current_revision_id"]),),
        ).fetchone()
        if revision is None:
            raise ServiceUnavailable("摘要头指向的版本不存在；已保留现场")
        direct, carried = _atomic_source_groups(conn, str(revision['id']))
        sources = direct + carried
        imported_sources = file_sources(conn, persona_id, str(revision["id"]))
    finally:
        conn.close()
    try:
        body = _read_digest_file(settings, str(revision["relative_path"]),
                                 str(revision["sha256"]))
    except (ServiceUnavailable, Conflict) as exc:
        raise ServiceUnavailable("摘要正文文件缺失或校验失败；已保留现场") from exc
    return {"topic": dict(topic), "digest": dict(digest), "revision": dict(revision),
            "body": body, "sources": sources, "file_sources": imported_sources}


def _digest_head(conn, persona_id: str, topic_id: str) -> dict[str, Any]:
    row = conn.execute(
        "SELECT t.id AS topic_id,t.name AS topic_name,t.status AS topic_status,"
        " d.id AS digest_id,d.current_revision_id,d.status AS digest_status"
        " FROM daily_topics t LEFT JOIN daily_topic_digests d ON d.topic_id=t.id"
        " WHERE t.id=? AND t.persona_id=?",
        (topic_id, persona_id),
    ).fetchone()
    if row is None:
        raise NotFound("主题不存在或不属于该人格")
    return dict(row)




def _atomic_source_groups(conn, revision_id: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """一版摘要的冻结原子来源；直接引用与沿革继承分开返回。"""
    direct: list[dict[str, Any]] = []
    carried: list[dict[str, Any]] = []
    for row in conn.execute(
        "SELECT s.atomic_memory_id,s.atomic_revision_id,s.disposition,"
        " s.carried_from_revision_id,s.coverage_basis,r.content"
        " FROM daily_topic_digest_atomic_sources s"
        " LEFT JOIN daily_atomic_memory_revisions r ON r.id=s.atomic_revision_id"
        " WHERE s.digest_revision_id=? ORDER BY s.created_at, s.atomic_memory_id",
        (revision_id,),
    ).fetchall():
        item = {
            "atomic_memory_id": str(row["atomic_memory_id"]),
            "atomic_revision_id": str(row["atomic_revision_id"]),
            "disposition": str(row["disposition"]),
            "coverage_basis": row["coverage_basis"],
            "content": str(row["content"]) if row["content"] else "",
        }
        if row["carried_from_revision_id"]:
            carried.append(item)
        else:
            direct.append(item)
    return direct, carried


def _digest_revision_row(conn, topic_id: str, revision_id: str):
    row = conn.execute(
        "SELECT * FROM daily_topic_digest_revisions WHERE id=? AND topic_id=?",
        (revision_id, topic_id),
    ).fetchone()
    if row is None:
        raise NotFound("摘要版本不存在或不属于该主题")
    return row


def list_digest_summaries(
    settings: Settings, persona_id: str, *, offset: int = 0, limit: int = 5,
) -> dict[str, Any]:
    """主动查询目录：有摘要的主题与其当前版本信息，不含正文。"""
    conn = connect(settings.db_path)
    try:
        rows = conn.execute(
            "SELECT t.id AS topic_id,t.name AS topic_name,t.status AS topic_status,"
            " d.id AS digest_id,d.current_revision_id,d.updated_at AS digest_updated_at,"
            " r.revision_no,r.title AS revision_title"
            " FROM daily_topics t"
            " JOIN daily_topic_digests d ON d.topic_id=t.id"
            " LEFT JOIN daily_topic_digest_revisions r ON r.id=d.current_revision_id"
            " WHERE t.persona_id=? ORDER BY t.created_at, t.id LIMIT ? OFFSET ?",
            (persona_id, limit, offset),
        ).fetchall()
        total = conn.execute(
            "SELECT COUNT(*) FROM daily_topics t"
            " JOIN daily_topic_digests d ON d.topic_id=t.id WHERE t.persona_id=?",
            (persona_id,),
        ).fetchone()[0]
    finally:
        conn.close()
    return {
        "items": [
            {
                "topic_id": str(row["topic_id"]),
                "topic_name": str(row["topic_name"]),
                "topic_status": str(row["topic_status"]),
                "digest_id": str(row["digest_id"]),
                "revision_id": (str(row["current_revision_id"])
                                if row["current_revision_id"] else None),
                "revision_no": (int(row["revision_no"]) if row["revision_no"] is not None else None),
                "title": (str(row["revision_title"]) if row["revision_title"] else None),
                "updated_at": str(row["digest_updated_at"]),
            }
            for row in rows
        ],
        "total": int(total), "offset": offset, "limit": limit,
    }


SEARCH_EXCERPT_CHARS = 240


def _digest_search_rows(conn, persona_id: str) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT d.id AS digest_id, d.topic_id, t.name AS topic_name, t.status AS topic_status,"
        " d.updated_at AS digest_updated_at,"
        " r.id AS revision_id, r.revision_no, r.title, r.sha256, r.relative_path,"
        " r.state, r.created_at AS revised_at"
        " FROM daily_topics t"
        " JOIN daily_topic_digests d ON d.topic_id = t.id"
        " JOIN daily_topic_digest_revisions r ON r.id = d.current_revision_id"
        " WHERE t.persona_id=? AND t.status='active' AND d.status='ok'"
        " AND d.current_revision_id IS NOT NULL ORDER BY d.id",
        (persona_id,),
    ).fetchall()
    return [dict(row) for row in rows]


def search_digest_summaries(
    settings: Settings, persona_id: str, query: str,
    request_model: Callable[..., dict], *, offset: int = 0, limit: int = 5,
) -> dict[str, Any]:
    """主动搜索主题摘要：当前版摘要 → 双路检索 → 精排；返回前复核版本栅栏。"""
    from . import daily_recall_rank as ranking
    from . import daily_recall_retrieval as retrieval

    conn = connect(settings.db_path)
    try:
        rows = _digest_search_rows(conn, persona_id)
    finally:
        conn.close()
    sources: list[dict[str, Any]] = []
    for row in rows:
        src = retrieval._verified_source(
            settings, row, source_kind=retrieval.SOURCE_DIGEST,
            entity_id=str(row["digest_id"]),
            extra={"topic_id": str(row["topic_id"]), "digest_id": str(row["digest_id"]),
                   "revised_at": str(row["revised_at"] or "") or None})
        if src is not None:
            sources.append(src)
    found = retrieval.retrieve(
        settings, persona_id=persona_id, query=query, sources=sources)
    def _run_rank():
        return asyncio.run(ranking.rank(
            request_model, settings, message=query, retrieval=found,
            max_units=ranking.MAX_RERANK_CANDIDATES))

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        ranked = _run_rank()
    else:
        with ThreadPoolExecutor(max_workers=1) as pool:
            ranked = pool.submit(_run_rank).result()
    # 版本栅栏：精排可能耗时数秒，期间摘要可能换版；返回前复核当前修订号
    # 与正文哈希，只回当前版摘录，不把旧版片段当现状递出去。
    conn = connect(settings.db_path)
    try:
        current = {str(row["digest_id"]): row for row in _digest_search_rows(conn, persona_id)}
    finally:
        conn.close()
    results: list[dict[str, Any]] = []
    stale_dropped = 0
    seen: set[str] = set()
    for candidate in ranked["selected"]:
        src = candidate["source"]
        row = current.get(str(src["entity_id"]))
        if row is None or str(row["digest_id"]) in seen:
            continue
        if (str(row["revision_id"]) != str(src["revision_id"])
                or str(row["sha256"]) != str(src["body_sha256"])):
            stale_dropped += 1
            continue
        seen.add(str(row["digest_id"]))
        results.append({
            "topic_id": str(row["topic_id"]),
            "topic_name": str(row["topic_name"]),
            "topic_status": str(row["topic_status"]),
            "digest_id": str(row["digest_id"]),
            "revision_id": str(row["revision_id"]),
            "revision_no": (int(row["revision_no"]) if row["revision_no"] is not None else None),
            "title": (str(row["title"]) if row["title"] else None),
            "updated_at": str(row["digest_updated_at"]),
            "paragraph_no": int(candidate["paragraph_no"]),
            "excerpt": str(candidate["content"])[:SEARCH_EXCERPT_CHARS],
            "score": float(candidate.get("score") or 0.0),
        })
    page = results[offset:offset + limit]
    more = offset + len(page) < len(results)
    return {
        "items": page, "total": len(results), "offset": offset, "limit": limit,
        "has_more": more, "next_offset": offset + len(page) if more else None,
        "mode": ranked["mode"], "vector_mode": found["vector_mode"],
        "rerank_mode": ranked["rerank_mode"], "stale_dropped": stale_dropped,
        "message": (
            "这是主题摘要的有界搜索结果（不代表全部匹配）；摘录取自当前版匹配段落，完整正文用 read_topic_digest 读取。"
            if results else
            "未在主题摘要中找到相关段落；可省略 query 翻看主题目录，或用 list_memories 搜原子记忆。"
        ),
    }


def list_digest_revisions(settings: Settings, persona_id: str, topic_id: str) -> dict[str, Any]:
    """主动查询：一个主题摘要的版本列表（current/superseded），不含正文。"""
    conn = connect(settings.db_path)
    try:
        _digest_head(conn, persona_id, topic_id)
        rows = conn.execute(
            "SELECT id,revision_no,title,state,created_at,edit_actor FROM daily_topic_digest_revisions"
            " WHERE topic_id=? AND state IN ('current','superseded')"
            " ORDER BY revision_no DESC",
            (topic_id,),
        ).fetchall()
    finally:
        conn.close()
    return {
        "topic_id": topic_id,
        "revisions": [
            {"id": str(row["id"]), "revision_no": int(row["revision_no"]),
             "title": str(row["title"]), "state": str(row["state"]),
             "created_at": str(row["created_at"]), "edit_actor": row["edit_actor"]}
            for row in rows
        ],
    }


def read_digest_revision(
    settings: Settings, persona_id: str, topic_id: str, revision_id: str | None = None,
    *, offset_chars: int = 0, limit_chars: int = 8000,
) -> dict[str, Any]:
    """主动查询：当前或指定历史版摘要正文 + 来源索引（直接/沿革分组）。"""
    conn = connect(settings.db_path)
    try:
        head = _digest_head(conn, persona_id, topic_id)
        target_id = revision_id or head["current_revision_id"]
        if not target_id:
            return {"topic_id": topic_id, "topic_name": head["topic_name"],
                    "digest_id": head["digest_id"], "revision_id": None,
                    "revision_no": None, "revision_state": None, "title": None,
                    "body": None, "offset_chars": offset_chars, "body_truncated": False,
                    "sources": {"direct": [], "carried": [],
                                "atomic": {"direct": [], "carried": []}, "files": []}}
        revision = _digest_revision_row(conn, topic_id, str(target_id))
        direct, carried = [], []
        atomic_direct, atomic_carried = _atomic_source_groups(conn, str(revision["id"]))
        imported_sources = file_sources(conn, persona_id, str(revision["id"]))
    finally:
        conn.close()
    try:
        body = _read_digest_file(settings, str(revision["relative_path"]),
                                 str(revision["sha256"]))
    except (ServiceUnavailable, Conflict) as exc:
        raise ServiceUnavailable("摘要正文文件缺失或校验失败；已保留现场") from exc
    shown = body[offset_chars:offset_chars + limit_chars]
    return {
        "topic_id": topic_id, "topic_name": head["topic_name"],
        "digest_id": head["digest_id"],
        "revision_id": str(revision["id"]), "revision_no": int(revision["revision_no"]),
        "revision_state": str(revision["state"]), "title": str(revision["title"]), "edit_actor": revision["edit_actor"],
        "body": shown, "offset_chars": offset_chars,
        "body_truncated": offset_chars + limit_chars < len(body),
        "sources": {
            "direct": direct, "carried": carried,
            "atomic": {"direct": atomic_direct, "carried": atomic_carried},
            "files": imported_sources,
        },
    }


def read_digest_source_groups(
    settings: Settings, persona_id: str, topic_id: str, revision_id: str,
) -> dict[str, Any]:
    """主动查询：指定摘要版本的来源明细（直接引用与沿革继承分开）。

    每条含原子 ID 与冻结 revision；配合 read_memory_sources 追溯 T0。
    direct/carried 顶层旧槽保持为空，当前来源位于 atomic。
    """
    conn = connect(settings.db_path)
    try:
        head = _digest_head(conn, persona_id, topic_id)
        revision = _digest_revision_row(conn, topic_id, revision_id)
        direct, carried = [], []
        atomic_direct, atomic_carried = _atomic_source_groups(conn, str(revision["id"]))
        imported_sources = file_sources(conn, persona_id, str(revision["id"]))
    finally:
        conn.close()
    return {
        "topic_id": topic_id, "topic_name": head["topic_name"],
        "digest_id": head["digest_id"],
        "revision_id": str(revision["id"]), "revision_no": int(revision["revision_no"]),
        "revision_state": str(revision["state"]), "edit_actor": revision["edit_actor"],
        "direct": direct, "carried": carried,
        "atomic": {"direct": atomic_direct, "carried": atomic_carried},
        "files": imported_sources,
    }
