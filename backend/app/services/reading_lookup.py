"""伙伴主动翻查和本回合首次续读提示。只投影同一读快照中可用的材料。"""
from __future__ import annotations

import json
from contextlib import closing
from itertools import islice

from ..db import connect
from ..errors import InvalidRequest
from .reading_derived_guard import is_derived_readable_for_persona, is_fact_readable_for_persona
from .reading_filter import ReadableMaterialFilter
from .reading_resume import PERSONA_RESUME_CHARS

QUERY_FIELDS = {
    "chapter_from": {"type": "integer", "minimum": 0},
    "chapter_to": {"type": "integer", "minimum": 0},
    "person": {"type": "string", "minLength": 1, "maxLength": 100},
    "keyword": {"type": "string", "minLength": 1, "maxLength": 100},
    "offset": {"type": "integer", "minimum": 0},
}


def scope(flt):
    return flt.persona_id, flt.space_id, flt.version_id, flt.round_number


def _bounds(args):
    for k in QUERY_FIELDS.keys() & args.keys():
        value = args[k]
        if k in {"person", "keyword"}:
            if not isinstance(value, str) or not value.strip() or len(value) > 100:
                raise InvalidRequest("请输入 1 至 100 字的人物或关键词")
        elif type(value) is not int or not 0 <= value <= 2**31 - 1:
            raise InvalidRequest("章节和偏移须为非负整数")
    lo, hi = args.get("chapter_from", 0), args.get("chapter_to", 2**31 - 1)
    if lo > hi:
        raise InvalidRequest("章节范围起点不可大于终点")
    return lo, hi


def _item(kind, row, chapter, para, char, text, **extra):
    return {"kind": kind, "id": row["id"], "chapter_index": chapter,
            "para_index": para, "char_offset": char, "text": text, **extra}


def _facts(conn, flt, params, person):
    rows = conn.execute(
        """SELECT f.* FROM reading_fact_versions f JOIN reading_paragraphs p
             ON p.version_id=f.version_id AND p.para_index=f.known_at_para AND p.chapter_index=f.known_at_chapter
           WHERE f.space_id=? AND f.version_id=? AND f.round_number=? AND f.deleted_at IS NULL
             AND f.known_at_chapter BETWEEN ? AND ?
           ORDER BY f.known_at_chapter DESC,f.known_at_para DESC,f.known_at_char DESC,f.fact_version DESC,f.id""",
        params,
    )
    seen = set()
    for r in rows:
        key = (r["entity_name"], r["fact_key"])
        if key in seen or person not in key[0].casefold() or not is_fact_readable_for_persona(conn, flt, dict(r)):
            continue
        seen.add(key)
        yield _item("fact", r, r["known_at_chapter"], r["known_at_para"], r["known_at_char"],
                    f"{key[0]} · {key[1]} · {r['fact_value']}", fact_version=r["fact_version"])


def _discussion(conn, flt, params, *, pending=False):
    rows = conn.execute(
        """SELECT a.id,a.body,a.highlight_id,a.author_kind,a.reply_state,a.pending_for_persona_id,
                  h.chapter_index,h.start_para_index,h.start_char_offset,h.end_para_index,h.end_char_offset
           FROM reading_annotations a JOIN reading_highlights h ON h.id=a.highlight_id
           WHERE h.space_id=? AND h.version_id=? AND h.round_number=? AND h.chapter_index BETWEEN ? AND ?
             AND h.deleted_at IS NULL AND h.anchor_status!='unmatched' AND a.deleted_at IS NULL
             AND h.book_id=a.book_id AND h.space_id=a.space_id AND h.round_number=a.round_number
             AND h.visibility='space' AND a.visibility='space'
           ORDER BY a.created_at DESC,a.id""", params,
    )
    for row in rows:
        if pending and (row["reply_state"] != "pending_partner" or row["pending_for_persona_id"] != flt.persona_id):
            continue
        if not flt.is_span_fully_readable(row["start_para_index"], row["start_char_offset"],
                                         row["end_para_index"], row["end_char_offset"]):
            continue
        yield _item("discussion", row, row["chapter_index"], row["start_para_index"], row["start_char_offset"],
                    row["body"], highlight_id=row["highlight_id"], author_kind=row["author_kind"],
                    reply_state=row["reply_state"])


def _journals(conn, flt, params):
    for r in conn.execute(
        """SELECT * FROM reading_journals WHERE space_id=? AND version_id=? AND round_number=?
           AND deleted_at IS NULL AND (anchor_chapter_index BETWEEN ? AND ? OR anchor_chapter_index IS NULL)
           AND (visibility='space' OR (author_kind='persona' AND author_id=?))
           ORDER BY created_at DESC,id""", (*params, flt.persona_id),
    ):
        ch = r["anchor_chapter_index"]
        if ch is None and params[-2:] != (0, 2**31 - 1):
            continue
        if flt.cap_pos and r["anchor_para_index"] is None:
            continue
        if not is_derived_readable_for_persona(conn, flt, dict(r), kind="journal"):
            continue
        yield _item("journal", r, ch, r["anchor_para_index"], r["anchor_char_offset"],
                    f"{r['title']} {r['body']}", author_kind=r["author_kind"], visibility=r["visibility"])


def _summaries(conn, flt, params):
    for kind, table, first, last in (
        ("chapter_summary", "reading_chapter_summaries", "chapter_index", "chapter_index"),
        ("annotation_digest", "reading_annotation_digests", "chapter_index", "chapter_index"),
        ("stage_summary", "reading_stage_summaries", "stage_start_chapter", "stage_end_chapter"),
    ):
        for row in conn.execute(
            f"SELECT * FROM {table} WHERE space_id=? AND version_id=? AND round_number=? "
            f"AND is_stale=0 AND {first}>=? AND {last}<=? ORDER BY {last} DESC,id", params,
        ):
            if not is_derived_readable_for_persona(conn, flt, dict(row), kind=kind):
                continue
            text = row["digest_text" if kind == "annotation_digest" else "summary_text"]
            yield _item(kind, row, row[last], row["covered_end_para"], row["covered_end_char"],
                        text, chapter_from=row[first])


def _matches(conn, flt, args):
    lo, hi = _bounds(args)
    params = (flt.space_id, flt.version_id, flt.round_number, lo, hi)
    person = args.get("person", "").strip().casefold()
    keyword = args.get("keyword", "").strip().casefold()
    sources = [_facts(conn, flt, params, person)]
    if not person:
        sources.extend((_discussion(conn, flt, params), _journals(conn, flt, params), _summaries(conn, flt, params)))
    for group in sources:
        for item in group:
            pos = item["text"].casefold().find(keyword)
            if pos >= 0:
                start = max(0, pos - 40)
                yield {**item, "text": item["text"][start:start+180]}


def lookup(settings, persona_id, space_id, args):
    _bounds(args)
    start = args.get("offset", 0)
    with closing(connect(settings.db_path)) as conn:
        conn.execute("BEGIN")
        flt = ReadableMaterialFilter.for_persona(conn, space_id, persona_id)
        page = {"space_id": space_id, "version_id": flt.version_id, "round_number": flt.round_number,
                "items": [], "next_offset": None}
        for item in islice(_matches(conn, flt, args), start, start + 6):
            items = page["items"]
            if len(items) == 5 or len(json.dumps({**page, "items": [*items, item]}, ensure_ascii=False)) + 12 > PERSONA_RESUME_CHARS:
                page["next_offset"] = start + len(items)
                break
            items.append(item)
        return page


def attach_hint(settings, persona_id, page, seen):
    """显式翻页不触发。只用已有衍生材料和问题，不额外返回正文。"""
    if seen is None or not page.get("resumed_from_saved_progress") or not page["paragraphs"]:
        return
    space = page["space"]
    key = (persona_id, space["space_id"], space["version"]["id"], space["current_round"])
    if key in seen:
        return
    with closing(connect(settings.db_path)) as conn:
        conn.execute("BEGIN")
        flt = ReadableMaterialFilter.for_persona(conn, space["space_id"], persona_id)
        if scope(flt) != key:
            return
        chapter = page["chapter"]["chapter_index"]
        params = (flt.space_id, flt.version_id, flt.round_number, 0, chapter)
        hint = {"tip": "从上次位置继续。可用 reading_get_context 查阅前情和未答原串。", "items": []}
        for group in (_discussion(conn, flt, params, pending=True), _journals(conn, flt, params),
                      _summaries(conn, flt, params)):
            row = next(group, None)
            if row:
                hint["items"].append({**row, "text": row["text"][:100]})
                if len(json.dumps(hint, ensure_ascii=False)) > 1000:
                    hint["items"].pop()
        page["resume_hint"] = hint
        seen.add(key)
