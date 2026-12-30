"""日常消息的稳定游标窗口；只读，不改变整理／回合状态。"""
from __future__ import annotations

import json
from typing import Any

from ..config import Settings
from ..db import connect
from ..errors import InvalidRequest, NotFound


_HISTORY = """
WITH history AS (
 SELECT s.id,s.conversation_id,s.turn_id,
 CASE WHEN t.turn_kind IN ('autonomous_wake','cognition_introspect') THEN 'system' ELSE 'user' END AS role,
 s.content,s.attachments,
 CASE WHEN t.turn_kind IN ('autonomous_wake','cognition_introspect') THEN t.turn_kind ELSE 'user_input' END AS source_kind,
 NULL AS model_role,NULL AS model_name,s.created_at,t.rowid AS turn_order,0 AS message_order
 FROM daily_visible_inputs s JOIN daily_turns t ON t.id=s.turn_id WHERE s.conversation_id=?
 UNION ALL
 SELECT m.id,m.conversation_id,m.turn_id,m.role,m.content,'[]' AS attachments,m.source_kind,
 m.model_role,m.model_name,m.created_at,t.rowid AS turn_order,1 AS message_order
 FROM daily_visible_replies m JOIN daily_turns t ON t.id=m.turn_id WHERE m.conversation_id=?
)
"""
_ORDER = "(turn_order,message_order,id)"


def with_assets(conn, messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """把每条消息的附件（daily_message_assets 权威来源）并入返回。

    attachments JSON 是旧投影，保持不动；新字段 assets 按关联序返回。
    """
    turn_ids = {row.get("turn_id") for row in messages if row.get("turn_id")}
    if not turn_ids:
        return messages
    marks = ",".join("?" * len(turn_ids))
    rows = conn.execute(
        "SELECT m.turn_id, m.source_message_id, m.assistant_message_id, m.asset_id, "
        "m.ordinal, m.purpose, a.kind, a.mime_type, a.sha256, a.original_filename, "
        "a.size_bytes, a.extraction_status "
        "FROM daily_message_assets m JOIN daily_assets a ON a.id=m.asset_id "
        f"WHERE m.turn_id IN ({marks}) ORDER BY m.turn_id, m.ordinal",
        list(turn_ids),
    ).fetchall()
    grouped: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        item = dict(row)
        item.pop("turn_id")
        grouped.setdefault(row["turn_id"], []).append(item)
    for message in messages:
        turn_assets = grouped.get(message.get("turn_id"), [])
        if not turn_assets:
            continue
        key = "source_message_id"
        message["assets"] = [
            item for item in turn_assets
            if (message["role"] == "user" and item.get(key) and item[key] == message["id"])
            or (message["role"] == "assistant" and item.get("assistant_message_id") == message["id"])
        ]
    return messages



def _decorate(conn, conversation_id: str, rows) -> list[dict[str, Any]]:
    from . import daily_chat_display

    messages = [dict(row) | {"attachments": json.loads(row["attachments"])} for row in rows]
    turn_ids = list({m['turn_id'] for m in messages if m['role'] == 'assistant'})
    counts = {}
    if turn_ids:
        marks = ','.join('?' for _ in turn_ids)
        counts = {row['turn_id']: row['n'] for row in conn.execute(
            "SELECT turn_id,SUM(CASE WHEN json_valid(payload_json) THEN "
            "COALESCE(json_array_length(payload_json,'$.tool_calls'),0) ELSE 1 END) AS n "
            f"FROM daily_turn_context_items WHERE kind='tool_call_batch' AND turn_id IN ({marks}) AND turn_id NOT IN (SELECT turn_id FROM daily_hidden_messages) GROUP BY turn_id",
            turn_ids,
        )}
    for message in messages:
        if message['role'] == 'assistant':
            message['tool_call_count'] = counts.get(message['turn_id'], 0)
    daily_chat_display.attach_messages(conn, conversation_id, messages)
    from . import daily_message_actions, daily_usage
    with_assets(conn, messages)
    daily_message_actions.decorate(conn, conversation_id, messages)
    daily_usage.attach_messages(conn, conversation_id, messages)
    from . import reading_invitations
    reading_invitations.attach_messages(conn, conversation_id, messages)
    return messages


def list_page(settings: Settings, conversation_id: str, limit: int = 60, *,
              before: str | None = None, after: str | None = None,
              around: str | None = None) -> dict[str, Any]:
    if sum(value is not None for value in (before, after, around)) > 1:
        raise InvalidRequest("只能指定一个消息游标")
    limit = max(1, min(limit, 1000))
    conn = connect(settings.db_path)
    try:
        # 固定同一个读取快照，避免分页标记与列表之间插入新回合。
        conn.execute("BEGIN")
        if conn.execute("SELECT 1 FROM daily_conversations WHERE id=?", (conversation_id,)).fetchone() is None:
            raise NotFound("会话不存在")
        scope = (conversation_id, conversation_id)

        def read(where="", params=(), *, ascending=False, count=limit):
            direction = "ASC" if ascending else "DESC"
            return conn.execute(_HISTORY + f"SELECT * FROM history {where} "
                                f"ORDER BY turn_order {direction},message_order {direction},id {direction} LIMIT ?",
                                (*scope, *params, count)).fetchall()

        cursor = before if before is not None else after if after is not None else around
        anchor = None
        if cursor is not None:
            anchor = conn.execute(_HISTORY + "SELECT * FROM history WHERE id=?", (*scope, cursor)).fetchone()
            if anchor is None:
                raise NotFound("消息游标不属于当前会话")
        key = tuple(anchor[field] for field in ("turn_order", "message_order", "id")) if anchor else ()
        if around is not None:
            older = read(f"WHERE {_ORDER} < (?,?,?)", key, count=limit // 2)
            newer = read(f"WHERE {_ORDER} > (?,?,?)", key, ascending=True, count=limit - len(older) - 1)
            rows = [*reversed(older), anchor, *newer]
        elif after is not None:
            rows = read(f"WHERE {_ORDER} > (?,?,?)", key, ascending=True)
        else:
            rows = list(reversed(read(f"WHERE {_ORDER} < (?,?,?)" if before is not None else "", key)))

        def exists_beyond(row, operator):
            if row is None:
                return False
            edge = tuple(row[field] for field in ("turn_order", "message_order", "id"))
            return bool(read(f"WHERE {_ORDER} {operator} (?,?,?)", edge, count=1))

        return {
            "messages": _decorate(conn, conversation_id, rows),
            "has_older": exists_beyond(rows[0] if rows else anchor, "<"),
            "has_newer": exists_beyond(rows[-1] if rows else anchor, ">"),
        }
    finally:
        conn.close()
