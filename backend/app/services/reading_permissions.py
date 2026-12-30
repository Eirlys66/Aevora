"""列车读书室统一权限与阅读边界真源（第四期开篇：按章开放 + 句级等待书签例外）。

规则：
- 私书（solo）只对所有者可见；
- 共读空间（coread）仅对指定且仍获授权的人格可见，撤权与回收站立即拒绝；
- 默认「陪我读」与未开启超前的「各自读」统一按用户实际打开过的章节整章开放（reading_opened_chapters）；
- 旧记录仅从同空间、同版本、当前轮次的可信实际已读片段（read_spans_json / read_ranges_json）恢复对应章节，
  绝不按 furthest_* 扩大权限；
- 「各自读 + allow_ahead=1」区分个人读取（for_user_sharing=False）与面向用户分享（for_user_sharing=True）；
- 「自由阅读」（free_reading_enabled）是独立的自主阅读许可，绝不扩大书籍或章节访问范围；
- 「等我一起读」保留为精确句/字符级硬上限，优先于普通章节开放规则。
"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from dataclasses import dataclass
from typing import Any, Sequence

from ..clock import utcnow_iso
from ..config import Settings
from ..db import connect, tx
from ..errors import Conflict, Forbidden, NotFound
from .reading_door import assert_door_open_for_persona
from .reading_spans import parse_read_ranges


@dataclass(frozen=True)
class ReaderIdentity:
    kind: str  # 'user' | 'persona'
    reader_id: str

    def __post_init__(self) -> None:
        if self.kind not in ("user", "persona"):
            raise ValueError(f"Unknown reader kind: {self.kind}")
        if not self.reader_id:
            raise ValueError("reader_id must not be empty")


def owner_reader(owner_id: str = "owner") -> ReaderIdentity:
    return ReaderIdentity(kind="user", reader_id=owner_id)


def persona_reader(persona_id: str) -> ReaderIdentity:
    return ReaderIdentity(kind="persona", reader_id=persona_id)


def _load_space_and_book(conn: sqlite3.Connection, space_id: str) -> dict[str, Any]:
    row = conn.execute(
        """
        SELECT
            s.id AS space_id,
            s.book_id,
            s.space_kind,
            s.persona_id,
            s.status AS space_status,
            s.reading_status,
            s.persona_access_allowed,
            s.boundary_mode,
            s.allow_ahead,
            s.persona_visible_in_shelf,
            s.current_round,
            s.perm_version,
            s.auto_organize_enabled,
            s.free_reading_enabled, s.allow_auto_note, s.allow_auto_reply, s.persona_reading_state,
            b.title,
            b.author,
            b.format,
            b.current_version_id,
            b.visibility,
            b.deleted_at,
            b.import_status,
            b.cover_relpath,
            b.cover_mime_type
        FROM reading_spaces s
        JOIN reading_books b ON b.id = s.book_id
        WHERE s.id = ?
        """,
        (space_id,),
    ).fetchone()
    if row is None:
        raise NotFound("阅读空间不存在")
    return dict(row)


def assert_space_access(
    conn: sqlite3.Connection,
    space_id: str,
    reader: ReaderIdentity,
    *,
    allow_trashed_owner: bool = False,
) -> dict[str, Any]:
    info = _load_space_and_book(conn, space_id)
    is_trashed = info.get("deleted_at") is not None

    if reader.kind == "user":
        if is_trashed and not allow_trashed_owner:
            raise Forbidden("该书已在回收站，请先恢复后再阅读")
        return info

    assert_door_open_for_persona(conn)
    if is_trashed:
        raise Forbidden("该书已被移入回收站，禁止访问")
    if info["space_kind"] == "solo":
        raise Forbidden("这是私密独读书籍，人格无权访问")
    if info["persona_id"] != reader.reader_id:
        raise Forbidden("无权访问其他人的共读空间")
    if info["space_status"] != "active" or int(info["persona_access_allowed"]) != 1:
        raise Forbidden("该书的共读授权已停用或撤销")
    if info["import_status"] != "ready" or not info.get("current_version_id"):
        raise Forbidden("该书尚未解析就绪")
    return info


def assert_book_access_for_persona(
    conn: sqlite3.Connection,
    book_id: str,
    persona_id: str,
) -> dict[str, Any]:
    book = conn.execute(
        "SELECT id, visibility, deleted_at, import_status, current_version_id FROM reading_books WHERE id = ?",
        (book_id,),
    ).fetchone()
    if book is None:
        raise NotFound("书籍不存在")
    if book["deleted_at"] is not None:
        raise Forbidden("该书已在回收站，禁止访问")
    space = conn.execute(
        """
        SELECT id FROM reading_spaces
        WHERE book_id = ? AND persona_id = ? AND space_kind IN ('coread', 'persona_own')
        """,
        (book_id, persona_id),
    ).fetchone()
    if space is None:
        raise Forbidden("未被邀请阅读此书")
    return assert_space_access(conn, str(space["id"]), persona_reader(persona_id))


def visible_highlight_clause(reader: ReaderIdentity, alias: str = "h") -> tuple[str, list[Any]]:
    prefix = f"{alias}." if alias else ""
    clause = (
        f"({prefix}deleted_at IS NULL AND "
        f"({prefix}visibility = 'space' OR ({prefix}author_kind = ? AND {prefix}author_id = ?)))"
    )
    return clause, [reader.kind, reader.reader_id]


def can_view_highlight(row: dict[str, Any], reader: ReaderIdentity) -> bool:
    if row.get("deleted_at") is not None:
        return False
    if row.get("visibility") == "space":
        return True
    return row.get("author_kind") == reader.kind and row.get("author_id") == reader.reader_id


def can_edit_highlight(row: dict[str, Any], reader: ReaderIdentity) -> bool:
    if row.get("deleted_at") is not None:
        return False
    return row.get("author_kind") == reader.kind and row.get("author_id") == reader.reader_id


def persona_authorized_space_clause(
    reader: ReaderIdentity,
    space_alias: str = "s",
    book_alias: str = "b",
) -> tuple[str, list[Any]]:
    """SQL WHERE 片段：确保人格在聚合查询中也只能触达其本人有效共读空间。"""
    b_pref = f"{book_alias}." if book_alias else ""
    s_pref = f"{space_alias}." if space_alias else ""
    if reader.kind == "user":
        return f"({b_pref}deleted_at IS NULL)", []
    clause = (
        f"({b_pref}deleted_at IS NULL AND "
        f"{s_pref}space_kind IN ('coread', 'persona_own') AND "
        f"{s_pref}persona_id = ? AND "
        f"{s_pref}status = 'active' AND "
        f"{s_pref}persona_access_allowed = 1)"
    )
    return clause, [reader.reader_id]


def list_opened_chapters_conn(
    conn: sqlite3.Connection,
    space_id: str,
    version_id: str,
    round_number: int,
) -> list[int]:
    """返回当前共读空间/版本/轮次在 reading_opened_chapters 中的显式开放章节（不扫描历史进度）。"""
    if not version_id:
        return []
    rows = conn.execute(
        "SELECT chapter_index FROM reading_opened_chapters "
        "WHERE space_id = ? AND version_id = ? AND round_number = ? "
        "ORDER BY chapter_index ASC",
        (space_id, version_id, int(round_number)),
    ).fetchall()
    return [int(r["chapter_index"]) for r in rows]


def owner_opened(conn, space, round_number):
    """独读空间无需开放记录。共读按指定轮次逐章核对，跳章不解锁中间章节。"""
    if space["space_kind"] != "coread":
        return None
    return set(list_opened_chapters_conn(conn, space["space_id"], space["current_version_id"], round_number))


def require_opened_jobs(conn, space, start, end):
    """手动生成不得绕过自动队列的超前隔离，包含重生成和阶段汇总。"""
    if space["space_kind"] != "coread":
        return
    if conn.execute(
        """SELECT 1 FROM reading_organize_jobs j WHERE j.space_id=? AND j.version_id=?
           AND j.round_number=? AND j.chapter_index BETWEEN ? AND ?
           AND NOT EXISTS (SELECT 1 FROM reading_opened_chapters o WHERE o.space_id=j.space_id
           AND o.version_id=j.version_id AND o.round_number=j.round_number AND o.chapter_index=j.chapter_index)
           LIMIT 1""",
        (space["space_id"], space["current_version_id"], space["current_round"], start, end),
    ).fetchone():
        raise Forbidden("请先打开涉及伙伴整理的章节")


def _chapters_to_whole_spans_conn(
    conn: sqlite3.Connection,
    version_id: str,
    chapter_indices: Sequence[int],
) -> list[list[int]]:
    if not version_id or not chapter_indices:
        return []
    idxs = sorted({int(i) for i in chapter_indices})
    ph = ",".join("?" for _ in idxs)
    rows = conn.execute(
        f"SELECT chapter_index, MIN(para_index) AS p_start, MAX(para_index) AS p_end "
        f"FROM reading_paragraphs WHERE version_id = ? AND chapter_index IN ({ph}) "
        f"GROUP BY chapter_index ORDER BY chapter_index ASC",
        [version_id, *idxs],
    ).fetchall()
    spans: list[list[int]] = []
    for r in rows:
        p_start, p_end = int(r["p_start"]), int(r["p_end"])
        last_row = conn.execute(
            "SELECT text FROM reading_paragraphs WHERE version_id = ? AND para_index = ?",
            (version_id, p_end),
        ).fetchone()
        last_len = len(str(last_row["text"] or "")) if last_row else 0
        spans.append([p_start, 0, p_end, last_len])
    return spans


def record_chapter_opened(
    settings: Settings,
    space_id: str,
    chapter_index: int,
    reader: ReaderIdentity,
    *,
    version_id: str | None = None,
    round_number: int | None = None,
) -> dict[str, Any]:
    """记录用户阅读器成功显示某章正文；不改变 reading_progress / 完读率 / 自动整理队列。"""
    if reader.kind != "user":
        raise Forbidden("只有用户打开章节才会开放共读范围")
    now = utcnow_iso()
    with closing(connect(settings.db_path)) as conn, tx(conn):
        space = assert_space_access(conn, space_id, reader)
        ver_id = str(space.get("current_version_id") or "")
        if not ver_id:
            raise NotFound("该书尚未解析出正文版本")
        round_no = int(space["current_round"])
        if (version_id is not None and str(version_id) != ver_id) or (round_number is not None and int(round_number) != round_no):
            raise Conflict(
                "章节版本或阅读轮次已变化，忽略过期打开记录",
                detail={"code": "stale_chapter_open", "current_version_id": ver_id, "current_round": round_no},
            )
        ch = conn.execute(
            "SELECT chapter_index FROM reading_chapters WHERE book_id = ? AND version_id = ? AND chapter_index = ?",
            (str(space["book_id"]), ver_id, int(chapter_index)),
        ).fetchone()
        if ch is None:
            raise NotFound("章节不存在")
        conn.execute(
            """
            INSERT INTO reading_opened_chapters
                (space_id, book_id, version_id, round_number, chapter_index,
                 opened_by_kind, opened_by_id, first_opened_at, last_opened_at)
            VALUES (?, ?, ?, ?, ?, 'user', ?, ?, ?)
            ON CONFLICT(space_id, version_id, round_number, chapter_index)
            DO UPDATE SET last_opened_at = excluded.last_opened_at
            """,
            (space_id, str(space["book_id"]), ver_id, round_no, int(chapter_index), reader.reader_id, now, now),
        )
        opened = list_opened_chapters_conn(conn, space_id, ver_id, round_no)
        return {
            "space_id": space_id,
            "book_id": str(space["book_id"]),
            "version_id": ver_id,
            "round_number": round_no,
            "chapter_index": int(chapter_index),
            "opened_chapters": opened,
        }


def compute_persona_readable_boundary(
    conn: sqlite3.Connection,
    space_id: str,
    persona_id: str,
    *,
    for_user_sharing: bool = False,
) -> dict[str, Any]:
    """统一计算人格可读范围（章节级开放 + 句级等待书签硬上限 + 各自读超前分享隔离）。"""
    info = assert_space_access(conn, space_id, persona_reader(persona_id))
    book_id = str(info["book_id"])
    version_id = str(info.get("current_version_id") or "")
    round_number = int(info.get("current_round") or 1)
    user_prog = conn.execute(
        "SELECT version_id, read_ranges_json, read_spans_json, anchor_status, chapter_index, para_index, char_offset "
        "FROM reading_progress WHERE space_id = ? AND reader_kind = 'user' "
        "ORDER BY updated_at DESC LIMIT 1",
        (space_id,),
    ).fetchone()
    user_status = str(user_prog["anchor_status"]) if user_prog else "none"
    opened_chapters = list_opened_chapters_conn(conn, space_id, version_id, round_number)
    whole_spans = _chapters_to_whole_spans_conn(conn, version_id, opened_chapters)

    wait_row = conn.execute(
        """
        SELECT id, chapter_index, para_index, char_offset, message, status
        FROM reading_bookmarks
        WHERE space_id = ? AND round_number = ? AND version_id = ?
          AND kind = 'wait' AND status IN ('active', 'partner_arrived', 'both_arrived')
        ORDER BY para_index ASC, char_offset ASC, created_at ASC
        LIMIT 1
        """,
        (space_id, round_number, version_id),
    ).fetchone()
    cap_pos: tuple[int, int] | None = (int(wait_row["para_index"]), int(wait_row["char_offset"])) if wait_row else None
    wait_bm = dict(wait_row) if wait_row else None

    is_ahead_personal = (
        info["boundary_mode"] == "independent"
        and int(info["allow_ahead"]) == 1
        and not for_user_sharing
    )
    if is_ahead_personal:
        mode = "independent_ahead"
        unrestricted = True
    else:
        mode = "user_shared_chapters" if for_user_sharing else str(info["boundary_mode"])
        unrestricted = False

    return {
        "space_id": space_id,
        "book_id": book_id,
        "version_id": version_id,
        "round_number": round_number,
        "boundary_mode": str(info["boundary_mode"]),
        "allow_ahead": bool(info.get("allow_ahead")),
        "free_reading_enabled": bool(info.get("free_reading_enabled")),
        "for_user_sharing": bool(for_user_sharing),
        "mode": mode,
        "unrestricted": unrestricted,
        "opened_chapters": opened_chapters,
        "allowed_ranges": parse_read_ranges(user_prog["read_ranges_json"]) if user_prog else [],
        "allowed_spans": whole_spans,
        "cap_pos": cap_pos,
        "wait_bookmark": wait_bm,
        "user_anchor_status": user_status,
    }
