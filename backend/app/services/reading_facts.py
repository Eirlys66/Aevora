"""列车读书室第三期：人物、事件、设定及事实版本管理（严格 as-of 防剧透查询）。"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from typing import Any, Sequence

from ..clock import utcnow_iso
from ..config import Settings
from ..db import connect, tx
from ..errors import Forbidden, InvalidRequest, NotFound
from ..ids import new_id
from .reading_derived_guard import is_fact_readable_for_persona
from .reading_filter import ReadableMaterialFilter
from .reading_permissions import ReaderIdentity, assert_space_access, owner_opened

VALID_ENTITY_KINDS = ("character", "event", "setting", "relationship", "clue")


def _row_to_dict(row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
    d = dict(row)
    d["is_manual_override"] = bool(d.get("is_manual_override"))
    return d


def append_fact_versions_tx(
    conn: sqlite3.Connection,
    *,
    space_id: str,
    book_id: str,
    version_id: str,
    round_number: int,
    facts: Sequence[dict[str, Any]],
    default_chapter: int,
    default_para: int,
    default_char: int = 0,
    source_summary_id: str | None = None,
    is_manual_override: bool = False,
) -> list[dict[str, Any]]:
    """追加事实版本链（绝不覆盖或抹除早期章节已知版本）。"""
    created: list[dict[str, Any]] = []
    now = utcnow_iso()
    for raw in facts:
        if not isinstance(raw, dict):
            continue
        entity_name = str(raw.get("entity_name") or "").strip()[:120]
        fact_key = str(raw.get("fact_key") or "").strip()[:120]
        fact_value = str(raw.get("fact_value") or "").strip()[:1000]
        if not entity_name or not fact_key or not fact_value:
            continue
        kind = str(raw.get("entity_kind") or "character").strip()
        if kind not in VALID_ENTITY_KINDS:
            kind = "character"
        ch_idx = max(0, int(raw.get("known_at_chapter", default_chapter)))
        p_idx = max(0, int(raw.get("known_at_para", default_para)))
        c_off = max(0, int(raw.get("known_at_char", default_char)))
        excerpt = str(raw.get("source_excerpt") or "").strip()[:500]

        prev = conn.execute(
            """
            SELECT id, fact_version, fact_value, is_manual_override
            FROM reading_fact_versions
            WHERE space_id = ? AND version_id = ? AND round_number = ?
              AND entity_name = ? AND fact_key = ? AND deleted_at IS NULL
            ORDER BY fact_version DESC LIMIT 1
            """,
            (space_id, version_id, int(round_number), entity_name, fact_key),
        ).fetchone()
        if prev and not is_manual_override and int(prev["is_manual_override"]) == 1:
            continue
        if prev and str(prev["fact_value"]) == fact_value and not is_manual_override:
            continue
        next_ver = (int(prev["fact_version"]) + 1) if prev else 1
        supersedes_id = str(prev["id"]) if prev else None
        fid = new_id("rfact")
        conn.execute(
            """
            INSERT INTO reading_fact_versions
                (id, space_id, book_id, version_id, round_number, entity_kind, entity_name,
                 fact_key, fact_value, known_at_chapter, known_at_para, known_at_char,
                 fact_version, supersedes_id, source_excerpt, source_summary_id,
                 is_manual_override, deleted_at, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?)
            """,
            (
                fid, space_id, book_id, version_id, int(round_number), kind, entity_name,
                fact_key, fact_value, ch_idx, p_idx, c_off,
                next_ver, supersedes_id, excerpt, source_summary_id,
                int(is_manual_override), now, now,
            ),
        )
        row = conn.execute("SELECT * FROM reading_fact_versions WHERE id = ?", (fid,)).fetchone()
        created.append(_row_to_dict(row))
    return created


def record_fact_version(
    settings: Settings,
    space_id: str,
    reader: ReaderIdentity,
    payload: dict[str, Any],
) -> dict[str, Any]:
    if reader.kind != "user":
        raise Forbidden("只有用户可以手动记录事实版本")
    with closing(connect(settings.db_path)) as conn, tx(conn):
        space = assert_space_access(conn, space_id, reader)
        ver_id = str(space.get("current_version_id") or "")
        if not ver_id:
            raise InvalidRequest("该书尚未解析出正文版本")
        items = append_fact_versions_tx(
            conn,
            space_id=space_id,
            book_id=str(space["book_id"]),
            version_id=ver_id,
            round_number=int(space["current_round"]),
            facts=[payload],
            default_chapter=int(payload.get("known_at_chapter", 0)),
            default_para=int(payload.get("known_at_para", 0)),
            default_char=int(payload.get("known_at_char", 0)),
            is_manual_override=True,
        )
        if not items:
            raise InvalidRequest("请填写实体名、事实键和事实内容")
        return items[0]


def _resolve_as_of_pos(
    conn: sqlite3.Connection,
    space: dict[str, Any],
    reader: ReaderIdentity,
    as_of_chapter: int | None,
    as_of_para: int | None,
    as_of_char: int | None,
) -> tuple[int | None, tuple[int, int] | None]:
    if as_of_para is not None:
        return (int(as_of_chapter) if as_of_chapter is not None else None), (int(as_of_para), int(as_of_char or 0))
    if as_of_chapter is not None:
        ver_id = str(space.get("current_version_id") or "")
        ch = conn.execute(
            "SELECT paragraph_start, paragraph_count FROM reading_chapters WHERE version_id = ? AND chapter_index = ?",
            (ver_id, int(as_of_chapter)),
        ).fetchone()
        if ch is not None and int(ch["paragraph_count"]) > 0:
            end_para = int(ch["paragraph_start"]) + int(ch["paragraph_count"]) - 1
            return int(as_of_chapter), (end_para, 10**9)
        return int(as_of_chapter), None
    prog = conn.execute(
        "SELECT chapter_index, para_index, char_offset FROM reading_progress "
        "WHERE space_id = ? AND reader_kind = ? AND reader_id = ?",
        (space["space_id"], reader.kind, reader.reader_id),
    ).fetchone()
    if prog is not None:
        return int(prog["chapter_index"]), (int(prog["para_index"]), int(prog["char_offset"]))
    return None, None


def list_facts_as_of(
    settings: Settings,
    space_id: str,
    reader: ReaderIdentity,
    *,
    as_of_chapter: int | None = None,
    as_of_para: int | None = None,
    as_of_char: int | None = None,
    include_history: bool = False,
    round_number: int | None = None,
) -> list[dict[str, Any]]:
    """按阅读位置返回当时已知的事实版本（第 36 章反转绝不出现在第 3 章视角中）。"""
    with closing(connect(settings.db_path)) as conn:
        space = assert_space_access(conn, space_id, reader)
        ver_id = str(space.get("current_version_id") or "")
        target_round = int(round_number) if round_number is not None else int(space["current_round"])
        rows = [
            _row_to_dict(r)
            for r in conn.execute(
                """
                SELECT * FROM reading_fact_versions
                WHERE space_id = ? AND version_id = ? AND round_number = ? AND deleted_at IS NULL
                ORDER BY known_at_chapter ASC, known_at_para ASC, known_at_char ASC, fact_version ASC
                """,
                (space_id, ver_id, target_round),
            ).fetchall()
        ]
        eff_ch, eff_pos = _resolve_as_of_pos(conn, space, reader, as_of_chapter, as_of_para, as_of_char)
        flt = ReadableMaterialFilter.for_persona(conn, space_id, reader.reader_id) if reader.kind == "persona" else None
        opened = owner_opened(conn, space, target_round) if flt is None else None
        eligible: list[dict[str, Any]] = []
        for f in rows:
            if opened is not None and f["source_summary_id"] and f["known_at_chapter"] not in opened:
                continue
            pos = (int(f["known_at_para"]), int(f["known_at_char"]))
            if eff_ch is not None and int(f["known_at_chapter"]) > eff_ch:
                continue
            if eff_pos is not None and pos > eff_pos:
                continue
            if flt is not None and not is_fact_readable_for_persona(conn, flt, f):
                continue
            eligible.append(f)

    if include_history:
        return eligible
    latest: dict[tuple[str, str], dict[str, Any]] = {}
    for f in eligible:
        key = (str(f["entity_name"]), str(f["fact_key"]))
        prev = latest.get(key)
        if prev is None or int(f["fact_version"]) >= int(prev["fact_version"]):
            latest[key] = f
    return list(latest.values())


def edit_fact_version(
    settings: Settings,
    fact_id: str,
    reader: ReaderIdentity,
    payload: dict[str, Any],
) -> dict[str, Any]:
    if reader.kind != "user":
        raise Forbidden("只有用户可以修正事实记录")
    now = utcnow_iso()
    with closing(connect(settings.db_path)) as conn, tx(conn):
        row = conn.execute("SELECT * FROM reading_fact_versions WHERE id = ? AND deleted_at IS NULL", (fact_id,)).fetchone()
        if row is None:
            raise NotFound("事实记录不存在")
        space = assert_space_access(conn, str(row["space_id"]), reader)
        opened = owner_opened(conn, space, row["round_number"])
        if opened is not None and row["source_summary_id"] and row["known_at_chapter"] not in opened:
            raise Forbidden("请先打开事实来源章节")
        if payload.get("delete"):
            conn.execute("UPDATE reading_fact_versions SET deleted_at = ?, updated_at = ? WHERE id = ?", (now, now, fact_id))
            return {"deleted": True, "id": fact_id}
        val = str(payload.get("fact_value", row["fact_value"])).strip()[:1000]
        if not val:
            raise InvalidRequest("事实内容不能为空")
        kind = str(payload.get("entity_kind", row["entity_kind"])).strip()
        if kind not in VALID_ENTITY_KINDS:
            raise InvalidRequest("实体类型不合法")
        excerpt = str(payload.get("source_excerpt", row["source_excerpt"])).strip()[:500]
        conn.execute(
            """
            UPDATE reading_fact_versions
            SET entity_kind = ?, fact_value = ?, source_excerpt = ?, is_manual_override = 1, updated_at = ?
            WHERE id = ?
            """,
            (kind, val, excerpt, now, fact_id),
        )
        updated = conn.execute("SELECT * FROM reading_fact_versions WHERE id = ?", (fact_id,)).fetchone()
        return _row_to_dict(updated)
