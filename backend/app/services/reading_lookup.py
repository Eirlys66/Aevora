"""伙伴主动翻查和本回合首次续读提示。只投影同一读快照中可用的材料。"""
from __future__ import annotations

import json
from contextlib import closing
from itertools import islice

from ..db import connect
from ..errors import InvalidRequest
from .reading_derived_guard import is_derived_readable_for_persona, is_fact_readable_for_persona
from .reading_filter import ReadableMaterialFilter

LOOKUP_MAX_CHARS = 6000
LOOKUP_PAGE_SIZE = 8
LOOKUP_SNIPPET_CHARS = 260
AUTO_HINT_MAX_CHARS = 1500
AUTO_HINT_SNIPPET_CHARS = 160
LOOKUP_KINDS = ("all", "bookmarks", "pending_questions")

QUERY_FIELDS = {
    "kind": {"type": "string", "enum": list(LOOKUP_KINDS)},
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
        if k == "kind":
            if value not in LOOKUP_KINDS:
                raise InvalidRequest("查阅类别仅支持 all、bookmarks 或 pending_questions")
        elif k in {"person", "keyword"}:
            if not isinstance(value, str) or not value.strip() or len(value) > 100:
                raise InvalidRequest("请输入 1 至 100 字的人物或关键词")
        elif type(value) is not int or not 0 <= value <= 2**31 - 1:
            raise InvalidRequest("章节和偏移须为非负整数")
    kind = args.get("kind") or "all"
    if kind in {"bookmarks", "pending_questions"} and "person" in args:
        raise InvalidRequest("按人物查阅仅支持书籍记忆中的人物与事件事实")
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


def _bookmarks(conn, flt, params):
    """按需分页查阅当前轮次/版本活跃书签；绝不返回 quote_preview。"""
    rows = conn.execute(
        """SELECT id,kind,status,proposer_kind,waiting_for_kind,chapter_index,para_index,char_offset,message
           FROM reading_bookmarks
           WHERE space_id=? AND version_id=? AND round_number=? AND chapter_index BETWEEN ? AND ?
             AND status IN ('active','partner_arrived','both_arrived')
           ORDER BY CASE WHEN kind='wait' THEN 0 ELSE 1 END,para_index ASC,char_offset ASC,created_at DESC,id ASC""",
        params,
    )
    for r in rows:
        if r["kind"] != "wait" and not flt.is_pos_readable(int(r["para_index"]), int(r["char_offset"]), inclusive_end=True):
            continue
        yield _item("bookmark", r, r["chapter_index"], r["para_index"], r["char_offset"],
                    str(r["message"] or ""), bookmark_kind=r["kind"], status=r["status"],
                    proposer_kind=r["proposer_kind"], waiting_for_kind=r["waiting_for_kind"])


def _discussion(conn, flt, params, *, pending=False):
    extra_sql = " AND a.reply_state='pending_partner' AND a.pending_for_persona_id=?" if pending else ""
    sql_params = (*params, flt.persona_id) if pending else params
    order_sql = "ORDER BY a.created_at ASC,a.id ASC" if pending else "ORDER BY a.created_at DESC,a.id"
    rows = conn.execute(
        f"""SELECT a.id,a.body,a.highlight_id,a.author_kind,a.reply_state,a.pending_for_persona_id,
                   h.chapter_index,h.start_para_index,h.start_char_offset,h.end_para_index,h.end_char_offset,
                   h.quote_text
            FROM reading_annotations a JOIN reading_highlights h ON h.id=a.highlight_id
            WHERE h.space_id=? AND h.version_id=? AND h.round_number=? AND h.chapter_index BETWEEN ? AND ?
              AND h.deleted_at IS NULL AND h.anchor_status!='unmatched' AND a.deleted_at IS NULL
              AND h.book_id=a.book_id AND h.space_id=a.space_id AND h.round_number=a.round_number
              AND h.visibility='space' AND a.visibility='space'{extra_sql}
            {order_sql}""",
        sql_params,
    )
    for row in rows:
        if pending and (row["reply_state"] != "pending_partner" or row["pending_for_persona_id"] != flt.persona_id):
            continue
        if not flt.is_span_fully_readable(row["start_para_index"], row["start_char_offset"],
                                         row["end_para_index"], row["end_char_offset"]):
            continue
        extra = {"highlight_id": row["highlight_id"], "author_kind": row["author_kind"], "reply_state": row["reply_state"]}
        if pending:
            quote = str(row["quote_text"] or "").strip()
            if quote:
                extra["quote_text"] = quote[:120]
        yield _item("discussion", row, row["chapter_index"], row["start_para_index"], row["start_char_offset"],
                    row["body"], **extra)


def _journals(conn, flt, params):
    for r in conn.execute(
        """SELECT * FROM reading_journals
           WHERE space_id=? AND version_id=? AND round_number=? AND deleted_at IS NULL
           AND (anchor_chapter_index BETWEEN ? AND ? OR anchor_chapter_index IS NULL)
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
    kind = args.get("kind") or "all"
    person = args.get("person", "").strip().casefold()
    keyword = args.get("keyword", "").strip().casefold()
    if kind == "bookmarks":
        sources = [_bookmarks(conn, flt, params)]
    elif kind == "pending_questions":
        sources = [_discussion(conn, flt, params, pending=True)]
    else:
        sources = [_facts(conn, flt, params, person)]
        if not person:
            sources.extend((_discussion(conn, flt, params), _journals(conn, flt, params), _summaries(conn, flt, params)))
    keep_full = kind in {"bookmarks", "pending_questions"}
    for group in sources:
        for item in group:
            pos = item["text"].casefold().find(keyword)
            if pos >= 0:
                if keep_full:
                    yield item
                else:
                    start = max(0, pos - 40)
                    yield {**item, "text": item["text"][start:start + LOOKUP_SNIPPET_CHARS]}


def _fit_oversized_item(page, item, next_offset):
    """极端单条记录超过整页 6000 字上限时，保留最长可容纳前缀并标记截断，避免空页死循环。"""
    raw = str(item.get("text") or "")
    lo, hi, best = 0, len(raw), 0
    while lo <= hi:
        mid = (lo + hi) // 2
        cand = {**item, "text": raw[:mid] + ("…" if mid < len(raw) else ""), "truncated": True, "full_chars": len(raw)}
        size = len(json.dumps({**page, "items": [cand], "next_offset": next_offset}, ensure_ascii=False, separators=(",", ":")))
        if size <= LOOKUP_MAX_CHARS:
            best = mid
            lo = mid + 1
        else:
            hi = mid - 1
    return {**item, "text": raw[:best] + ("…" if best < len(raw) else ""), "truncated": True, "full_chars": len(raw)}


def lookup(settings, persona_id, space_id, args):
    _bounds(args)
    start = args.get("offset", 0)
    with closing(connect(settings.db_path)) as conn:
        conn.execute("BEGIN")
        flt = ReadableMaterialFilter.for_persona(conn, space_id, persona_id)
        page = {"space_id": space_id, "version_id": flt.version_id, "round_number": flt.round_number,
                "items": [], "next_offset": None}
        for item in islice(_matches(conn, flt, args), start, start + LOOKUP_PAGE_SIZE + 1):
            items = page["items"]
            size_with_item = len(json.dumps({**page, "items": [*items, item]}, ensure_ascii=False, separators=(",", ":"))) + 16
            if len(items) == LOOKUP_PAGE_SIZE:
                page["next_offset"] = start + len(items)
                break
            if size_with_item > LOOKUP_MAX_CHARS:
                if items:
                    page["next_offset"] = start + len(items)
                    break
                items.append(_fit_oversized_item(page, item, start + 1))
                continue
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
                hint["items"].append({**row, "text": row["text"][:AUTO_HINT_SNIPPET_CHARS]})
                if len(json.dumps(hint, ensure_ascii=False, separators=(",", ":"))) > AUTO_HINT_MAX_CHARS:
                    hint["items"].pop()
        page["resume_hint"] = hint
        seen.add(key)
