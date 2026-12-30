"""对已经过章节权限和等待书签过滤的段落应用章内游标与单次预算。"""
from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class ReadWindow:
    args: dict[str, Any]
    max_chars: int
    autonomous: bool

    def select(self, conn: sqlite3.Connection, chapter: dict[str, Any]) -> dict[str, Any]:
        space = chapter["space"]
        start, offset, resumed = _resolve_read_cursor(
            conn, space["space_id"], space["persona_id"], chapter["chapter"]["chapter_index"],
            space["version"]["id"], chapter["paragraphs"], self.args,
        )
        out = _slice_and_trim_chapter(chapter, start, offset, self.max_chars)
        if resumed:
            out["resumed_from_saved_progress"] = True
        if not self.autonomous:
            # 整章划线含 quote_text，不能借它夹带本页之外的原文。
            out["highlights"] = _page_highlights(out)
        return out


def _page_highlights(page: dict[str, Any]) -> list[dict[str, Any]]:
    if not page["paragraphs"]:
        return []
    start, end = page["read_start"], page["read_end"]
    return [
        h for h in page["highlights"]
        if (start["para_index"], start["char_offset"]) <= (h["start_para_index"], h["start_char_offset"])
        and (h["end_para_index"], h["end_char_offset"]) <= (end["para_index"], end["char_offset"])
    ]


def _resolve_read_cursor(
    conn: sqlite3.Connection,
    space_id: str,
    persona_id: str,
    ch_idx: int,
    ver_id: str,
    paragraphs: list[dict[str, Any]],
    args: dict[str, Any],
) -> tuple[int | None, int, bool]:
    if not paragraphs:
        return None, 0, False
    if args.get("start_para_index") is not None:
        return int(args["start_para_index"]), max(0, int(args.get("start_char_offset") or 0)), False
    if args.get("from_saved_progress") is False:
        return None, 0, False
    row = conn.execute(
        "SELECT version_id, chapter_index, para_index, char_offset "
        "FROM reading_progress WHERE space_id = ? AND reader_kind = 'persona' AND reader_id = ? "
        "ORDER BY updated_at DESC LIMIT 1",
        (space_id, persona_id),
    ).fetchone()
    if row is None or str(row["version_id"] or "") != ver_id or int(row["chapter_index"]) != ch_idx:
        return None, 0, False
    sp, sc = int(row["para_index"]), max(0, int(row["char_offset"] or 0))
    first = paragraphs[0]
    last = paragraphs[-1]
    start_pos = (int(first["para_index"]), int(first.get("slice_start_cp", 0)))
    end_pos = (int(last["para_index"]), int(last.get("slice_end_cp", len(str(last.get("text") or "")))))
    if start_pos < (sp, sc) < end_pos:
        return sp, sc, True
    return None, 0, False


def _slice_and_trim_chapter(
    res: dict[str, Any],
    start_para: int | None,
    start_char: int,
    max_chars: int,
) -> dict[str, Any]:
    kept: list[dict[str, Any]] = []
    remaining = max_chars
    more = False
    for pr in res["paragraphs"]:
        index = int(pr["para_index"])
        if start_para is not None and index < start_para:
            continue
        text = pr["text"]
        base = int(pr["slice_start_cp"])
        offset = max(0, start_char - base) if index == start_para else 0
        if offset >= len(text):
            continue
        if remaining == 0:
            more = True
            break
        piece = text[offset:offset + remaining]
        start = base + offset
        more = offset + len(piece) < len(text)
        kept.append({
            **pr, "text": piece, "char_count": len(piece),
            "slice_start_cp": start, "slice_end_cp": start + len(piece),
            "truncated": more or pr["truncated"],
        })
        remaining -= len(piece)
        if more:
            break
    out = {
        **res, "paragraphs": kept, "budget_truncated": more,
        "has_more_in_chapter": more, "next_cursor": None,
    }
    if kept:
        first, last = kept[0], kept[-1]
        out["read_start"] = {"para_index": first["para_index"], "char_offset": first["slice_start_cp"]}
        out["read_end"] = {"para_index": last["para_index"], "char_offset": last["slice_end_cp"]}
        if more:
            out["next_cursor"] = out["read_end"]
    return out
