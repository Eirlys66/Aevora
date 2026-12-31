"""列车读书室第四期 D：每空间独立纪念页「我们读过的书」。

原则：
- 按双方实际完成记录确认历史首次共同读完日期与「第一本共同读完的书」，重读不抹去纪念事实；
- 条目由用户或人格显式写下，绝不推断对方未说过的喜好；
- 支持可选关联同空间合法来源（划线/批注/手记/书签/邀请），严格校验空间归属、删除状态与可见边界；
- 支持隐藏/恢复/移除与跳回来源（来源已删除或撤权时安全降级）。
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
from .reading_door import assert_door_open_for_persona
from .reading_filter import ReadableMaterialFilter
from .reading_permissions import ReaderIdentity, assert_space_access
from .reading_traces import partner_traces_for_space_conn
from .reading_stats import _historical_completion_summary_conn, activity_stats_conn, completion_summaries_conn

VALID_KINDS = frozenset({"favorite_quote", "favorite_character", "first_divergence", "book_review", "one_liner"})
VALID_SOURCES = frozenset({"", "highlight", "annotation", "journal", "bookmark", "invitation"})


def _resolve_source_link(conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
    sk = str(row["source_kind"] or "")
    sid = row["source_id"]
    if not sk or not sid:
        return {"source_valid": False, "source_route": "", "source_unavailable_reason": ""}
    sp_id = str(row["space_id"])
    bk_id = str(row["book_id"])
    pid = str(row["persona_id"] or "")
    para = row["anchor_para_index"]
    para_q = f"&para={int(para)}" if para is not None else ""
    if sk == "highlight":
        ok = conn.execute("SELECT 1 FROM reading_highlights WHERE id = ? AND deleted_at IS NULL", (sid,)).fetchone()
        if ok:
            return {"source_valid": True, "source_route": f"#/reading?space={sp_id}&book={bk_id}{para_q}&highlight={sid}", "source_unavailable_reason": ""}
        return {"source_valid": False, "source_route": "", "source_unavailable_reason": "原划线已删除"}
    if sk == "annotation":
        ok = conn.execute("SELECT highlight_id FROM reading_annotations WHERE id = ? AND deleted_at IS NULL", (sid,)).fetchone()
        if ok:
            return {"source_valid": True, "source_route": f"#/reading?space={sp_id}&book={bk_id}{para_q}&highlight={ok['highlight_id']}", "source_unavailable_reason": ""}
        return {"source_valid": False, "source_route": "", "source_unavailable_reason": "原批注已删除"}
    if sk == "journal":
        ok = conn.execute("SELECT 1 FROM reading_journals WHERE id = ? AND deleted_at IS NULL", (sid,)).fetchone()
        if ok:
            return {"source_valid": True, "source_route": f"#/reading?space={sp_id}&book={bk_id}&journal={sid}", "source_unavailable_reason": ""}
        return {"source_valid": False, "source_route": "", "source_unavailable_reason": "原手记已删除"}
    if sk == "bookmark":
        ok = conn.execute("SELECT 1 FROM reading_bookmarks WHERE id = ?", (sid,)).fetchone()
        if ok:
            return {"source_valid": True, "source_route": f"#/reading?space={sp_id}&book={bk_id}&bookmark={sid}", "source_unavailable_reason": ""}
        return {"source_valid": False, "source_route": "", "source_unavailable_reason": "原书签已移除"}
    if sk == "invitation":
        ok = conn.execute("SELECT 1 FROM reading_invitations WHERE id = ?", (sid,)).fetchone()
        if ok:
            return {"source_valid": True, "source_route": f"#/reading?persona={pid}&view=invitations&invitation={sid}", "source_unavailable_reason": ""}
        return {"source_valid": False, "source_route": "", "source_unavailable_reason": "原邀请记录已清理"}
    return {"source_valid": False, "source_route": "", "source_unavailable_reason": "来源不可用"}


def _hydrate_item(conn: sqlite3.Connection, row: sqlite3.Row, owner_label: str, persona_label: str) -> dict[str, Any]:
    ak = str(row["author_kind"])
    author_label = "双方" if ak == "both" else (owner_label if ak == "user" else persona_label)
    return {
        "id": str(row["id"]),
        "space_id": str(row["space_id"]),
        "book_id": str(row["book_id"]),
        "persona_id": row["persona_id"],
        "kind": str(row["kind"]),
        "author_kind": ak,
        "author_id": str(row["author_id"]),
        "author_label": author_label,
        "title": str(row["title"] or ""),
        "body": str(row["body"]),
        "source_kind": str(row["source_kind"] or ""),
        "source_id": row["source_id"],
        "anchor_para_index": row["anchor_para_index"],
        "is_hidden": bool(row["is_hidden"]),
        "created_at": str(row["created_at"]),
        "updated_at": str(row["updated_at"]),
        **_resolve_source_link(conn, row),
    }


def _check_source_visibility(
    reader: ReaderIdentity,
    row_dict: dict[str, Any],
    *,
    kind: str,
    pfilter: ReadableMaterialFilter | None,
) -> None:
    vis = str(row_dict.get("visibility") or "space")
    author_kind = str(row_dict.get("author_kind") or "")
    if vis == "private" and author_kind != reader.kind:
        raise Forbidden("无权关联对方的私密内容作为纪念来源")
    if pfilter is None:
        return
    if kind == "highlight" and not pfilter.is_highlight_allowed(row_dict):
        raise Forbidden("该划线不在当前可共读范围内，无法关联")
    if kind == "journal":
        anchor_ch = row_dict.get("anchor_chapter_index")
        if anchor_ch is not None and not pfilter.is_chapter_opened(int(anchor_ch)):
            raise Forbidden("该手记所属章节尚未开放，无法关联")


def _validate_source_for_space(
    conn: sqlite3.Connection,
    space_id: str,
    sp: dict[str, Any] | sqlite3.Row,
    reader: ReaderIdentity,
    source_kind: str,
    source_id: str | None,
    anchor_para_int: int | None,
) -> tuple[str, str | None, int | None]:
    if not source_kind and not source_id:
        return "", None, anchor_para_int
    if not source_kind or not source_id:
        raise InvalidRequest("关联来源时必须同时提供 source_kind 和 source_id")
    pfilter = ReadableMaterialFilter.for_persona(conn, space_id, reader.reader_id) if reader.kind == "persona" else None

    if source_kind == "highlight":
        row = conn.execute("SELECT * FROM reading_highlights WHERE id = ? AND deleted_at IS NULL", (source_id,)).fetchone()
        if row is None or str(row["space_id"]) != space_id:
            raise InvalidRequest("所选划线不存在、已删除或不属于当前共读空间")
        rd = dict(row)
        _check_source_visibility(reader, rd, kind="highlight", pfilter=pfilter)
        return source_kind, source_id, anchor_para_int if anchor_para_int is not None else int(rd["start_para_index"])

    if source_kind == "annotation":
        row = conn.execute("SELECT * FROM reading_annotations WHERE id = ? AND deleted_at IS NULL", (source_id,)).fetchone()
        if row is None or str(row["space_id"]) != space_id:
            raise InvalidRequest("所选批注不存在、已删除或不属于当前共读空间")
        rd = dict(row)
        _check_source_visibility(reader, rd, kind="annotation", pfilter=pfilter)
        hl = conn.execute("SELECT * FROM reading_highlights WHERE id = ? AND deleted_at IS NULL", (rd["highlight_id"],)).fetchone()
        if hl is None or str(hl["space_id"]) != space_id:
            raise InvalidRequest("该批注对应的划线已删除或不属于当前共读空间")
        _check_source_visibility(reader, dict(hl), kind="highlight", pfilter=pfilter)
        return source_kind, source_id, anchor_para_int if anchor_para_int is not None else int(hl["start_para_index"])

    if source_kind == "journal":
        row = conn.execute("SELECT * FROM reading_journals WHERE id = ? AND deleted_at IS NULL", (source_id,)).fetchone()
        if row is None or str(row["space_id"]) != space_id:
            raise InvalidRequest("所选手记不存在、已删除或不属于当前共读空间")
        rd = dict(row)
        _check_source_visibility(reader, rd, kind="journal", pfilter=pfilter)
        p_idx = rd.get("anchor_para_index")
        return source_kind, source_id, anchor_para_int if anchor_para_int is not None else (int(p_idx) if p_idx is not None else None)

    if source_kind == "bookmark":
        row = conn.execute("SELECT * FROM reading_bookmarks WHERE id = ?", (source_id,)).fetchone()
        if row is None or str(row["space_id"]) != space_id:
            raise InvalidRequest("所选书签不存在或不属于当前共读空间")
        if pfilter is not None and not pfilter.is_chapter_opened(int(row["chapter_index"])):
            raise Forbidden("该书签所属章节尚未开放，无法关联")
        return source_kind, source_id, anchor_para_int if anchor_para_int is not None else int(row["para_index"])

    if source_kind == "invitation":
        row = conn.execute("SELECT * FROM reading_invitations WHERE id = ?", (source_id,)).fetchone()
        if row is None or str(row["persona_id"] or "") != str(sp["persona_id"] or "") or str(row["book_id"]) != str(sp["book_id"]):
            raise InvalidRequest("所选邀请不存在或不属于当前共读空间")
        return source_kind, source_id, anchor_para_int

    raise InvalidRequest("来源类型不合法")


def list_memorial_sources(settings: Settings, space_id: str, viewer_reader: ReaderIdentity) -> dict[str, Any]:
    with closing(connect(settings.db_path)) as conn:
        if viewer_reader.kind == "persona":
            assert_door_open_for_persona(conn)
        assert_space_access(conn, space_id, viewer_reader)
        vis_sql = "(visibility = 'space' OR (visibility = 'private' AND author_kind = ?))"
        hl_rows = conn.execute(
            "SELECT id, chapter_index, start_para_index, quote_text, note_text, author_kind, visibility "
            f"FROM reading_highlights WHERE space_id = ? AND deleted_at IS NULL AND {vis_sql} "
            "ORDER BY created_at DESC LIMIT 50",
            (space_id, viewer_reader.kind),
        ).fetchall()
        ann_rows = conn.execute(
            "SELECT a.id, a.body, a.author_kind, a.visibility, h.start_para_index "
            "FROM reading_annotations a JOIN reading_highlights h ON h.id = a.highlight_id "
            f"WHERE a.space_id = ? AND a.deleted_at IS NULL AND h.deleted_at IS NULL "
            "AND (a.visibility = 'space' OR (a.visibility = 'private' AND a.author_kind = ?)) "
            "AND (h.visibility = 'space' OR (h.visibility = 'private' AND h.author_kind = ?)) "
            "ORDER BY a.created_at DESC LIMIT 50",
            (space_id, viewer_reader.kind, viewer_reader.kind),
        ).fetchall()
        j_rows = conn.execute(
            "SELECT id, title, body, anchor_para_index, author_kind, visibility "
            f"FROM reading_journals WHERE space_id = ? AND deleted_at IS NULL AND {vis_sql} "
            "ORDER BY created_at DESC LIMIT 50",
            (space_id, viewer_reader.kind),
        ).fetchall()
    return {
        "highlights": [
            {
                "source_kind": "highlight",
                "source_id": str(r["id"]),
                "label": f"第 {int(r['chapter_index']) + 1} 章划线：{str(r['quote_text'] or '')[:28]}",
                "preview": str(r["quote_text"] or "")[:80],
                "anchor_para_index": int(r["start_para_index"]),
            }
            for r in hl_rows
        ],
        "annotations": [
            {
                "source_kind": "annotation",
                "source_id": str(r["id"]),
                "label": f"批注：{str(r['body'] or '')[:28]}",
                "preview": str(r["body"] or "")[:80],
                "anchor_para_index": int(r["start_para_index"]),
            }
            for r in ann_rows
        ],
        "journals": [
            {
                "source_kind": "journal",
                "source_id": str(r["id"]),
                "label": f"手记：{str(r['title'] or r['body'] or '')[:28]}",
                "preview": str(r["body"] or "")[:80],
                "anchor_para_index": int(r["anchor_para_index"]) if r["anchor_para_index"] is not None else None,
            }
            for r in j_rows
        ],
    }


def list_books_we_read(
    settings: Settings,
    *,
    persona_id: str,
    viewer_reader: ReaderIdentity | None = None,
) -> dict[str, Any]:
    with closing(connect(settings.db_path)) as conn:
        if viewer_reader and viewer_reader.kind == "persona":
            assert_door_open_for_persona(conn)
            if persona_id != viewer_reader.reader_id:
                raise Forbidden("无权查看其他人格的共读纪念")
        rows = conn.execute(
            "SELECT s.id AS space_id, s.book_id, s.persona_id, s.current_round, s.reading_status, "
            "b.title, b.author, b.cover_relpath, p.label AS persona_label, "
            "(SELECT COUNT(*) FROM reading_memorial_items WHERE space_id=s.id AND is_hidden=0) AS memorial_count, "
            "(SELECT COUNT(*) FROM reading_invitations WHERE persona_id=s.persona_id AND book_id=s.book_id) AS invitation_count "
            "FROM reading_spaces s "
            "JOIN reading_books b ON b.id = s.book_id "
            "LEFT JOIN daily_personas p ON p.id = s.persona_id "
            "WHERE s.persona_id = ? AND s.space_kind = 'coread' AND s.status = 'active' "
            "  AND s.persona_access_allowed = 1 AND b.deleted_at IS NULL "
            "ORDER BY s.updated_at DESC",
            (persona_id,),
        ).fetchall()
        summaries = completion_summaries_conn(conn, {r["space_id"]: r["current_round"] for r in rows})
        items: list[dict[str, Any]] = []
        for r in rows:
            sp_id = str(r["space_id"])
            items.append({
                "space_id": sp_id,
                "book_id": str(r["book_id"]),
                "persona_id": persona_id,
                "persona_label": str(r["persona_label"] or persona_id),
                "title": str(r["title"] or ""),
                "author": str(r["author"] or ""),
                "has_cover": bool(r["cover_relpath"]),
                "memorial_count": r["memorial_count"],
                "invitation_count": r["invitation_count"],
                "is_first_joint_book": False,
                **summaries[sp_id],
            })
        completed_sorted = sorted(
            [i for i in items if i["joint_completed"]],
            key=lambda x: (str(x["joint_completed_at"] or ""), int(x.get("first_joint_rowid") or 0), str(x["space_id"])),
        )
        if completed_sorted:
            completed_sorted[0]["is_first_joint_book"] = True
        return {"books": items, "joint_completed_count": len(completed_sorted)}


def get_memorial_page(
    settings: Settings,
    space_id: str,
    viewer_reader: ReaderIdentity,
    *,
    include_hidden: bool = False,
) -> dict[str, Any]:
    owner_label = settings.owner_display_name or "我"
    with closing(connect(settings.db_path)) as conn:
        if viewer_reader.kind == "persona":
            assert_door_open_for_persona(conn)
        sp = assert_space_access(conn, space_id, viewer_reader)
        book = conn.execute("SELECT id, title, author, cover_relpath, deleted_at FROM reading_books WHERE id = ?", (sp["book_id"],)).fetchone()
        if book is None or book["deleted_at"] is not None:
            raise NotFound("书籍不存在或已在回收站")
        pid = str(sp["persona_id"] or "")
        prow = conn.execute("SELECT label FROM daily_personas WHERE id = ?", (pid,)).fetchone() if pid else None
        plabel = str(prow["label"] or pid) if prow else "共读伙伴"

        cs = _historical_completion_summary_conn(conn, space_id, int(sp["current_round"] or 1))
        first_check = list_books_we_read(settings, persona_id=pid, viewer_reader=viewer_reader)["books"] if pid else []
        is_first = any(b["space_id"] == space_id and b["is_first_joint_book"] for b in first_check)

        hidden_clause = "" if (include_hidden and viewer_reader.kind == "user") else "AND is_hidden = 0"
        item_rows = conn.execute(
            f"SELECT * FROM reading_memorial_items WHERE space_id = ? {hidden_clause} ORDER BY created_at DESC, rowid DESC",
            (space_id,),
        ).fetchall()
        items = [_hydrate_item(conn, r, owner_label, plabel) for r in item_rows]

        inv_rows = conn.execute(
            "SELECT id, sender_kind, status, created_at FROM reading_invitations "
            "WHERE persona_id = ? AND book_id = ? ORDER BY created_at ASC, rowid ASC",
            (pid, sp["book_id"]),
        ).fetchall() if pid else []
        invitations = [dict(r) for r in inv_rows]

        _, _, calendar_days = activity_stats_conn(conn, space_id, pid if viewer_reader.kind == "persona" else None)
        traces = partner_traces_for_space_conn(conn, space_id) if viewer_reader.kind == "user" else None
    return {
        "space_id": space_id,
        "book": {
            "id": str(book["id"]),
            "title": str(book["title"] or ""),
            "author": str(book["author"] or ""),
            "has_cover": bool(book["cover_relpath"]),
        },
        "persona_id": pid or None,
        "persona_label": plabel,
        "is_first_joint_book": is_first,
        "completion": cs,
        "items": items,
        "calendar_days": calendar_days,
        "invitations": invitations,
        "partner_traces": traces,
    }


def add_memorial_item(settings: Settings, space_id: str, reader: ReaderIdentity, payload: dict[str, Any]) -> dict[str, Any]:
    kind = str(payload.get("kind") or "").strip()
    if kind not in VALID_KINDS:
        raise InvalidRequest("纪念条目类型不合法")
    body = str(payload.get("body") or "").strip()[:3000]
    if not body:
        raise InvalidRequest("条目内容不能为空")
    title = str(payload.get("title") or "").strip()[:160]
    source_kind = str(payload.get("source_kind") or "").strip()
    if source_kind not in VALID_SOURCES:
        raise InvalidRequest("来源类型不合法")
    source_id = str(payload.get("source_id") or "").strip() or None
    anchor_para = payload.get("anchor_para_index")
    anchor_para_int = int(anchor_para) if anchor_para is not None else None
    author_kind = str(payload.get("author_kind") or reader.kind)
    if reader.kind == "persona":
        author_kind = "persona"
    elif author_kind not in {"user", "both"}:
        author_kind = "user"

    now = utcnow_iso()
    owner_label = settings.owner_display_name or "我"
    item_id = new_id("rmem")
    with closing(connect(settings.db_path)) as conn, tx(conn):
        if reader.kind == "persona":
            assert_door_open_for_persona(conn)
        sp = assert_space_access(conn, space_id, reader)
        source_kind, source_id, anchor_para_int = _validate_source_for_space(
            conn, space_id, sp, reader, source_kind, source_id, anchor_para_int,
        )
        pid = str(sp["persona_id"] or "")
        prow = conn.execute("SELECT label FROM daily_personas WHERE id = ?", (pid,)).fetchone() if pid else None
        plabel = str(prow["label"] or pid) if prow else "共读伙伴"
        conn.execute(
            "INSERT INTO reading_memorial_items "
            "(id, space_id, book_id, persona_id, kind, author_kind, author_id, title, body, "
            " source_kind, source_id, anchor_para_index, is_hidden, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)",
            (item_id, space_id, sp["book_id"], sp["persona_id"], kind, author_kind, reader.reader_id,
             title, body, source_kind, source_id, anchor_para_int, now, now),
        )
        row = conn.execute("SELECT * FROM reading_memorial_items WHERE id = ?", (item_id,)).fetchone()
        return _hydrate_item(conn, row, owner_label, plabel)


def set_memorial_item_hidden(settings: Settings, item_id: str, hidden: bool) -> dict[str, Any]:
    now = utcnow_iso()
    with closing(connect(settings.db_path)) as conn, tx(conn):
        row = conn.execute("SELECT * FROM reading_memorial_items WHERE id = ?", (item_id,)).fetchone()
        if row is None:
            raise NotFound("未找到纪念条目")
        conn.execute("UPDATE reading_memorial_items SET is_hidden = ?, updated_at = ? WHERE id = ?", (1 if hidden else 0, now, item_id))
        updated = conn.execute("SELECT * FROM reading_memorial_items WHERE id = ?", (item_id,)).fetchone()
        return {"id": str(updated["id"]), "is_hidden": bool(updated["is_hidden"]), "updated_at": now}


def delete_memorial_item(settings: Settings, item_id: str) -> dict[str, Any]:
    with closing(connect(settings.db_path)) as conn, tx(conn):
        cur = conn.execute("DELETE FROM reading_memorial_items WHERE id = ?", (item_id,))
        if cur.rowcount == 0:
            raise NotFound("未找到纪念条目")
        return {"deleted": True, "id": item_id}
