"""心语卡的版本、来源与恢复服务。

挂靠原子记忆或主题；本模块提供卡片版本、来源与恢复。
"""
from __future__ import annotations

import hashlib
import re
import sqlite3
from contextlib import contextmanager
from typing import Any, Literal

from ..clock import utcnow_iso
from ..config import Settings
from ..db import connect, tx
from ..errors import Conflict, InvalidRequest, NotFound, ServiceUnavailable
from ..ids import canonical_digest, new_id
from ..security import PathSecurityError
from .daily_memory_store import (
    _markdown, _memory_root, _resolve_memory_path, _atomic_write, _read_revision_file,
)
from .daily_memory_events import _event

_ENTITY = {"card": {
    "table": "daily_emotion_cards", "revision_table": "daily_emotion_card_revisions",
    "parent_column": "card_id", "prefix": "feel", "directory": "emotion-cards",
    "source_table": "daily_emotion_card_sources", "event_prefix": "daily.emotion_card",
}}
_ID_RE = re.compile(r"^[a-z][a-z0-9_]{1,95}$")


def _sources(refs: list[dict[str, str]]) -> list[tuple[str, str]]:
    if not isinstance(refs, list) or not refs or len(refs) > 500:
        raise InvalidRequest("必须提供 1 至 500 条原始消息来源")
    result: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for ref in refs:
        if not isinstance(ref, dict) or ref.get("kind") not in {"user", "assistant"}:
            raise InvalidRequest("来源必须指定 kind=user 或 kind=assistant")
        source_id = str(ref.get("id") or "").strip()
        if not source_id or len(source_id) > 128:
            raise InvalidRequest("来源消息 ID 无效")
        item = (str(ref["kind"]), source_id)
        if item in seen:
            raise InvalidRequest("同一版本中不能重复引用同一条来源消息")
        seen.add(item)
        result.append(item)
    return result


def _source_persona(conn, kind: str, source_id: str) -> str | None:
    if kind == "user":
        row = conn.execute(
            "SELECT c.persona_id FROM daily_visible_inputs s "
            "JOIN daily_conversations c ON c.id=s.conversation_id WHERE s.id=?",
            (source_id,),
        ).fetchone()
    else:
        row = conn.execute(
            "SELECT c.persona_id FROM daily_visible_replies m "
            "JOIN daily_conversations c ON c.id=m.conversation_id WHERE m.id=?",
            (source_id,),
        ).fetchone()
    return None if row is None else str(row["persona_id"])


def _insert_sources(conn, kind: str, entity_id: str, revision_id: str, persona_id: str,
                    refs: list[tuple[str, str]], now: str) -> None:
    table = _ENTITY[kind]["source_table"]
    parent_column = _ENTITY[kind]["parent_column"]
    for ordinal, (source_kind, source_id) in enumerate(refs):
        if _source_persona(conn, source_kind, source_id) != persona_id:
            raise InvalidRequest("来源消息不存在，或属于其他人格的会话")
        user_id = source_id if source_kind == "user" else None
        assistant_id = source_id if source_kind == "assistant" else None
        conn.execute(
            f"INSERT INTO {table} "
            f"({parent_column},revision_id,persona_id,ordinal,source_user_message_id,"
            "source_assistant_message_id,created_at) VALUES (?,?,?,?,?,?,?)",
            (entity_id, revision_id, persona_id, ordinal, user_id, assistant_id, now),
        )


def _finalize(conn, kind: str, entity_id: str, revision_id: str) -> None:
    spec = _ENTITY[kind]
    table, revision_table = spec["table"], spec["revision_table"]
    parent_column = spec["parent_column"]
    revision = conn.execute(
        f"SELECT * FROM {revision_table} WHERE id=? AND {parent_column}=?",
        (revision_id, entity_id),
    ).fetchone()
    entity = conn.execute(f"SELECT * FROM {table} WHERE id=?", (entity_id,)).fetchone()
    if revision is None or entity is None:
        raise NotFound("待完成的记忆版本不存在")
    if revision["state"] in {"current", "superseded"}:
        return
    if revision["state"] != "pending":
        raise Conflict("该记忆版本处于不可写状态")

    current_id = entity["current_revision_id"]
    if current_id:
        conn.execute(
            f"UPDATE {revision_table} SET state='superseded' "
            f"WHERE id=? AND {parent_column}=? AND state='current'",
            (current_id, entity_id),
        )
    conn.execute(f"UPDATE {revision_table} SET state='current' WHERE id=?", (revision_id,))
    conn.execute(
        f"UPDATE {table} SET title=?,status='active',current_revision_id=?,updated_at=? "
        "WHERE id=?",
        (revision["title"], revision_id, utcnow_iso(), entity_id),
    )
    persona_id = str(entity["persona_id"])
    revision_field = "card_revision_id"
    entity_field = "card_id"
    _event(
        conn,
        persona_id=persona_id,
        event_type=f"{spec['event_prefix']}.revision_committed",
        payload={"revision_no": revision["revision_no"]},
        **{entity_field: entity_id, revision_field: revision_id},
    )


@contextmanager
def _tx_scope(conn: sqlite3.Connection, external: bool):
    """外部连接意味着调用方已经持有事务，直接复用，不再 BEGIN（不可嵌套）。"""
    if external:
        yield conn
        return
    with tx(conn):
        yield conn


def _save_revision(
    settings: Settings,
    kind: Literal["card"],
    persona_id: str,
    title: str,
    body: str,
    source_refs: list[dict[str, str]],
    idempotency_key: str,
    *,
    entity_id: str | None = None,
    expected_revision_id: str | None = None,
    link_source: str = "live_dialogue",
    card_type: str = "expression",
    topic_id: str | None = None,
    atomic_memory_id: str | None = None,
    conn: sqlite3.Connection | None = None,
    edit_actor: str | None = None,
) -> dict[str, Any]:
    """写入一个心语卡版本。

    ``conn`` 非空时整个写入落在调用方已开启的事务里（不外开连接、不再 BEGIN），
    调用方因此可以把"核验处理权 + 记忆可见 + 进度推进"合成一个原子发布步骤。
    """
    if kind != "card":
        raise InvalidRequest("该服务只处理心语卡")
    if entity_id is not None:
        lookup = connect(settings.db_path) if conn is None else conn
        try:
            target = attachment(lookup, persona_id, entity_id)
            if topic_id is not None and topic_id != target['topic_id']:
                raise Conflict('心语卡必须保持原有的唯一归属')
            if atomic_memory_id is not None and atomic_memory_id != target['atomic_memory_id']:
                raise Conflict('心语卡必须保持原有的唯一归属')
            topic_id, atomic_memory_id = target['topic_id'], target['atomic_memory_id']
            card_type = target['card_type']
        finally:
            if conn is None:
                lookup.close()
    spec = _ENTITY[kind]
    title, clean_body, text = _markdown(title, body)
    refs = _sources(source_refs)
    key = str(idempotency_key or "").strip()
    if len(key) < 8 or len(key) > 128:
        raise InvalidRequest("幂等键长度必须为 8 至 128 个字符")
    if kind == "card" and link_source not in {"live_dialogue", "daily_archive"}:
        raise InvalidRequest("心语卡片关联来源无效")
    # 挂靠目标唯一：原子记忆或主题摘要，二选一。
    target_count = (1 if topic_id is not None else 0) + (1 if atomic_memory_id is not None else 0)
    if kind == "card" and target_count > 1:
        raise InvalidRequest("一张心语卡只能选择一个挂靠对象：原子记忆或主题摘要")
    if kind == "card" and entity_id is None and target_count == 0:
        raise InvalidRequest("心语卡必须挂靠原子记忆或主题摘要；未挂靠卡已不再支持")
    if kind == "card" and card_type not in {"expression", "reflection"}:
        raise InvalidRequest("心语卡类型必须是 expression 或 reflection")
    markdown_sha = hashlib.sha256(text.encode("utf-8")).hexdigest()
    source_digest = canonical_digest({"sources": refs})
    request_digest = canonical_digest({
        "title": title,
        "body": clean_body,
        "sources": refs,
        **({"edit_actor": edit_actor, "edit_basis": expected_revision_id} if edit_actor else {}),
        "link_source": link_source if kind == "card" else None,
        "card_type": card_type if kind == "card" else None,
        "topic_id": topic_id if kind == "card" else None,
        **({"atomic_memory_id": atomic_memory_id} if kind == "card" and atomic_memory_id is not None else {}),
    })

    external = conn is not None
    if conn is None:
        conn = connect(settings.db_path)
    try:
        with _tx_scope(conn, external):
            persona = conn.execute(
                "SELECT id FROM daily_personas WHERE id=? AND status='active'", (persona_id,)
            ).fetchone()
            if persona is None:
                raise NotFound("人格不存在或已归档")
            existing = conn.execute(
                f"SELECT * FROM {spec['revision_table']} "
                "WHERE persona_id=? AND idempotency_key=?",
                (persona_id, key),
            ).fetchone()
            if existing is not None:
                if existing["request_digest"] != request_digest:
                    raise Conflict("相同幂等键不能用于不同记忆内容或来源")
                found_entity_id = str(existing[spec["parent_column"]])
                if entity_id is not None and entity_id != found_entity_id:
                    raise Conflict("相同幂等键已用于另一条记忆")
                entity_id = found_entity_id
                revision_id = str(existing["id"])
                revision_no = int(existing["revision_no"])
                relative_path = str(existing["relative_path"])
                revision_state = str(existing["state"])
                if revision_state == "inconsistent":
                    raise Conflict("该记忆版本已标记为不一致；保留现场并先调查")
                # 幂等不能复活已删除的记忆。命中一条已删/待删实体的旧版本会让调用方
                # 以为"保存成功"，蒸馏批次就会据此标 succeeded 并指向一条空壳。
                entity_row = conn.execute(
                    f"SELECT status FROM {spec['table']} WHERE id=?", (entity_id,)
                ).fetchone()
                if entity_row is None or entity_row["status"] in {"deleted", "delete_pending"}:
                    raise Conflict(
                        "该幂等键对应的记忆已被删除；不能复用其幂等键",
                        detail={
                            "memory_id": entity_id,
                            "memory_status": None if entity_row is None else entity_row["status"],
                        },
                    )
            else:
                if entity_id is None:
                    entity_id = new_id(spec["prefix"])
                    if not _ID_RE.fullmatch(persona_id):
                        raise InvalidRequest("人格 ID 不适用于安全存储路径")
                    if kind == "card":
                        conn.execute(
                            f"INSERT INTO {spec['table']} "
                            "(id,persona_id,title,card_type,status,created_at,updated_at) "
                            "VALUES (?,?,?,?, 'writing',?,?)",
                            (entity_id, persona_id, title, card_type,
                             utcnow_iso(), utcnow_iso()),
                        )
                else:
                    if not _ID_RE.fullmatch(entity_id):
                        raise InvalidRequest("记忆 ID 无效")
                    entity = conn.execute(
                        f"SELECT * FROM {spec['table']} WHERE id=? AND persona_id=?",
                        (entity_id, persona_id),
                    ).fetchone()
                    if entity is None or entity["status"] != "active":
                        raise NotFound("可更新的记忆不存在")
                    bound = attachment(conn, persona_id, entity_id)
                    if bound['topic_id'] != topic_id or bound['atomic_memory_id'] != atomic_memory_id:
                        raise Conflict('心语卡挂靠已变化，请重新读取')
                    if entity["current_revision_id"] != expected_revision_id:
                        raise Conflict("记忆版本已变化；请重新读取后再更新")
                    pending = conn.execute(
                        f"SELECT 1 FROM {spec['revision_table']} "
                        f"WHERE {spec['parent_column']}=? AND state='pending'", (entity_id,)
                    ).fetchone()
                    if pending is not None:
                        raise Conflict("该记忆已有待恢复版本，不能并发更新")

                if kind == "card":
                    atomic_linked = conn.execute(
                        "SELECT 1 FROM daily_atomic_memory_emotion_cards WHERE card_id=? LIMIT 1",
                        (entity_id,),
                    ).fetchone()
                    if topic_id is not None:
                        # 挂主题摘要：主题须属于本人格且有正式摘要（active）。
                        # 一张卡只挂一次：已存在任何挂靠对象时拒绝再挂。
                        if atomic_linked is not None:
                            raise Conflict("心语卡已挂靠原子记忆，不能再挂主题摘要")
                        topic = conn.execute(
                            "SELECT id,persona_id,status FROM daily_topics WHERE id=?",
                            (topic_id,),
                        ).fetchone()
                        if topic is None or topic["persona_id"] != persona_id:
                            raise InvalidRequest("主题不存在或不属于当前人格")
                        if topic["status"] != "active":
                            raise InvalidRequest("只有已发布摘要的正式主题可以挂靠心语卡")
                        topic_linked = conn.execute(
                            "SELECT 1 FROM daily_topic_emotion_cards WHERE card_id=?",
                            (entity_id,),
                        ).fetchone()
                        if topic_linked is not None and expected_revision_id is not None:
                            pass  # 修订沿用原挂靠，幂等写不新增
                    if atomic_memory_id is not None:
                        atom = conn.execute(
                            "SELECT m.id,m.persona_id,m.status,d.system_key FROM daily_atomic_memories m "
                            "JOIN daily_domains d ON d.id=m.domain_id AND d.persona_id=m.persona_id WHERE m.id=?",
                            (atomic_memory_id,),
                        ).fetchone()
                        if atom is None or atom["persona_id"] != persona_id or atom["status"] != "active" or atom["system_key"] == "private":
                            raise InvalidRequest("原子记忆不存在或不属于当前人格")
                        if conn.execute(
                            "SELECT 1 FROM daily_topic_emotion_cards WHERE card_id=? LIMIT 1",
                            (entity_id,),
                        ).fetchone() is not None:
                            raise Conflict("心语卡已挂靠主题摘要，不能再挂原子记忆")
                        other_atom = conn.execute(
                            "SELECT atomic_memory_id FROM daily_atomic_memory_emotion_cards "
                            "WHERE card_id=? AND atomic_memory_id<>? LIMIT 1",
                            (entity_id, atomic_memory_id),
                        ).fetchone()
                        if other_atom is not None:
                            raise Conflict("心语卡已挂靠其他原子记忆，不能更换挂靠对象")

                revision_no = int(conn.execute(
                    f"SELECT COALESCE(MAX(revision_no),0)+1 FROM {spec['revision_table']} "
                    f"WHERE {spec['parent_column']}=?", (entity_id,)
                ).fetchone()[0])
                revision_id = new_id("feelrev")
                relative_path = (
                    f"personas/{persona_id}/{spec['directory']}/{entity_id}/"
                    f"revisions/{revision_no:06d}.md"
                )
                now = utcnow_iso()
                conn.execute(
                    f"INSERT INTO {spec['revision_table']} "
                    f"(id,{spec['parent_column']},persona_id,revision_no,title,relative_path,"
                    "sha256,body_chars,source_digest,request_digest,idempotency_key,state,created_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,'pending',?)",
                    (revision_id, entity_id, persona_id, revision_no, title, relative_path,
                     markdown_sha, len(clean_body), source_digest, request_digest, key, now),
                )
                conn.execute(f"UPDATE {spec['revision_table']} SET edit_actor=? WHERE id=?", (edit_actor or 'assistant', revision_id))
                _insert_sources(conn, kind, entity_id, revision_id, persona_id, refs, now)
                if kind == "card":
                    if topic_id is not None:
                        conn.execute(
                            "INSERT INTO daily_topic_emotion_cards "
                            "(persona_id,topic_id,card_id,created_at) VALUES (?,?,?,?) "
                            "ON CONFLICT(topic_id,card_id) DO NOTHING",
                            (persona_id, topic_id, entity_id, now),
                        )
                    if atomic_memory_id is not None:
                        conn.execute(
                            "INSERT INTO daily_atomic_memory_emotion_cards "
                            "(persona_id,atomic_memory_id,card_id,created_at,link_source) "
                            "VALUES (?,?,?,?,?) "
                            "ON CONFLICT(atomic_memory_id,card_id) DO NOTHING",
                            (persona_id, atomic_memory_id, entity_id, now, link_source),
                        )
                entity_field = "card_id"
                revision_field = "card_revision_id"
                _event(
                    conn,
                    persona_id=persona_id,
                    event_type=f"{spec['event_prefix']}.revision_prepared",
                    payload={"revision_no": revision_no, **{"edit_actor": edit_actor or "assistant"}},
                    **{entity_field: entity_id, revision_field: revision_id},
                )
                revision_state = "pending"

        if revision_state == "pending":
            file_written = False
            try:
                _atomic_write(_memory_root(settings), relative_path, text, markdown_sha)
                file_written = True
                with _tx_scope(conn, external):
                    _finalize(conn, kind, entity_id, revision_id)
            except Exception:
                entity_field = "card_id"
                revision_field = "card_revision_id"
                try:
                    with _tx_scope(conn, external):
                        _event(
                            conn,
                            persona_id=persona_id,
                            event_type=f"{spec['event_prefix']}.revision_failed",
                            payload={"code": "metadata_commit_failed" if file_written else "markdown_write_failed"},
                            **{entity_field: entity_id, revision_field: revision_id},
                        )
                except Exception:
                    pass
                raise
        if external:
            # 调用方事务尚未提交：另开连接看不到这些行，直接回传写入结果。
            # 走到这里说明版本已在同一事务内 _finalize（pending → current）。
            return {
                "id": entity_id,
                "persona_id": persona_id,
                "revision_id": revision_id,
                "revision_no": revision_no,
                "title": title,
                "status": "active" if revision_state in {"pending", "current"} else "writing",
                "revision_state": "current" if revision_state == "pending" else revision_state,
                "sha256": markdown_sha,
            }
        return _get_revision(settings, kind, revision_id)
    finally:
        if not external:
            # 外部连接归调用方（及其事务）所有，这里不能关。
            conn.close()


def create_emotion_card(settings: Settings, persona_id: str, title: str, body: str,
                        source_refs: list[dict[str, str]], idempotency_key: str, *,
                        link_source: str = 'live_dialogue', card_type: str = 'expression',
                        topic_id: str | None = None, atomic_memory_id: str | None = None) -> dict[str, Any]:
    return _save_revision(settings, 'card', persona_id, title, body, source_refs, idempotency_key,
                          link_source=link_source, card_type=card_type, topic_id=topic_id,
                          atomic_memory_id=atomic_memory_id)


def revise_emotion_card(settings: Settings, card_id: str, persona_id: str, title: str, body: str,
                        source_refs: list[dict[str, str]], idempotency_key: str, expected_revision_id: str,
                        *, atomic_memory_id: str | None = None, topic_id: str | None = None) -> dict[str, Any]:
    return _save_revision(settings, 'card', persona_id, title, body, source_refs, idempotency_key,
                          entity_id=card_id, expected_revision_id=expected_revision_id,
                          atomic_memory_id=atomic_memory_id, topic_id=topic_id)


def _revision_sources(conn, kind: str, revision_id: str) -> list[dict[str, Any]]:
    table = _ENTITY[kind]["source_table"]
    rows = conn.execute(
        f"SELECT src.ordinal,src.source_user_message_id,src.source_assistant_message_id,"
        "COALESCE(s.created_at,m.created_at) AS created_at,src.created_at AS linked_at "
        f"FROM {table} src "
        "LEFT JOIN daily_visible_inputs s ON s.id=src.source_user_message_id "
        "LEFT JOIN daily_visible_replies m ON m.id=src.source_assistant_message_id "
        "WHERE src.revision_id=? ORDER BY src.ordinal",
        (revision_id,),
    ).fetchall()
    return [
        {
            "ordinal": row["ordinal"],
            "kind": "user" if row["source_user_message_id"] else "assistant",
            "id": row["source_user_message_id"] or row["source_assistant_message_id"],
            "created_at": row["created_at"],
            "linked_at": row['linked_at'],
        }
        for row in rows
    ]


def _get_revision(settings: Settings, kind: str, revision_id: str) -> dict[str, Any]:
    if kind != "card":
        raise InvalidRequest("该服务只处理心语卡")
    spec = _ENTITY[kind]
    conn = connect(settings.db_path)
    try:
        row = conn.execute(
            f"SELECT r.*,e.status AS entity_status FROM {spec['revision_table']} r "
            f"JOIN {spec['table']} e ON e.id=r.{spec['parent_column']} WHERE r.id=?",
            (revision_id,),
        ).fetchone()
        if row is None:
            raise NotFound("记忆版本不存在")
        if row["state"] == "pending":
            raise Conflict("记忆版本尚未完成；可运行一致性恢复")
        if row["state"] == "inconsistent":
            raise ServiceUnavailable("记忆版本已标记为不一致；已保留现场")
        result = {
            "id": row[spec["parent_column"]],
            "persona_id": row["persona_id"],
            "revision_id": row["id"],
            "revision_no": row["revision_no"],
            "title": row["title"],
            "status": row["entity_status"],
            "revision_state": row["state"],
            "sha256": row["sha256"],
            "created_at": row["created_at"],
            "markdown": _read_revision_file(settings, row),
            "sources": _revision_sources(conn, kind, revision_id),
        }
        return result
    finally:
        conn.close()


def list_memory_emotion_cards(settings: Settings, memory_id: str, persona_id: str,
                              *, offset: int = 0, limit: int = 5) -> dict[str, Any]:
    if not memory_id.startswith('atom_'):
        raise NotFound('只支持原子记忆 ID')
    if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 5:
        raise InvalidRequest('心语卡列表范围无效；每次最多读取 5 张')
    conn = connect(settings.db_path)
    try:
        owner = conn.execute(
            "SELECT 1 FROM daily_atomic_memories a JOIN daily_domains d "
            "ON d.id=a.domain_id AND d.persona_id=a.persona_id "
            "WHERE a.id=? AND a.persona_id=? AND a.status='active' "
            "AND COALESCE(d.system_key,'')<>'private'", (memory_id, persona_id)).fetchone()
        if not owner:
            raise NotFound('当前人格下没有这条可读取的有效原子记忆')
        source = (" FROM daily_atomic_memory_emotion_cards l JOIN daily_emotion_cards c "
                  "ON c.id=l.card_id AND c.persona_id=l.persona_id "
                  "JOIN daily_emotion_card_revisions r ON r.id=c.current_revision_id "
                  "AND r.card_id=c.id AND r.persona_id=c.persona_id AND r.state='current' "
                  "WHERE l.atomic_memory_id=? AND l.persona_id=? AND c.status IN ('active','archived')")
        total = int(conn.execute('SELECT COUNT(*)'+source, (memory_id,persona_id)).fetchone()[0])
        rows = conn.execute(
            "SELECT c.id,c.status,c.card_type,c.created_at,c.updated_at,r.id AS revision_id,"
            "r.revision_no,r.title,r.created_at AS revision_created_at,"
            "(SELECT MAX(e.seq) FROM daily_memory_events e WHERE e.card_id=c.id) AS last_event"+source+
            " ORDER BY last_event DESC,c.updated_at DESC,c.id DESC LIMIT ? OFFSET ?",
            (memory_id,persona_id,limit,offset)).fetchall()
        return {'memory_id':memory_id,'total':total,'offset':offset,'limit':limit,
                'has_more':offset+len(rows)<total,'items':[{**{k:r[k] for k in r.keys() if k not in {'last_event','id'}}, 'card_id':r['id']} for r in rows]}
    finally:
        conn.close()


def list_emotion_card_revisions(
    settings: Settings, memory_id: str, persona_id: str, card_id: str, *,
    offset: int = 0, limit: int = 5,
) -> dict[str, Any]:
    if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 5:
        raise InvalidRequest("心语卡版本列表范围无效；每次最多读取 5 个版本")
    conn = connect(settings.db_path)
    try:
        if memory_id.startswith("atom_"):
            owner = conn.execute(
                "SELECT 1 FROM daily_atomic_memory_emotion_cards link "
                "JOIN daily_atomic_memories atom ON atom.id=link.atomic_memory_id "
                "AND atom.persona_id=link.persona_id AND atom.status='active' "
                "JOIN daily_domains domain ON domain.id=atom.domain_id AND domain.persona_id=atom.persona_id "
                "AND COALESCE(domain.system_key,'')<>'private' "
                "JOIN daily_emotion_cards card ON card.id=link.card_id AND card.persona_id=link.persona_id "
                "WHERE link.atomic_memory_id=? AND link.card_id=? AND link.persona_id=? "
                "AND card.status IN ('active','archived')",
                (memory_id, card_id, persona_id),
            ).fetchone()
        else:
            raise NotFound('只支持原子记忆 ID')
        if owner is None:
            raise NotFound("这张心语卡不属于当前记忆或人格")
        total = int(conn.execute(
            "SELECT COUNT(*) FROM daily_emotion_card_revisions "
            "WHERE card_id=? AND state IN ('current','superseded')", (card_id,),
        ).fetchone()[0])
        rows = conn.execute(
            "SELECT id AS revision_id,revision_no,title,state,created_at "
            "FROM daily_emotion_card_revisions WHERE card_id=? AND state IN ('current','superseded') "
            "ORDER BY revision_no DESC LIMIT ? OFFSET ?", (card_id, limit, offset),
        ).fetchall()
        revisions = [dict(row) for row in rows]
        return {"memory_id": memory_id, "card_id": card_id, "total_count": total,
                "offset": offset, "limit": limit, "has_more": offset + len(revisions) < total,
                "revisions": revisions}
    finally:
        conn.close()


def read_memory_emotion_card_revision(
    settings: Settings, memory_id: str, persona_id: str, card_id: str,
    revision_id: str | None = None,
) -> dict[str, Any]:
    conn = connect(settings.db_path)
    try:
        if memory_id.startswith("atom_"):
            revision = conn.execute(
                "SELECT revision.id FROM daily_atomic_memory_emotion_cards link "
                "JOIN daily_atomic_memories atom ON atom.id=link.atomic_memory_id "
                "AND atom.persona_id=link.persona_id AND atom.status='active' "
                "JOIN daily_domains domain ON domain.id=atom.domain_id AND domain.persona_id=atom.persona_id "
                "AND COALESCE(domain.system_key,'')<>'private' "
                "JOIN daily_emotion_cards card ON card.id=link.card_id AND card.persona_id=link.persona_id "
                "JOIN daily_emotion_card_revisions revision ON revision.card_id=card.id AND revision.persona_id=link.persona_id "
                "WHERE link.atomic_memory_id=? AND link.card_id=? AND link.persona_id=? "
                "AND card.status IN ('active','archived') "
                "AND revision.state IN ('current','superseded') "
                "AND (? IS NULL OR revision.id=?) "
                "ORDER BY CASE WHEN revision.state='current' THEN 0 ELSE 1 END,revision.revision_no DESC LIMIT 1",
                (memory_id, card_id, persona_id, revision_id, revision_id),
            ).fetchone()
        else:
            raise NotFound('只支持原子记忆 ID')
        if revision is None:
            raise NotFound("心语卡版本不存在，或不属于当前记忆和人格")
        selected_revision_id = str(revision["id"])
    finally:
        conn.close()
    return _get_revision(settings, "card", selected_revision_id)


def list_topic_emotion_cards(
    settings: Settings, topic_id: str, persona_id: str, *, offset: int = 0, limit: int = 5,
) -> dict[str, Any]:
    """主题摘要挂靠的心语卡目录（标题/版本号，不含正文）。"""
    if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 5:
        raise InvalidRequest("心语卡列表范围无效；每次最多读取 5 张")
    conn = connect(settings.db_path)
    try:
        topic = conn.execute(
            "SELECT id FROM daily_topics WHERE id=? AND persona_id=?", (topic_id, persona_id),
        ).fetchone()
        if topic is None:
            raise NotFound("当前人格下没有这个主题")
        total = int(conn.execute(
            "SELECT COUNT(*) FROM daily_topic_emotion_cards link "
            "JOIN daily_emotion_cards card ON card.id=link.card_id AND card.persona_id=link.persona_id "
            "WHERE link.topic_id=? AND card.status IN ('active','archived')",
            (topic_id,),
        ).fetchone()[0])
        rows = conn.execute(
            "SELECT card.id,card.title,card.card_type,card.status,card.created_at,card.updated_at,"
            "revision.id AS revision_id,revision.revision_no,revision.created_at AS revision_created_at "
            "FROM daily_topic_emotion_cards link "
            "JOIN daily_emotion_cards card ON card.id=link.card_id AND card.persona_id=link.persona_id "
            "JOIN daily_emotion_card_revisions revision ON revision.id=card.current_revision_id "
            "WHERE link.topic_id=? AND card.status IN ('active','archived') "
            "AND revision.state='current' "
            "ORDER BY link.created_at DESC,card.updated_at DESC,card.id DESC LIMIT ? OFFSET ?",
            (topic_id, limit, offset),
        ).fetchall()
        cards = [dict(row) for row in rows]
        return {"topic_id": topic_id, "total_count": total, "offset": offset,
                "limit": limit, "has_more": offset + len(cards) < total, "cards": cards}
    finally:
        conn.close()


def read_topic_emotion_card_revision(
    settings: Settings, topic_id: str, persona_id: str, card_id: str,
    revision_id: str | None = None,
) -> dict[str, Any]:
    """读取挂在主题摘要下的一张心语卡的当前或指定历史版本。"""
    conn = connect(settings.db_path)
    try:
        revision = conn.execute(
            "SELECT revision.id FROM daily_topic_emotion_cards link "
            "JOIN daily_topics topic ON topic.id=link.topic_id AND topic.persona_id=link.persona_id "
            "JOIN daily_emotion_cards card ON card.id=link.card_id AND card.persona_id=link.persona_id "
            "JOIN daily_emotion_card_revisions revision ON revision.card_id=card.id AND revision.persona_id=link.persona_id "
            "WHERE link.topic_id=? AND link.card_id=? AND link.persona_id=? "
            "AND card.status IN ('active','archived') "
            "AND revision.state IN ('current','superseded') "
            "AND (? IS NULL OR revision.id=?) "
            "ORDER BY CASE WHEN revision.state='current' THEN 0 ELSE 1 END,"
            "revision.revision_no DESC LIMIT 1",
            (topic_id, card_id, persona_id, revision_id, revision_id),
        ).fetchone()
        if revision is None:
            raise NotFound("心语卡版本不存在，或不属于当前主题和人格")
        selected_revision_id = str(revision["id"])
    finally:
        conn.close()
    return _get_revision(settings, "card", selected_revision_id)


def list_revisions(settings: Settings, kind: Literal["card"], entity_id: str) -> list[dict[str, Any]]:
    if kind != "card":
        raise InvalidRequest("该服务只处理心语卡")
    spec = _ENTITY[kind]
    conn = connect(settings.db_path)
    try:
        rows = conn.execute(
            f"SELECT id,{spec['parent_column']} AS entity_id,persona_id,revision_no,title,"
            "sha256,body_chars,state,created_at FROM " + spec["revision_table"] +
            f" WHERE {spec['parent_column']}=? ORDER BY revision_no DESC",
            (entity_id,),
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


def read_revision(
    settings: Settings,
    kind: Literal["card"],
    entity_id: str,
    revision_id: str,
) -> dict[str, Any]:
    if kind != "card":
        raise InvalidRequest("该服务只处理心语卡")
    spec = _ENTITY[kind]
    conn = connect(settings.db_path)
    try:
        row = conn.execute(
            f"SELECT 1 FROM {spec['revision_table']} "
            f"WHERE {spec['parent_column']}=? AND id=? AND state!='pending'",
            (entity_id, revision_id),
        ).fetchone()
        if row is None:
            raise NotFound("记忆版本不存在或尚未完成")
    finally:
        conn.close()
    return _get_revision(settings, kind, revision_id)


def read_emotion_card(settings: Settings, card_id: str) -> dict[str, Any]:
    conn = connect(settings.db_path)
    try:
        row = conn.execute(
            "SELECT card.current_revision_id,revision.state AS revision_state "
            "FROM daily_emotion_cards card "
            "LEFT JOIN daily_emotion_card_revisions revision ON revision.id=card.current_revision_id "
            "WHERE card.id=? AND card.status IN ('active','archived')", (card_id,)
        ).fetchone()
        if row is None or row["current_revision_id"] is None:
            raise NotFound("心语卡片不存在")
        if row["revision_state"] != "current":
            raise ServiceUnavailable("心语卡片版本指针不一致；已保留现场")
        revision_id = str(row["current_revision_id"])
    finally:
        conn.close()
    return _get_revision(settings, "card", revision_id)


def recover_pending(settings: Settings) -> list[str]:
    """仅将 SHA-256 完全匹配的 pending 版本提交为当前版本；异常现场原样保留。"""
    conn = connect(settings.db_path)
    try:
        pending = []
        for kind, spec in _ENTITY.items():
            pending.extend(
                (kind, row)
                for row in conn.execute(
                    f"SELECT id,{spec['parent_column']} AS entity_id,relative_path,sha256 "
                    f"FROM {spec['revision_table']} WHERE state='pending' ORDER BY created_at,id"
                ).fetchall()
            )
    finally:
        conn.close()

    recovered: list[str] = []
    root = _memory_root(settings)
    for kind, row in pending:
        try:
            path = _resolve_memory_path(root, row["relative_path"])
            data = path.read_bytes()
        except (OSError, PathSecurityError):
            continue
        if hashlib.sha256(data).hexdigest() != row["sha256"]:
            continue
        spec = _ENTITY[kind]
        conn = connect(settings.db_path)
        try:
            with tx(conn):
                _finalize(conn, kind, row["entity_id"], row["id"])
                entity_field = "card_id"
                revision_field = "card_revision_id"
                entity = conn.execute(f"SELECT persona_id FROM {spec['table']} WHERE id=?", (row["entity_id"],)).fetchone()
                _event(
                    conn,
                    persona_id=entity["persona_id"],
                    event_type=f"{spec['event_prefix']}.recovered",
                    payload={"sha256_verified": True},
                    **{entity_field: row["entity_id"], revision_field: row["id"]},
                )
            recovered.append(str(row["id"]))
        finally:
            conn.close()
    return recovered


def attachment(conn, persona_id, card_id):
    card = conn.execute('SELECT card_type FROM daily_emotion_cards WHERE id=? AND persona_id=?',
                        (card_id, persona_id)).fetchone()
    if card is None:
        raise NotFound('当前人格下没有这张心语卡')
    atoms = conn.execute('SELECT atomic_memory_id FROM daily_atomic_memory_emotion_cards WHERE card_id=? AND persona_id=?',
                         (card_id, persona_id)).fetchall()
    topics = conn.execute('SELECT topic_id FROM daily_topic_emotion_cards WHERE card_id=? AND persona_id=?',
                          (card_id, persona_id)).fetchall()
    if len(atoms) + len(topics) != 1:
        raise Conflict('无法确认心语卡的唯一原子或主题归属；请保留现场')
    return {'atomic_memory_id': atoms[0][0] if atoms else None,
            'topic_id': topics[0][0] if topics else None, 'card_type': card['card_type']}
