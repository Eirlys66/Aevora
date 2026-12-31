"""列车读书室 A4：他的阅读痕迹与私人批注章节存在感聚合统计。

只向用户侧返回聚合整数与章节标题，绝不读取或投影私人批注原文、原句引用或精确位置。
"""

from __future__ import annotations

import sqlite3
from typing import Any

from .reading_highlights import chapter_ranges_conn, is_highlight_visible_to_user


def _chapter_titles_conn(conn: sqlite3.Connection, ver_id: str) -> dict[int, str]:
    if not ver_id:
        return {}
    rows = conn.execute(
        "SELECT chapter_index, title FROM reading_chapters WHERE version_id = ? ORDER BY chapter_index ASC",
        (ver_id,),
    ).fetchall()
    return {int(r["chapter_index"]): str(r["title"] or f"第 {int(r['chapter_index']) + 1} 章") for r in rows}


def _aggregate_space_traces(conn: sqlite3.Connection, sp: dict[str, Any]) -> dict[str, Any] | None:
    if str(sp.get("space_kind") or "") != "coread" or str(sp.get("status") or "") != "active":
        return None
    persona_id = str(sp.get("persona_id") or "").strip()
    ver_id = str(sp.get("current_version_id") or "").strip()
    if not persona_id or not ver_id:
        return None
    space_id = str(sp["id"])
    book_id = str(sp["book_id"])
    round_no = int(sp["current_round"])

    totals = conn.execute(
        """
        SELECT
            SUM(CASE WHEN visibility = 'space' THEN 1 ELSE 0 END) AS highlight_count,
            SUM(CASE WHEN visibility = 'space' AND TRIM(COALESCE(note_text, '')) != '' THEN 1 ELSE 0 END) AS shared_note_count,
            SUM(CASE WHEN visibility = 'private' AND TRIM(COALESCE(note_text, '')) != '' THEN 1 ELSE 0 END) AS private_note_count,
            SUM(CASE WHEN visibility = 'space' AND is_excerpt = 1 THEN 1 ELSE 0 END) AS excerpt_count
        FROM reading_highlights
        WHERE space_id = ? AND book_id = ? AND version_id = ? AND round_number = ?
          AND author_kind = 'persona' AND author_id = ? AND deleted_at IS NULL
        """,
        (space_id, book_id, ver_id, round_no, persona_id),
    ).fetchone()

    priv_rows = conn.execute(
        """
        SELECT chapter_index, COUNT(*) AS cnt
        FROM reading_highlights
        WHERE space_id = ? AND book_id = ? AND version_id = ? AND round_number = ?
          AND author_kind = 'persona' AND author_id = ? AND deleted_at IS NULL
          AND visibility = 'private' AND TRIM(COALESCE(note_text, '')) != ''
        GROUP BY chapter_index
        ORDER BY chapter_index ASC
        """,
        (space_id, book_id, ver_id, round_no, persona_id),
    ).fetchall()

    titles = _chapter_titles_conn(conn, ver_id) if priv_rows else {}
    chapters = [
        {
            "chapter_index": int(r["chapter_index"]),
            "chapter_title": titles.get(int(r["chapter_index"]), f"第 {int(r['chapter_index']) + 1} 章"),
            "count": int(r["cnt"]),
        }
        for r in priv_rows
        if int(r["cnt"]) > 0
    ]
    return {
        "space_id": space_id,
        "book_id": book_id,
        "book_title": str(sp.get("title") or ""),
        "persona_id": persona_id,
        "persona_label": str(sp.get("persona_label") or persona_id),
        "round_number": round_no,
        "highlight_count": int(totals["highlight_count"] or 0) if totals else 0,
        "shared_note_count": int(totals["shared_note_count"] or 0) if totals else 0,
        "private_note_count": int(totals["private_note_count"] or 0) if totals else 0,
        "excerpt_count": int(totals["excerpt_count"] or 0) if totals else 0,
        "private_note_chapters": chapters,
    }


def partner_traces_for_space_conn(conn: sqlite3.Connection, space_id: str) -> dict[str, Any] | None:
    row = conn.execute(
        """
        SELECT s.id, s.book_id, s.persona_id, s.space_kind, s.status, s.current_round,
               b.title, b.current_version_id, b.deleted_at,
               p.label AS persona_label
        FROM reading_spaces s
        JOIN reading_books b ON b.id = s.book_id
        LEFT JOIN daily_personas p ON p.id = s.persona_id
        WHERE s.id = ? AND b.deleted_at IS NULL
        """,
        (space_id,),
    ).fetchone()
    if row is None:
        return None
    return _aggregate_space_traces(conn, dict(row))


def partner_traces_for_persona_conn(conn: sqlite3.Connection, persona_id: str) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT s.id, s.book_id, s.persona_id, s.space_kind, s.status, s.current_round,
               b.title, b.current_version_id,
               p.label AS persona_label
        FROM reading_spaces s
        JOIN reading_books b ON b.id = s.book_id
        LEFT JOIN daily_personas p ON p.id = s.persona_id
        WHERE s.persona_id = ? AND s.space_kind = 'coread' AND s.status = 'active'
          AND b.deleted_at IS NULL
        ORDER BY s.updated_at DESC
        """,
        (persona_id,),
    ).fetchall()
    out: list[dict[str, Any]] = []
    for r in rows:
        item = _aggregate_space_traces(conn, dict(r))
        if item is not None:
            out.append(item)
    return out


def chapter_private_note_count_conn(conn: sqlite3.Connection, space: dict[str, Any], chapter_index: int) -> int:
    persona_id = str(space.get("persona_id") or "").strip()
    ver_id = str(space.get("current_version_id") or "").strip()
    space_id = str(space.get("space_id") or space.get("id") or "")
    if not persona_id or not ver_id or not space_id:
        return 0
    row = conn.execute(
        """
        SELECT COUNT(*) AS cnt
        FROM reading_highlights
        WHERE space_id = ? AND book_id = ? AND version_id = ? AND round_number = ?
          AND author_kind = 'persona' AND author_id = ? AND deleted_at IS NULL
          AND visibility = 'private' AND TRIM(COALESCE(note_text, '')) != ''
          AND chapter_index = ?
        """,
        (space_id, str(space["book_id"]), ver_id, int(space["current_round"]), persona_id, int(chapter_index)),
    ).fetchone()
    return int(row["cnt"] or 0) if row else 0


def toc_chapter_counts_conn(
    conn: sqlite3.Connection,
    space: dict[str, Any],
    opened_chapters: set[int],
) -> dict[int, tuple[int, int]]:
    """返回 {chapter_index: (discussion_count, partner_private_note_count)}。"""
    persona_id = str(space.get("persona_id") or "").strip()
    ver_id = str(space.get("current_version_id") or "").strip()
    space_id = str(space.get("space_id") or space.get("id") or "")
    book_id = str(space.get("book_id") or "")
    round_no = int(space["current_round"])
    if not ver_id or not space_id:
        return {}

    ch_ranges = chapter_ranges_conn(conn, ver_id)
    disc_rows = conn.execute(
        """
        SELECT h.author_kind, h.version_id, h.round_number, h.chapter_index,
               h.start_para_index, h.end_para_index
        FROM reading_highlights h
        WHERE h.space_id = ? AND h.book_id = ? AND h.version_id = ? AND h.round_number = ?
          AND h.deleted_at IS NULL AND h.visibility = 'space'
          AND (
              TRIM(COALESCE(h.note_text, '')) != ''
              OR EXISTS (
                  SELECT 1 FROM reading_annotations a
                  WHERE a.highlight_id = h.id AND a.deleted_at IS NULL AND a.visibility = 'space'
              )
          )
        """,
        (space_id, book_id, ver_id, round_no),
    ).fetchall()
    counts: dict[int, list[int]] = {}
    for r in disc_rows:
        item = dict(r)
        if not is_highlight_visible_to_user(opened_chapters, ver_id, round_no, ch_ranges, item):
            continue
        ch = int(item["chapter_index"])
        counts.setdefault(ch, [0, 0])[0] += 1

    if persona_id:
        priv_rows = conn.execute(
            """
            SELECT chapter_index, COUNT(*) AS cnt
            FROM reading_highlights
            WHERE space_id = ? AND book_id = ? AND version_id = ? AND round_number = ?
              AND author_kind = 'persona' AND author_id = ? AND deleted_at IS NULL
              AND visibility = 'private' AND TRIM(COALESCE(note_text, '')) != ''
            GROUP BY chapter_index
            """,
            (space_id, book_id, ver_id, round_no, persona_id),
        ).fetchall()
        for r in priv_rows:
            ch = int(r["chapter_index"])
            counts.setdefault(ch, [0, 0])[1] = int(r["cnt"] or 0)

    return {ch: (pair[0], pair[1]) for ch, pair in counts.items()}
