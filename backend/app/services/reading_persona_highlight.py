"""列车读书室 A3：人格主动落笔服务（原句定位、同章限制、防重复、复用既有权限与划线落库）。"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from typing import Any

from ..config import Settings
from ..db import connect
from ..errors import Forbidden, InvalidRequest, NotFound
from . import reading_autonomy_policy, reading_highlights, reading_prefs
from .reading_filter import ReadableMaterialFilter
from .reading_permissions import assert_space_access, persona_reader

CROSS_CHAPTER_MSG = "单条划线仅支持在同一章节内（允许同章跨段），跨章节原句请拆成两条分别落笔"


def _escape_like(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _fetch_paras_by_ids(conn: sqlite3.Connection, ver_id: str, idxs: list[int]) -> list[dict[str, Any]]:
    if not idxs:
        return []
    marks = ",".join("?" for _ in idxs)
    rows = conn.execute(
        f"SELECT para_index, chapter_index, text FROM reading_paragraphs "
        f"WHERE version_id = ? AND para_index IN ({marks}) ORDER BY para_index ASC",
        [ver_id, *idxs],
    ).fetchall()
    return [dict(r) for r in rows]


def _load_candidate_paragraphs(
    conn: sqlite3.Connection,
    ver_id: str,
    flt: ReadableMaterialFilter,
    quote: str,
    *,
    chapter_index: int | None,
    para_index: int | None,
) -> list[dict[str, Any]]:
    line_count = quote.count("\n") + 1
    if para_index is not None:
        prow = conn.execute(
            "SELECT para_index, chapter_index, text FROM reading_paragraphs WHERE version_id = ? AND para_index = ?",
            (ver_id, para_index),
        ).fetchone()
        if prow is None:
            raise NotFound(f"段落不存在：{para_index}")
        p_ch = int(prow["chapter_index"])
        if chapter_index is not None and p_ch != chapter_index:
            raise InvalidRequest("指定的段落不属于该章节")
        if not flt.is_chapter_opened(p_ch) or (flt.cap_pos is not None and para_index > flt.cap_pos[0]):
            raise Forbidden("该段落超出当前允许阅读范围或位于等待书签之后")
        rows = conn.execute(
            "SELECT para_index, chapter_index, text FROM reading_paragraphs "
            "WHERE version_id = ? AND chapter_index = ? AND para_index >= ? AND para_index < ? "
            "ORDER BY para_index ASC",
            (ver_id, p_ch, para_index, para_index + line_count),
        ).fetchall()
        return [dict(r) for r in rows]

    if chapter_index is not None:
        crow = conn.execute(
            "SELECT chapter_index FROM reading_chapters WHERE version_id = ? AND chapter_index = ?",
            (ver_id, chapter_index),
        ).fetchone()
        if crow is None:
            raise NotFound(f"章节不存在：{chapter_index}")
        if not flt.is_chapter_opened(chapter_index):
            raise Forbidden("该章节尚未开放，无法在此落笔")
        rows = conn.execute(
            "SELECT para_index, chapter_index, text FROM reading_paragraphs "
            "WHERE version_id = ? AND chapter_index = ? ORDER BY para_index ASC",
            (ver_id, chapter_index),
        ).fetchall()
        return [dict(r) for r in rows]

    if not flt.unrestricted:
        if not flt.opened_chapters:
            raise Forbidden("当前尚无已开放章节，无法落笔")
        chs = sorted(flt.opened_chapters)
        marks = ",".join("?" for _ in chs)
        rows = conn.execute(
            f"SELECT para_index, chapter_index, text FROM reading_paragraphs "
            f"WHERE version_id = ? AND chapter_index IN ({marks}) ORDER BY para_index ASC",
            [ver_id, *chs],
        ).fetchall()
        return [dict(r) for r in rows]

    first_line = quote.split("\n", 1)[0]
    hits = conn.execute(
        "SELECT para_index, chapter_index FROM reading_paragraphs "
        "WHERE version_id = ? AND text LIKE ? ESCAPE '\\' ORDER BY para_index ASC LIMIT 50",
        (ver_id, f"%{_escape_like(first_line)}%"),
    ).fetchall()
    if line_count == 1:
        return _fetch_paras_by_ids(conn, ver_id, [int(r["para_index"]) for r in hits])
    if not hits:
        return []
    seen: set[int] = set()
    for r in hits:
        base = int(r["para_index"])
        seen.update(range(base, base + line_count))
    return _fetch_paras_by_ids(conn, ver_id, sorted(seen))


def _build_blocks(
    paras: list[dict[str, Any]],
    flt: ReadableMaterialFilter,
    *,
    same_chapter_only: bool = True,
) -> tuple[list[tuple[str, list[tuple[int, int, int, int, int]]]], bool]:
    blocks: list[tuple[str, list[tuple[int, int, int, int, int]]]] = []
    cur_parts: list[str] = []
    cur_map: list[tuple[int, int, int, int, int]] = []
    cursor = 0
    prev_p: int | None = None
    prev_ch: int | None = None
    prev_trunc = False
    had_truncated = False

    def flush() -> None:
        nonlocal cur_parts, cur_map, cursor
        if cur_parts:
            blocks.append(("".join(cur_parts), cur_map))
            cur_parts, cur_map, cursor = [], [], 0

    for p in paras:
        p_idx, ch_idx = int(p["para_index"]), int(p["chapter_index"])
        clipped, s_cp, _e_cp, trunc = flt.clip_paragraph(p_idx, str(p.get("text") or ""))
        if trunc:
            had_truncated = True
        if not clipped:
            flush()
            prev_p, prev_ch, prev_trunc = None, None, False
            continue
        can_join = (
            prev_p is not None and p_idx == prev_p + 1 and not prev_trunc and s_cp == 0
            and (not same_chapter_only or ch_idx == prev_ch)
        )
        if cur_parts:
            if can_join:
                cur_parts.append("\n")
                cursor += 1
            else:
                flush()
        start = cursor
        end = start + len(clipped)
        cur_parts.append(clipped)
        cur_map.append((p_idx, s_cp, start, end, ch_idx))
        cursor = end
        prev_p, prev_ch, prev_trunc = p_idx, ch_idx, trunc
    flush()
    return blocks, had_truncated


def _match_quote_in_blocks(
    blocks: list[tuple[str, list[tuple[int, int, int, int, int]]]],
    quote: str,
    *,
    required_start_para: int | None = None,
) -> list[tuple[int, int, int, int, int]]:
    matches: list[tuple[int, int, int, int, int]] = []
    seen: set[tuple[int, int, int, int]] = set()
    q_len = len(quote)
    for text, seg_map in blocks:
        pos = 0
        while True:
            found = text.find(quote, pos)
            if found < 0:
                break
            end = found + q_len
            start_hit = next((m for m in seg_map if m[2] <= found < m[3]), None)
            end_hit = next((m for m in seg_map if m[2] < end <= m[3]), None)
            if start_hit and end_hit:
                sp, so = start_hit[0], start_hit[1] + (found - start_hit[2])
                ep, eo = end_hit[0], end_hit[1] + (end - end_hit[2])
                key = (sp, so, ep, eo)
                if (required_start_para is None or sp == required_start_para) and key not in seen:
                    seen.add(key)
                    matches.append((sp, so, ep, eo, start_hit[4]))
            pos = found + 1
    return matches


def _is_readable_cross_chapter_quote(
    conn: sqlite3.Connection,
    ver_id: str,
    flt: ReadableMaterialFilter,
    paras: list[dict[str, Any]],
    quote: str,
    *,
    para_index: int | None,
) -> bool:
    if "\n" not in quote:
        return False
    check_paras = paras
    if para_index is not None:
        line_count = quote.count("\n") + 1
        rows = conn.execute(
            "SELECT para_index, chapter_index, text FROM reading_paragraphs "
            "WHERE version_id = ? AND para_index >= ? AND para_index < ? ORDER BY para_index ASC",
            (ver_id, para_index, para_index + line_count),
        ).fetchall()
        check_paras = [dict(r) for r in rows if flt.is_chapter_opened(int(r["chapter_index"]))]
    cross_blocks, _ = _build_blocks(check_paras, flt, same_chapter_only=False)
    hits = _match_quote_in_blocks(cross_blocks, quote, required_start_para=para_index)
    by_p = {int(p["para_index"]): int(p["chapter_index"]) for p in check_paras}
    return any(by_p.get(sp) != by_p.get(ep) for sp, _so, ep, _eo, _ch in hits)


def locate_quote_in_readable_paragraphs(
    conn: sqlite3.Connection,
    space_id: str,
    persona_id: str,
    quote_text: str,
    *,
    chapter_index: int | None = None,
    para_index: int | None = None,
) -> dict[str, Any]:
    quote = str(quote_text or "").replace("\r\n", "\n").strip()
    if not quote:
        raise InvalidRequest("原句 quote_text 不能为空")
    space = assert_space_access(conn, space_id, persona_reader(persona_id))
    ver_id = str(space.get("current_version_id") or "")
    if not ver_id:
        raise InvalidRequest("书籍尚未解析就绪")
    flt = ReadableMaterialFilter.for_persona(conn, space_id, persona_id, for_user_sharing=False)

    paras = _load_candidate_paragraphs(
        conn, ver_id, flt, quote, chapter_index=chapter_index, para_index=para_index,
    )
    blocks, had_truncated = _build_blocks(paras, flt, same_chapter_only=True)
    matches = _match_quote_in_blocks(blocks, quote, required_start_para=para_index)

    if len(matches) == 0:
        if _is_readable_cross_chapter_quote(conn, ver_id, flt, paras, quote, para_index=para_index):
            raise InvalidRequest(CROSS_CHAPTER_MSG)
        raw_joined = "\n".join(str(p.get("text") or "") for p in paras)
        if had_truncated and quote in raw_joined:
            raise Forbidden("该原句位于等待书签之后，暂不可在此落笔")
        if para_index is not None:
            raise InvalidRequest(f"在第 {para_index} 段（及其同章后续段落）中未找到以该段开始的匹配原句，请核对 para_index 与原文")
        raise InvalidRequest("在当前可读正文中未找到完全匹配的原句，请直接摘录原文（不要改写），并可补充 chapter_index 或 para_index")
    if len(matches) > 1:
        locs = "、".join(dict.fromkeys(f"第{m[4]}章第{m[0]}段" for m in matches[:5]))
        raise InvalidRequest(f"该原句在当前可读范围内出现 {len(matches)} 处（如 {locs}），无法唯一定位，请补充 para_index 或提供更长的连续原文。")

    sp, so, ep, eo, ch_idx = matches[0]
    return {
        "book_id": str(space["book_id"]),
        "version_id": ver_id,
        "round_number": int(space["current_round"]),
        "chapter_index": ch_idx,
        "start_para_index": sp,
        "start_char_offset": so,
        "end_para_index": ep,
        "end_char_offset": eo,
    }


def _find_duplicate_persona_highlight(
    conn: sqlite3.Connection,
    space_id: str,
    persona_id: str,
    loc: dict[str, Any],
    *,
    style: str,
    visibility: str,
    is_excerpt: bool,
    note_text: str,
) -> dict[str, Any] | None:
    row = conn.execute(
        """
        SELECT * FROM reading_highlights
        WHERE space_id = ? AND version_id = ? AND round_number = ?
          AND author_kind = 'persona' AND author_id = ? AND deleted_at IS NULL
          AND start_para_index = ? AND start_char_offset = ?
          AND end_para_index = ? AND end_char_offset = ?
          AND style = ? AND visibility = ? AND is_excerpt = ? AND note_text = ?
        LIMIT 1
        """,
        (
            space_id, loc["version_id"], loc["round_number"], persona_id,
            loc["start_para_index"], loc["start_char_offset"],
            loc["end_para_index"], loc["end_char_offset"],
            style, visibility, int(is_excerpt), note_text,
        ),
    ).fetchone()
    if row is None:
        return None
    flt = ReadableMaterialFilter.for_persona(conn, space_id, persona_id, for_user_sharing=False)
    out = dict(row)
    out["is_excerpt"] = bool(out.get("is_excerpt"))
    return flt.sanitize_highlight(out)


def create_persona_highlight(
    settings: Settings,
    persona_id: str,
    space_id: str,
    args: dict[str, Any],
    autonomy_ctx: dict[str, Any] | None = None,
) -> dict[str, Any]:
    raw_ch = args.get("chapter_index")
    raw_p = args.get("para_index")
    ch_idx = int(raw_ch) if raw_ch is not None else None
    p_idx = int(raw_p) if raw_p is not None else None
    style = str(args.get("style") or "highlight")
    visibility = str(args.get("visibility") or "space")
    is_excerpt = bool(args.get("is_excerpt", False))
    note_text = str(args.get("note_text") or "").strip()[:2000]
    idemp_key = str(args["idempotency_key"]).strip()[:128] if args.get("idempotency_key") else None

    with closing(connect(settings.db_path)) as conn:
        loc = locate_quote_in_readable_paragraphs(
            conn, space_id, persona_id, str(args.get("quote_text") or ""),
            chapter_index=ch_idx, para_index=p_idx,
        )
        if not idemp_key:
            dup = _find_duplicate_persona_highlight(
                conn, space_id, persona_id, loc,
                style=style, visibility=visibility, is_excerpt=is_excerpt, note_text=note_text,
            )
            if dup is not None:
                return {"highlight": dup, "deduplicated": True}

    color_key = str(reading_prefs.get_preferences(settings, loc["book_id"]).get("persona_highlight_color") or "sage")
    hl = reading_highlights.create_highlight(
        settings, space_id, persona_reader(persona_id),
        {
            "style": style,
            "color_key": color_key,
            "visibility": visibility,
            "is_excerpt": is_excerpt,
            "note_text": note_text,
            "start_para_index": loc["start_para_index"],
            "start_char_offset": loc["start_char_offset"],
            "end_para_index": loc["end_para_index"],
            "end_char_offset": loc["end_char_offset"],
            "idempotency_key": idemp_key,
        },
    )
    reading_autonomy_policy.record_autonomous_usage(
        settings, persona_id, space_id=space_id, action_kind="create_highlight",
        chars_consumed=0, autonomy_ctx=autonomy_ctx,
        detail={"highlight_id": hl["id"], "visibility": visibility, "has_note": bool(note_text), "is_excerpt": is_excerpt},
    )
    return {"highlight": hl, "deduplicated": False}
