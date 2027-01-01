"""列车读书室书架、导入、版本重建、空间邀请、回收站与推荐服务。

所有文件落盘遵循「事务外写入临时文件 → fsync → os.replace」，
提交数据库事务成功后再清理旧文件。
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

from ..clock import utcnow_iso
from ..config import Settings, effective_reading_dir
from ..db import connect, tx
from ..errors import Conflict, Forbidden, InvalidRequest, NotFound
from ..ids import new_id
from ..security import PathSecurityError, resolve_within
from .daily_assets import sniff_image
from .reading_notifications import hide_notifications_for_book

MAX_BOOK_FILE_BYTES = 40 * 1024 * 1024
MAX_COVER_BYTES = 5 * 1024 * 1024



def _parse_tags(raw: Any) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (ValueError, TypeError):
            raw = [s.strip() for s in raw.replace("，", ",").split(",") if s.strip()]
    if not isinstance(raw, list):
        return []
    seen: list[str] = []
    for item in raw:
        val = str(item).strip()[:32]
        if val and val not in seen:
            seen.append(val)
    return seen[:20]


def _book_summary_row(conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
    book = dict(row)
    book_id = book["id"]
    book["tags"] = _parse_tags(book.pop("tags_json", "[]"))
    book["has_cover"] = bool(book.pop("cover_relpath", None))
    book.pop("cover_mime_type", None)
    book.pop("source_file_relpath", None)

    ver = None
    if book.get("current_version_id"):
        vrow = conn.execute(
            "SELECT id, version_number, chapter_count, paragraph_count, total_chars, created_at "
            "FROM reading_book_versions WHERE id = ?",
            (book["current_version_id"],),
        ).fetchone()
        if vrow:
            ver = dict(vrow)
    book["version"] = ver
    arrival = conn.execute(
        """SELECT r.source,r.work_id,r.edition,r.received_at,p.label AS persona_label FROM reading_bookshop r
           JOIN daily_personas p ON p.id=r.persona_id WHERE r.book_id=?
           ORDER BY r.received_at,r.work_id!='' DESC,r.rowid LIMIT 1""", (book_id,),
    ).fetchone()
    if arrival:
        from .reading_bookshop_source import source_display_name
        arr = dict(arrival)
        arr["source_name"] = source_display_name(arr.get("source") or "")
        book["arrival"] = arr

    spaces = [
        dict(s)
        for s in conn.execute(
            """
            SELECT s.id, s.space_kind, s.persona_id, s.status, s.reading_status,
                   s.persona_access_allowed, s.boundary_mode, s.allow_ahead, s.free_reading_enabled, s.allow_auto_note, s.allow_auto_reply, s.persona_reading_state,
                   s.persona_visible_in_shelf, s.current_round, s.perm_version, s.updated_at,
                   p.label AS persona_label
            FROM reading_spaces s
            LEFT JOIN daily_personas p ON p.id = s.persona_id
            WHERE s.book_id = ?
            ORDER BY CASE s.space_kind WHEN 'coread' THEN 0 WHEN 'solo' THEN 1 ELSE 2 END, s.updated_at DESC
            """,
            (book_id,),
        ).fetchall()
    ]
    for sp in spaces:
        sp["persona_access_allowed"] = bool(sp["persona_access_allowed"])
        sp["allow_ahead"] = bool(sp["allow_ahead"])
        sp["free_reading_enabled"] = bool(sp.get("free_reading_enabled"))
        sp["allow_auto_note"] = bool(sp.get("allow_auto_note", 1))
        sp["allow_auto_reply"] = bool(sp.get("allow_auto_reply", 1))
        sp["persona_visible_in_shelf"] = bool(sp["persona_visible_in_shelf"])
        user_prog = conn.execute(
            "SELECT chapter_index, para_index, char_offset, quote_preview, progress_ratio, revision, updated_at "
            "FROM reading_progress WHERE space_id = ? AND reader_kind = 'user' LIMIT 1",
            (sp["id"],),
        ).fetchone()
        partner_prog = conn.execute(
            "SELECT chapter_index, para_index, char_offset, quote_preview, progress_ratio, revision, updated_at "
            "FROM reading_progress WHERE space_id = ? AND reader_kind = 'persona' LIMIT 1",
            (sp["id"],),
        ).fetchone()
        sp["user_progress"] = dict(user_prog) if user_prog else None
        sp["partner_progress"] = dict(partner_prog) if partner_prog else None
    book["spaces"] = spaces
    return book


def get_home_summary(settings: Settings, persona_id: str | None = None) -> dict[str, Any]:
    with closing(connect(settings.db_path)) as conn:
        counts = {
            "coread": conn.execute(
                """
                SELECT COUNT(DISTINCT b.id) FROM reading_books b
                JOIN reading_spaces s ON s.book_id = b.id
                WHERE b.deleted_at IS NULL AND s.space_kind = 'coread' AND s.status = 'active'
                  AND (? IS NULL OR s.persona_id = ?)
                """,
                (persona_id, persona_id),
            ).fetchone()[0],
            "mine": conn.execute(
                "SELECT COUNT(*) FROM reading_books WHERE deleted_at IS NULL"
            ).fetchone()[0],
            "persona": conn.execute(
                """
                SELECT COUNT(DISTINCT b.id) FROM reading_books b
                JOIN reading_spaces s ON s.book_id = b.id
                WHERE b.deleted_at IS NULL AND s.space_kind = 'persona_own' AND s.persona_visible_in_shelf = 1
                  AND (? IS NULL OR s.persona_id = ?)
                """,
                (persona_id, persona_id),
            ).fetchone()[0],
            "trash": conn.execute("SELECT COUNT(*) FROM reading_books WHERE deleted_at IS NOT NULL").fetchone()[0],
            "excerpts": conn.execute(
                """
                SELECT COUNT(*) FROM reading_highlights h
                JOIN reading_books b ON b.id = h.book_id
                WHERE h.is_excerpt = 1 AND h.deleted_at IS NULL AND b.deleted_at IS NULL
                """
            ).fetchone()[0],
        }
        recent_row = conn.execute(
            """
            SELECT b.*, s.id AS active_space_id
            FROM reading_books b
            LEFT JOIN reading_spaces s ON s.book_id = b.id AND s.space_kind = 'coread' AND s.status = 'active'
                AND (? IS NULL OR s.persona_id = ?)
            WHERE b.deleted_at IS NULL AND b.import_status = 'ready'
            ORDER BY CASE WHEN s.id IS NOT NULL THEN 0 ELSE 1 END, b.updated_at DESC
            LIMIT 1
            """,
            (persona_id, persona_id),
        ).fetchone()
        featured = None
        if recent_row:
            raw_dict = _book_summary_row(conn, recent_row)
            featured = {
                **raw_dict,
                "active_space_id": recent_row["active_space_id"] or (raw_dict["spaces"][0]["id"] if raw_dict["spaces"] else None),
                "waiting_bookmarks_count": conn.execute(
                    "SELECT COUNT(*) FROM reading_bookmarks WHERE book_id = ? AND kind = 'wait' AND status IN ('active', 'partner_arrived', 'both_arrived')",
                    (raw_dict["id"],),
                ).fetchone()[0],
                "unread_replies_count": conn.execute(
                    "SELECT COUNT(*) FROM reading_notifications WHERE book_id = ? AND status = 'unread'",
                    (raw_dict["id"],),
                ).fetchone()[0],
            }
        return {"featured": featured, "counts": counts}


def list_books(
    settings: Settings,
    *,
    scope: str = "all",
    persona_id: str | None = None,
    status: str | None = None,
    q: str | None = None,
    category: str | None = None,
    tag: str | None = None,
) -> list[dict[str, Any]]:
    where: list[str] = []
    params: list[Any] = []
    if scope == "trash":
        where.append("b.deleted_at IS NOT NULL")
    else:
        where.append("b.deleted_at IS NULL")
        if scope == "mine":
            where.append("EXISTS (SELECT 1 FROM reading_spaces s WHERE s.book_id=b.id AND s.space_kind='solo')")
        elif scope == "coread":
            where.append(
                "EXISTS (SELECT 1 FROM reading_spaces s WHERE s.book_id = b.id "
                "AND s.space_kind = 'coread' AND s.status = 'active' AND (? IS NULL OR s.persona_id = ?))"
            )
            params.extend([persona_id, persona_id])
        elif scope == "persona":
            where.append(
                "EXISTS (SELECT 1 FROM reading_spaces s WHERE s.book_id = b.id "
                "AND s.space_kind = 'persona_own' AND s.persona_visible_in_shelf = 1 AND (? IS NULL OR s.persona_id = ?))"
            )
            params.extend([persona_id, persona_id])
    if status in {"want_to_read", "reading", "paused", "finished"}:
        where.append("b.owner_status = ?")
        params.append(status)
    if category:
        where.append("b.category = ?")
        params.append(category.strip())
    if q and q.strip():
        escaped = q.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        like = f"%{escaped}%"
        where.append("(b.title LIKE ? ESCAPE '\\' OR b.author LIKE ? ESCAPE '\\' OR b.category LIKE ? ESCAPE '\\')")
        params.extend([like, like, like])

    sql = f"SELECT b.* FROM reading_books b WHERE {' AND '.join(where)} ORDER BY b.updated_at DESC"
    with closing(connect(settings.db_path)) as conn:
        rows = conn.execute(sql, params).fetchall()
        items = [_book_summary_row(conn, r) for r in rows]
    if tag and tag.strip():
        target = tag.strip()
        items = [it for it in items if target in it["tags"]]
    return items


def update_book_meta(settings: Settings, book_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    now = utcnow_iso()
    with closing(connect(settings.db_path)) as conn, tx(conn):
        row = conn.execute("SELECT * FROM reading_books WHERE id = ?", (book_id,)).fetchone()
        if row is None:
            raise NotFound("书籍不存在")
        title = str(payload["title"]).strip()[:200] if "title" in payload and payload["title"] is not None else row["title"]
        if not title:
            raise InvalidRequest("书名不能为空")
        author = str(payload["author"]).strip()[:160] if "author" in payload and payload["author"] is not None else row["author"]
        category = str(payload["category"]).strip()[:64] if "category" in payload and payload["category"] is not None else row["category"]
        desc = str(payload["description"]).strip()[:2000] if "description" in payload and payload["description"] is not None else row["description"]
        tags_json = json.dumps(_parse_tags(payload["tags"]), ensure_ascii=False) if "tags" in payload and payload["tags"] is not None else row["tags_json"]
        status = payload.get("owner_status", row["owner_status"])
        if status not in {"want_to_read", "reading", "paused", "finished"}:
            raise InvalidRequest("阅读状态不合法")
        conn.execute(
            """
            UPDATE reading_books
            SET title = ?, author = ?, category = ?, description = ?, tags_json = ?, owner_status = ?, updated_at = ?
            WHERE id = ?
            """,
            (title, author, category, desc, tags_json, status, now, book_id),
        )
        updated = conn.execute("SELECT * FROM reading_books WHERE id = ?", (book_id,)).fetchone()
        return _book_summary_row(conn, updated)


def upload_cover(settings: Settings, book_id: str, raw: bytes) -> dict[str, Any]:
    if not raw or len(raw) > MAX_COVER_BYTES:
        raise InvalidRequest("封面图片为空或超过 5 MiB 上限")
    sniffed = sniff_image(raw[:16])
    if not sniffed:
        raise InvalidRequest("封面仅支持 PNG/JPEG/GIF/WEBP 图片")
    mime, ext = sniffed
    rel = f"books/{book_id}/cover_{new_id('cv')}{ext}"
    reading_root = effective_reading_dir(settings)
    from .reading_import import _unlink_safe, _write_atomic
    _write_atomic(reading_root, rel, raw)
    now = utcnow_iso()
    old_rel: str | None = None
    with closing(connect(settings.db_path)) as conn, tx(conn):
        row = conn.execute("SELECT * FROM reading_books WHERE id = ?", (book_id,)).fetchone()
        if row is None:
            _unlink_safe(reading_root, rel)
            raise NotFound("书籍不存在")
        old_rel = row["cover_relpath"]
        conn.execute(
            "UPDATE reading_books SET cover_relpath = ?, cover_mime_type = ?, updated_at = ? WHERE id = ?",
            (rel, mime, now, book_id),
        )
        updated = conn.execute("SELECT * FROM reading_books WHERE id = ?", (book_id,)).fetchone()
        result = _book_summary_row(conn, updated)
    if old_rel and old_rel != rel and "/resources/" not in old_rel:
        _unlink_safe(reading_root, old_rel)
    return result


def get_cover_file(settings: Settings, book_id: str) -> tuple[Path, str]:
    reading_root = effective_reading_dir(settings)
    with closing(connect(settings.db_path)) as conn:
        row = conn.execute(
            "SELECT cover_relpath, cover_mime_type FROM reading_books WHERE id = ?",
            (book_id,),
        ).fetchone()
    if not row or not row["cover_relpath"]:
        raise NotFound("未设置封面")
    try:
        path = resolve_within(reading_root, row["cover_relpath"])
    except PathSecurityError as exc:
        raise NotFound("封面路径不可用") from exc
    if not path.is_file():
        raise NotFound("封面文件不存在")
    return path, str(row["cover_mime_type"] or "application/octet-stream")


def trash_book(settings: Settings, book_id: str) -> dict[str, Any]:
    now = utcnow_iso()
    with closing(connect(settings.db_path)) as conn, tx(conn):
        row = conn.execute("SELECT * FROM reading_books WHERE id = ?", (book_id,)).fetchone()
        if row is None:
            raise NotFound("书籍不存在")
        conn.execute("UPDATE reading_books SET deleted_at = ?, updated_at = ? WHERE id = ?", (now, now, book_id))
        hide_notifications_for_book(conn, book_id)
        conn.execute(
            "UPDATE reading_spaces SET perm_version = perm_version + 1, updated_at = ? WHERE book_id = ?",
            (now, book_id),
        )
        updated = conn.execute("SELECT * FROM reading_books WHERE id = ?", (book_id,)).fetchone()
        return _book_summary_row(conn, updated)


def restore_book(settings: Settings, book_id: str) -> dict[str, Any]:
    now = utcnow_iso()
    with closing(connect(settings.db_path)) as conn, tx(conn):
        row = conn.execute("SELECT * FROM reading_books WHERE id = ?", (book_id,)).fetchone()
        if row is None:
            raise NotFound("书籍不存在")
        conn.execute("UPDATE reading_books SET deleted_at = NULL, updated_at = ? WHERE id = ?", (now, book_id))
        updated = conn.execute("SELECT * FROM reading_books WHERE id = ?", (book_id,)).fetchone()
        return _book_summary_row(conn, updated)


def get_deletion_impact(settings: Settings, book_id: str) -> dict[str, Any]:
    with closing(connect(settings.db_path)) as conn:
        row = conn.execute("SELECT id, title, deleted_at FROM reading_books WHERE id = ?", (book_id,)).fetchone()
        if row is None:
            raise NotFound("书籍不存在")
        return {
            "book_id": row["id"],
            "title": row["title"],
            "in_trash": row["deleted_at"] is not None,
            "versions": conn.execute("SELECT COUNT(*) FROM reading_book_versions WHERE book_id = ?", (book_id,)).fetchone()[0],
            "spaces": conn.execute("SELECT COUNT(*) FROM reading_spaces WHERE book_id = ?", (book_id,)).fetchone()[0],
            "highlights": conn.execute("SELECT COUNT(*) FROM reading_highlights WHERE book_id = ? AND deleted_at IS NULL", (book_id,)).fetchone()[0],
            "resources": conn.execute("SELECT COUNT(*) FROM reading_resources WHERE book_id = ?", (book_id,)).fetchone()[0],
            "invitations": conn.execute("SELECT COUNT(*) FROM reading_invitations WHERE book_id = ?", (book_id,)).fetchone()[0],
            "memorial_items": conn.execute("SELECT COUNT(*) FROM reading_memorial_items WHERE book_id = ?", (book_id,)).fetchone()[0],
        }


def permanently_delete_book(settings: Settings, book_id: str, *, confirm: bool = False, delete_invitations: bool = False) -> dict[str, Any]:
    if not confirm:
        raise InvalidRequest("永久删除前必须显式确认（confirm=true）")
    reading_root = effective_reading_dir(settings)
    rels: list[str] = []
    with closing(connect(settings.db_path)) as conn, tx(conn):
        row = conn.execute("SELECT * FROM reading_books WHERE id = ?", (book_id,)).fetchone()
        if row is None:
            raise NotFound("书籍不存在")
        if row["source_file_relpath"]:
            rels.append(str(row["source_file_relpath"]))
        if row["cover_relpath"]:
            rels.append(str(row["cover_relpath"]))
        for r in conn.execute("SELECT rel_path FROM reading_resources WHERE book_id = ?", (book_id,)).fetchall():
            rels.append(str(r["rel_path"]))
        if delete_invitations:
            conn.execute("DELETE FROM reading_invitations WHERE book_id = ?", (book_id,))
        else:
            # 不借快照恢复已删除封面或私密资料
            conn.execute(
                "UPDATE reading_invitations SET book_snapshot_json = json_set(book_snapshot_json, '$.has_cover', json('false')) "
                "WHERE book_id = ?",
                (book_id,),
            )
        conn.execute(
            "DELETE FROM meta WHERE key IN (SELECT 'reading_event:' || id FROM reading_notifications WHERE book_id=?)",
            (book_id,),
        )
        conn.execute(
            "DELETE FROM meta WHERE key IN (SELECT 'reading_incremental:' || id FROM reading_spaces WHERE book_id=?)",
            (book_id,),
        )
        conn.execute("DELETE FROM reading_books WHERE id = ?", (book_id,))
        conn.execute("DELETE FROM reading_preferences WHERE book_id = ?", (book_id,))
    for rel in rels:
        from .reading_import import _unlink_safe
        _unlink_safe(reading_root, rel)
    return {"deleted": True, "book_id": book_id}


