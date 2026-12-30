"""列车读书室关门锁、定时暂停与在途写回守卫。

规则：
- 全局关门优先于局部许可；用户仍可正常阅读，所有人格读取/写入/搜索/新聊天取书暂停；
- 「今晚先不读了」到期只解除该次定时暂停，绝不覆盖后来开启的手动长期关门；
- 每次门锁变更递增 lock_version；
- 模型无权调用开门工具。
"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from .reading_filter import ReadableMaterialFilter

from ..clock import iso_utc, utcnow, utcnow_iso
from ..config import Settings
from ..db import connect, tx
from ..errors import Conflict, Forbidden, InvalidRequest

GLOBAL_SCOPE = "global"


@dataclass(frozen=True)
class ReadingWriteGuard:
    space_id: str
    persona_id: str | None
    lock_version: int
    perm_version: int
    boundary: ReadableMaterialFilter | None
    highlight_span: tuple[int, int, int, int] | None = None


def _parse_iso(raw: str | None) -> datetime | None:
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _read_row_and_maybe_expire(conn: sqlite3.Connection, *, persist: bool = False) -> dict[str, Any]:
    row = conn.execute(
        "SELECT * FROM reading_door_locks WHERE scope_key = ?",
        (GLOBAL_SCOPE,),
    ).fetchone()
    if row is None:
        return {
            "scope_key": GLOBAL_SCOPE,
            "is_locked": False,
            "lock_kind": "open",
            "reason": "",
            "resume_at": None,
            "resume_timezone": "Asia/Shanghai",
            "lock_version": 1,
            "updated_by": "system",
            "updated_at": utcnow_iso(),
        }
    d = dict(row)
    d["is_locked"] = bool(d["is_locked"])
    # 仅在 scheduled_pause 到期时自动解除；绝不动 manual 长期关门
    if d["is_locked"] and d["lock_kind"] == "scheduled_pause" and d.get("resume_at"):
        resume_dt = _parse_iso(d["resume_at"])
        if resume_dt is not None and utcnow() >= resume_dt:
            now = utcnow_iso()
            next_ver = int(d["lock_version"]) + 1
            if persist:
                conn.execute(
                    """
                    UPDATE reading_door_locks
                    SET is_locked = 0, lock_kind = 'open', reason = '', resume_at = NULL,
                        lock_version = ?, updated_by = 'schedule_auto', updated_at = ?
                    WHERE scope_key = ? AND lock_kind = 'scheduled_pause'
                    """,
                    (next_ver, now, GLOBAL_SCOPE),
                )
            d.update({
                "is_locked": False,
                "lock_kind": "open",
                "reason": "",
                "resume_at": None,
                "lock_version": next_ver,
                "updated_by": "schedule_auto",
                "updated_at": now,
            })
    return d


def get_door_state_conn(conn: sqlite3.Connection, *, persist_expiry: bool = False) -> dict[str, Any]:
    return _read_row_and_maybe_expire(conn, persist=persist_expiry)


def get_door_state(settings: Settings) -> dict[str, Any]:
    with closing(connect(settings.db_path)) as conn:
        row = conn.execute("SELECT * FROM reading_door_locks WHERE scope_key = ?", (GLOBAL_SCOPE,)).fetchone()
        if row and row["is_locked"] and row["lock_kind"] == "scheduled_pause" and row["resume_at"]:
            resume_dt = _parse_iso(row["resume_at"])
            if resume_dt is not None and utcnow() >= resume_dt:
                with tx(conn):
                    return _read_row_and_maybe_expire(conn, persist=True)
        return _read_row_and_maybe_expire(conn, persist=False)


def assert_door_open_for_persona(conn: sqlite3.Connection) -> dict[str, Any]:
    state = _read_row_and_maybe_expire(conn, persist=False)
    if state["is_locked"]:
        msg = "读书室今晚暂停中，待恢复后再继续共读" if state["lock_kind"] == "scheduled_pause" else "读书室已暂时关门，所有人格读取与写入暂停"
        raise Forbidden(msg, detail={"lock_kind": state["lock_kind"], "resume_at": state["resume_at"]})
    return state


def _upsert_door(
    settings: Settings,
    *,
    is_locked: bool,
    lock_kind: str,
    reason: str,
    resume_at: str | None,
    resume_timezone: str,
    updated_by: str,
) -> dict[str, Any]:
    now = utcnow_iso()
    with closing(connect(settings.db_path)) as conn, tx(conn):
        cur = conn.execute("SELECT lock_version FROM reading_door_locks WHERE scope_key = ?", (GLOBAL_SCOPE,)).fetchone()
        next_ver = (int(cur["lock_version"]) + 1) if cur else 2
        conn.execute(
            """
            INSERT INTO reading_door_locks
                (scope_key, is_locked, lock_kind, reason, resume_at, resume_timezone, lock_version, updated_by, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(scope_key) DO UPDATE SET
                is_locked=excluded.is_locked,
                lock_kind=excluded.lock_kind,
                reason=excluded.reason,
                resume_at=excluded.resume_at,
                resume_timezone=excluded.resume_timezone,
                lock_version=excluded.lock_version,
                updated_by=excluded.updated_by,
                updated_at=excluded.updated_at
            """,
            (GLOBAL_SCOPE, int(is_locked), lock_kind, reason[:300], resume_at, resume_timezone[:64], next_ver, updated_by, now),
        )
        return _read_row_and_maybe_expire(conn, persist=False)


def set_manual_lock(settings: Settings, *, reason: str = "", updated_by: str = "owner") -> dict[str, Any]:
    return _upsert_door(
        settings,
        is_locked=True,
        lock_kind="manual",
        reason=reason.strip(),
        resume_at=None,
        resume_timezone="Asia/Shanghai",
        updated_by=updated_by,
    )


def set_scheduled_pause(
    settings: Settings,
    *,
    resume_at: str,
    resume_timezone: str = "Asia/Shanghai",
    reason: str = "今晚先不读了",
    updated_by: str = "owner",
) -> dict[str, Any]:
    dt = _parse_iso(resume_at)
    if dt is None:
        raise InvalidRequest("请提供合法的恢复时间（ISO-8601）")
    if dt <= utcnow():
        raise InvalidRequest("恢复时间必须晚于当前时间")
    return _upsert_door(
        settings,
        is_locked=True,
        lock_kind="scheduled_pause",
        reason=(reason or "今晚先不读了").strip(),
        resume_at=iso_utc(dt),
        resume_timezone=(resume_timezone or "Asia/Shanghai").strip(),
        updated_by=updated_by,
    )


def open_door(settings: Settings, *, updated_by: str = "owner") -> dict[str, Any]:
    return _upsert_door(
        settings,
        is_locked=False,
        lock_kind="open",
        reason="",
        resume_at=None,
        resume_timezone="Asia/Shanghai",
        updated_by=updated_by,
    )


def capture_write_guard(
    conn: sqlite3.Connection,
    space_id: str,
    persona_id: str | None,
    *,
    boundary: ReadableMaterialFilter | None,
    highlight_span: tuple[int, int, int, int] | None = None,
) -> ReadingWriteGuard:
    door = _read_row_and_maybe_expire(conn, persist=False)
    sp = conn.execute(
        "SELECT s.perm_version, b.deleted_at FROM reading_spaces s JOIN reading_books b ON b.id = s.book_id WHERE s.id = ?",
        (space_id,),
    ).fetchone()
    if sp is None:
        raise Conflict("阅读空间已不存在")
    if sp["deleted_at"] is not None:
        raise Forbidden("该书已移入回收站")
    if persona_id and boundary is None:
        raise Conflict("缺少共读权限快照")
    return ReadingWriteGuard(
        space_id=space_id,
        persona_id=persona_id,
        lock_version=int(door["lock_version"]),
        perm_version=int(sp["perm_version"]),
        boundary=boundary,
        highlight_span=highlight_span,
    )


def verify_write_guard(
    conn: sqlite3.Connection,
    guard: ReadingWriteGuard,
    *,
    require_persona_access: bool = True,
) -> None:
    """在模型返回准备落库前核验门锁、空间授权、回收站与原阅读范围仍然有效。"""
    if require_persona_access:
        door = assert_door_open_for_persona(conn)
        if int(door["lock_version"]) != guard.lock_version:
            raise Conflict("请求期间门锁状态已变化，本次回复未写入")
    sp = conn.execute(
        """
        SELECT s.perm_version, s.status, s.persona_access_allowed, b.deleted_at
        FROM reading_spaces s
        JOIN reading_books b ON b.id = s.book_id
        WHERE s.id = ?
        """,
        (guard.space_id,),
    ).fetchone()
    if sp is None or sp["deleted_at"] is not None:
        raise Conflict("请求期间书籍已删除或移入回收站，本次回复未写入")
    if sp["status"] != "active":
        raise Conflict("请求期间阅读空间状态已变更，本次回复未写入")
    if require_persona_access and int(sp["persona_access_allowed"]) != 1:
        raise Conflict("请求期间共读授权已撤销，本次回复未写入")
    if int(sp["perm_version"]) != guard.perm_version:
        raise Conflict("请求期间权限或边界已变化，本次回复未写入")
    if guard.persona_id:
        from .reading_filter import ReadableMaterialFilter
        flt = ReadableMaterialFilter.for_persona(conn, guard.space_id, guard.persona_id, for_user_sharing=bool(guard.boundary.for_user_sharing) if guard.boundary else False)
        if guard.boundary is None or not flt.still_covers(guard.boundary):
            raise Conflict("请求期间阅读边界已变更或收紧，本次回复未写入")
        if guard.highlight_span is not None and not flt.is_span_fully_readable(*guard.highlight_span):
            raise Conflict("请求期间划线所在区间已不可读，本次回复未写入")
