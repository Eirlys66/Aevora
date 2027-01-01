"""沿途书店。未核实的网址仅作为书单文字存储，绝不进入网络请求。"""
from __future__ import annotations

import hashlib
import re
import shutil
from contextlib import closing

from ..clock import utcnow_iso
from ..config import Settings, effective_reading_dir
from ..db import connect, tx
from ..errors import Conflict, Forbidden, InvalidRequest, NotFound
from ..ids import new_id
from . import reading_autonomy_policy, reading_import, reading_bookshop_source as source, reading_spaces
from .reading_door import assert_door_open_for_persona
from .reading_library import _book_summary_row


def _check_persona(conn, persona_id: str) -> None:
    if not conn.execute("SELECT 1 FROM daily_personas WHERE id=?", (persona_id,)).fetchone():
        raise NotFound("请先选择收书的伙伴")


def _check_tool_access(conn, settings, persona_id, autonomy_ctx):
    door = assert_door_open_for_persona(conn)
    reading_autonomy_policy.enforce_autonomous_tool_access(
        settings, persona_id, space_id=None, action_kind="bookshop",
        autonomy_ctx=autonomy_ctx, connection=conn,
    )
    return door


def search_books(settings: Settings, persona_id: str, args: dict, *, autonomy_ctx=None) -> dict:
    """按已接入开放书源动态检索作品，仅返回精简元数据，不触发下载或阅读。"""
    allowed = {"query", "source", "search_mode", "page", "limit"}
    if set(args) - allowed:
        raise InvalidRequest("检索参数仅支持 query、source、search_mode、page、limit")
    query = str(args.get("query") or "").strip()
    if "://" in query or query.startswith("//"):
        raise InvalidRequest("请输入书名、作者或关键词；未接入网址请用 reading_leave_wish 留书单")
    src_id = str(args.get("source") or source.SOURCE).strip() or source.SOURCE
    search_mode = str(args.get("search_mode") or "all").strip().lower()
    if search_mode not in {"all", "title", "author"}:
        raise InvalidRequest("search_mode 仅支持 all、title 或 author")
    try:
        page = int(args.get("page", 1))
        limit = int(args.get("limit", 6))
    except (TypeError, ValueError) as exc:
        raise InvalidRequest("page 和 limit 必须是整数") from exc
    with closing(connect(settings.db_path)) as conn:
        _check_persona(conn, persona_id)
        _check_tool_access(conn, settings, persona_id, autonomy_ctx)
    return source.search_books(src_id, query, search_mode=search_mode, page=page, limit=limit)


def recommend(settings: Settings, persona_id: str, args: dict, *, autonomy_ctx=None) -> dict:
    """推荐只是文字留言，不关联未授权书籍，也不允许指定其他收发人。"""
    limits = {"title": 200, "author": 160, "reason": 600}
    if any(k not in limits or not isinstance(v, str) or len(v) > limits[k] for k, v in args.items()):
        raise InvalidRequest("请只填写书名、作者和简短理由")
    fields = {k: args.get(k, "").strip() for k in limits}
    with closing(connect(settings.db_path)) as conn, tx(conn):
        _check_persona(conn, persona_id)
        _check_tool_access(conn, settings, persona_id, autonomy_ctx)
        if conn.execute(
            """SELECT 1 FROM reading_recommendations WHERE from_kind='persona' AND from_id=?
               AND to_kind='user' AND to_id=? AND title=? AND author=? AND reason=?""",
            (persona_id, settings.owner_id, fields["title"], fields["author"], fields["reason"]),
        ).fetchone():
            return {"status": "already_recommended"}
        reading_spaces.insert_recommendation_tx(
            conn, **fields, book_id=None, from_kind="persona", from_id=persona_id,
            to_kind="user", to_id=settings.owner_id,
        )
    return {"status": "recommended"}


def _received_recommendations(conn, owner_id, persona_id, as_persona):
    direction = ("user", owner_id, "persona", persona_id) if as_persona else ("persona", persona_id, "user", owner_id)
    rows = conn.execute(
        """SELECT title,author,reason,created_at FROM reading_recommendations r
           WHERE from_kind=? AND from_id=? AND to_kind=? AND to_id=? AND status!='dismissed'
             AND (r.book_id IS NULL OR (
                 EXISTS (SELECT 1 FROM reading_books b WHERE b.id=r.book_id AND b.deleted_at IS NULL)
                 AND NOT EXISTS (SELECT 1 FROM reading_spaces s WHERE s.book_id=r.book_id AND s.persona_id=?
                                 AND (s.status!='active' OR s.persona_access_allowed=0))))
           ORDER BY created_at DESC,rowid DESC LIMIT 20""", (*direction, persona_id),
    )
    return [dict(row) for row in rows]


def _attach_journeys(conn, persona_id, recent):
    """仅给用户展示这批入架书的真实事件，不把阅读活动附送给人格。"""
    if not recent:
        return
    by_space = {book["space_id"]: book for book in recent}
    marks = ",".join("?" for _ in by_space)
    rows = conn.execute(
        f"""SELECT s.id,
              (SELECT MIN(w.created_at) FROM reading_bookshop w WHERE w.book_id=s.book_id
               AND w.persona_id=s.persona_id AND w.source='local'
               AND (w.title!='' OR w.author!='' OR w.edition!='' OR w.reason!='' OR w.url_hint!='')) AS wished_at,
              (SELECT MIN(i.accepted_at) FROM reading_invitations i
               WHERE i.space_id=s.id AND i.persona_id=s.persona_id AND i.book_id=s.book_id) AS accepted_at,
              (SELECT MIN(o.first_opened_at) FROM reading_opened_chapters o
               WHERE s.space_kind='coread' AND o.space_id=s.id AND o.book_id=s.book_id) AS opened_at
            FROM reading_spaces s WHERE s.persona_id=? AND s.id IN ({marks})""",
        (persona_id, *by_space),
    )
    for row in rows:
        by_space[row["id"]]["journey"] = {k: row[k] for k in ("wished_at", "accepted_at", "opened_at")}


def _fulfilled_wishes(conn, persona_id: str, *, as_persona: bool) -> list[dict]:
    rows = conn.execute(
        """SELECT r.id, r.title, r.author, r.edition, r.reason, r.url_hint, r.created_at, r.received_at,
                  r.book_id, r.source, b.title AS book_title, b.author AS book_author, b.deleted_at,
                  s.id AS space_id, s.status AS space_status, s.persona_access_allowed
           FROM reading_bookshop r
           LEFT JOIN reading_books b ON b.id = r.book_id
           LEFT JOIN reading_spaces s ON s.book_id = b.id AND s.persona_id = r.persona_id
           WHERE r.persona_id = ? AND r.received_at IS NOT NULL
             AND (r.id LIKE 'rwish_%' OR r.reason != '' OR r.url_hint != '')
           ORDER BY r.received_at DESC, r.rowid DESC LIMIT ?""",
        (persona_id, 20 if as_persona else -1),
    ).fetchall()
    out: list[dict] = []
    for row in rows:
        can_open = bool(
            row["book_id"] and row["deleted_at"] is None
            and row["space_id"] and row["space_status"] == "active"
            and row["persona_access_allowed"]
        )
        out.append({
            "id": row["id"], "title": row["title"], "author": row["author"],
            "edition": row["edition"], "reason": row["reason"], "url_hint": row["url_hint"],
            "created_at": row["created_at"], "received_at": row["received_at"],
            "book_id": row["book_id"], "book_title": row["book_title"] or "",
            "book_author": row["book_author"] or "", "source": row["source"],
            "source_name": source.source_display_name(row["source"]),
            "can_open": can_open, "space_id": row["space_id"] if can_open else None,
        })
    return out


def overview(settings: Settings, persona_id: str, *, as_persona: bool = False, autonomy_ctx=None) -> dict:
    with closing(connect(settings.db_path)) as conn:
        _check_persona(conn, persona_id)
        if as_persona:
            _check_tool_access(conn, settings, persona_id, autonomy_ctx)
        wishes = conn.execute(
            """SELECT id,title,author,edition,reason,url_hint,created_at FROM reading_bookshop
               WHERE persona_id=? AND received_at IS NULL ORDER BY created_at DESC,rowid DESC LIMIT ?""",
            (persona_id, 20 if as_persona else -1),
        ).fetchall()
        # 同秒补关联旧书单时，书单 rowid 更小，仍应展示最初取书的固定版本。
        recent = conn.execute(
            """SELECT b.id AS book_id,b.title,b.author,s.id AS space_id,r.source,r.work_id,r.edition,
                      r.received_at
               FROM reading_bookshop r JOIN reading_books b ON b.id=r.book_id
               JOIN reading_spaces s ON s.book_id=b.id AND s.persona_id=r.persona_id
               WHERE r.persona_id=? AND b.deleted_at IS NULL AND s.status='active' AND s.persona_access_allowed=1
                 AND r.rowid=(SELECT original.rowid FROM reading_bookshop original WHERE original.book_id=b.id
                              ORDER BY original.received_at,original.work_id!='' DESC,original.rowid LIMIT 1)
               ORDER BY r.received_at DESC, r.rowid DESC LIMIT 20""",
            (persona_id,),
        ).fetchall()
        arrivals = [{**dict(r), "source_name": source.source_display_name(r["source"]), "can_open": True} for r in recent]
        if not as_persona:
            _attach_journeys(conn, persona_id, arrivals)
        fulfilled_wishes = _fulfilled_wishes(conn, persona_id, as_persona=as_persona)
        recommendations = _received_recommendations(conn, settings.owner_id, persona_id, as_persona)
    return {
        "wishes": [dict(w) for w in wishes],
        "fulfilled_wishes": fulfilled_wishes,
        "recommendations": recommendations,
        "recent": arrivals,
        "sources": source.list_sources_info(),
        "catalog": source.list_sample_catalog(),
    }


def leave_wish(settings: Settings, persona_id: str, args: dict, *, autonomy_ctx=None) -> dict:
    allowed = {"title", "author", "edition", "found_via", "reason", "url_hint"}
    if set(args) - allowed:
        raise InvalidRequest("书单参数仅支持 title、author、edition、found_via、reason、url_hint")
    limits = {"title": 200, "author": 160, "edition": 300, "reason": 1000, "url_hint": 2048}
    found_via = str(args.get("found_via") or "").strip()
    if len(found_via) > 160:
        raise InvalidRequest("发现来源过长，请精简后再留")
    fields = {key: str(args.get(key) or "").strip() for key in limits}
    if found_via:
        fields["edition"] = f"{fields['edition']} · {found_via}" if fields["edition"] else found_via
    if not any(fields.values()):
        raise InvalidRequest("留下一句话或一条书籍线索就好")
    if any(len(value) > limits[key] for key, value in fields.items()):
        raise InvalidRequest("书单内容过长，请精简后再留")
    now = utcnow_iso()
    with closing(connect(settings.db_path)) as conn, tx(conn):
        _check_persona(conn, persona_id)
        _check_tool_access(conn, settings, persona_id, autonomy_ctx)
        row = conn.execute(
            """SELECT id FROM reading_bookshop WHERE persona_id=? AND received_at IS NULL
               AND title=? AND author=? AND edition=? AND reason=? AND url_hint=?""",
            (persona_id, *fields.values()),
        ).fetchone()
        if row:
            return {"wish_id": row["id"], "status": "already_listed"}
        wid = new_id("rwish")
        conn.execute(
            """INSERT INTO reading_bookshop(id,persona_id,title,author,edition,reason,url_hint,created_at)
               VALUES(?,?,?,?,?,?,?,?)""", (wid, persona_id, *fields.values(), now),
        )
    return {"wish_id": wid, "status": "listed"}


def _existing(conn, persona_id: str, *, sha: str = "", source_id: str = "", work_id: str = "", alt_work_id: str = ""):
    row = conn.execute(
        """SELECT b.*,s.id AS space_id,s.status AS space_status,s.persona_access_allowed,r.source AS shop_source,r.work_id AS shop_work_id,r.edition AS shop_edition
           FROM reading_bookshop r JOIN reading_books b ON b.id=r.book_id
           JOIN reading_spaces s ON s.book_id=b.id AND s.persona_id=r.persona_id
           WHERE r.persona_id=? AND (
               (? != '' AND b.source_sha256=?)
               OR (? != '' AND r.source=? AND r.work_id IN (?, ?))
           )
           ORDER BY b.deleted_at IS NULL DESC LIMIT 1""",
        (persona_id, sha, sha, work_id, source_id or source.SOURCE, work_id, alt_work_id or work_id),
    ).fetchone()
    if row and (row["deleted_at"] or row["space_status"] != "active" or not row["persona_access_allowed"]):
        raise Forbidden("这本书已移入回收站或权限已撤销，不能自动重新入架")
    return row


def _record_arrival(conn, persona_id, book_id, source_id, work_id, edition, wish_id, now):
    if wish_id:
        updated = conn.execute(
            """UPDATE reading_bookshop SET book_id=?,source='local',received_at=?
               WHERE id=? AND persona_id=? AND received_at IS NULL""", (book_id, now, wish_id, persona_id),
        )
        if not updated.rowcount:
            raise Conflict("这条书单已带回，或不属于所选伙伴")
    else:
        src_val = (source_id or source.SOURCE) if work_id else "local"
        conn.execute(
            """INSERT INTO reading_bookshop(id,persona_id,book_id,source,work_id,edition,created_at,received_at)
               VALUES(?,?,?,?,?,?,?,?)""",
            (new_id("rshop"), persona_id, book_id, src_val, work_id, edition, now, now),
        )


def _result(conn, row, *, reused: bool, for_tool: bool, meta: dict | None = None):
    status = "reused" if reused else "created"
    if for_tool:
        out = {"status": status, "book_id": row["id"], "space_id": row["space_id"], "title": row["title"]}
        if meta:
            out.update({k: v for k, v in meta.items() if v is not None})
        return out
    book = conn.execute("SELECT * FROM reading_books WHERE id=?", (row["id"],)).fetchone()
    return {"status": status, "book": _book_summary_row(conn, book)}


def bring_book(
    settings: Settings, persona_id: str, *, filename: str, raw: bytes, wish_id: str = "",
    source_id: str = "", work_id: str = "", alt_work_id: str = "", edition: str = "",
    lock_version: int | None = None, autonomy_ctx=None, title=None, author=None, category=None,
    tags=None, description=None, encoding=None, chapter_pattern=None,
) -> dict:
    """先解析，后在同一事务中核对收书人、去重、入架并关联书单。"""
    clean_name, ext, fmt, fallback = reading_import._validate_upload_payload(filename, raw)
    parsed = reading_import._parse_book_payload(fmt, raw, fallback, encoding, chapter_pattern)
    sha = hashlib.sha256(raw).hexdigest()
    book_id, version_id = new_id("rbk"), new_id("rver")
    root = effective_reading_dir(settings)
    rel = f"books/{book_id}/source_{sha[:16]}{ext}"
    stored = False
    meta = {"source": source_id or source.SOURCE, "work_id": work_id, "author": author or "", "edition": edition} if work_id else None
    try:
        reading_import._write_atomic(root, rel, raw)
        resources = reading_import._persist_parsed_files(root, book_id, version_id, parsed)
        now = utcnow_iso()
        with closing(connect(settings.db_path)) as conn, tx(conn):
            _check_persona(conn, persona_id)
            if work_id and _check_tool_access(conn, settings, persona_id, autonomy_ctx)["lock_version"] != lock_version:
                raise Forbidden("取书期间读书室门锁已变更")
            existing = _existing(conn, persona_id, sha=sha, source_id=source_id, work_id=work_id, alt_work_id=alt_work_id)
            if existing:
                if wish_id:
                    _record_arrival(conn, persona_id, existing["id"], "", "", "", wish_id, now)
                reuse_meta = {"source": existing["shop_source"], "work_id": existing["shop_work_id"], "author": existing["author"] or "", "edition": existing["shop_edition"] or ""} if work_id else None
                return _result(conn, existing, reused=True, for_tool=bool(work_id), meta=reuse_meta)
            reading_import.insert_new_book_tx(
                conn, book_id=book_id, version_id=version_id, parsed=parsed, sha=sha,
                clean_name=clean_name, fmt=fmt, source_rel=rel, fallback_title=fallback, title=title,
                author=author, description=description, category=category, tags=tags,
                resources=resources, now=now, shelf_persona_id=persona_id,
            )
            _record_arrival(conn, persona_id, book_id, source_id, work_id, edition, wish_id, now)
            space_id = conn.execute("SELECT id FROM reading_spaces WHERE book_id=?", (book_id,)).fetchone()[0]
            row = {"id": book_id, "title": title or parsed.title or fallback, "space_id": space_id}
            result = _result(conn, row, reused=False, for_tool=bool(work_id), meta=meta)
        stored = True
        return result
    finally:
        if not stored:
            # Only this attempt's fresh server-generated directory, never the existing book.
            shutil.rmtree(root / "books" / book_id, ignore_errors=True)


def fetch_work(settings: Settings, persona_id: str, args: dict, *, autonomy_ctx=None) -> dict:
    if set(args) - {"source", "work_id"}:
        raise InvalidRequest("下载工具只接受 source 和 work_id，不接受任意网址")
    src_id = str(args.get("source") or "").strip()
    raw_work_id = str(args.get("work_id") or "").strip()
    canonical_id = source.normalize_work_id(src_id, raw_work_id)
    with closing(connect(settings.db_path)) as conn:
        _check_persona(conn, persona_id)
        door = _check_tool_access(conn, settings, persona_id, autonomy_ctx)
        existing = _existing(conn, persona_id, source_id=src_id, work_id=canonical_id, alt_work_id=raw_work_id)
        if existing:
            meta = {"source": existing["shop_source"], "work_id": existing["shop_work_id"], "author": existing["author"] or "", "edition": existing["shop_edition"] or ""}
            return _result(conn, existing, reused=True, for_tool=True, meta=meta)
    fetched = source.fetch_work(src_id, canonical_id)
    ext = "epub" if fetched.get("format") == "epub" else "txt"
    safe_title = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', "_", str(fetched["title"])).strip(" ._")[:120] or "book"
    return bring_book(
        settings, persona_id, filename=f"{safe_title}.{ext}", raw=fetched["raw_bytes"],
        title=fetched["title"], author=fetched["author"], description=fetched["attribution"],
        encoding="utf-8" if ext == "txt" else None,
        source_id=fetched["source"], work_id=fetched["work_id"], alt_work_id=raw_work_id,
        edition=fetched["edition_label"], lock_version=door["lock_version"], autonomy_ctx=autonomy_ctx,
    )
