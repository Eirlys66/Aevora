"""T3 自我觉察：Markdown 正文、版本化来源与动态 T2 展示。

周度自动整理（定时消费 T1 记忆生成/更新觉察）已随旧记忆生产链路移除；
本模块只保留人工创建、修订、合并、状态与读取能力，以及进程重启后的
pending 版本恢复。
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from contextlib import nullcontext
from typing import Any

from ..clock import utcnow_iso
from ..config import Settings
from ..db import connect, tx
from ..errors import Conflict, InvalidRequest, NotFound, ServiceUnavailable
from ..ids import canonical_digest, new_id
from . import daily_memories

_ID_RE = re.compile(r"^[a-z][a-z0-9_]{1,95}$")
_MAX_SOURCE_T2 = 100
_MAX_SOURCE_CARDS = 20
log = logging.getLogger("aevora.daily.self_awareness")



def _event(conn, entity_id: str, persona_id: str, event_type: str,
           payload: dict[str, Any], revision_id: str | None = None) -> None:
    conn.execute(
        "INSERT INTO daily_self_awareness_events "
        "(self_awareness_id,revision_id,persona_id,type,payload,created_at) VALUES (?,?,?,?,?,?)",
        (entity_id, revision_id, persona_id, event_type,
         json.dumps(payload, ensure_ascii=False, sort_keys=True), utcnow_iso()),
    )


def _validate_sources(conn, persona_id: str, memory_ids: list[str]) -> list[str]:
    # 不设条数下限：月度整理合并、单条反思归拢都可能只带一条来源。
    if not isinstance(memory_ids, list) or len(memory_ids) > _MAX_SOURCE_T2:
        raise InvalidRequest("T3 来源最多 100 条，且必须是 T2 记忆 ID 列表")
    if any(not isinstance(item, str) or not item for item in memory_ids):
        raise InvalidRequest("T2 来源 ID 无效")
    ordered = list(dict.fromkeys(memory_ids))
    if len(ordered) != len(memory_ids):
        raise InvalidRequest("T3 来源中不能重复添加同一条 T2")
    for memory_id in ordered:
        row = conn.execute(
            "SELECT 1 FROM daily_memories memory "
            "JOIN daily_memory_emotion_cards link ON link.memory_id=memory.id "
            "JOIN daily_emotion_cards card ON card.id=link.card_id "
            "JOIN daily_emotion_card_revisions revision "
            "ON revision.id=card.current_revision_id AND revision.state='current' "
            "WHERE memory.id=? AND memory.persona_id=? AND memory.status IN ('active','archived') "
            "AND card.status='active' LIMIT 1",
            (memory_id, persona_id),
        ).fetchone()
        if row is None:
            raise InvalidRequest(f"来源 {memory_id} 不存在、人格不符，或当前没有有效心语卡（不是 T2）")
    return ordered


def _validate_card_sources(
    conn, persona_id: str, card_ids: list[str],
) -> list[tuple[str, str]]:
    """用户整理的来源是心语卡本身，不是 T1：只认反思卡、只认当前有效版本。"""
    if not isinstance(card_ids, list) or not 1 <= len(card_ids) <= _MAX_SOURCE_CARDS:
        raise InvalidRequest(f"心语卡来源须为 1 至 {_MAX_SOURCE_CARDS} 张")
    ordered = list(dict.fromkeys(card_ids))
    if len(ordered) != len(card_ids):
        raise InvalidRequest("心语卡来源中不能重复添加同一张卡")
    result: list[tuple[str, str]] = []
    for card_id in ordered:
        row = conn.execute(
            "SELECT card.current_revision_id FROM daily_emotion_cards card "
            "JOIN daily_emotion_card_revisions revision "
            "ON revision.id=card.current_revision_id AND revision.state='current' "
            "WHERE card.id=? AND card.persona_id=? AND card.status='active' "
            "AND card.card_type='reflection'",
            (card_id, persona_id),
        ).fetchone()
        if row is None:
            raise InvalidRequest(f"心语卡 {card_id} 不存在、不是反思卡，或当前没有有效版本")
        result.append((card_id, str(row["current_revision_id"])))
    return result


def _read_body(settings: Settings, row) -> str:
    try:
        path = daily_memories._resolve_memory_path(
            daily_memories._memory_root(settings), str(row["relative_path"])
        )
        data = path.read_bytes()
    except (OSError, daily_memories.PathSecurityError) as exc:
        raise ServiceUnavailable("T3 正文文件缺失或路径不安全；已保留现场") from exc
    if hashlib.sha256(data).hexdigest() != str(row["sha256"]):
        raise ServiceUnavailable("T3 正文与索引校验值不一致；已保留现场")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ServiceUnavailable("T3 正文不是有效 UTF-8；已保留现场") from exc


def _current_source_rows(
    conn, entity_id: str, revision_id: str, *, offset: int = 0, limit: int | None = None,
) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT source.source_no,source.memory_id,memory.title AS memory_title,"
        "memory.status AS memory_status,memory.current_revision_id AS memory_revision_id,"
        "card.id AS card_id,card.title AS card_title,card_revision.id AS card_revision_id,"
        "card_revision.revision_no AS card_revision_no,card_revision.created_at AS card_revision_created_at "
        "FROM daily_self_awareness_t2_sources source "
        "JOIN daily_memories memory ON memory.id=source.memory_id "
        "LEFT JOIN daily_memory_emotion_cards link ON link.memory_id=memory.id "
        "LEFT JOIN daily_emotion_cards card ON card.id=link.card_id AND card.status='active' "
        "AND card.current_revision_id IS NOT NULL "
        "LEFT JOIN daily_emotion_card_revisions card_revision "
        "ON card_revision.id=card.current_revision_id AND card_revision.state='current' "
        "WHERE source.self_awareness_id=? AND source.revision_id=? "
        "ORDER BY source.source_no,COALESCE((SELECT MAX(event.seq) FROM daily_memory_events event "
        "WHERE event.card_id=card.id AND event.type='daily.emotion_card.revision_committed'),0) DESC,"
        "card.updated_at DESC,card.id DESC",
        (entity_id, revision_id),
    ).fetchall()
    result: list[dict[str, Any]] = []
    seen: set[int] = set()
    for row in rows:
        source_no = int(row["source_no"])
        if source_no in seen:
            continue
        seen.add(source_no)
        result.append({
            "source_no": source_no,
            "memory_id": row["memory_id"],
            "memory_title": row["memory_title"],
            "memory_status": row["memory_status"],
            "memory_revision_id": row["memory_revision_id"],
            "latest_emotion_card": None if row["card_id"] is None else {
                "id": row["card_id"],
                "title": row["card_title"],
                "revision_id": row["card_revision_id"],
                "revision_no": row["card_revision_no"],
                "created_at": row["card_revision_created_at"],
            },
        })
    return result[offset:] if limit is None else result[offset:offset + limit]


def _save_revision(
    settings: Settings, persona_id: str, title: str, body: str, idempotency_key: str,
    *, entity_id: str | None, expected_revision_id: str | None,
    source_memory_ids: list[str],
    origin: str = "curated",
    chat_source_user_message_id: str | None = None,
    card_source_ids: list[str] | None = None,
    edit_actor: str | None = None,
    preserve_card_revisions: bool = False,
    _conn=None,
) -> dict[str, Any]:
    # 批次调用方持有整个发布事务；独立写入仍使用原有恢复流程。
    if _conn is not None and not _conn.in_transaction:
        raise RuntimeError("共享写连接必须已开启事务")
    title = " ".join(str(title).split()).strip()
    body = str(body).strip()
    key = str(idempotency_key or "").strip()
    if not title or len(title) > 200:
        raise InvalidRequest("T3 标题不能为空且不得超过 200 个字符")
    if not body or len(body) > 100_000:
        raise InvalidRequest("T3 感悟正文不能为空且不得超过 100000 个字符")
    if len(key) < 8 or len(key) > 128:
        raise InvalidRequest("幂等键长度必须为 8 至 128 个字符")
    if not _ID_RE.fullmatch(persona_id):
        raise InvalidRequest("人格 ID 不适用于安全存储路径")
    if entity_id is not None and not _ID_RE.fullmatch(entity_id):
        raise InvalidRequest("T3 ID 无效")
    if origin not in {"chat", "curated", "reflection"}:
        raise InvalidRequest("T3 产生渠道无效")
    if origin == "chat":
        # chat 渠道必须附当时的对话原文（用户消息）；T1 来源可为零。
        if not chat_source_user_message_id:
            raise InvalidRequest("chat 渠道认知条目必须附当时的对话原文")
        source_memory_ids = []
    elif origin == "reflection":
        # 用户整理渠道：来源是被选中的反思卡，不写对话原文，T1 来源可为零。
        if chat_source_user_message_id is not None:
            raise InvalidRequest("reflection 渠道不写对话原文出处")
        if entity_id is None and not card_source_ids:
            raise InvalidRequest("reflection 渠道认知条目必须附至少一张反思心语卡")
    else:
        if chat_source_user_message_id is not None:
            raise InvalidRequest("curated 渠道不写对话原文出处")
    content = f"# {title}\n\n{body}\n"
    content_bytes = content.encode("utf-8")
    sha256 = hashlib.sha256(content_bytes).hexdigest()
    digest = canonical_digest({
        "entity_id": entity_id,
        **({"edit_actor": edit_actor, "source_revision": expected_revision_id} if edit_actor else {}),
        "title": title,
        "body": body,
        "source_memory_ids": source_memory_ids,
        "origin": origin,
        "chat_source_user_message_id": chat_source_user_message_id,
        "card_source_ids": list(card_source_ids or []),
    })

    conn = _conn if _conn is not None else connect(settings.db_path)
    try:
        with (nullcontext(conn) if _conn is not None else tx(conn)):
            persona = conn.execute(
                "SELECT 1 FROM daily_personas WHERE id=? AND status='active'", (persona_id,)
            ).fetchone()
            if persona is None:
                raise NotFound("人格不存在或已归档")
            if origin == "chat":
                source = conn.execute(
                    "SELECT source.id FROM daily_source_messages source "
                    "JOIN daily_conversations conversation ON conversation.id=source.conversation_id "
                    "WHERE source.id=? AND conversation.persona_id=?",
                    (str(chat_source_user_message_id), persona_id),
                ).fetchone()
                if source is None:
                    raise InvalidRequest("对话原文出处不存在或不属于当前人格")
            prior = conn.execute(
                "SELECT id,self_awareness_id,revision_no,relative_path,state,request_digest "
                "FROM daily_self_awareness_revisions WHERE persona_id=? AND idempotency_key=?",
                (persona_id, key),
            ).fetchone()
            if prior is not None:
                if prior["request_digest"] != digest:
                    raise Conflict("相同幂等键不能用于不同的 T3 正文或来源")
                if entity_id is not None and entity_id != prior["self_awareness_id"]:
                    raise Conflict("相同幂等键已用于另一条 T3")
                entity_id = str(prior["self_awareness_id"])
                revision_id = str(prior["id"])
                if prior["state"] == "inconsistent":
                    raise Conflict("该 T3 版本已标记为不一致；请先检查存储状态")
                if prior["state"] == "pending":
                    raise Conflict("T3 版本仍待恢复；请运行记忆库一致性恢复，不会覆盖现场")
                return ({"id": entity_id, "revision_id": revision_id} if _conn is not None
                        else _read_revision(settings, entity_id, revision_id))

            ordered_sources = (
                [] if origin == "chat"
                else _validate_sources(conn, persona_id, source_memory_ids)
            )
            now = utcnow_iso()
            is_new = entity_id is None
            if is_new:
                entity_id = new_id("t3")
                conn.execute(
                    "INSERT INTO daily_self_awareness "
                    "(id,persona_id,title,status,origin,created_at,updated_at) "
                    "VALUES (?,?,?,'active',?,?,?)",
                    (entity_id, persona_id, title, origin, now, now),
                )
            else:
                entity_origin = conn.execute(
                    "SELECT origin FROM daily_self_awareness WHERE id=? AND persona_id=?",
                    (entity_id, persona_id),
                ).fetchone()
                stored_origin = None if entity_origin is None else str(entity_origin["origin"])
                if origin == "chat" and stored_origin not in (None, "chat"):
                    # 渠道是实体的稳定属性：已存在条目一律沿用它自己的渠道，
                    # 不允许通过修订换道（三路门槛语义不同）。修订同样必须
                    # 附对话原文（触发器对每个 current 版都核 ≥1 条）。
                    raise InvalidRequest("该认知条目不是 chat 渠道，不能用对话原文出处修订")
                if origin == "reflection" and stored_origin not in (None, "reflection"):
                    raise InvalidRequest("该认知条目不是 reflection 渠道，不能用反思心语卡修订")
                entity = conn.execute(
                    "SELECT status,current_revision_id FROM daily_self_awareness "
                    "WHERE id=? AND persona_id=?", (entity_id, persona_id),
                ).fetchone()
                if entity is None or entity["status"] not in {"active", "inactive"}:
                    raise NotFound("可更新的 T3 不存在")
                if entity["current_revision_id"] != expected_revision_id:
                    raise Conflict("T3 已更新；请重新读取后再修改")
                pending = conn.execute(
                    "SELECT 1 FROM daily_self_awareness_revisions "
                    "WHERE self_awareness_id=? AND state='pending'", (entity_id,),
                ).fetchone()
                if pending is not None:
                    raise Conflict("该 T3 已有待恢复版本，不能并发更新")

            revision_no = int(conn.execute(
                "SELECT COALESCE(MAX(revision_no),0)+1 FROM daily_self_awareness_revisions "
                "WHERE self_awareness_id=?", (entity_id,),
            ).fetchone()[0])
            revision_id = new_id("t3rev")
            relative_path = (
                f"personas/{persona_id}/self-awareness/{entity_id}/revisions/{revision_no:06d}.md"
            )
            conn.execute(
                "INSERT INTO daily_self_awareness_revisions "
                "(id,self_awareness_id,persona_id,revision_no,title,relative_path,sha256,body_chars,"
                "request_digest,idempotency_key,state,created_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,'pending',?)",
                (revision_id, entity_id, persona_id, revision_no, title, relative_path,
                 sha256, len(body), digest, key, now),
            )
            for source_no, memory_id in enumerate(ordered_sources, 1):
                conn.execute(
                    "INSERT INTO daily_self_awareness_t2_sources "
                    "(revision_id,self_awareness_id,persona_id,source_no,memory_id,created_at) "
                    "VALUES (?,?,?,?,?,?)",
                    (revision_id, entity_id, persona_id, source_no, memory_id, now),
                )
            if origin == "chat":
                # 先写出处、后翻 state：current 门槛触发器要求本版已有 ≥1 条原文。
                conn.execute(
                    "INSERT INTO daily_self_awareness_chat_sources "
                    "(revision_id,self_awareness_id,persona_id,source_user_message_id,created_at) "
                    "VALUES (?,?,?,?,?)",
                    (revision_id, entity_id, persona_id,
                     str(chat_source_user_message_id), now),
                )
            # 心语卡出处是 reflection 渠道的专属来源；其他渠道一律不带，
            # 防止 chat/curated 的条目悄悄混进卡片出处。
            if preserve_card_revisions:
                if not edit_actor or not entity_id or not expected_revision_id or origin != "reflection":
                    raise InvalidRequest("只有已有反思认知的人工修订可保留冻结卡片版本")
                card_sources = [(r[0], r[1]) for r in conn.execute(
                    "SELECT card_id,card_revision_id FROM daily_self_awareness_card_sources "
                    "WHERE revision_id=? AND self_awareness_id=? AND persona_id=? ORDER BY source_no",
                    (expected_revision_id, entity_id, persona_id))]
            else:
                card_sources = (
                    _validate_card_sources(conn, persona_id, card_source_ids or [])
                    if origin == "reflection" else []
                )
            if origin != "reflection" and card_source_ids:
                raise InvalidRequest("只有 reflection 渠道允许登记心语卡来源")
            for card_no, (card_id, card_revision_id) in enumerate(card_sources, 1):
                conn.execute(
                    "INSERT INTO daily_self_awareness_card_sources "
                    "(revision_id,self_awareness_id,persona_id,source_no,card_id,"
                    "card_revision_id,created_at) VALUES (?,?,?,?,?,?,?)",
                    (revision_id, entity_id, persona_id, card_no, card_id,
                     card_revision_id, now),
                )
            _event(conn, entity_id, persona_id, "daily.self_awareness.revision_prepared",
                   {"revision_no": revision_no, "source_t2_count": len(ordered_sources),
                    **({"edit_actor": edit_actor} if edit_actor else {})}, revision_id)
        _write_pending(settings, conn, persona_id, entity_id, revision_id, content, sha256)
        return ({"id": entity_id, "revision_id": revision_id} if _conn is not None
                else _read_revision(settings, entity_id, revision_id))
    finally:
        if _conn is None:
            conn.close()


def _write_pending(
    settings: Settings, conn, persona_id: str, entity_id: str, revision_id: str,
    content: str, sha256: str,
) -> None:
    row = conn.execute(
        "SELECT relative_path,sha256,state FROM daily_self_awareness_revisions "
        "WHERE id=? AND self_awareness_id=?", (revision_id, entity_id),
    ).fetchone()
    if row is None:
        raise NotFound("T3 待提交版本不存在")
    if str(row["sha256"]) != sha256:
        raise Conflict("T3 写入内容与待提交版本摘要不一致；已保留现场")
    if row["state"] == "pending":
        try:
            daily_memories._atomic_write(
                daily_memories._memory_root(settings), str(row["relative_path"]), content, sha256
            )
            with (nullcontext(conn) if conn.in_transaction else tx(conn)):
                current = conn.execute(
                    "SELECT state FROM daily_self_awareness_revisions WHERE id=?", (revision_id,)
                ).fetchone()
                if current is not None and current["state"] == "pending":
                    _finalize(conn, entity_id, revision_id)
        except Exception:
            try:
                with (nullcontext(conn) if conn.in_transaction else tx(conn)):
                    _event(conn, entity_id, persona_id, "daily.self_awareness.revision_failed",
                           {"code": "markdown_or_metadata_commit_failed"}, revision_id)
            except Exception:
                pass
            raise


def _finalize(conn, entity_id: str, revision_id: str) -> None:
    revision = conn.execute(
        "SELECT * FROM daily_self_awareness_revisions "
        "WHERE id=? AND self_awareness_id=?", (revision_id, entity_id),
    ).fetchone()
    entity = conn.execute(
        "SELECT * FROM daily_self_awareness WHERE id=?", (entity_id,)
    ).fetchone()
    if revision is None or entity is None:
        raise NotFound("T3 待完成版本不存在")
    if revision["state"] in {"current", "superseded"}:
        return
    if revision["state"] != "pending":
        raise Conflict("该 T3 版本处于不可写状态")
    # 来源门槛只核验 chat 渠道（与触发器同规则，双保险）：每版须 ≥1 条对话
    # 原文。curated（月度整理）不设条数下限，来源行照常登记。
    if str(entity["origin"]) == "chat" and int(conn.execute(
        "SELECT COUNT(*) FROM daily_self_awareness_chat_sources WHERE revision_id=?",
        (revision_id,),
    ).fetchone()[0]) < 1:
        raise Conflict("chat 渠道 T3 版本至少需要一条对话原文出处")
    if str(entity["origin"]) == "reflection" and int(conn.execute(
        "SELECT COUNT(*) FROM daily_self_awareness_card_sources WHERE revision_id=?",
        (revision_id,),
    ).fetchone()[0]) < 1:
        raise Conflict("reflection 渠道 T3 版本至少需要一张反思心语卡出处")
    previous_id = entity["current_revision_id"]
    if previous_id:
        conn.execute(
            "UPDATE daily_self_awareness_revisions SET state='superseded' "
            "WHERE id=? AND state='current'", (previous_id,),
        )
    conn.execute(
        "UPDATE daily_self_awareness_revisions SET state='current' WHERE id=?", (revision_id,)
    )
    next_status = "active" if previous_id is None else str(entity["status"])
    conn.execute(
        "UPDATE daily_self_awareness SET title=?,status=?,current_revision_id=?,updated_at=? WHERE id=?",
        (revision["title"], next_status, revision_id, utcnow_iso(), entity_id),
    )
    _event(conn, str(entity_id), str(entity["persona_id"]),
           "daily.self_awareness.revision_committed",
           {"revision_no": revision["revision_no"], "source_t2_count": int(conn.execute(
               "SELECT COUNT(*) FROM daily_self_awareness_t2_sources WHERE revision_id=?",
               (revision_id,),
           ).fetchone()[0])}, revision_id)


_LINKED_MEMBER_LIMIT = 20


def _linked_group_rows(conn, persona_id: str, entity_id: str) -> tuple[list[dict[str, Any]], bool]:
    """connected 连线组的成员（不含自己）。双向边 BFS 连通分量，传递展开。"""
    adjacency: dict[str, set[str]] = {}
    for row in conn.execute(
        "SELECT entry_id,related_entry_id FROM daily_cognition_links "
        "WHERE persona_id=? AND kind='connected'", (persona_id,),
    ).fetchall():
        a, b = str(row[0]), str(row[1])
        adjacency.setdefault(a, set()).add(b)
        adjacency.setdefault(b, set()).add(a)
    seen = {entity_id}
    frontier = [entity_id]
    while frontier:
        nxt: list[str] = []
        for node in frontier:
            for peer in adjacency.get(node, ()):
                if peer not in seen:
                    seen.add(peer)
                    nxt.append(peer)
        frontier = nxt
    seen.discard(entity_id)
    members = sorted(seen)
    truncated = False
    if len(members) > _LINKED_MEMBER_LIMIT:
        members = members[:_LINKED_MEMBER_LIMIT]
        truncated = True
    if not members:
        return [], False
    marks = ",".join("?" * len(members))
    rows = conn.execute(
        f"SELECT id,title,status FROM daily_self_awareness "
        f"WHERE persona_id=? AND id IN ({marks}) ORDER BY id",
        (persona_id, *members),
    ).fetchall()
    return [dict(row) for row in rows], truncated


def _read_revision(
    settings: Settings, entity_id: str, revision_id: str, *, offset: int = 0, limit: int | None = None,
) -> dict[str, Any]:
    conn = connect(settings.db_path)
    try:
        row = conn.execute(
            "SELECT revision.*,entity.status AS entity_status FROM daily_self_awareness_revisions revision "
            "JOIN daily_self_awareness entity ON entity.id=revision.self_awareness_id "
            "WHERE revision.id=? AND revision.self_awareness_id=?",
            (revision_id, entity_id),
        ).fetchone()
        if row is None:
            raise NotFound("T3 版本不存在")
        if row["state"] == "pending":
            raise Conflict("T3 版本尚未完成；可运行一致性恢复")
        if row["state"] == "inconsistent":
            raise ServiceUnavailable("T3 版本已标记为不一致；已保留现场")
        body = _read_body(settings, row)
        total_sources = int(conn.execute(
            "SELECT COUNT(*) FROM daily_self_awareness_t2_sources WHERE revision_id=?",
            (revision_id,),
        ).fetchone()[0])
        sources = _current_source_rows(conn, entity_id, revision_id, offset=offset, limit=limit)
        chat_sources = [dict(item) for item in conn.execute(
            "SELECT source_user_message_id, created_at FROM daily_self_awareness_chat_sources "
            "WHERE revision_id=? ORDER BY created_at, source_user_message_id",
            (revision_id,),
        ).fetchall()]
        linked, linked_truncated = _linked_group_rows(conn, str(row["persona_id"]), entity_id)
        return {
            "id": entity_id,
            "persona_id": row["persona_id"],
            "title": row["title"],
            "status": row["entity_status"],
            "revision_id": row["id"],
            "revision_no": row["revision_no"],
            "created_at": row["created_at"],
            "markdown": body,
            "source_t2_count": total_sources,
            "source_t2_total": total_sources,
            "source_t2": sources,
            "source_t2_offset": offset,
            "source_t2_has_more": offset + len(sources) < total_sources,
            "source_chat": chat_sources,
            "source_chat_count": len(chat_sources),
            "linked": linked,
            "linked_truncated": linked_truncated,
        }
    finally:
        conn.close()


def create_self_awareness(
    settings: Settings, persona_id: str, title: str, body: str,
    source_memory_ids: list[str], idempotency_key: str,
) -> dict[str, Any]:
    return _save_revision(settings, persona_id, title, body, idempotency_key,
                          entity_id=None, expected_revision_id=None,
                          source_memory_ids=source_memory_ids)


def create_chat_self_awareness(
    settings: Settings, persona_id: str, title: str, body: str,
    source_user_message_id: str, idempotency_key: str,
) -> dict[str, Any]:
    """日常自主形成认知条目（chat 渠道）：附当时的对话原文（用户消息），
    不要求 T1 来源。门槛由 ``trg_daily_self_awareness_minimum_sources`` 兜底。
    """
    return _save_revision(settings, persona_id, title, body, idempotency_key,
                          entity_id=None, expected_revision_id=None,
                          source_memory_ids=[], origin="chat",
                          chat_source_user_message_id=source_user_message_id)


def revise_chat_self_awareness(
    settings: Settings, entity_id: str, persona_id: str, title: str, body: str,
    source_user_message_id: str, idempotency_key: str, expected_revision_id: str,
) -> dict[str, Any]:
    """chat 渠道认知条目修订：每个版本都必须带对话原文（门槛触发器逐版核验）。"""
    return _save_revision(settings, persona_id, title, body, idempotency_key,
                          entity_id=entity_id, expected_revision_id=expected_revision_id,
                          source_memory_ids=[], origin="chat",
                          chat_source_user_message_id=source_user_message_id)


def create_reflection_self_awareness(
    settings: Settings, persona_id: str, title: str, body: str,
    card_ids: list[str], idempotency_key: str,
) -> dict[str, Any]:
    """用户整理（reflection 渠道）：来源是被选中的反思心语卡，不要求对话原文。"""
    return _save_revision(settings, persona_id, title, body, idempotency_key,
                          entity_id=None, expected_revision_id=None,
                          source_memory_ids=[], origin="reflection",
                          card_source_ids=card_ids)


def _current_entity(settings: Settings, entity_id: str, persona_id: str | None = None) -> dict[str, Any]:
    """取 T3 当前实体，可限定所属人格。

    persona_id 的语义：
    - 传入：只能取该人格名下的 T3，跨人格一律 NotFound；
    - 传 None：不限定人格，**仅供内部跨人格批处理**（月度整理、恢复扫描）。

    凡由模型工具或用户请求触发的读取，都必须显式传入 persona_id。
    「不传即放行」是这里唯一保留的历史容忍点，新代码不要再依赖它
    （实测过：T3 两个读取工具曾因此不校验归属）。

    未来的共享记忆（群聊、跨区公共记忆）不应靠省略 persona_id 来实现，
    而应在实体上增加显式的作用域/可见性标记后再放行——否则无法审计
    「谁在什么场景下读到了谁的记忆」，也会让「忘记传参」重新变成漏洞。
    """
    conn = connect(settings.db_path)
    try:
        row = conn.execute(
            "SELECT id,persona_id,title,status,current_revision_id FROM daily_self_awareness "
            "WHERE id=? AND (? IS NULL OR persona_id=?)",
            (entity_id, persona_id, persona_id),
        ).fetchone()
        if row is None:
            raise NotFound("T3 不存在")
        if row["status"] in {"deleted", "delete_pending", "inconsistent"}:
            raise Conflict("T3 状态不允许读取或更新")
        if not row["current_revision_id"]:
            raise Conflict("T3 尚无已提交版本")
        state = conn.execute(
            "SELECT state FROM daily_self_awareness_revisions WHERE id=?", (row["current_revision_id"],)
        ).fetchone()
        if state is None or state["state"] != "current":
            raise ServiceUnavailable("T3 当前版本指针不一致；已保留现场")
        return dict(row)
    finally:
        conn.close()


def revise_self_awareness(
    settings: Settings, entity_id: str, persona_id: str, title: str, body: str,
    add_memory_ids: list[str], idempotency_key: str, expected_revision_id: str,
) -> dict[str, Any]:
    current = _current_entity(settings, entity_id, persona_id)
    conn = connect(settings.db_path)
    try:
        prior = [str(row[0]) for row in conn.execute(
            "SELECT memory_id FROM daily_self_awareness_t2_sources "
            "WHERE self_awareness_id=? AND revision_id=? ORDER BY source_no",
            (entity_id, current["current_revision_id"]),
        ).fetchall()]
    finally:
        conn.close()
    additions = list(dict.fromkeys(add_memory_ids or []))
    sources = prior + [item for item in additions if item not in set(prior)]
    return _save_revision(settings, persona_id, title, body, idempotency_key,
                          entity_id=entity_id, expected_revision_id=expected_revision_id,
                          source_memory_ids=sources)


def merge_self_awareness(
    settings: Settings, target_id: str, persona_id: str, source_t3_ids: list[str],
    title: str, body: str, idempotency_key: str, expected_revision_id: str,
) -> dict[str, Any]:
    target = _current_entity(settings, target_id, persona_id)
    if not isinstance(source_t3_ids, list) or not source_t3_ids or len(source_t3_ids) > 20:
        raise InvalidRequest("合并时至少指定 1 条、最多 20 条来源 T3")
    if target_id in source_t3_ids or len(set(source_t3_ids)) != len(source_t3_ids):
        raise InvalidRequest("合并来源不能包含目标 T3 或重复 ID")
    conn = connect(settings.db_path)
    try:
        ids = [str(row[0]) for row in conn.execute(
            "SELECT memory_id FROM daily_self_awareness_t2_sources "
            "WHERE self_awareness_id=? AND revision_id=? ORDER BY source_no",
            (target_id, target["current_revision_id"]),
        ).fetchall()]
        for source_id in source_t3_ids:
            source = _current_entity(settings, source_id, persona_id)
            ids.extend(str(row[0]) for row in conn.execute(
                "SELECT memory_id FROM daily_self_awareness_t2_sources "
                "WHERE self_awareness_id=? AND revision_id=? ORDER BY source_no",
                (source_id, source["current_revision_id"]),
            ).fetchall())
        sources = list(dict.fromkeys(ids))
    finally:
        conn.close()
    return _save_revision(settings, persona_id, title, body, idempotency_key,
                          entity_id=target_id, expected_revision_id=expected_revision_id,
                          source_memory_ids=sources)


def set_self_awareness_status(settings: Settings, entity_id: str, persona_id: str, status: str) -> dict[str, Any]:
    if status not in {"active", "inactive"}:
        raise InvalidRequest("T3 状态只能设为 active 或 inactive")
    now = utcnow_iso()
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            row = conn.execute(
                "SELECT status,current_revision_id FROM daily_self_awareness WHERE id=? AND persona_id=?",
                (entity_id, persona_id),
            ).fetchone()
            if row is None:
                raise NotFound("当前人格下没有这条 T3")
            if row["status"] not in {"active", "inactive"} or not row["current_revision_id"]:
                raise Conflict("T3 当前状态不允许切换")
            conn.execute(
                "UPDATE daily_self_awareness SET status=?,updated_at=? WHERE id=?",
                (status, now, entity_id),
            )
            _event(conn, entity_id, persona_id, "daily.self_awareness.status_changed",
                   {"from": row["status"], "to": status}, str(row["current_revision_id"]))
    finally:
        conn.close()
    return read_self_awareness(settings, entity_id)


def read_self_awareness(
    settings: Settings, entity_id: str, *, offset: int = 0, limit: int = 5,
    revision_id: str | None = None, persona_id: str | None = None,
) -> dict[str, Any]:
    """读取 T3 正文与来源索引；persona_id 语义见 _current_entity。"""
    if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 5:
        raise InvalidRequest("T3 来源分页范围无效；每次最多返回 5 个 T2")
    entity = _current_entity(settings, entity_id, persona_id)
    selected_revision = revision_id or str(entity["current_revision_id"])
    conn = connect(settings.db_path)
    try:
        exists = conn.execute(
            "SELECT 1 FROM daily_self_awareness_revisions WHERE self_awareness_id=? "
            "AND id=? AND state IN ('current','superseded')",
            (entity_id, selected_revision),
        ).fetchone()
        if exists is None:
            raise NotFound("T3 修订版本不存在")
    finally:
        conn.close()
    return _read_revision(settings, entity_id, selected_revision,
                           offset=offset, limit=limit)


def list_self_awareness_revisions(
    settings: Settings, entity_id: str, *, persona_id: str | None = None,
) -> list[dict[str, Any]]:
    _current_entity(settings, entity_id, persona_id)
    conn = connect(settings.db_path)
    try:
        rows = conn.execute(
            "SELECT revision.id,revision.revision_no,revision.title,revision.state,revision.created_at,"
            "(SELECT COUNT(*) FROM daily_self_awareness_t2_sources source "
            "WHERE source.revision_id=revision.id) AS source_t2_count "
            "FROM daily_self_awareness_revisions revision WHERE revision.self_awareness_id=? "
            "AND revision.state IN ('current','superseded') ORDER BY revision.revision_no DESC",
            (entity_id,),
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


def read_self_awareness_t2(
    settings: Settings, entity_id: str, memory_id: str, revision_id: str | None = None,
    *, persona_id: str | None = None,
) -> dict[str, Any]:
    """沿 T3 读其来源 T2；persona_id 语义见 _current_entity。"""
    entity = _current_entity(settings, entity_id, persona_id)
    selected_revision_id = revision_id or str(entity["current_revision_id"])
    conn = connect(settings.db_path)
    try:
        row = conn.execute(
            "SELECT 1 FROM daily_self_awareness_t2_sources "
            "WHERE self_awareness_id=? AND revision_id=? AND memory_id=?",
            (entity_id, selected_revision_id, memory_id),
        ).fetchone()
        if row is None:
            raise NotFound("该 T2 不属于这条 T3 的当前版本")
        persona_id = str(entity["persona_id"])
    finally:
        conn.close()
    memory = daily_memories.read_memory(settings, memory_id)
    if memory["persona_id"] != persona_id:
        raise NotFound("T2 不属于当前人格")
    # read_memory 动态返回 T1 当前正文和最新有效心语卡；历史卡版本仍由原卡 API 查询。
    return {"t3_id": entity_id, "t3_revision_id": selected_revision_id, "t2": memory}


def list_self_awareness(
    settings: Settings, persona_id: str, *, include_inactive: bool = False,
    offset: int = 0, limit: int = 5,
) -> dict[str, Any]:
    if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 10:
        raise InvalidRequest("T3 列表范围无效；每次最多 10 条")
    conn = connect(settings.db_path)
    try:
        if conn.execute("SELECT 1 FROM daily_personas WHERE id=?", (persona_id,)).fetchone() is None:
            raise NotFound("人格不存在")
        statuses = ("active", "inactive") if include_inactive else ("active",)
        marks = ",".join("?" for _ in statuses)
        total = int(conn.execute(
            f"SELECT COUNT(*) FROM daily_self_awareness WHERE persona_id=? AND status IN ({marks})",
            (persona_id, *statuses),
        ).fetchone()[0])
        rows = conn.execute(
            "SELECT entity.id,entity.persona_id,entity.title,entity.status,entity.current_revision_id,"
            "revision.revision_no,revision.created_at AS revision_created_at,"
            "(SELECT COUNT(*) FROM daily_self_awareness_t2_sources source "
            "WHERE source.self_awareness_id=entity.id AND source.revision_id=entity.current_revision_id) "
            "AS source_t2_count FROM daily_self_awareness entity "
            "JOIN daily_self_awareness_revisions revision ON revision.id=entity.current_revision_id "
            f"WHERE entity.persona_id=? AND entity.status IN ({marks}) "
            "AND revision.state='current' ORDER BY entity.updated_at DESC,entity.id LIMIT ? OFFSET ?",
            (persona_id, *statuses, limit, offset),
        ).fetchall()
        items = [dict(row) for row in rows]
        return {"self_awareness": items, "total_count": total, "offset": offset,
                "limit": limit, "has_more": offset + len(items) < total,
                "include_inactive": include_inactive}
    finally:
        conn.close()


def recover_pending(settings: Settings) -> list[str]:
    """Finalize only T3 revisions whose already-written Markdown matches its SQL hash."""
    conn = connect(settings.db_path)
    try:
        pending = [dict(row) for row in conn.execute(
            "SELECT revision.id,revision.self_awareness_id,revision.persona_id,revision.relative_path,"
            "revision.sha256 FROM daily_self_awareness_revisions revision "
            "WHERE revision.state='pending' ORDER BY revision.created_at,revision.id"
        ).fetchall()]
    finally:
        conn.close()
    recovered: list[str] = []
    for row in pending:
        try:
            path = daily_memories._resolve_memory_path(
                daily_memories._memory_root(settings), str(row["relative_path"])
            )
            content = path.read_bytes()
        except (OSError, daily_memories.PathSecurityError):
            continue
        if hashlib.sha256(content).hexdigest() != str(row["sha256"]):
            continue
        conn = connect(settings.db_path)
        try:
            with tx(conn):
                _finalize(conn, str(row["self_awareness_id"]), str(row["id"]))
                _event(conn, str(row["self_awareness_id"]), str(row["persona_id"]),
                       "daily.self_awareness.recovered", {"sha256_verified": True}, str(row["id"]))
            recovered.append(str(row["id"]))
        finally:
            conn.close()
    return recovered


