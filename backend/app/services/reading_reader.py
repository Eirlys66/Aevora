"""列车读书室阅读器、进度、划线摘抄、搜索、按书偏好与自定义字体服务。

一期严格边界：
- 划线、波浪线、收藏摘抄不触发任何模型调用，也不创建待回复义务；
- 进度更新检查 ``expected_revision`` 乐观锁，旧设备绝不覆盖新位置；
- 只有 ``mark_read=True`` 才把段落区间合并进 ``read_ranges_json``，跳章/回翻/搜索不补中间已读。
"""

from __future__ import annotations

import json
import os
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
from .reading_anchors import CONTEXT_WINDOW
from .reading_bookmarks import check_and_mark_arrival
from .reading_filter import ReadableMaterialFilter
from .reading_range import ReadWindow
from .reading_auto_organize import enqueue_partner_completed_chapters_tx
from .reading_organizer import record_engagement
from .reading_highlights import _highlight_row_to_dict, chapter_ranges_conn, is_highlight_visible_to_user
from .reading_traces import chapter_private_note_count_conn, toc_chapter_counts_conn
from .reading_permissions import (
    list_opened_chapters_conn,
    ReaderIdentity,
    assert_book_access_for_persona,
    assert_space_access,
    visible_highlight_clause,
)
from .reading_spans import (
    compute_read_ratio,
    max_pos_from_spans,
    merge_read_ranges,
    merge_read_spans,
    parse_read_ranges,
    parse_read_spans,
    spans_to_para_ranges,
)


def _progress_row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    d = dict(row)
    d["read_ranges"] = parse_read_ranges(d.pop("read_ranges_json", "[]"))
    d["read_spans"] = parse_read_spans(d.pop("read_spans_json", "[]"))
    return d


def _space_meta(conn: sqlite3.Connection, space: dict[str, Any]) -> dict[str, Any]:
    ver_id = space.get("current_version_id")
    ver = None
    if ver_id:
        vrow = conn.execute(
            "SELECT id, version_number, chapter_count, paragraph_count, total_chars, created_at "
            "FROM reading_book_versions WHERE id = ?",
            (ver_id,),
        ).fetchone()
        ver = dict(vrow) if vrow else None
    return {
        "space_id": space["space_id"],
        "book_id": space["book_id"],
        "space_kind": space["space_kind"],
        "persona_id": space["persona_id"],
        "space_status": space["space_status"],
        "boundary_mode": space["boundary_mode"],
        "allow_ahead": bool(space.get("allow_ahead")),
        "free_reading_enabled": bool(space.get("free_reading_enabled")),
        "allow_auto_note": bool(space.get("allow_auto_note", 1)),
        "allow_auto_reply": bool(space.get("allow_auto_reply", 1)),
        "persona_reading_state": str(space.get("persona_reading_state") or "active"),
        "current_round": space["current_round"],
        "perm_version": space["perm_version"],
        "title": space["title"],
        "author": space["author"],
        "format": space["format"],
        "has_cover": bool(space.get("cover_relpath")),
        "version": ver,
    }


def get_toc(settings: Settings, space_id: str, reader: ReaderIdentity) -> dict[str, Any]:
    with closing(connect(settings.db_path)) as conn:
        space = assert_space_access(conn, space_id, reader)
        ver_id = space.get("current_version_id")
        chapters = []
        if ver_id:
            chapters = [
                dict(r)
                for r in conn.execute(
                    """
                    SELECT chapter_index, book_id, version_id, title, paragraph_start, paragraph_count, char_count
                    FROM reading_chapters WHERE version_id = ? ORDER BY chapter_index ASC
                    """,
                    (ver_id,),
                ).fetchall()
            ]
        if reader.kind == "persona":
            flt = ReadableMaterialFilter.for_persona(conn, space_id, reader.reader_id)
            chapters = [flt.filter_chapter_meta(ch) for ch in chapters]
        elif space.get("space_kind") == "coread" and ver_id:
            opened = set(list_opened_chapters_conn(conn, space_id, str(ver_id), int(space["current_round"])))
            counts = toc_chapter_counts_conn(conn, space, opened)
            for ch in chapters:
                disc, priv = counts.get(int(ch["chapter_index"]), (0, 0))
                ch["discussion_count"], ch["partner_private_note_count"] = disc, priv
        return {"space": _space_meta(conn, space), "chapters": chapters}


def resolve_default_chapter_index(settings: Settings, space_id: str, reader: ReaderIdentity) -> int:
    """无指定章节时：有已保存进度则沿用进度章，否则定位到首个包含文字且可读的章节。"""
    with closing(connect(settings.db_path)) as conn:
        space = assert_space_access(conn, space_id, reader)
        ver_id = space.get("current_version_id")
        if not ver_id:
            return 0
        prog = conn.execute(
            """
            SELECT chapter_index FROM reading_progress
            WHERE space_id = ? AND version_id = ?
              AND reader_kind = ? AND reader_id = ?
            """,
            (space_id, ver_id, reader.kind, reader.reader_id),
        ).fetchone()
        if prog is not None:
            return int(prog["chapter_index"])
        chapters = [
            dict(r)
            for r in conn.execute(
                """
                SELECT chapter_index, paragraph_start, paragraph_count, char_count
                FROM reading_chapters WHERE version_id = ? ORDER BY chapter_index ASC
                """,
                (ver_id,),
            ).fetchall()
        ]
        flt = ReadableMaterialFilter.for_persona(conn, space_id, reader.reader_id) if reader.kind == "persona" else None
        for ch in chapters:
            if int(ch.get("char_count") or 0) <= 0:
                continue
            if flt is None or flt.chapter_readability(ch)[0]:
                return int(ch["chapter_index"])
        return 0



def get_chapter(
    settings: Settings, space_id: str, chapter_index: int, reader: ReaderIdentity,
    *, window: ReadWindow | None = None,
) -> dict[str, Any]:
    with closing(connect(settings.db_path)) as conn:
        space = assert_space_access(conn, space_id, reader)
        ver_id = space.get("current_version_id")
        if not ver_id:
            raise InvalidRequest("该书尚未解析出正文版本")
        ch = conn.execute(
            "SELECT * FROM reading_chapters WHERE version_id = ? AND chapter_index = ?",
            (ver_id, chapter_index),
        ).fetchone()
        if ch is None:
            raise NotFound("章节不存在")
        paragraphs = [
            dict(r)
            for r in conn.execute(
                """
                SELECT id, book_id, version_id, chapter_index, para_index, chapter_para_index,
                       block_type, text, char_count, resource_id, image_alt
                FROM reading_paragraphs
                WHERE version_id = ? AND chapter_index = ?
                ORDER BY chapter_para_index ASC
                """,
                (ver_id, chapter_index),
            ).fetchall()
        ]
        if paragraphs:
            p_start = int(paragraphs[0]["para_index"])
            p_end = int(paragraphs[-1]["para_index"])
            vis_sql, vis_params = visible_highlight_clause(reader, "h")
            highlights = [
                _highlight_row_to_dict(r)
                for r in conn.execute(
                    f"""
                    SELECT h.* FROM reading_highlights h
                    WHERE h.space_id = ? AND h.version_id = ? AND {vis_sql}
                      AND h.start_para_index <= ? AND h.end_para_index >= ?
                    ORDER BY h.start_para_index ASC, h.start_char_offset ASC, h.created_at ASC
                    """,
                    [space_id, ver_id, *vis_params, p_end, p_start],
                ).fetchall()
            ]
        else:
            highlights = []
        chapter_out = dict(ch)
        if reader.kind == "persona":
            flt = ReadableMaterialFilter.for_persona(conn, space_id, reader.reader_id)
            chapter_out = flt.filter_chapter_meta(chapter_out)
            if chapter_out.get("locked"):
                paragraphs = []
                highlights = []
            else:
                clipped_paras: list[dict[str, Any]] = []
                for p in paragraphs:
                    c_text, s_cp, e_cp, trunc = flt.clip_paragraph(int(p["para_index"]), str(p.get("text") or ""))
                    if not c_text:
                        continue
                    clipped_paras.append({**p, "text": c_text, "char_count": len(c_text), "slice_start_cp": s_cp, "slice_end_cp": e_cp, "truncated": trunc})
                paragraphs = clipped_paras
                highlights = flt.filter_highlights(highlights)
        elif reader.kind == "user" and space.get("space_kind") == "coread":
            chapter_out["partner_private_note_count"] = chapter_private_note_count_conn(conn, space, int(chapter_index))
            if highlights:
                cur_round = int(space["current_round"])
                opened = set(list_opened_chapters_conn(conn, space_id, str(ver_id), cur_round)) | {int(chapter_index)}
                ch_ranges = chapter_ranges_conn(conn, str(ver_id))
                highlights = [h for h in highlights if is_highlight_visible_to_user(opened, str(ver_id), cur_round, ch_ranges, h)]
        result = {
            "space": _space_meta(conn, space),
            "chapter": chapter_out,
            "paragraphs": paragraphs,
            "highlights": highlights,
        }
        if window is not None:
            result = window.select(conn, result)
        if reader.kind == "persona" and result["paragraphs"]:
            with tx(conn):
                record_engagement(
                    conn, space_id=space_id, book_id=str(space["book_id"]),
                    version_id=str(ver_id), round_number=int(space["current_round"]),
                    actor_kind="persona", actor_id=reader.reader_id,
                    engagement_kind="deep_read", target_kind="chapter",
                    target_id=f"{chapter_index}", chapter_index=int(chapter_index),
                    detail={
                        "paragraphs": len(result["paragraphs"]),
                        "spans": [[p["para_index"], p["slice_start_cp"], p["para_index"], p["slice_end_cp"]]
                                  for p in result["paragraphs"]],
                    },
                )
                if space.get("space_kind") == "coread" and int(space.get("auto_organize_enabled") or 0) == 1:
                    enqueue_partner_completed_chapters_tx(
                        conn, space, flt=flt, chapter_indices=[int(chapter_index)],
                    )
        return result


def get_resource_file(settings: Settings, resource_id: str, reader: ReaderIdentity) -> tuple[Path, str]:
    reading_root = effective_reading_dir(settings)
    with closing(connect(settings.db_path)) as conn:
        row = conn.execute(
            """
            SELECT r.rel_path, r.mime_type, r.book_id, b.deleted_at
            FROM reading_resources r
            JOIN reading_books b ON b.id = r.book_id
            WHERE r.id = ?
            """,
            (resource_id,),
        ).fetchone()
        if row is None:
            raise NotFound("资源不存在")
        if row["deleted_at"] is not None:
            raise Forbidden("该书已在回收站")
        if reader.kind == "persona":
            from .reading_permissions import assert_book_access_for_persona
            assert_book_access_for_persona(conn, str(row["book_id"]), reader.reader_id)
    try:
        path = resolve_within(reading_root, row["rel_path"])
    except PathSecurityError as exc:
        raise NotFound("资源路径不可用") from exc
    if not path.is_file():
        raise NotFound("资源文件不存在")
    return path, str(row["mime_type"] or "application/octet-stream")


def search_space(
    settings: Settings,
    space_id: str,
    query: str,
    reader: ReaderIdentity,
    *,
    limit: int = 50,
) -> list[dict[str, Any]]:
    needle = (query or "").strip()
    if not needle:
        return []
    safe_limit = max(1, min(int(limit), 100))
    escaped = needle.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    like = f"%{escaped}%"
    with closing(connect(settings.db_path)) as conn:
        space = assert_space_access(conn, space_id, reader)
        ver_id = space.get("current_version_id")
        if not ver_id:
            return []
        rows = conn.execute(
            """
            SELECT p.chapter_index, p.para_index, p.text,
                   c.title AS chapter_title, c.paragraph_start, c.paragraph_count, c.char_count AS chapter_char_count
            FROM reading_paragraphs p
            JOIN reading_chapters c ON c.id = p.chapter_id
            WHERE p.version_id = ? AND p.block_type != 'image' AND p.text LIKE ? ESCAPE '\\'
            ORDER BY p.para_index ASC
            LIMIT ?
            """,
            (ver_id, like, safe_limit),
        ).fetchall()
        flt = ReadableMaterialFilter.for_persona(conn, space_id, reader.reader_id) if reader.kind == "persona" else None
    needle_low = needle.lower()
    results: list[dict[str, Any]] = []
    for r in rows:
        txt = str(r["text"])
        ch_title = str(r["chapter_title"])
        if flt is not None:
            ch_meta = flt.filter_chapter_meta({
                "chapter_index": r["chapter_index"],
                "title": ch_title,
                "paragraph_start": r["paragraph_start"],
                "paragraph_count": r["paragraph_count"],
                "char_count": r["chapter_char_count"],
            })
            if ch_meta.get("locked"):
                continue
            ch_title = str(ch_meta["title"])
            matched_seg = None
            for seg_start, _seg_end, seg_text in flt.readable_segments_in_paragraph(int(r["para_index"]), txt):
                local_pos = seg_text.lower().find(needle_low)
                if local_pos >= 0:
                    matched_seg = (seg_start, seg_text, local_pos)
                    break
            if matched_seg is None:
                continue
            offset_base, seg_text, pos = matched_seg
            start_snip = max(0, pos - 24)
            end_snip = min(len(seg_text), pos + len(needle) + 48)
            snippet = seg_text[start_snip:end_snip]
        else:
            offset_base = 0
            pos = txt.lower().find(needle_low)
            if pos < 0:
                pos = 0
            start_snip = max(0, pos - 24)
            end_snip = min(len(txt), pos + len(needle) + 48)
            snippet = txt[start_snip:end_snip]
        results.append({
            "chapter_index": r["chapter_index"],
            "chapter_title": ch_title,
            "para_index": r["para_index"],
            "char_offset": offset_base + pos,
            "match_length": len(needle),
            "snippet": snippet,
        })
    return results


def get_progress(settings: Settings, space_id: str, reader: ReaderIdentity) -> dict[str, Any]:
    with closing(connect(settings.db_path)) as conn:
        space = assert_space_access(conn, space_id, reader)
        mine = conn.execute(
            "SELECT * FROM reading_progress WHERE space_id = ? AND reader_kind = ? AND reader_id = ?",
            (space_id, reader.kind, reader.reader_id),
        ).fetchone()
        partner_kind = "persona" if reader.kind == "user" else "user"
        partner = conn.execute(
            "SELECT * FROM reading_progress WHERE space_id = ? AND reader_kind = ? ORDER BY updated_at DESC LIMIT 1",
            (space_id, partner_kind),
        ).fetchone()
        self_prog = _progress_row_to_dict(mine)
        partner_prog = _progress_row_to_dict(partner)
        if reader.kind == "persona":
            flt = ReadableMaterialFilter.for_persona(conn, space_id, reader.reader_id)
            self_prog = flt.sanitize_progress(self_prog)
            partner_prog = flt.sanitize_progress(partner_prog)
        return {
            "space_id": space_id,
            "self": self_prog,
            "partner": partner_prog,
        }


def _validate_persona_progress_update(
    conn: sqlite3.Connection,
    space_id: str,
    reader: ReaderIdentity,
    para_index: int,
    safe_offset: int,
    read_spans: list[list[int]] | None,
) -> ReadableMaterialFilter | None:
    """人格更新进度前校验等待书签与允许共读范围；到达等待书签时先提交状态再抛 Forbidden。"""
    if reader.kind != "persona":
        return None
    persona_flt = ReadableMaterialFilter.for_persona(conn, space_id, reader.reader_id)
    cap = persona_flt.cap_pos
    if cap is not None and (para_index, safe_offset) > cap:
        # 先提交到达状态与去重通知，再抛 Forbidden 阻断越界更新（避免随异常回滚）
        check_and_mark_arrival(conn, space_id, reader, cap[0], cap[1])
        conn.execute("COMMIT")
        raise Forbidden(
            "已到达对方设置的等待书签，需对方确认继续后才能往后阅读",
            detail={"wait_bookmark": persona_flt.wait_bookmark},
        )
    if not persona_flt.is_pos_readable(para_index, safe_offset, inclusive_end=True):
        raise Forbidden("目标位置超出当前允许共读范围")
    if read_spans:
        for sp_item in read_spans:
            if isinstance(sp_item, (list, tuple)) and len(sp_item) == 4:
                persona_flt.assert_span_readable(int(sp_item[0]), int(sp_item[1]), int(sp_item[2]), int(sp_item[3]))
    return persona_flt


def _compute_progress_context(p_text: str, safe_offset: int, *, is_persona: bool) -> tuple[str, str, str]:
    """人格进度不落库预览上下文，用户进度截取前后文用于重解析定位。"""
    if is_persona:
        return "", "", ""
    quote_preview = p_text[safe_offset:safe_offset + 48] or p_text[:48]
    prefix_ctx = p_text[max(0, safe_offset - CONTEXT_WINDOW):safe_offset]
    q_end = safe_offset + len(quote_preview) if p_text[safe_offset:safe_offset + 48] else len(quote_preview)
    suffix_ctx = p_text[q_end:q_end + CONTEXT_WINDOW]
    return quote_preview, prefix_ctx, suffix_ctx


def _merge_progress_read_state(
    conn: sqlite3.Connection,
    ver_id: str,
    total_paras: int,
    *,
    existing_ranges: list[list[int]],
    existing_spans: list[list[int]],
    prev_furthest: tuple[int, int, int],
    para_index: int,
    read_start_para: int | None,
    read_end_para: int | None,
    read_ranges: list[list[int]] | None,
    read_spans: list[list[int]] | None,
    mark_read: bool,
) -> tuple[list[list[int]], list[list[int]], float, tuple[int, int, int]]:
    """合并本次显式已读区间/字符 spans，并严格基于实际已读范围重算占比与最远位置。"""
    spans = merge_read_spans(existing_spans, read_spans) if (mark_read and read_spans) else list(existing_spans)
    ranges = list(existing_ranges)
    if mark_read:
        if read_ranges:
            for pair in read_ranges:
                if isinstance(pair, (list, tuple)) and len(pair) == 2:
                    s_i, e_i = max(0, int(pair[0])), min(max(0, total_paras - 1), int(pair[1]))
                    if e_i >= s_i:
                        ranges = merge_read_ranges(ranges, s_i, e_i)
        elif read_start_para is not None or read_end_para is not None:
            s_p = max(0, int(read_start_para if read_start_para is not None else para_index))
            e_p = min(max(0, total_paras - 1), int(read_end_para if read_end_para is not None else s_p))
            if e_p >= s_p:
                ranges = merge_read_ranges(ranges, s_p, e_p)
        if read_spans:
            for sr in spans_to_para_ranges(read_spans):
                ranges = merge_read_ranges(ranges, sr[0], sr[1])

    ratio = compute_read_ratio(ranges, total_paras)
    f_ch, f_p, f_o = prev_furthest
    if ranges and ranges[-1][1] >= f_p:
        max_p = ranges[-1][1]
        mrow = conn.execute(
            "SELECT chapter_index, text FROM reading_paragraphs WHERE version_id = ? AND para_index = ?",
            (ver_id, max_p),
        ).fetchone()
        if mrow is not None:
            f_ch, f_p, f_o = int(mrow["chapter_index"]), max_p, len(str(mrow["text"] or ""))
    mp = max_pos_from_spans(spans)
    if mp is not None and (mp[0] > f_p or (mp[0] == f_p and mp[1] > f_o)):
        f_p, f_o = mp[0], mp[1]
    return ranges, spans, ratio, (f_ch, f_p, f_o)


def update_progress(
    settings: Settings,
    space_id: str,
    reader: ReaderIdentity,
    *,
    chapter_index: int,
    para_index: int,
    char_offset: int = 0,
    read_start_para: int | None = None,
    read_end_para: int | None = None,
    read_ranges: list[list[int]] | None = None,
    read_spans: list[list[int]] | None = None,
    mark_read: bool = False,
    expected_revision: int | None = None,
) -> dict[str, Any]:
    if chapter_index < 0 or para_index < 0 or char_offset < 0:
        raise InvalidRequest("进度坐标不能为负数")
    now = utcnow_iso()
    with closing(connect(settings.db_path)) as conn, tx(conn):
        space = assert_space_access(conn, space_id, reader)
        ver_id = space.get("current_version_id")
        if not ver_id:
            raise InvalidRequest("该书尚未解析完成")
        vrow = conn.execute("SELECT paragraph_count FROM reading_book_versions WHERE id = ?", (ver_id,)).fetchone()
        total_paras = int(vrow["paragraph_count"]) if vrow else 0
        prow = conn.execute(
            "SELECT text, chapter_index FROM reading_paragraphs WHERE version_id = ? AND para_index = ?",
            (ver_id, para_index),
        ).fetchone()
        if prow is None:
            raise NotFound("目标段落不存在")
        p_text = str(prow["text"] or "")
        safe_offset = min(int(char_offset), len(p_text))
        persona_flt = _validate_persona_progress_update(conn, space_id, reader, para_index, safe_offset, read_spans)
        quote_preview, prefix_ctx, suffix_ctx = _compute_progress_context(p_text, safe_offset, is_persona=persona_flt is not None)
        actual_chapter = int(prow["chapter_index"])

        existing = conn.execute(
            "SELECT * FROM reading_progress WHERE space_id = ? AND reader_kind = ? AND reader_id = ?",
            (space_id, reader.kind, reader.reader_id),
        ).fetchone()
        if existing is None:
            if expected_revision is not None and expected_revision not in (0,):
                raise Conflict("进度版本冲突，请刷新后重试", detail={"current_revision": 0})
            ranges, spans, ratio, (f_ch, f_p, f_o) = _merge_progress_read_state(
                conn, ver_id, total_paras,
                existing_ranges=[], existing_spans=[], prev_furthest=(0, 0, 0),
                para_index=para_index, read_start_para=read_start_para, read_end_para=read_end_para,
                read_ranges=read_ranges, read_spans=read_spans, mark_read=mark_read,
            )
            conn.execute(
                """
                INSERT INTO reading_progress
                    (id, space_id, book_id, version_id, reader_kind, reader_id,
                     chapter_index, para_index, char_offset, quote_preview,
                     prefix_context, suffix_context, anchor_status,
                     furthest_chapter_index, furthest_para_index, furthest_char_offset,
                     read_ranges_json, read_spans_json, progress_ratio, revision, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'exact', ?, ?, ?, ?, ?, ?, 1, ?)
                """,
                (
                    new_id("rprg"), space_id, space["book_id"], ver_id, reader.kind, reader.reader_id,
                    actual_chapter, para_index, safe_offset, quote_preview,
                    prefix_ctx, suffix_ctx, f_ch, f_p, f_o,
                    json.dumps(ranges), json.dumps(spans), ratio, now,
                ),
            )
        else:
            cur_rev = int(existing["revision"])
            if expected_revision is not None and expected_revision != cur_rev:
                raise Conflict(
                    "其他设备已更新阅读位置，已保留最新进度",
                    detail={"current_revision": cur_rev, "current": _progress_row_to_dict(existing)},
                )
            prev_f = (int(existing["furthest_chapter_index"]), int(existing["furthest_para_index"]), int(existing["furthest_char_offset"]))
            ranges, spans, ratio, (f_ch, f_p, f_o) = _merge_progress_read_state(
                conn, ver_id, total_paras,
                existing_ranges=parse_read_ranges(existing["read_ranges_json"]),
                existing_spans=parse_read_spans(existing["read_spans_json"]),
                prev_furthest=prev_f,
                para_index=para_index, read_start_para=read_start_para, read_end_para=read_end_para,
                read_ranges=read_ranges, read_spans=read_spans, mark_read=mark_read,
            )
            conn.execute(
                """
                UPDATE reading_progress
                SET version_id = ?, chapter_index = ?, para_index = ?, char_offset = ?,
                    quote_preview = ?, prefix_context = ?, suffix_context = ?, anchor_status = 'exact',
                    furthest_chapter_index = ?, furthest_para_index = ?, furthest_char_offset = ?,
                    read_ranges_json = ?, read_spans_json = ?, progress_ratio = ?, revision = revision + 1, updated_at = ?
                WHERE id = ?
                """,
                (
                    ver_id, actual_chapter, para_index, safe_offset, quote_preview,
                    prefix_ctx, suffix_ctx, f_ch, f_p, f_o,
                    json.dumps(ranges), json.dumps(spans), ratio, now, existing["id"],
                ),
            )
        if reader.kind == "user" and mark_read:
            conn.execute(
                "UPDATE reading_books SET owner_status = CASE WHEN owner_status = 'want_to_read' THEN 'reading' ELSE owner_status END, updated_at = ? WHERE id = ?",
                (now, space["book_id"]),
            )
        if reader.kind == "persona":
            check_and_mark_arrival(conn, space_id, reader, para_index, safe_offset)
        updated = conn.execute(
            "SELECT * FROM reading_progress WHERE space_id = ? AND reader_kind = ? AND reader_id = ?",
            (space_id, reader.kind, reader.reader_id),
        ).fetchone()
        out = _progress_row_to_dict(updated) or {}
        return (persona_flt.sanitize_progress(out) or {}) if persona_flt is not None else out


def preview_partner_position(settings: Settings, space_id: str, reader: ReaderIdentity) -> dict[str, Any]:
    """只读预览对方位置，绝不自动修改本人或对方进度。"""
    with closing(connect(settings.db_path)) as conn:
        space = assert_space_access(conn, space_id, reader)
        partner_kind = "persona" if reader.kind == "user" else "user"
        partner = conn.execute(
            "SELECT * FROM reading_progress WHERE space_id = ? AND reader_kind = ? ORDER BY updated_at DESC LIMIT 1",
            (space_id, partner_kind),
        ).fetchone()
        if partner is None:
            return {"available": False, "partner": None, "chapter_title": "", "snippet": ""}
        ch = conn.execute(
            "SELECT chapter_index, title, paragraph_start, paragraph_count, char_count "
            "FROM reading_chapters WHERE version_id = ? AND chapter_index = ?",
            (space["current_version_id"], partner["chapter_index"]),
        ).fetchone()
        prow = conn.execute(
            "SELECT text FROM reading_paragraphs WHERE version_id = ? AND para_index = ?",
            (space["current_version_id"], partner["para_index"]),
        ).fetchone()
        partner_dict = _progress_row_to_dict(partner)
        if reader.kind == "persona":
            flt = ReadableMaterialFilter.for_persona(conn, space_id, reader.reader_id)
            ch_title = str(flt.filter_chapter_meta(dict(ch))["title"]) if ch else ""
            clipped = flt.clip_paragraph(int(partner["para_index"]), str(prow["text"] or ""))[0] if prow else ""
            return {
                "available": True,
                "partner": flt.sanitize_progress(partner_dict),
                "chapter_title": ch_title,
                "snippet": clipped[:160],
            }
        return {
            "available": True,
            "partner": partner_dict,
            "chapter_title": str(ch["title"]) if ch else "",
            "snippet": str(prow["text"])[:160] if prow else str(partner["quote_preview"]),
        }
