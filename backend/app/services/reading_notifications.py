"""列车读书室星核通知合并与权限核验回跳服务。

默认仅向星核展示书名和动态数量（私密正文不进锁屏/通知摘要）；
点击实际打开时才标记为 seen，若删书或撤权则隐藏预览并说明失效原因。
"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from typing import Any

from ..clock import utcnow_iso
from ..config import Settings
from ..db import connect, tx
from ..errors import NotFound
from ..ids import new_id


def attention_key(conn, notice_id: str) -> str:
    # 书中定位沿用稳定 ID。星核只保留最新一版的回执键，旧数据沿用原键。
    row = conn.execute("SELECT value FROM meta WHERE key=?", ("reading_event:" + notice_id,)).fetchone()
    return f"attention:reading:{notice_id}" + (":" + row[0] if row else "")


def upsert_reading_notification(
    conn: sqlite3.Connection,
    *,
    space_id: str,
    book_id: str,
    persona_id: str | None,
    thread_key: str,
    kind: str,
    highlight_id: str | None = None,
    bookmark_id: str | None = None,
    actor_label: str = "",
    snippet: str = "",
) -> str:
    now = utcnow_iso()
    existing = conn.execute(
        "SELECT id, event_count, status FROM reading_notifications WHERE space_id = ? AND thread_key = ?",
        (space_id, thread_key),
    ).fetchone()
    clean_snip = (snippet or "").strip()[:120]
    if existing:
        nid = str(existing["id"])
        conn.execute("DELETE FROM starcore_activity_reads WHERE activity_key=?", (attention_key(conn, nid),))
        conn.execute(
            "INSERT INTO meta(key,value,updated_at) VALUES (?,?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
            ("reading_event:" + nid, new_id("evt"), now),
        )
        next_count = int(existing["event_count"]) + 1 if existing["status"] == "unread" else 1
        conn.execute(
            """
            UPDATE reading_notifications
            SET event_count = ?, status = 'unread', preview_hidden = 0,
                highlight_id = COALESCE(?, highlight_id),
                latest_actor_label = ?, latest_snippet = ?, updated_at = ?
            WHERE id = ?
            """,
            (next_count, highlight_id, actor_label[:64], clean_snip, now, existing["id"]),
        )
        return str(existing["id"])

    nid = new_id("rntf")
    conn.execute(
        """
        INSERT INTO reading_notifications
            (id, space_id, book_id, persona_id, thread_key, kind,
             highlight_id, bookmark_id, event_count, status, preview_hidden,
             latest_actor_label, latest_snippet, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1, 'unread', 0, ?, ?, ?, ?)
        """,
        (nid, space_id, book_id, persona_id, thread_key, kind, highlight_id, bookmark_id, actor_label[:64], clean_snip, now, now),
    )
    return nid


def hide_notifications_for_book(conn: sqlite3.Connection, book_id: str) -> None:
    conn.execute(
        "UPDATE reading_notifications SET preview_hidden = 1, latest_snippet = '' WHERE book_id = ?",
        (book_id,),
    )


def hide_notifications_for_space(conn: sqlite3.Connection, space_id: str) -> None:
    conn.execute(
        "UPDATE reading_notifications SET preview_hidden = 1, latest_snippet = '' WHERE space_id = ?",
        (space_id,),
    )


def list_reading_notifications(settings: Settings, *, only_unread: bool = False) -> list[dict[str, Any]]:
    where = "WHERE n.status = 'unread'" if only_unread else ""
    with closing(connect(settings.db_path)) as conn:
        rows = conn.execute(
            f"""
            SELECT n.*, b.title AS book_title, b.deleted_at AS book_deleted_at,
                   s.status AS space_status, s.persona_access_allowed
            FROM reading_notifications n
            LEFT JOIN reading_books b ON b.id = n.book_id
            LEFT JOIN reading_spaces s ON s.id = n.space_id
            {where}
            ORDER BY n.updated_at DESC
            LIMIT 100
            """
        ).fetchall()
    out: list[dict[str, Any]] = []
    for r in rows:
        d = dict(r)
        invalid_reason = None
        if d.get("book_deleted_at") is not None:
            invalid_reason = "book_trashed"
        elif d.get("space_status") != "active" or not d.get("persona_access_allowed"):
            invalid_reason = "space_revoked"
        d["invalid_reason"] = invalid_reason
        if invalid_reason or d.get("preview_hidden"):
            d["latest_snippet"] = ""
        d["preview_hidden"] = bool(d.get("preview_hidden") or invalid_reason)
        d.pop("book_deleted_at", None)
        d.pop("persona_access_allowed", None)
        out.append(d)
    return out


def open_reading_notification(settings: Settings, notice_id: str) -> dict[str, Any]:
    """实际打开通知时核验权限并标记 seen；失效链接返回明确原因并隐藏预览。"""
    now = utcnow_iso()
    with closing(connect(settings.db_path)) as conn, tx(conn):
        row = conn.execute(
            """
            SELECT n.*, b.title AS book_title, b.deleted_at AS book_deleted_at,
                   s.status AS space_status, s.persona_access_allowed
            FROM reading_notifications n
            LEFT JOIN reading_books b ON b.id = n.book_id
            LEFT JOIN reading_spaces s ON s.id = n.space_id
            WHERE n.id = ?
            """,
            (notice_id,),
        ).fetchone()
        if row is None:
            raise NotFound("未找到对应的阅读通知")

        d = dict(row)
        invalid_reason = None
        invalid_message = ""
        if d.get("book_deleted_at") is not None:
            invalid_reason = "book_trashed"
            invalid_message = "该书已被移入回收站，恢复后可继续查看。"
        elif d.get("space_status") != "active" or not d.get("persona_access_allowed"):
            invalid_reason = "space_revoked"
            invalid_message = "该共读空间的授权已撤销，无法定位原文。"

        para_index = None
        if not invalid_reason and d.get("highlight_id"):
            hrow = conn.execute(
                "SELECT start_para_index, deleted_at FROM reading_highlights WHERE id = ?",
                (d["highlight_id"],),
            ).fetchone()
            if hrow is None or hrow["deleted_at"] is not None:
                invalid_reason = "highlight_deleted"
                invalid_message = "原划线或讨论已被删除。"
            else:
                para_index = int(hrow["start_para_index"])
        elif not invalid_reason and d.get("bookmark_id"):
            brow = conn.execute(
                "SELECT para_index FROM reading_bookmarks WHERE id = ?",
                (d["bookmark_id"],),
            ).fetchone()
            if brow is None:
                invalid_reason = "bookmark_deleted"
                invalid_message = "该书签已被移除。"
            else:
                para_index = int(brow["para_index"])

        if invalid_reason:
            conn.execute(
                "UPDATE reading_notifications SET status = 'dismissed', preview_hidden = 1, latest_snippet = '', opened_at = ?, updated_at = ? WHERE id = ?",
                (now, now, notice_id),
            )
            return {
                "valid": False,
                "reason": invalid_reason,
                "message": invalid_message,
                "notice_id": notice_id,
                "book_title": d.get("book_title") or "",
            }

        conn.execute(
            "UPDATE reading_notifications SET status = CASE WHEN status = 'unread' THEN 'seen' ELSE status END, opened_at = ?, updated_at = ? WHERE id = ?",
            (now, now, notice_id),
        )
        return {
            "valid": True,
            "notice_id": notice_id,
            "space_id": d["space_id"],
            "book_id": d["book_id"],
            "book_title": d.get("book_title") or "",
            "highlight_id": d.get("highlight_id"),
            "bookmark_id": d.get("bookmark_id"),
            "para_index": para_index,
            "kind": d["kind"],
            "status": "seen",
        }
