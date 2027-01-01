"""列车读书室书籍导入、解析落盘、版本管理与重解析重定位服务。"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

from ..clock import utcnow_iso
from ..config import Settings, effective_reading_dir
from ..db import connect, tx
from ..errors import Forbidden, InvalidRequest, NotFound
from ..ids import new_id
from ..security import PathSecurityError, resolve_within
from .reading_anchors import relocate_progress_for_new_version, verify_or_relocate_anchor
from .reading_library import MAX_BOOK_FILE_BYTES, _book_summary_row, _parse_tags
from .reading_parser import ParsedBook, parse_epub_bytes, parse_txt_bytes
from .reading_spans import parse_read_ranges


def _write_atomic(root: Path, rel_path: str, data: bytes) -> str:
    try:
        dest = resolve_within(root, rel_path)
    except PathSecurityError as exc:
        raise InvalidRequest(f"存储路径非法：{exc}") from exc
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(f".{dest.name}.{os.getpid()}.tmp")
    with open(tmp, "wb") as fh:
        fh.write(data)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, dest)
    return rel_path


def _unlink_safe(root: Path, rel_path: str | None) -> None:
    if not rel_path:
        return
    try:
        path = resolve_within(root, rel_path)
    except PathSecurityError:
        return
    try:
        if path.is_file():
            path.unlink()
    except OSError:
        pass



def _persist_parsed_files(
    reading_root: Path,
    book_id: str,
    version_id: str,
    parsed: ParsedBook,
) -> tuple[list[dict[str, Any]], dict[str, str], str | None, str | None]:
    """在写事务外原子写入 EPUB 内联图片与封面，返回资源元数据列表。"""
    resources_meta: list[dict[str, Any]] = []
    href_to_res_id: dict[str, str] = {}
    cover_rel: str | None = None
    cover_mime: str | None = None

    ext_map = {"image/jpeg": ".jpg", "image/png": ".png", "image/gif": ".gif", "image/webp": ".webp"}
    for res in parsed.resources:
        res_id = new_id("rres")
        ext = ext_map.get(res.mime_type, ".bin")
        rel = f"books/{book_id}/versions/{version_id}/resources/{res_id}{ext}"
        _write_atomic(reading_root, rel, res.data)
        digest = hashlib.sha256(res.data).hexdigest()
        resources_meta.append({
            "id": res_id,
            "orig_href": res.orig_href,
            "mime_type": res.mime_type,
            "rel_path": rel,
            "byte_size": len(res.data),
            "sha256": digest,
        })
        href_to_res_id[res.orig_href] = res_id
        if parsed.cover_href and res.orig_href == parsed.cover_href:
            cover_rel = rel
            cover_mime = res.mime_type
    return resources_meta, href_to_res_id, cover_rel, cover_mime


def _insert_version_tx(
    conn: sqlite3.Connection,
    book_id: str,
    version_id: str,
    version_number: int,
    source_sha256: str,
    parsed: ParsedBook,
    resources_meta: list[dict[str, Any]],
    href_to_res_id: dict[str, str],
    now: str,
) -> tuple[list[dict[str, Any]], int, int, int]:
    toc: list[dict[str, Any]] = []
    all_paras: list[dict[str, Any]] = []
    chapter_rows: list[tuple[Any, ...]] = []
    para_rows: list[tuple[Any, ...]] = []
    para_cursor = 0
    total_chars = 0

    for ch_idx, ch in enumerate(parsed.chapters):
        ch_id = new_id("rch")
        ch_start = para_cursor
        ch_chars = 0
        for cp_idx, blk in enumerate(ch.blocks):
            text = blk.text or ""
            char_len = len(text)
            res_id = href_to_res_id.get(blk.resource_href) if blk.resource_href else None
            para_rows.append((
                new_id("rp"), version_id, ch_id, book_id, ch_idx,
                para_cursor, cp_idx, blk.block_type, text, char_len, res_id, blk.image_alt or "",
            ))
            all_paras.append({"para_index": para_cursor, "chapter_index": ch_idx, "text": text})
            ch_chars += char_len
            total_chars += char_len
            para_cursor += 1
        ch_count = para_cursor - ch_start
        chapter_rows.append((ch_id, version_id, book_id, ch_idx, ch.title, ch.href, ch_start, ch_count, ch_chars))
        toc.append({"chapter_index": ch_idx, "title": ch.title, "paragraph_start": ch_start, "paragraph_count": ch_count})

    opts = {"encoding": parsed.encoding, "chapter_pattern": parsed.chapter_pattern}
    conn.execute(
        """
        INSERT INTO reading_book_versions
            (id, book_id, version_number, source_sha256, parse_options_json,
             chapter_count, paragraph_count, total_chars, toc_json, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            version_id, book_id, version_number, source_sha256,
            json.dumps(opts, ensure_ascii=False), len(chapter_rows),
            len(para_rows), total_chars, json.dumps(toc, ensure_ascii=False), now,
        ),
    )
    conn.executemany(
        """
        INSERT INTO reading_chapters
            (id, version_id, book_id, chapter_index, title, href, paragraph_start, paragraph_count, char_count)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        chapter_rows,
    )
    conn.executemany(
        """
        INSERT INTO reading_paragraphs
            (id, version_id, chapter_id, book_id, chapter_index, para_index,
             chapter_para_index, block_type, text, char_count, resource_id, image_alt)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        para_rows,
    )
    for res in resources_meta:
        conn.execute(
            """
            INSERT INTO reading_resources
                (id, book_id, version_id, orig_href, mime_type, rel_path, byte_size, sha256, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                res["id"], book_id, version_id, res["orig_href"], res["mime_type"],
                res["rel_path"], res["byte_size"], res["sha256"], now,
            ),
        )
    return all_paras, len(chapter_rows), len(para_rows), total_chars


def _relocate_book_highlights_tx(
    conn: sqlite3.Connection,
    book_id: str,
    new_version_id: str,
    new_paras: list[dict[str, Any]],
    now: str,
) -> dict[str, int]:
    rows = conn.execute(
        "SELECT * FROM reading_highlights WHERE book_id = ? AND deleted_at IS NULL",
        (book_id,),
    ).fetchall()
    counts = {"exact": 0, "relocated": 0, "unmatched": 0}
    for r in rows:
        anchor = dict(r)
        res = verify_or_relocate_anchor(new_paras, anchor)
        status = res["status"]
        counts[status] += 1
        conn.execute(
            """
            UPDATE reading_highlights
            SET version_id = ?, chapter_index = ?, start_para_index = ?, start_char_offset = ?,
                end_para_index = ?, end_char_offset = ?, anchor_status = ?, updated_at = ?
            WHERE id = ?
            """,
            (
                new_version_id, res["chapter_index"], res["start_para_index"], res["start_char_offset"],
                res["end_para_index"], res["end_char_offset"], status, now, r["id"],
            ),
        )
    return counts


def _relocate_book_progress_tx(
    conn: sqlite3.Connection,
    book_id: str,
    old_version_id: str | None,
    new_version_id: str,
    new_paras: list[dict[str, Any]],
    now: str,
) -> dict[str, int]:
    """跨版本迁移该书下全部读者（用户与人格）的阅读进度与已读区间。"""
    old_paras_by_ver: dict[str, list[dict[str, Any]]] = {}
    rows = conn.execute("SELECT * FROM reading_progress WHERE book_id = ?", (book_id,)).fetchall()
    counts = {"exact": 0, "relocated": 0, "unmatched": 0, "dropped_read_paras": 0}
    for r in rows:
        prog = dict(r)
        src_ver = str(prog.get("version_id") or old_version_id or "")
        if src_ver not in old_paras_by_ver:
            old_paras_by_ver[src_ver] = [
                dict(p)
                for p in conn.execute(
                    "SELECT para_index, chapter_index, text FROM reading_paragraphs WHERE version_id = ? ORDER BY para_index ASC",
                    (src_ver,),
                ).fetchall()
            ]
        res = relocate_progress_for_new_version(old_paras_by_ver[src_ver], new_paras, prog)
        counts[res["status"]] += 1
        counts["dropped_read_paras"] += int(res["dropped_read_paras"])
        conn.execute(
            """
            UPDATE reading_progress
            SET version_id = ?, chapter_index = ?, para_index = ?, char_offset = ?,
                quote_preview = ?, prefix_context = ?, suffix_context = ?, anchor_status = ?,
                furthest_chapter_index = ?, furthest_para_index = ?, furthest_char_offset = ?,
                read_ranges_json = ?, read_spans_json = ?, progress_ratio = ?, revision = revision + 1, updated_at = ?
            WHERE id = ?
            """,
            (
                new_version_id, res["chapter_index"], res["para_index"], res["char_offset"],
                res["quote_preview"], res["prefix_context"], res["suffix_context"], res["status"],
                res["furthest_chapter_index"], res["furthest_para_index"], res["furthest_char_offset"],
                json.dumps(res["read_ranges"]), json.dumps(res.get("read_spans", [])), res["progress_ratio"], now, r["id"],
            ),
        )
    return counts


def _validate_upload_payload(filename: str, raw: bytes) -> tuple[str, str, str, str]:
    if not raw:
        raise InvalidRequest("文件内容为空")
    if len(raw) > MAX_BOOK_FILE_BYTES:
        raise InvalidRequest("书籍文件超过 40 MiB 上限")
    clean_name = Path(filename or "book.txt").name
    ext = Path(clean_name).suffix.lower()
    if ext == ".epub":
        fmt = "epub"
    elif ext == ".txt":
        fmt = "txt"
    else:
        raise InvalidRequest("目前仅支持导入 .epub 或 .txt 文件")
    fallback_title = Path(clean_name).stem or "未命名书籍"
    return clean_name, ext, fmt, fallback_title


def _parse_book_payload(
    fmt: str,
    raw: bytes,
    fallback_title: str,
    encoding: str | None,
    chapter_pattern: str | None,
) -> ParsedBook:
    if fmt == "epub":
        return parse_epub_bytes(raw, fallback_title=fallback_title)
    return parse_txt_bytes(raw, fallback_title=fallback_title, encoding=encoding, chapter_pattern=chapter_pattern)


def _record_failed_import_tx(
    conn: sqlite3.Connection,
    *,
    book_id: str,
    title: str | None,
    fallback_title: str,
    author: str | None,
    fmt: str,
    sha: str,
    clean_name: str,
    source_rel: str,
    category: str | None,
    tags: list[str] | None,
    description: str | None,
    error_text: str,
    encoding: str | None,
    chapter_pattern: str | None,
    now: str,
) -> dict[str, Any]:
    conn.execute(
        """
        INSERT INTO reading_books
            (id, title, author, format, source_sha256, source_filename, source_file_relpath,
             category, tags_json, description, import_status, import_error,
             txt_encoding, txt_chapter_pattern, visibility, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'failed', ?, ?, ?, 'private', ?, ?)
        """,
        (
            book_id, (title or fallback_title)[:200], (author or "")[:160], fmt, sha,
            clean_name[:180], source_rel, (category or "")[:64],
            json.dumps(_parse_tags(tags), ensure_ascii=False), (description or "")[:2000],
            error_text[:500], encoding, chapter_pattern, now, now,
        ),
    )
    conn.execute(
        """
        INSERT INTO reading_spaces
            (id, book_id, space_kind, persona_id, status, reading_status,
             persona_access_allowed, created_at, updated_at)
        VALUES (?, ?, 'solo', NULL, 'active', 'want_to_read', 0, ?, ?)
        """,
        (new_id("rsp"), book_id, now, now),
    )
    row = conn.execute("SELECT * FROM reading_books WHERE id = ?", (book_id,)).fetchone()
    return {"status": "failed", "error": error_text, "book": _book_summary_row(conn, row)}


def _check_version_target(conn: sqlite3.Connection, book_id: str) -> sqlite3.Row:
    book = conn.execute("SELECT * FROM reading_books WHERE id = ? AND deleted_at IS NULL", (book_id,)).fetchone()
    if book is None:
        raise NotFound("目标书籍不存在")
    if not conn.execute(
        "SELECT 1 FROM reading_spaces WHERE book_id=? AND space_kind='solo'", (book_id,),
    ).fetchone():
        raise Forbidden("普通导入不能替换伙伴书架的书籍，请另建新书")
    return book


def _persist_new_version_tx(
    conn: sqlite3.Connection,
    *,
    book_id: str,
    version_id: str,
    sha: str,
    source_rel: str,
    parsed: ParsedBook,
    res_meta: list[dict[str, Any]],
    href_map: dict[str, str],
    now: str,
) -> dict[str, Any]:
    brow = _check_version_target(conn, book_id)
    max_v = conn.execute(
        "SELECT COALESCE(MAX(version_number), 0) FROM reading_book_versions WHERE book_id = ?",
        (book_id,),
    ).fetchone()[0]
    new_paras, _, _, _ = _insert_version_tx(
        conn, book_id, version_id, int(max_v) + 1, sha, parsed, res_meta, href_map, now,
    )
    conn.execute(
        """
        UPDATE reading_books
        SET source_sha256 = ?, source_file_relpath = ?, current_version_id = ?,
            import_status = 'ready', import_error = '',
            txt_encoding = ?, txt_chapter_pattern = ?, updated_at = ?
        WHERE id = ?
        """,
        (sha, source_rel, version_id, parsed.encoding, parsed.chapter_pattern, now, book_id),
    )
    reloc = _relocate_book_highlights_tx(conn, book_id, version_id, new_paras, now)
    prog_reloc = _relocate_book_progress_tx(conn, book_id, brow["current_version_id"], version_id, new_paras, now)
    row = conn.execute("SELECT * FROM reading_books WHERE id = ?", (book_id,)).fetchone()
    return {"status": "version_created", "relocation": reloc, "progress_relocation": prog_reloc, "book": _book_summary_row(conn, row)}


def import_book(
    settings: Settings,
    *,
    filename: str,
    raw: bytes,
    title: str | None = None,
    author: str | None = None,
    category: str | None = None,
    tags: list[str] | None = None,
    description: str | None = None,
    encoding: str | None = None,
    chapter_pattern: str | None = None,
    duplicate_action: str = "check",  # check | reuse | new_version | create_new
    target_book_id: str | None = None,
) -> dict[str, Any]:
    clean_name, ext, fmt, fallback_title = _validate_upload_payload(filename, raw)
    sha = hashlib.sha256(raw).hexdigest()

    with closing(connect(settings.db_path)) as conn:
        if duplicate_action == "new_version" and target_book_id:
            _check_version_target(conn, target_book_id)
        existing = conn.execute(
            "SELECT b.* FROM reading_books b WHERE b.source_sha256 = ? AND b.deleted_at IS NULL "
            "AND EXISTS (SELECT 1 FROM reading_spaces s WHERE s.book_id=b.id AND s.space_kind='solo') "
            "ORDER BY b.updated_at DESC LIMIT 1",
            (sha,),
        ).fetchone()
        if existing and duplicate_action == "check":
            return {
                "status": "duplicate",
                "existing_book": _book_summary_row(conn, existing),
                "message": "书架上已有内容相同的文件，请选择复用已有、新建版本或另建新书。",
            }
        if existing and duplicate_action == "reuse":
            return {"status": "reused", "book": _book_summary_row(conn, existing)}

    reading_root = effective_reading_dir(settings)
    is_new_version = duplicate_action == "new_version" and (target_book_id or existing is not None)
    book_id = str(target_book_id or existing["id"]) if is_new_version else new_id("rbk")
    source_rel = f"books/{book_id}/source_{sha[:16]}{ext}"
    _write_atomic(reading_root, source_rel, raw)

    try:
        parsed = _parse_book_payload(fmt, raw, fallback_title, encoding, chapter_pattern)
    except InvalidRequest as exc:
        if is_new_version:
            raise
        with closing(connect(settings.db_path)) as conn, tx(conn):
            return _record_failed_import_tx(
                conn, book_id=book_id, title=title, fallback_title=fallback_title, author=author,
                fmt=fmt, sha=sha, clean_name=clean_name, source_rel=source_rel, category=category,
                tags=tags, description=description, error_text=str(exc),
                encoding=encoding, chapter_pattern=chapter_pattern, now=utcnow_iso(),
            )

    version_id = new_id("rver")
    res_meta, href_map, cover_rel, cover_mime = _persist_parsed_files(reading_root, book_id, version_id, parsed)
    now = utcnow_iso()

    with closing(connect(settings.db_path)) as conn, tx(conn):
        if is_new_version:
            return _persist_new_version_tx(
                conn, book_id=book_id, version_id=version_id, sha=sha, source_rel=source_rel,
                parsed=parsed, res_meta=res_meta, href_map=href_map, now=now,
            )
        insert_new_book_tx(
            conn, book_id=book_id, version_id=version_id, parsed=parsed, sha=sha, clean_name=clean_name,
            fmt=fmt, source_rel=source_rel, fallback_title=fallback_title, title=title, author=author,
            description=description, category=category, tags=tags,
            resources=(res_meta, href_map, cover_rel, cover_mime), now=now,
        )
        row = conn.execute("SELECT * FROM reading_books WHERE id = ?", (book_id,)).fetchone()
        return {"status": "created", "book": _book_summary_row(conn, row)}


def insert_new_book_tx(
    conn: sqlite3.Connection, *, book_id: str, version_id: str, parsed: ParsedBook, sha: str,
    clean_name: str, fmt: str, source_rel: str, fallback_title: str, title: str | None,
    author: str | None, description: str | None, category: str | None, tags: list[str] | None,
    resources: tuple[list[dict[str, Any]], dict[str, str], str | None, str | None],
    now: str, shelf_persona_id: str | None = None,
) -> None:
    res_meta, href_map, cover_rel, cover_mime = resources
    conn.execute(
        """
        INSERT INTO reading_books
            (id, title, author, format, source_sha256, source_filename, source_file_relpath,
             current_version_id, cover_relpath, cover_mime_type, owner_status,
             category, tags_json, description, import_status, import_error,
             txt_encoding, txt_chapter_pattern, visibility, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'want_to_read', ?, ?, ?, 'ready', '', ?, ?, 'private', ?, ?)
        """,
        (
            book_id, (title or parsed.title or fallback_title)[:200],
            (author if author is not None else parsed.author)[:160],
            fmt, sha, clean_name[:180], source_rel, version_id, cover_rel, cover_mime,
            (category or "")[:64], json.dumps(_parse_tags(tags), ensure_ascii=False),
            (description if description is not None else parsed.description)[:2000],
            parsed.encoding, parsed.chapter_pattern, now, now,
        ),
    )
    _insert_version_tx(conn, book_id, version_id, 1, sha, parsed, res_meta, href_map, now)
    if shelf_persona_id:
        conn.execute(
            """INSERT INTO reading_spaces
               (id, book_id, space_kind, persona_id, persona_access_allowed, persona_visible_in_shelf,
                boundary_mode, allow_ahead, created_at, updated_at)
               VALUES (?, ?, 'persona_own', ?, 1, 1, 'independent', 1, ?, ?)""",
            (new_id("rsp"), book_id, shelf_persona_id, now, now),
        )
    else:
        conn.execute(
            """
            INSERT INTO reading_spaces
                (id, book_id, space_kind, persona_id, status, reading_status,
                 persona_access_allowed, created_at, updated_at)
            VALUES (?, ?, 'solo', NULL, 'active', 'want_to_read', 0, ?, ?)
            """,
            (new_id("rsp"), book_id, now, now),
        )


def retry_or_reparse_book(
    settings: Settings,
    book_id: str,
    *,
    encoding: str | None = None,
    chapter_pattern: str | None = None,
) -> dict[str, Any]:
    reading_root = effective_reading_dir(settings)
    with closing(connect(settings.db_path)) as conn:
        row = conn.execute("SELECT * FROM reading_books WHERE id = ?", (book_id,)).fetchone()
        if row is None:
            raise NotFound("书籍不存在")
        if row["deleted_at"] is not None:
            raise Forbidden("回收站中的书籍请先恢复后再操作")
        rel = row["source_file_relpath"]
        fmt = row["format"]
        sha = row["source_sha256"]
        fallback_title = row["title"]
        if not rel:
            raise InvalidRequest("找不到原始书籍文件，无法重试解析")
        try:
            src_path = resolve_within(reading_root, rel)
        except PathSecurityError as exc:
            raise InvalidRequest("原始文件路径不合法") from exc
        if not src_path.is_file():
            raise InvalidRequest("原始书籍文件缺失")
        raw = src_path.read_bytes()

    if fmt == "epub":
        parsed = parse_epub_bytes(raw, fallback_title=fallback_title)
    else:
        parsed = parse_txt_bytes(raw, fallback_title=fallback_title, encoding=encoding, chapter_pattern=chapter_pattern)

    version_id = new_id("rver")
    res_meta, href_map, cover_rel, cover_mime = _persist_parsed_files(reading_root, book_id, version_id, parsed)
    now = utcnow_iso()
    with closing(connect(settings.db_path)) as conn, tx(conn):
        old_ver_row = conn.execute("SELECT current_version_id FROM reading_books WHERE id = ?", (book_id,)).fetchone()
        old_ver_id = old_ver_row["current_version_id"] if old_ver_row else None
        max_v = conn.execute(
            "SELECT COALESCE(MAX(version_number), 0) FROM reading_book_versions WHERE book_id = ?",
            (book_id,),
        ).fetchone()[0]
        new_paras, _, _, _ = _insert_version_tx(
            conn, book_id, version_id, int(max_v) + 1, sha, parsed, res_meta, href_map, now,
        )
        conn.execute(
            """
            UPDATE reading_books
            SET current_version_id = ?, import_status = 'ready', import_error = '',
                cover_relpath = COALESCE(cover_relpath, ?), cover_mime_type = COALESCE(cover_mime_type, ?),
                txt_encoding = ?, txt_chapter_pattern = ?, updated_at = ?
            WHERE id = ?
            """,
            (version_id, cover_rel, cover_mime, parsed.encoding, parsed.chapter_pattern, now, book_id),
        )
        reloc = _relocate_book_highlights_tx(conn, book_id, version_id, new_paras, now)
        prog_reloc = _relocate_book_progress_tx(conn, book_id, old_ver_id, version_id, new_paras, now)
        updated = conn.execute("SELECT * FROM reading_books WHERE id = ?", (book_id,)).fetchone()
        return {"status": "reparsed", "relocation": reloc, "progress_relocation": prog_reloc, "book": _book_summary_row(conn, updated)}
