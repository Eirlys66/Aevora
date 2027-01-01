"""列车读书室共读空间邀请、状态管理与推荐书单（推荐不授予读书权限）。"""

from __future__ import annotations

from contextlib import closing
from typing import Any

from ..clock import utcnow_iso
from ..config import Settings
from ..db import connect, tx
from ..errors import InvalidRequest, NotFound
from ..ids import new_id
from .reading_derived_guard import invalidate_derived_for_space_tx
from .reading_notifications import hide_notifications_for_space


def invite_persona_space(
    settings: Settings,
    book_id: str,
    persona_id: str,
    *,
    boundary_mode: str = "accompany",
    allow_ahead: bool = False,
    free_reading_enabled: bool = False,
) -> dict[str, Any]:
    if boundary_mode not in {"accompany", "independent"}:
        raise InvalidRequest("边界模式不合法")
    eff_ahead = int(bool(allow_ahead)) if boundary_mode == "independent" else 0
    eff_free = int(bool(free_reading_enabled))
    now = utcnow_iso()
    with closing(connect(settings.db_path)) as conn, tx(conn):
        book = conn.execute("SELECT * FROM reading_books WHERE id = ? AND deleted_at IS NULL", (book_id,)).fetchone()
        if book is None:
            raise NotFound("书籍不存在或已在回收站")
        persona = conn.execute("SELECT id, label FROM daily_personas WHERE id = ?", (persona_id,)).fetchone()
        if persona is None:
            raise NotFound("未找到对应人格")
        existing = conn.execute(
            "SELECT * FROM reading_spaces WHERE book_id = ? AND persona_id = ?",
            (book_id, persona_id),
        ).fetchone()
        if existing:
            conn.execute(
                """
                UPDATE reading_spaces
                SET space_kind = 'coread', status = 'active', persona_access_allowed = 1,
                    boundary_mode = ?, allow_ahead = ?, free_reading_enabled = ?, perm_version = perm_version + 1, updated_at = ?
                WHERE id = ?
                """,
                (boundary_mode, eff_ahead, eff_free, now, existing["id"]),
            )
            space_id = str(existing["id"])
        else:
            space_id = new_id("rsp")
            conn.execute(
                """
                INSERT INTO reading_spaces
                    (id, book_id, space_kind, persona_id, status, reading_status,
                     persona_access_allowed, boundary_mode, allow_ahead, free_reading_enabled, created_at, updated_at)
                VALUES (?, ?, 'coread', ?, 'active', 'want_to_read', 1, ?, ?, ?, ?, ?)
                """,
                (space_id, book_id, persona_id, boundary_mode, eff_ahead, eff_free, now, now),
            )
        conn.execute("UPDATE reading_books SET visibility = 'shared', updated_at = ? WHERE id = ?", (now, book_id))
        updated = conn.execute("SELECT * FROM reading_spaces WHERE id = ?", (space_id,)).fetchone()
        d = dict(updated)
        d["persona_label"] = persona["label"]
        d["persona_access_allowed"] = bool(d["persona_access_allowed"])
        d["allow_ahead"] = bool(d["allow_ahead"])
        d["free_reading_enabled"] = bool(d.get("free_reading_enabled"))
        d["allow_auto_note"] = bool(d.get("allow_auto_note", 1))
        d["allow_auto_reply"] = bool(d.get("allow_auto_reply", 1))
        return d


def update_space(settings: Settings, space_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    now = utcnow_iso()
    with closing(connect(settings.db_path)) as conn, tx(conn):
        row = conn.execute("SELECT * FROM reading_spaces WHERE id = ?", (space_id,)).fetchone()
        if row is None:
            raise NotFound("阅读空间不存在")
        status = payload.get("status", row["status"])
        if status not in {"active", "revoked", "archived"}:
            raise InvalidRequest("空间状态不合法")
        access = int(bool(payload["persona_access_allowed"])) if "persona_access_allowed" in payload and payload["persona_access_allowed"] is not None else int(row["persona_access_allowed"])
        if status != "active":
            access = 0
        bmode = payload.get("boundary_mode", row["boundary_mode"])
        if bmode not in {"accompany", "independent"}:
            raise InvalidRequest("边界模式不合法")
        allow_ahead = int(bool(payload["allow_ahead"])) if "allow_ahead" in payload and payload["allow_ahead"] is not None else int(row["allow_ahead"])
        if bmode == "accompany":
            allow_ahead = 0
        free_reading = int(bool(payload["free_reading_enabled"])) if "free_reading_enabled" in payload and payload["free_reading_enabled"] is not None else int(row["free_reading_enabled"] or 0)
        allow_auto_note = int(bool(payload["allow_auto_note"])) if "allow_auto_note" in payload and payload["allow_auto_note"] is not None else int(row["allow_auto_note"] if row["allow_auto_note"] is not None else 1)
        allow_auto_reply = int(bool(payload["allow_auto_reply"])) if "allow_auto_reply" in payload and payload["allow_auto_reply"] is not None else int(row["allow_auto_reply"] if row["allow_auto_reply"] is not None else 1)
        rstatus = payload.get("reading_status", row["reading_status"])
        if rstatus not in {"want_to_read", "reading", "paused", "finished"}:
            raise InvalidRequest("阅读状态不合法")
        conn.execute(
            """
            UPDATE reading_spaces
            SET status = ?, persona_access_allowed = ?, boundary_mode = ?, allow_ahead = ?, free_reading_enabled = ?,
                allow_auto_note = ?, allow_auto_reply = ?, reading_status = ?, perm_version = perm_version + 1, updated_at = ?
            WHERE id = ?
            """,
            (status, access, bmode, allow_ahead, free_reading, allow_auto_note, allow_auto_reply, rstatus, now, space_id),
        )
        if status != 'active' or not access:
            hide_notifications_for_space(conn, space_id)
            invalidate_derived_for_space_tx(conn, space_id, invalidate_digests=True, invalidate_stages=True)
        elif bmode != row["boundary_mode"] or allow_ahead != int(row["allow_ahead"]):
            invalidate_derived_for_space_tx(conn, space_id, invalidate_digests=True, invalidate_stages=True)
        updated = conn.execute("SELECT * FROM reading_spaces WHERE id = ?", (space_id,)).fetchone()
        d = dict(updated)
        d["persona_access_allowed"] = bool(d["persona_access_allowed"])
        d["allow_ahead"] = bool(d["allow_ahead"])
        d["free_reading_enabled"] = bool(d.get("free_reading_enabled"))
        d["allow_auto_note"] = bool(d.get("allow_auto_note", 1))
        d["allow_auto_reply"] = bool(d.get("allow_auto_reply", 1))
        return d


def list_recommendations(settings: Settings) -> list[dict[str, Any]]:
    with closing(connect(settings.db_path)) as conn:
        rows = conn.execute(
            "SELECT * FROM reading_recommendations ORDER BY created_at DESC LIMIT 100"
        ).fetchall()
        return [dict(r) for r in rows]


def create_recommendation(
    settings: Settings,
    *,
    title: str,
    author: str = "",
    reason: str = "",
    book_id: str | None = None,
    from_kind: str = "user",
    from_id: str = "owner",
    to_kind: str = "persona",
    to_id: str = "",
) -> dict[str, Any]:
    with closing(connect(settings.db_path)) as conn, tx(conn):
        return insert_recommendation_tx(
            conn, title=title, author=author, reason=reason, book_id=book_id,
            from_kind=from_kind, from_id=from_id, to_kind=to_kind, to_id=to_id,
        )


def insert_recommendation_tx(
    conn, *, title: str, author: str, reason: str, book_id: str | None,
    from_kind: str, from_id: str, to_kind: str, to_id: str,
) -> dict[str, Any]:
    clean_title = (title or "").strip()[:200]
    if not clean_title:
        raise InvalidRequest("推荐书名不能为空")
    if from_kind not in {"user", "persona"} or to_kind not in {"user", "persona"}:
        raise InvalidRequest("推荐对象类型不合法")
    if not to_id:
        raise InvalidRequest("请选择推荐对象")
    now = utcnow_iso()
    rec_id = new_id("rrec")
    if book_id:
        if not conn.execute("SELECT 1 FROM reading_books WHERE id = ? AND deleted_at IS NULL", (book_id,)).fetchone():
            raise NotFound("关联书籍不存在")
    conn.execute(
        """
        INSERT INTO reading_recommendations
            (id, book_id, title, author, reason, from_kind, from_id, to_kind, to_id, status, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)
        """,
        (rec_id, book_id, clean_title, (author or "")[:160], (reason or "")[:600], from_kind, from_id, to_kind, to_id, now, now),
    )
    row = conn.execute("SELECT * FROM reading_recommendations WHERE id = ?", (rec_id,)).fetchone()
    return dict(row)


def update_recommendation(settings: Settings, rec_id: str, status: str) -> dict[str, Any]:
    if status not in {"pending", "accepted", "dismissed"}:
        raise InvalidRequest("推荐状态不合法")
    now = utcnow_iso()
    with closing(connect(settings.db_path)) as conn, tx(conn):
        if not conn.execute("SELECT 1 FROM reading_recommendations WHERE id = ?", (rec_id,)).fetchone():
            raise NotFound("推荐记录不存在")
        conn.execute("UPDATE reading_recommendations SET status = ?, updated_at = ? WHERE id = ?", (status, now, rec_id))
        row = conn.execute("SELECT * FROM reading_recommendations WHERE id = ?", (rec_id,)).fetchone()
        return dict(row)
