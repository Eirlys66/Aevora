"""自主普通念头管理：按 persona_id 隔离，预留衰减锚点与归档状态，复用 daily_events。"""

from __future__ import annotations

import hashlib
import sqlite3
from typing import Any

from ..clock import utcnow_iso
from ..config import Settings
from ..db import connect, tx
from ..errors import InvalidRequest, NotFound
from ..ids import new_id
from . import daily_conversations

MAX_CONTENT_CHARS = 2000
MAX_LIST_LIMIT = 50


def _require_persona(conn: sqlite3.Connection, persona_id: str) -> None:
    row = conn.execute(
        "SELECT 1 FROM daily_personas WHERE id=? AND status='active'",
        (persona_id,),
    ).fetchone()
    if row is None:
        raise NotFound("人格不存在或已不可用")


def _emit(
    conn: sqlite3.Connection,
    conversation_id: str,
    turn_id: str,
    event_type: str,
    payload: dict[str, Any],
) -> None:
    if conversation_id:
        daily_conversations._event(conn, conversation_id, turn_id or None, event_type, payload)


def _view(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "persona_id": row["persona_id"],
        "conversation_id": row["conversation_id"],
        "source_turn_id": row["source_turn_id"],
        "content": row["content"],
        "status": row["status"],
        "decay_anchor_at": row["decay_anchor_at"],
        "archived_at": row["archived_at"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _fetch_visible(conn: sqlite3.Connection, persona_id: str, thought_id: str) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM daily_thoughts WHERE id=? AND persona_id=? AND status!='deleted'",
        (thought_id, persona_id),
    ).fetchone()
    if row is None:
        raise NotFound("念头不存在")
    return row


def create_thought(
    settings: Settings,
    persona_id: str,
    *,
    content: str,
    conversation_id: str = "",
    turn_id: str = "",
    idempotency_key: str = "",
) -> dict[str, Any]:
    text = str(content or "").strip()
    if not text:
        raise InvalidRequest("念头内容不能为空")
    if len(text) > MAX_CONTENT_CHARS:
        raise InvalidRequest(f"念头内容 {len(text)} 字超过 {MAX_CONTENT_CHARS} 字上限")
    key = str(idempotency_key or "").strip()
    if not key:
        if turn_id:
            digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]
            key = f"{turn_id}:{digest}"
        else:
            key = new_id("idem")

    conn = connect(settings.db_path)
    try:
        _require_persona(conn, persona_id)
        existing = conn.execute(
            "SELECT * FROM daily_thoughts WHERE persona_id=? AND idempotency_key=?",
            (persona_id, key),
        ).fetchone()
        if existing is not None:
            if existing["status"] == "deleted":
                raise NotFound("念头已删除")
            return {**_view(existing), "already_saved": True}

        with tx(conn):
            existing = conn.execute(
                "SELECT * FROM daily_thoughts WHERE persona_id=? AND idempotency_key=?",
                (persona_id, key),
            ).fetchone()
            if existing is not None:
                if existing["status"] == "deleted":
                    raise NotFound("念头已删除")
                return {**_view(existing), "already_saved": True}

            thought_id = new_id("thought")
            now = utcnow_iso()
            conn.execute(
                "INSERT INTO daily_thoughts "
                "(id,persona_id,conversation_id,source_turn_id,content,status,"
                "idempotency_key,decay_anchor_at,archived_at,deleted_at,created_at,updated_at) "
                "VALUES (?,?,?,?,?,'active',?,?,NULL,NULL,?,?)",
                (thought_id, persona_id, conversation_id or None, turn_id or None,
                 text, key, now, now, now),
            )
            _emit(conn, conversation_id, turn_id, "daily.autonomy.thought_created", {
                "persona_id": persona_id,
                "thought_id": thought_id,
                "turn_id": turn_id or None,
            })
            row = conn.execute("SELECT * FROM daily_thoughts WHERE id=?", (thought_id,)).fetchone()
            return _view(row)
    finally:
        conn.close()


def list_thoughts(
    settings: Settings,
    persona_id: str,
    *,
    include_archived: bool = False,
    limit: int = 20,
    offset: int = 0,
) -> dict[str, Any]:
    capped_limit = max(1, min(int(limit), MAX_LIST_LIMIT))
    capped_offset = max(0, int(offset))
    statuses = ("active", "archived") if include_archived else ("active",)
    placeholders = ",".join("?" for _ in statuses)
    conn = connect(settings.db_path)
    try:
        _require_persona(conn, persona_id)
        rows = conn.execute(
            f"SELECT * FROM daily_thoughts WHERE persona_id=? AND status IN ({placeholders}) "
            "ORDER BY updated_at DESC, id DESC LIMIT ? OFFSET ?",
            (persona_id, *statuses, capped_limit, capped_offset),
        ).fetchall()
        total = conn.execute(
            f"SELECT COUNT(*) FROM daily_thoughts WHERE persona_id=? AND status IN ({placeholders})",
            (persona_id, *statuses),
        ).fetchone()[0]
        return {
            "items": [_view(r) for r in rows],
            "total": int(total),
            "limit": capped_limit,
            "offset": capped_offset,
        }
    finally:
        conn.close()


def get_thought(settings: Settings, persona_id: str, thought_id: str) -> dict[str, Any]:
    ident = str(thought_id or "").strip()
    if not ident:
        raise InvalidRequest("缺少 thought_id")
    conn = connect(settings.db_path)
    try:
        _require_persona(conn, persona_id)
        return _view(_fetch_visible(conn, persona_id, ident))
    finally:
        conn.close()


def update_thought(
    settings: Settings,
    persona_id: str,
    thought_id: str,
    *,
    content: str | None = None,
    status: str | None = None,
    conversation_id: str = "",
    turn_id: str = "",
) -> dict[str, Any]:
    ident = str(thought_id or "").strip()
    if not ident:
        raise InvalidRequest("缺少 thought_id")
    if content is None and status is None:
        raise InvalidRequest("至少提供 content 或 status 之一")
    new_content: str | None = None
    if content is not None:
        new_content = str(content).strip()
        if not new_content:
            raise InvalidRequest("念头内容不能为空")
        if len(new_content) > MAX_CONTENT_CHARS:
            raise InvalidRequest(f"念头内容 {len(new_content)} 字超过 {MAX_CONTENT_CHARS} 字上限")
    if status is not None and status not in {"active", "archived"}:
        raise InvalidRequest("念头状态只能更新为 active 或 archived")

    conn = connect(settings.db_path)
    try:
        _require_persona(conn, persona_id)
        with tx(conn):
            row = _fetch_visible(conn, persona_id, ident)
            target_content = new_content if new_content is not None else row["content"]
            target_status = status if status is not None else row["status"]
            if target_content == row["content"] and target_status == row["status"]:
                return {**_view(row), "unchanged": True}
            now = utcnow_iso()
            archived_at = now if target_status == "archived" else None
            conn.execute(
                "UPDATE daily_thoughts SET content=?, status=?, decay_anchor_at=?, "
                "archived_at=?, updated_at=? WHERE id=? AND persona_id=?",
                (target_content, target_status, now, archived_at, now, ident, persona_id),
            )
            _emit(conn, conversation_id, turn_id, "daily.autonomy.thought_updated", {
                "persona_id": persona_id,
                "thought_id": ident,
                "status": target_status,
                "turn_id": turn_id or None,
            })
            updated = conn.execute("SELECT * FROM daily_thoughts WHERE id=?", (ident,)).fetchone()
            return _view(updated)
    finally:
        conn.close()


def delete_thought(
    settings: Settings,
    persona_id: str,
    thought_id: str,
    *,
    conversation_id: str = "",
    turn_id: str = "",
) -> dict[str, Any]:
    ident = str(thought_id or "").strip()
    if not ident:
        raise InvalidRequest("缺少 thought_id")
    conn = connect(settings.db_path)
    try:
        _require_persona(conn, persona_id)
        with tx(conn):
            row = conn.execute(
                "SELECT * FROM daily_thoughts WHERE id=? AND persona_id=?",
                (ident, persona_id),
            ).fetchone()
            if row is None:
                raise NotFound("念头不存在")
            if row["status"] == "deleted":
                return {"id": ident, "status": "deleted", "already_deleted": True}
            now = utcnow_iso()
            conn.execute(
                "UPDATE daily_thoughts SET status='deleted', deleted_at=?, updated_at=? "
                "WHERE id=? AND persona_id=?",
                (now, now, ident, persona_id),
            )
            _emit(conn, conversation_id, turn_id, "daily.autonomy.thought_deleted", {
                "persona_id": persona_id,
                "thought_id": ident,
                "turn_id": turn_id or None,
            })
            return {"id": ident, "status": "deleted"}
    finally:
        conn.close()
