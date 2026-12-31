"""列车读书室划线、批注摘抄与跨空间可见性过滤服务。

一期严格边界：
- 划线、波浪线、收藏摘抄不触发任何模型调用，也不创建待回复义务；
- 人格读取/创建/编辑/重定位/摘抄列表全部经 ReadableMaterialFilter 强制防剧透与作用域校验。
"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from typing import Any

from ..clock import utcnow_iso
from ..config import Settings
from ..db import connect, tx
from ..errors import Conflict, Forbidden, InvalidRequest, NotFound
from ..ids import new_id
from .reading_anchors import extract_quote
from .reading_filter import ReadableMaterialFilter
from .reading_notifications import upsert_reading_notification
from .reading_organizer import mark_annotation_digest_stale
from .reading_permissions import (
    ReaderIdentity,
    assert_book_access_for_persona,
    assert_space_access,
    can_edit_highlight,
    list_opened_chapters_conn,
    persona_authorized_space_clause,
    visible_highlight_clause,
)

ALLOWED_COLORS = frozenset({"brass", "sage", "clay", "ink", "slate", "rose"})
ALLOWED_STYLES = frozenset({"highlight", "underline", "wavy"})


def _highlight_row_to_dict(row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
    d = dict(row)
    d["is_excerpt"] = bool(d.get("is_excerpt"))
    return d


def chapter_ranges_conn(conn: sqlite3.Connection, ver_id: str) -> list[tuple[int, int, int]]:
    if not ver_id:
        return []
    rows = conn.execute(
        "SELECT chapter_index, paragraph_start, paragraph_count FROM reading_chapters "
        "WHERE version_id = ? ORDER BY chapter_index ASC",
        (ver_id,),
    ).fetchall()
    return [
        (int(r["chapter_index"]), int(r["paragraph_start"]), int(r["paragraph_start"]) + max(0, int(r["paragraph_count"]) - 1))
        for r in rows
    ]


def is_highlight_visible_to_user(
    opened: set[int],
    cur_ver: str,
    cur_round: int,
    ch_ranges: list[tuple[int, int, int]],
    item: dict[str, Any],
) -> bool:
    """用户侧隐藏触及任何未开放章节的人格划线（兼容历史跨章异常记录）。"""
    if str(item.get("author_kind")) != "persona":
        return True
    if str(item.get("version_id") or "") != cur_ver or int(item.get("round_number") or 0) != cur_round:
        return True
    sp = int(item.get("start_para_index", -1))
    ep = int(item.get("end_para_index", sp))
    touched = [ch for ch, p0, p1 in ch_ranges if p0 <= ep and p1 >= sp]
    if not touched:
        return int(item.get("chapter_index", -1)) in opened
    return all(ch in opened for ch in touched)


def _maybe_notify_persona_note(
    conn: sqlite3.Connection,
    *,
    space_id: str,
    book_id: str,
    persona_id: str,
    highlight_id: str,
    start_para: int,
    start_off: int,
    end_para: int,
    end_off: int,
) -> None:
    share_flt = ReadableMaterialFilter.for_persona(conn, space_id, persona_id, for_user_sharing=True)
    if share_flt.is_span_fully_readable(start_para, start_off, end_para, end_off):
        upsert_reading_notification(
            conn,
            space_id=space_id,
            book_id=book_id,
            persona_id=persona_id,
            thread_key=f"note:{space_id}",
            kind="note",
            highlight_id=highlight_id,
            actor_label="共读伙伴",
            snippet="在书页旁写下了新批注",
        )


def list_highlights(
    settings: Settings,
    space_id: str,
    reader: ReaderIdentity,
    *,
    only_excerpts: bool = False,
) -> list[dict[str, Any]]:
    with closing(connect(settings.db_path)) as conn:
        space = assert_space_access(conn, space_id, reader)
        vis_sql, vis_params = visible_highlight_clause(reader, "h")
        extra = "AND h.is_excerpt = 1" if only_excerpts else ""
        rows = conn.execute(
            f"""
            SELECT h.*, b.title AS book_title
            FROM reading_highlights h
            JOIN reading_books b ON b.id = h.book_id
            WHERE h.space_id = ? AND {vis_sql} {extra}
            ORDER BY h.chapter_index ASC, h.start_para_index ASC, h.start_char_offset ASC, h.created_at DESC
            """,
            [space_id, *vis_params],
        ).fetchall()
        items = [_highlight_row_to_dict(r) for r in rows]
        if reader.kind == "persona":
            flt = ReadableMaterialFilter.for_persona(conn, space_id, reader.reader_id)
            return flt.filter_highlights(items, require_scope=True)
        if space.get("space_kind") == "coread":
            cur_ver = str(space.get("current_version_id") or "")
            cur_round = int(space["current_round"])
            opened = set(list_opened_chapters_conn(conn, space_id, cur_ver, cur_round))
            ch_ranges = chapter_ranges_conn(conn, cur_ver)
            return [it for it in items if is_highlight_visible_to_user(opened, cur_ver, cur_round, ch_ranges, it)]
        return items


def create_highlight(
    settings: Settings,
    space_id: str,
    reader: ReaderIdentity,
    payload: dict[str, Any],
) -> dict[str, Any]:
    style = str(payload.get("style") or "highlight")
    if style not in ALLOWED_STYLES:
        raise InvalidRequest("划线样式不合法")
    color_key = str(payload.get("color_key") or ("brass" if reader.kind == "user" else "sage"))
    if color_key not in ALLOWED_COLORS:
        raise InvalidRequest("标注颜色不合法")
    visibility = str(payload.get("visibility") or "space")
    if visibility not in {"private", "space"}:
        raise InvalidRequest("可见范围不合法")
    is_excerpt = bool(payload.get("is_excerpt", False))
    note_text = str(payload.get("note_text") or "").strip()[:2000]
    idemp_key = str(payload["idempotency_key"]).strip()[:128] if payload.get("idempotency_key") else None

    start_para = int(payload["start_para_index"])
    start_off = int(payload["start_char_offset"])
    end_para = int(payload["end_para_index"])
    end_off = int(payload["end_char_offset"])

    now = utcnow_iso()
    with closing(connect(settings.db_path)) as conn, tx(conn):
        space = assert_space_access(conn, space_id, reader)
        ver_id = space.get("current_version_id")
        if not ver_id:
            raise InvalidRequest("书籍尚未解析就绪")
        hl_flt: ReadableMaterialFilter | None = None
        if reader.kind == "persona":
            hl_flt = ReadableMaterialFilter.for_persona(conn, space_id, reader.reader_id)
            hl_flt.assert_span_readable(start_para, start_off, end_para, end_off)

        if idemp_key:
            dup = conn.execute(
                "SELECT * FROM reading_highlights WHERE space_id = ? AND idempotency_key = ?",
                (space_id, idemp_key),
            ).fetchone()
            if dup is not None:
                same = (
                    int(dup["start_para_index"]) == start_para
                    and int(dup["start_char_offset"]) == start_off
                    and int(dup["end_para_index"]) == end_para
                    and int(dup["end_char_offset"]) == end_off
                    and str(dup["style"]) == style
                    and str(dup["color_key"]) == color_key
                    and str(dup["visibility"]) == visibility
                    and bool(dup["is_excerpt"]) == is_excerpt
                    and str(dup["note_text"]) == note_text
                )
                if not same:
                    raise Conflict("幂等键已用于不同的划线内容")
                dup_out = _highlight_row_to_dict(dup)
                return hl_flt.sanitize_highlight(dup_out) if hl_flt is not None else dup_out

        paras = [
            dict(r)
            for r in conn.execute(
                "SELECT para_index, chapter_index, text FROM reading_paragraphs "
                "WHERE version_id = ? AND para_index >= ? AND para_index <= ? ORDER BY para_index ASC",
                (ver_id, start_para, end_para),
            ).fetchall()
        ]
        if reader.kind == "persona" and len({int(p["chapter_index"]) for p in paras}) > 1:
            raise InvalidRequest("单条划线仅支持在同一章节内（允许同章跨段），跨章节原句请拆成两条分别落笔")
        quote, prefix, suffix, digest = extract_quote(paras, start_para, start_off, end_para, end_off)
        chapter_index = int(paras[0]["chapter_index"]) if paras else 0

        hl_id = new_id("rhl")
        conn.execute(
            """
            INSERT INTO reading_highlights
                (id, space_id, book_id, version_id, round_number, author_kind, author_id,
                 style, color_key, is_excerpt, visibility, chapter_index,
                 start_para_index, start_char_offset, end_para_index, end_char_offset,
                 quote_text, quote_sha256, prefix_context, suffix_context, note_text,
                 anchor_status, idempotency_key, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'exact', ?, ?, ?)
            """,
            (
                hl_id, space_id, space["book_id"], ver_id, int(space["current_round"]),
                reader.kind, reader.reader_id, style, color_key, int(is_excerpt), visibility,
                chapter_index, start_para, start_off, end_para, end_off,
                quote, digest, prefix, suffix, note_text, idemp_key, now, now,
            ),
        )
        if visibility == "space":
            mark_annotation_digest_stale(conn, space_id, chapter_index=chapter_index)
        if reader.kind == "persona" and visibility == "space" and note_text:
            _maybe_notify_persona_note(
                conn,
                space_id=space_id,
                book_id=str(space["book_id"]),
                persona_id=reader.reader_id,
                highlight_id=hl_id,
                start_para=start_para,
                start_off=start_off,
                end_para=end_para,
                end_off=end_off,
            )
        row = conn.execute("SELECT * FROM reading_highlights WHERE id = ?", (hl_id,)).fetchone()
        out = _highlight_row_to_dict(row)
        return hl_flt.sanitize_highlight(out) if hl_flt is not None else out


def update_highlight(
    settings: Settings,
    highlight_id: str,
    reader: ReaderIdentity,
    payload: dict[str, Any],
) -> dict[str, Any]:
    now = utcnow_iso()
    with closing(connect(settings.db_path)) as conn, tx(conn):
        row = conn.execute("SELECT * FROM reading_highlights WHERE id = ?", (highlight_id,)).fetchone()
        if row is None or row["deleted_at"] is not None:
            raise NotFound("划线不存在")
        assert_space_access(conn, str(row["space_id"]), reader)
        if not can_edit_highlight(dict(row), reader):
            raise Forbidden("只能编辑自己的划线或批注")
        style = str(payload.get("style", row["style"]))
        if style not in ALLOWED_STYLES:
            raise InvalidRequest("划线样式不合法")
        color_key = str(payload.get("color_key", row["color_key"]))
        if color_key not in ALLOWED_COLORS:
            raise InvalidRequest("标注颜色不合法")
        visibility = str(payload.get("visibility", row["visibility"]))
        if visibility not in {"private", "space"}:
            raise InvalidRequest("可见范围不合法")
        is_excerpt = int(bool(payload["is_excerpt"])) if "is_excerpt" in payload and payload["is_excerpt"] is not None else int(row["is_excerpt"])
        note_text = str(payload["note_text"]).strip()[:2000] if "note_text" in payload and payload["note_text"] is not None else row["note_text"]
        conn.execute(
            """
            UPDATE reading_highlights
            SET style = ?, color_key = ?, visibility = ?, is_excerpt = ?, note_text = ?, updated_at = ?
            WHERE id = ?
            """,
            (style, color_key, visibility, is_excerpt, note_text, now, highlight_id),
        )
        if visibility != row["visibility"] or (visibility == "space" and note_text != row["note_text"]):
            mark_annotation_digest_stale(conn, str(row["space_id"]), chapter_index=int(row["chapter_index"]))
        updated = conn.execute("SELECT * FROM reading_highlights WHERE id = ?", (highlight_id,)).fetchone()
        out = _highlight_row_to_dict(updated)
        if reader.kind == "persona":
            upd_flt = ReadableMaterialFilter.for_persona(conn, str(row["space_id"]), reader.reader_id)
            upd_flt.assert_highlight_readable(out)
            return upd_flt.sanitize_highlight(out)
        return out


def delete_highlight(
    settings: Settings,
    highlight_id: str,
    reader: ReaderIdentity,
    *,
    if_no_replies: bool = False,
) -> dict[str, Any]:
    now = utcnow_iso()
    with closing(connect(settings.db_path)) as conn, tx(conn):
        row = conn.execute("SELECT * FROM reading_highlights WHERE id = ?", (highlight_id,)).fetchone()
        if row is None or row["deleted_at"] is not None:
            raise NotFound("划线不存在")
        assert_space_access(conn, str(row["space_id"]), reader)
        if not can_edit_highlight(dict(row), reader):
            raise Forbidden("只能删除自己的划线")
        if if_no_replies:
            cur = conn.execute(
                """
                UPDATE reading_highlights
                SET deleted_at = ?, updated_at = ?
                WHERE id = ?
                  AND deleted_at IS NULL
                  AND NOT EXISTS (
                      SELECT 1 FROM reading_annotations
                      WHERE highlight_id = ? AND deleted_at IS NULL
                  )
                """,
                (now, now, highlight_id, highlight_id),
            )
            if cur.rowcount == 0:
                has_reply = conn.execute(
                    "SELECT 1 FROM reading_annotations WHERE highlight_id = ? AND deleted_at IS NULL LIMIT 1",
                    (highlight_id,),
                ).fetchone()
                if has_reply is not None:
                    raise Conflict("该划线已有讨论，未执行撤销")
                raise NotFound("划线不存在")
        else:
            conn.execute("UPDATE reading_highlights SET deleted_at = ?, updated_at = ? WHERE id = ?", (now, now, highlight_id))
        if row["visibility"] == "space":
            mark_annotation_digest_stale(conn, str(row["space_id"]), chapter_index=int(row["chapter_index"]))
        return {"deleted": True, "id": highlight_id}


def relocate_highlight(
    settings: Settings,
    highlight_id: str,
    reader: ReaderIdentity,
    *,
    start_para_index: int,
    start_char_offset: int,
    end_para_index: int,
    end_char_offset: int,
) -> dict[str, Any]:
    now = utcnow_iso()
    with closing(connect(settings.db_path)) as conn, tx(conn):
        row = conn.execute("SELECT * FROM reading_highlights WHERE id = ?", (highlight_id,)).fetchone()
        if row is None or row["deleted_at"] is not None:
            raise NotFound("划线不存在")
        space = assert_space_access(conn, str(row["space_id"]), reader)
        if not can_edit_highlight(dict(row), reader):
            raise Forbidden("只能重定位自己的划线")
        rel_flt: ReadableMaterialFilter | None = None
        if reader.kind == "persona":
            rel_flt = ReadableMaterialFilter.for_persona(conn, str(row["space_id"]), reader.reader_id)
            rel_flt.assert_span_readable(start_para_index, start_char_offset, end_para_index, end_char_offset)
        ver_id = space["current_version_id"]
        paras = [
            dict(r)
            for r in conn.execute(
                "SELECT para_index, chapter_index, text FROM reading_paragraphs "
                "WHERE version_id = ? AND para_index >= ? AND para_index <= ? ORDER BY para_index ASC",
                (ver_id, start_para_index, end_para_index),
            ).fetchall()
        ]
        quote, prefix, suffix, digest = extract_quote(paras, start_para_index, start_char_offset, end_para_index, end_char_offset)
        chapter_index = int(paras[0]["chapter_index"]) if paras else 0
        conn.execute(
            """
            UPDATE reading_highlights
            SET version_id = ?, chapter_index = ?, start_para_index = ?, start_char_offset = ?,
                end_para_index = ?, end_char_offset = ?, quote_text = ?, quote_sha256 = ?,
                prefix_context = ?, suffix_context = ?, anchor_status = 'relocated', updated_at = ?
            WHERE id = ?
            """,
            (ver_id, chapter_index, start_para_index, start_char_offset, end_para_index, end_char_offset, quote, digest, prefix, suffix, now, highlight_id),
        )
        updated = conn.execute("SELECT * FROM reading_highlights WHERE id = ?", (highlight_id,)).fetchone()
        out = _highlight_row_to_dict(updated)
        return rel_flt.sanitize_highlight(out) if rel_flt is not None else out


def list_excerpts(
    settings: Settings,
    reader: ReaderIdentity,
    *,
    book_id: str | None = None,
    space_id: str | None = None,
    q: str | None = None,
) -> list[dict[str, Any]]:
    vis_sql, vis_params = visible_highlight_clause(reader, "h")
    auth_sql, auth_params = persona_authorized_space_clause(reader, "s", "b")
    where = [vis_sql, auth_sql, "h.is_excerpt = 1"]
    params: list[Any] = [*vis_params, *auth_params]
    if book_id:
        where.append("h.book_id = ?")
        params.append(book_id)
    if space_id:
        where.append("h.space_id = ?")
        params.append(space_id)
    if q and q.strip():
        escaped = q.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        like = f"%{escaped}%"
        where.append("(h.quote_text LIKE ? ESCAPE '\\' OR h.note_text LIKE ? ESCAPE '\\' OR b.title LIKE ? ESCAPE '\\')")
        params.extend([like, like, like])
    with closing(connect(settings.db_path)) as conn:
        if space_id:
            assert_space_access(conn, space_id, reader)
        elif book_id and reader.kind == "persona":
            assert_book_access_for_persona(conn, book_id, reader.reader_id)
        rows = conn.execute(
            f"""
            SELECT h.*, b.title AS book_title, b.author AS book_author, b.current_version_id AS space_cur_version_id,
                   s.space_kind, s.current_round AS space_cur_round, s.persona_id, p.label AS persona_label
            FROM reading_highlights h
            JOIN reading_books b ON b.id = h.book_id
            JOIN reading_spaces s ON s.id = h.space_id
            LEFT JOIN daily_personas p ON p.id = s.persona_id
            WHERE {' AND '.join(where)}
            ORDER BY h.created_at DESC
            LIMIT 200
            """,
            params,
        ).fetchall()
        items = [_highlight_row_to_dict(r) for r in rows]
        if reader.kind == "persona":
            flt_cache: dict[str, ReadableMaterialFilter] = {}
            filtered: list[dict[str, Any]] = []
            for item in items:
                sid = str(item["space_id"])
                flt = flt_cache.get(sid)
                if flt is None:
                    flt = ReadableMaterialFilter.for_persona(conn, sid, reader.reader_id)
                    flt_cache[sid] = flt
                if flt.is_highlight_allowed(item, require_scope=True):
                    filtered.append(flt.sanitize_highlight(item))
            return filtered
        opened_cache: dict[tuple[str, str, int], set[int]] = {}
        range_cache: dict[str, list[tuple[int, int, int]]] = {}
        user_items: list[dict[str, Any]] = []
        for item in items:
            if item.get("space_kind") == "coread" and str(item.get("author_kind")) == "persona":
                sid = str(item["space_id"])
                cur_ver = str(item.get("space_cur_version_id") or "")
                cur_round = int(item.get("space_cur_round") or 1)
                ck = (sid, cur_ver, cur_round)
                if ck not in opened_cache:
                    opened_cache[ck] = set(list_opened_chapters_conn(conn, sid, cur_ver, cur_round))
                if cur_ver not in range_cache:
                    range_cache[cur_ver] = chapter_ranges_conn(conn, cur_ver)
                if not is_highlight_visible_to_user(opened_cache[ck], cur_ver, cur_round, range_cache[cur_ver], item):
                    continue
            item.pop("space_cur_version_id", None)
            item.pop("space_cur_round", None)
            user_items.append(item)
        return user_items

