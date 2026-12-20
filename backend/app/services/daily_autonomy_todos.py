"""自主待办管理：支持 CRUD、状态流转与「今天想做这个」意愿确认，复用 daily_events。"""

from __future__ import annotations

import hashlib
import sqlite3
from typing import Any

from ..clock import utcnow_iso
from ..config import Settings
from ..db import connect, tx
from ..errors import Conflict, InvalidRequest, NotFound
from ..ids import new_id
from . import daily_conversations

MAX_TITLE_CHARS = 120
MAX_DETAIL_CHARS = 2000
MAX_REASON_CHARS = 500
MAX_LIST_LIMIT = 50
VISIBLE_STATUSES = frozenset({"open", "done", "abandoned"})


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
        "title": row["title"],
        "detail": row["detail"],
        "status": row["status"],
        "decay_anchor_at": row["decay_anchor_at"],
        "today_confirmed_at": row["today_confirmed_at"],
        "today_confirm_count": int(row["today_confirm_count"] or 0),
        "completed_at": row["completed_at"],
        "abandoned_at": row["abandoned_at"],
        "abandon_reason": row["abandon_reason"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _fetch_visible(conn: sqlite3.Connection, persona_id: str, todo_id: str) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM daily_todos WHERE id=? AND persona_id=? AND status!='deleted'",
        (todo_id, persona_id),
    ).fetchone()
    if row is None:
        raise NotFound("待办不存在")
    return row


def create_todo(
    settings: Settings,
    persona_id: str,
    *,
    title: str,
    detail: str = "",
    conversation_id: str = "",
    turn_id: str = "",
    idempotency_key: str = "",
) -> dict[str, Any]:
    title_text = str(title or "").strip()
    if not title_text:
        raise InvalidRequest("待办标题不能为空")
    if len(title_text) > MAX_TITLE_CHARS:
        raise InvalidRequest(f"待办标题 {len(title_text)} 字超过 {MAX_TITLE_CHARS} 字上限")
    detail_text = str(detail or "").strip()
    if len(detail_text) > MAX_DETAIL_CHARS:
        raise InvalidRequest(f"待办详情 {len(detail_text)} 字超过 {MAX_DETAIL_CHARS} 字上限")

    key = str(idempotency_key or "").strip()
    if not key:
        if turn_id:
            digest = hashlib.sha256(f"{title_text}\0{detail_text}".encode("utf-8")).hexdigest()[:16]
            key = f"{turn_id}:{digest}"
        else:
            key = new_id("idem")

    conn = connect(settings.db_path)
    try:
        _require_persona(conn, persona_id)
        existing = conn.execute(
            "SELECT * FROM daily_todos WHERE persona_id=? AND idempotency_key=?",
            (persona_id, key),
        ).fetchone()
        if existing is not None:
            if existing["status"] == "deleted":
                raise NotFound("待办已删除")
            return {**_view(existing), "already_saved": True}

        with tx(conn):
            existing = conn.execute(
                "SELECT * FROM daily_todos WHERE persona_id=? AND idempotency_key=?",
                (persona_id, key),
            ).fetchone()
            if existing is not None:
                if existing["status"] == "deleted":
                    raise NotFound("待办已删除")
                return {**_view(existing), "already_saved": True}

            todo_id = new_id("todo")
            now = utcnow_iso()
            conn.execute(
                "INSERT INTO daily_todos "
                "(id,persona_id,conversation_id,source_turn_id,title,detail,status,"
                "idempotency_key,decay_anchor_at,created_at,updated_at) "
                "VALUES (?,?,?,?,?,?,'open',?,?,?,?)",
                (todo_id, persona_id, conversation_id or None, turn_id or None,
                 title_text, detail_text, key, now, now, now),
            )
            _emit(conn, conversation_id, turn_id, "daily.autonomy.todo_created", {
                "persona_id": persona_id,
                "todo_id": todo_id,
                "turn_id": turn_id or None,
            })
            row = conn.execute("SELECT * FROM daily_todos WHERE id=?", (todo_id,)).fetchone()
            return _view(row)
    finally:
        conn.close()


def list_todos(
    settings: Settings,
    persona_id: str,
    *,
    statuses: list[str] | None = None,
    limit: int = 20,
    offset: int = 0,
) -> dict[str, Any]:
    capped_limit = max(1, min(int(limit), MAX_LIST_LIMIT))
    capped_offset = max(0, int(offset))
    if statuses:
        clean = [str(s).strip() for s in statuses if str(s).strip()]
        invalid = [s for s in clean if s not in VISIBLE_STATUSES]
        if invalid:
            raise InvalidRequest("无效的待办状态筛选")
        target_statuses = tuple(dict.fromkeys(clean)) or ("open",)
    else:
        target_statuses = ("open",)
    placeholders = ",".join("?" for _ in target_statuses)
    conn = connect(settings.db_path)
    try:
        _require_persona(conn, persona_id)
        rows = conn.execute(
            f"SELECT * FROM daily_todos WHERE persona_id=? AND status IN ({placeholders}) "
            "ORDER BY updated_at DESC, id DESC LIMIT ? OFFSET ?",
            (persona_id, *target_statuses, capped_limit, capped_offset),
        ).fetchall()
        total = conn.execute(
            f"SELECT COUNT(*) FROM daily_todos WHERE persona_id=? AND status IN ({placeholders})",
            (persona_id, *target_statuses),
        ).fetchone()[0]
        return {
            "items": [_view(r) for r in rows],
            "total": int(total),
            "limit": capped_limit,
            "offset": capped_offset,
        }
    finally:
        conn.close()


def get_todo(settings: Settings, persona_id: str, todo_id: str) -> dict[str, Any]:
    ident = str(todo_id or "").strip()
    if not ident:
        raise InvalidRequest("缺少 todo_id")
    conn = connect(settings.db_path)
    try:
        _require_persona(conn, persona_id)
        return _view(_fetch_visible(conn, persona_id, ident))
    finally:
        conn.close()


def update_todo(
    settings: Settings,
    persona_id: str,
    todo_id: str,
    *,
    title: str | None = None,
    detail: str | None = None,
    conversation_id: str = "",
    turn_id: str = "",
) -> dict[str, Any]:
    ident = str(todo_id or "").strip()
    if not ident:
        raise InvalidRequest("缺少 todo_id")
    if title is None and detail is None:
        raise InvalidRequest("至少提供 title 或 detail 之一")
    new_title: str | None = None
    if title is not None:
        new_title = str(title).strip()
        if not new_title:
            raise InvalidRequest("待办标题不能为空")
        if len(new_title) > MAX_TITLE_CHARS:
            raise InvalidRequest(f"待办标题 {len(new_title)} 字超过 {MAX_TITLE_CHARS} 字上限")
    new_detail: str | None = None
    if detail is not None:
        new_detail = str(detail).strip()
        if len(new_detail) > MAX_DETAIL_CHARS:
            raise InvalidRequest(f"待办详情 {len(new_detail)} 字超过 {MAX_DETAIL_CHARS} 字上限")

    conn = connect(settings.db_path)
    try:
        _require_persona(conn, persona_id)
        with tx(conn):
            row = _fetch_visible(conn, persona_id, ident)
            if row["status"] != "open":
                raise Conflict("已完成或已放弃的待办不能修改")
            target_title = new_title if new_title is not None else row["title"]
            target_detail = new_detail if new_detail is not None else row["detail"]
            if target_title == row["title"] and target_detail == row["detail"]:
                return {**_view(row), "unchanged": True}
            now = utcnow_iso()
            conn.execute(
                "UPDATE daily_todos SET title=?, detail=?, decay_anchor_at=?, updated_at=? "
                "WHERE id=? AND persona_id=?",
                (target_title, target_detail, now, now, ident, persona_id),
            )
            _emit(conn, conversation_id, turn_id, "daily.autonomy.todo_updated", {
                "persona_id": persona_id,
                "todo_id": ident,
                "turn_id": turn_id or None,
            })
            updated = conn.execute("SELECT * FROM daily_todos WHERE id=?", (ident,)).fetchone()
            return _view(updated)
    finally:
        conn.close()


def confirm_todo_today(
    settings: Settings,
    persona_id: str,
    todo_id: str,
    *,
    conversation_id: str = "",
    turn_id: str = "",
) -> dict[str, Any]:
    """明确表示「今天想做这个」：记录确认时间、刷新活跃度并记事件；不标记为完成。"""
    ident = str(todo_id or "").strip()
    if not ident:
        raise InvalidRequest("缺少 todo_id")
    conn = connect(settings.db_path)
    try:
        _require_persona(conn, persona_id)
        with tx(conn):
            row = _fetch_visible(conn, persona_id, ident)
            if row["status"] != "open":
                raise Conflict("只有进行中的待办才能确认今天想做")
            if turn_id and row["last_confirmed_turn_id"] == turn_id:
                return {**_view(row), "already_confirmed": True}
            now = utcnow_iso()
            conn.execute(
                "UPDATE daily_todos SET today_confirmed_at=?, today_confirm_count=today_confirm_count+1, "
                "last_confirmed_turn_id=?, decay_anchor_at=?, updated_at=? WHERE id=? AND persona_id=?",
                (now, turn_id or None, now, now, ident, persona_id),
            )
            _emit(conn, conversation_id, turn_id, "daily.autonomy.todo_confirmed_today", {
                "persona_id": persona_id,
                "todo_id": ident,
                "confirmed_at": now,
                "turn_id": turn_id or None,
            })
            updated = conn.execute("SELECT * FROM daily_todos WHERE id=?", (ident,)).fetchone()
            return _view(updated)
    finally:
        conn.close()


def complete_todo(
    settings: Settings,
    persona_id: str,
    todo_id: str,
    *,
    conversation_id: str = "",
    turn_id: str = "",
) -> dict[str, Any]:
    ident = str(todo_id or "").strip()
    if not ident:
        raise InvalidRequest("缺少 todo_id")
    conn = connect(settings.db_path)
    try:
        _require_persona(conn, persona_id)
        with tx(conn):
            row = _fetch_visible(conn, persona_id, ident)
            if row["status"] == "done":
                return {**_view(row), "already_in_status": True}
            if row["status"] == "abandoned":
                raise Conflict("已放弃的待办不能直接标记为完成")
            now = utcnow_iso()
            conn.execute(
                "UPDATE daily_todos SET status='done', completed_at=?, updated_at=? "
                "WHERE id=? AND persona_id=?",
                (now, now, ident, persona_id),
            )
            _emit(conn, conversation_id, turn_id, "daily.autonomy.todo_completed", {
                "persona_id": persona_id,
                "todo_id": ident,
                "turn_id": turn_id or None,
            })
            updated = conn.execute("SELECT * FROM daily_todos WHERE id=?", (ident,)).fetchone()
            return _view(updated)
    finally:
        conn.close()


def abandon_todo(
    settings: Settings,
    persona_id: str,
    todo_id: str,
    *,
    reason: str = "",
    conversation_id: str = "",
    turn_id: str = "",
) -> dict[str, Any]:
    ident = str(todo_id or "").strip()
    if not ident:
        raise InvalidRequest("缺少 todo_id")
    reason_text = str(reason or "").strip()
    if len(reason_text) > MAX_REASON_CHARS:
        raise InvalidRequest(f"放弃理由 {len(reason_text)} 字超过 {MAX_REASON_CHARS} 字上限")
    conn = connect(settings.db_path)
    try:
        _require_persona(conn, persona_id)
        with tx(conn):
            row = _fetch_visible(conn, persona_id, ident)
            if row["status"] == "abandoned":
                return {**_view(row), "already_in_status": True}
            if row["status"] == "done":
                raise Conflict("已完成的待办不能改为放弃")
            now = utcnow_iso()
            conn.execute(
                "UPDATE daily_todos SET status='abandoned', abandoned_at=?, abandon_reason=?, updated_at=? "
                "WHERE id=? AND persona_id=?",
                (now, reason_text or None, now, ident, persona_id),
            )
            _emit(conn, conversation_id, turn_id, "daily.autonomy.todo_abandoned", {
                "persona_id": persona_id,
                "todo_id": ident,
                "reason": reason_text or None,
                "turn_id": turn_id or None,
            })
            updated = conn.execute("SELECT * FROM daily_todos WHERE id=?", (ident,)).fetchone()
            return _view(updated)
    finally:
        conn.close()


def delete_todo(
    settings: Settings,
    persona_id: str,
    todo_id: str,
    *,
    conversation_id: str = "",
    turn_id: str = "",
) -> dict[str, Any]:
    ident = str(todo_id or "").strip()
    if not ident:
        raise InvalidRequest("缺少 todo_id")
    conn = connect(settings.db_path)
    try:
        _require_persona(conn, persona_id)
        with tx(conn):
            row = conn.execute(
                "SELECT * FROM daily_todos WHERE id=? AND persona_id=?",
                (ident, persona_id),
            ).fetchone()
            if row is None:
                raise NotFound("待办不存在")
            if row["status"] == "deleted":
                return {"id": ident, "status": "deleted", "already_deleted": True}
            now = utcnow_iso()
            conn.execute(
                "UPDATE daily_todos SET status='deleted', deleted_at=?, updated_at=? "
                "WHERE id=? AND persona_id=?",
                (now, now, ident, persona_id),
            )
            _emit(conn, conversation_id, turn_id, "daily.autonomy.todo_deleted", {
                "persona_id": persona_id,
                "todo_id": ident,
                "turn_id": turn_id or None,
            })
            return {"id": ident, "status": "deleted"}
    finally:
        conn.close()
