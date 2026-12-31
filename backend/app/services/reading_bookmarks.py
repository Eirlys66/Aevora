"""列车读书室共同书签（「等我一起读」等待点与普通留言）。

- 最早未解除的 wait 书签硬截断人格继续阅读，即使在 independent + allow_ahead=1 模式下亦然；
- 人格到达只通知一次（arrived_notified_at 去重）；
- 只有用户可确认继续或提前解除，人格无权解除用户书签；
- 用户自行翻页绝不自动清除等待书签。
"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from typing import Any

from ..clock import utcnow_iso
from ..config import Settings
from ..db import connect, tx
from ..errors import Forbidden, InvalidRequest, NotFound
from ..ids import new_id
from .reading_notifications import upsert_reading_notification
from .reading_auto_organize import invalidate_partner_backfill_tx
from .reading_filter import ReadableMaterialFilter
from .reading_permissions import ReaderIdentity, assert_space_access, list_opened_chapters_conn


def get_earliest_active_wait(conn: sqlite3.Connection, space_id: str) -> dict[str, Any] | None:
    row = conn.execute(
        """
        SELECT * FROM reading_bookmarks
        WHERE space_id = ? AND kind = 'wait' AND status IN ('active', 'partner_arrived', 'both_arrived')
        ORDER BY para_index ASC, char_offset ASC, created_at ASC
        LIMIT 1
        """,
        (space_id,),
    ).fetchone()
    return dict(row) if row else None


def check_and_mark_arrival(
    conn: sqlite3.Connection,
    space_id: str,
    reader: ReaderIdentity,
    para_index: int,
    char_offset: int,
) -> dict[str, Any] | None:
    """人格或用户到达最早等待书签时更新到达状态，并确保只通知一次。"""
    bm = get_earliest_active_wait(conn, space_id)
    if bm is None:
        return None
    if (para_index, char_offset) < (int(bm["para_index"]), int(bm["char_offset"])):
        return None
    now = utcnow_iso()
    cur_status = str(bm["status"])
    if reader.kind == "persona":
        next_status = "both_arrived" if cur_status == "both_arrived" else "partner_arrived"
        should_notify = bm.get("arrived_notified_at") is None
        conn.execute(
            """
            UPDATE reading_bookmarks
            SET status = ?, arrived_notified_at = COALESCE(arrived_notified_at, ?), updated_at = ?
            WHERE id = ?
            """,
            (next_status, now, now, bm["id"]),
        )
        if should_notify:
            sp = conn.execute("SELECT book_id, persona_id FROM reading_spaces WHERE id = ?", (space_id,)).fetchone()
            if sp:
                upsert_reading_notification(
                    conn,
                    space_id=space_id,
                    book_id=sp["book_id"],
                    persona_id=sp["persona_id"],
                    thread_key=f"bm:{bm['id']}",
                    kind="bookmark_arrived",
                    bookmark_id=bm["id"],
                    actor_label="共读伙伴",
                    snippet="已到达约定的等待书签",
                )
        updated = conn.execute("SELECT * FROM reading_bookmarks WHERE id = ?", (bm["id"],)).fetchone()
        return dict(updated) if updated else None
    return bm


def list_bookmarks(settings: Settings, space_id: str, reader: ReaderIdentity, *, include_all_rounds: bool = False) -> list[dict[str, Any]]:
    with closing(connect(settings.db_path)) as conn:
        space = assert_space_access(conn, space_id, reader)
        sql = "SELECT * FROM reading_bookmarks WHERE space_id = ?"
        params: list[Any] = [space_id]
        if reader.kind == "persona" or not include_all_rounds:
            sql += " AND round_number = ? AND version_id = ?"
            params.extend([int(space["current_round"]), str(space.get("current_version_id") or "")])
        sql += " ORDER BY CASE WHEN status IN ('active', 'partner_arrived', 'both_arrived') THEN 0 ELSE 1 END, para_index ASC, char_offset ASC, created_at DESC"
        rows = conn.execute(sql, params).fetchall()
        items = [dict(r) for r in rows]
        if reader.kind == "persona":
            flt = ReadableMaterialFilter.for_persona(conn, space_id, reader.reader_id)
            return [flt.sanitize_bookmark(item) for item in items]
        # 纵深防御：用户侧列表隐藏人格留在当前版本/轮次未开放章节上的共享书签（保留用户自己的书签）
        if space.get("space_kind") == "coread":
            cur_ver = str(space.get("current_version_id") or "")
            cur_round = int(space["current_round"])
            opened = set(list_opened_chapters_conn(conn, space_id, cur_ver, cur_round))
            items = [
                it for it in items
                if str(it.get("proposer_kind")) != "persona"
                or str(it.get("version_id") or "") != cur_ver
                or int(it.get("round_number") or 0) != cur_round
                or int(it.get("chapter_index", -1)) in opened
            ]
        return items


def create_bookmark(
    settings: Settings,
    space_id: str,
    reader: ReaderIdentity,
    *,
    para_index: int,
    char_offset: int = 0,
    kind: str = "wait",
    message: str = "",
    waiting_for_kind: str = "persona",
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    if kind not in {"wait", "note"}:
        raise InvalidRequest("书签类型仅支持 wait 或 note")
    if waiting_for_kind not in {"user", "persona", "both"}:
        raise InvalidRequest("等待对象不合法")
    now = utcnow_iso()
    clean_msg = (message or "").strip()[:500]
    with closing(connect(settings.db_path)) as conn, tx(conn):
        space = assert_space_access(conn, space_id, reader)
        ver_id = space.get("current_version_id")
        if not ver_id:
            raise InvalidRequest("书籍尚未解析就绪")
        if idempotency_key:
            dup = conn.execute(
                "SELECT * FROM reading_bookmarks WHERE space_id = ? AND idempotency_key = ?",
                (space_id, idempotency_key),
            ).fetchone()
            if dup:
                dup_dict = dict(dup)
                if reader.kind == "persona":
                    dup_flt = ReadableMaterialFilter.for_persona(conn, space_id, reader.reader_id, for_user_sharing=True)
                    return dup_flt.sanitize_bookmark(dup_dict)
                return dup_dict
        prow = conn.execute(
            "SELECT chapter_index, text FROM reading_paragraphs WHERE version_id = ? AND para_index = ?",
            (ver_id, para_index),
        ).fetchone()
        if prow is None:
            raise NotFound("目标段落不存在")
        txt = str(prow["text"] or "")
        safe_off = max(0, min(int(char_offset), len(txt)))
        flt = None
        if reader.kind == "persona":
            # 共享书签统一遵循用户已开放章节与等待书签上限，防止超前内容经书签泄露给用户
            flt = ReadableMaterialFilter.for_persona(conn, space_id, reader.reader_id, for_user_sharing=True)
            if not flt.is_pos_readable(para_index, safe_off, inclusive_end=True):
                raise Forbidden("共享书签不能放在对方尚未打开的章节或等待书签之后")
            preview = ""
        else:
            preview = txt[safe_off:safe_off + 48] or txt[:48]
        bm_id = new_id("rbm")
        conn.execute(
            """
            INSERT INTO reading_bookmarks
                (id, space_id, book_id, version_id, round_number, kind, proposer_kind, proposer_id,
                 waiting_for_kind, chapter_index, para_index, char_offset, quote_preview,
                 message, status, idempotency_key, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?, ?)
            """,
            (
                bm_id, space_id, space["book_id"], ver_id, int(space["current_round"]), kind, reader.kind, reader.reader_id,
                waiting_for_kind, int(prow["chapter_index"]), int(para_index), safe_off, preview,
                clean_msg, idempotency_key, now, now,
            ),
        )
        # 放置/收紧等待书签时递增 perm_version 使在途任务失效
        if kind == "wait":
            conn.execute("UPDATE reading_spaces SET perm_version = perm_version + 1, updated_at = ? WHERE id = ?", (now, space_id))
        row = conn.execute("SELECT * FROM reading_bookmarks WHERE id = ?", (bm_id,)).fetchone()
        out = dict(row)
        return flt.sanitize_bookmark(out) if flt is not None else out


def release_bookmark(settings: Settings, bookmark_id: str, reader: ReaderIdentity) -> dict[str, Any]:
    if reader.kind != "user":
        raise Forbidden("只有用户可以确认继续并解除共同书签")
    now = utcnow_iso()
    with closing(connect(settings.db_path)) as conn, tx(conn):
        row = conn.execute("SELECT * FROM reading_bookmarks WHERE id = ?", (bookmark_id,)).fetchone()
        if row is None:
            raise NotFound("书签不存在")
        assert_space_access(conn, str(row["space_id"]), reader)
        conn.execute(
            "UPDATE reading_bookmarks SET status = 'released', released_by_kind = ?, released_at = ?, updated_at = ? WHERE id = ?",
            (reader.kind, now, now, bookmark_id),
        )
        if row["kind"] == "wait" and row["status"] != "released":
            invalidate_partner_backfill_tx(conn, str(row["space_id"]))
        conn.execute("UPDATE reading_spaces SET perm_version = perm_version + 1, updated_at = ? WHERE id = ?", (now, row["space_id"]))
        updated = conn.execute("SELECT * FROM reading_bookmarks WHERE id = ?", (bookmark_id,)).fetchone()
        return dict(updated)


def delete_bookmark(settings: Settings, bookmark_id: str, reader: ReaderIdentity) -> dict[str, Any]:
    now = utcnow_iso()
    with closing(connect(settings.db_path)) as conn, tx(conn):
        row = conn.execute("SELECT * FROM reading_bookmarks WHERE id = ?", (bookmark_id,)).fetchone()
        if row is None:
            raise NotFound("书签不存在")
        assert_space_access(conn, str(row["space_id"]), reader)
        if reader.kind != "user" and row["proposer_id"] != reader.reader_id:
            raise Forbidden("无权删除他人的书签")
        conn.execute("DELETE FROM reading_bookmarks WHERE id = ?", (bookmark_id,))
        if row["kind"] == "wait" and row["status"] != "released":
            invalidate_partner_backfill_tx(conn, str(row["space_id"]))
        conn.execute("UPDATE reading_spaces SET perm_version = perm_version + 1, updated_at = ? WHERE id = ?", (now, row["space_id"]))
        return {"deleted": True, "id": bookmark_id}
