#!/usr/bin/env python3
"""将 Aevora 数据库从 schema v152 升级到 v153（列车读书室第四期开篇 · 按章开放与自由阅读许可）。"""

from __future__ import annotations

import argparse
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

SOURCE_VERSION = "152"
TARGET_VERSION = "153"

REQUIRED_TABLES = ("reading_opened_chapters",)
REQUIRED_INDEXES = ("idx_reading_opened_chapters_lookup",)
COLUMN_ADDITIONS = (
    ("reading_spaces", "free_reading_enabled", "INTEGER NOT NULL DEFAULT 0 CHECK (free_reading_enabled IN (0, 1))"),
)

DDL_STATEMENTS = """
-- ================= 列车读书室 · 第四期开篇按章开放（v153） =================

CREATE TABLE IF NOT EXISTS reading_opened_chapters (
    space_id        TEXT NOT NULL REFERENCES reading_spaces (id) ON DELETE CASCADE,
    book_id         TEXT NOT NULL REFERENCES reading_books (id) ON DELETE CASCADE,
    version_id      TEXT NOT NULL REFERENCES reading_book_versions (id) ON DELETE CASCADE,
    round_number    INTEGER NOT NULL DEFAULT 1 CHECK (round_number >= 1),
    chapter_index   INTEGER NOT NULL CHECK (chapter_index >= 0),
    opened_by_kind  TEXT NOT NULL DEFAULT 'user' CHECK (opened_by_kind IN ('user')),
    opened_by_id    TEXT NOT NULL DEFAULT 'owner',
    first_opened_at TEXT NOT NULL,
    last_opened_at  TEXT NOT NULL,
    PRIMARY KEY (space_id, version_id, round_number, chapter_index)
);

CREATE INDEX IF NOT EXISTS idx_reading_opened_chapters_lookup
    ON reading_opened_chapters (space_id, version_id, round_number, chapter_index ASC);
"""


def _utcnow_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _object_names(conn: sqlite3.Connection, kind: str) -> set[str]:
    return {
        str(r[0])
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type=? AND name NOT LIKE 'sqlite_%'",
            (kind,),
        )
    }


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {str(r[1]) for r in conn.execute(f"PRAGMA table_info({table})")}


def _validate(conn: sqlite3.Connection) -> None:
    tables = _object_names(conn, "table")
    missing_tables = [n for n in REQUIRED_TABLES if n not in tables]
    if missing_tables:
        raise RuntimeError(f"v153 缺少表：{', '.join(missing_tables)}")
    indexes = _object_names(conn, "index")
    missing_indexes = [n for n in REQUIRED_INDEXES if n not in indexes]
    if missing_indexes:
        raise RuntimeError(f"v153 缺少索引：{', '.join(missing_indexes)}")
    for tbl, col, _ in COLUMN_ADDITIONS:
        if col not in _table_columns(conn, tbl):
            raise RuntimeError(f"v153 表 {tbl} 缺少列 {col}")
    fk_issues = conn.execute("PRAGMA foreign_key_check").fetchall()
    if fk_issues:
        raise RuntimeError(f"v153 外键检查失败：{fk_issues[:3]}")
    integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
    if integrity != "ok":
        raise RuntimeError(f"v153 完整性检查失败：{integrity}")


def _parse_para_ranges(raw_spans: object, raw_ranges: object) -> list[tuple[int, int]]:
    out: list[tuple[int, int]] = []
    for raw, expect_len in ((raw_spans, 4), (raw_ranges, 2)):
        try:
            items = json.loads(str(raw or "[]"))
        except (TypeError, ValueError):
            items = []
        if not isinstance(items, list):
            continue
        for item in items:
            if not isinstance(item, list) or len(item) != expect_len:
                continue
            try:
                sp = int(item[0])
                ep = int(item[2] if expect_len == 4 else item[1])
            except (TypeError, ValueError):
                continue
            if sp >= 0 and ep >= sp:
                out.append((sp, ep))
    return out


def _backfill_opened_chapters(conn: sqlite3.Connection, now: str) -> None:
    """一次性从同空间、同版本且可信的历史实际已读片段恢复开放章节，绝不按 furthest_* 扩权。"""
    rows = conn.execute(
        """
        SELECT s.id AS space_id, s.book_id, b.current_version_id AS version_id,
               s.current_round AS round_number, p.read_spans_json, p.read_ranges_json, p.updated_at
        FROM reading_spaces s
        JOIN reading_books b ON b.id = s.book_id
        JOIN reading_progress p ON p.space_id = s.id AND p.reader_kind = 'user'
        WHERE b.current_version_id IS NOT NULL
          AND p.version_id = b.current_version_id
          AND COALESCE(p.anchor_status, '') != 'unmatched'
        """
    ).fetchall()
    for space_id, book_id, ver_id, round_no, raw_spans, raw_ranges, updated_at in rows:
        ranges = _parse_para_ranges(raw_spans, raw_ranges)
        if not ranges:
            continue
        ts = str(updated_at or now)
        seen: set[int] = set()
        for sp, ep in ranges:
            chs = conn.execute(
                "SELECT DISTINCT chapter_index FROM reading_paragraphs "
                "WHERE version_id = ? AND para_index BETWEEN ? AND ?",
                (str(ver_id), sp, ep),
            ).fetchall()
            for (ch_idx,) in chs:
                seen.add(int(ch_idx))
        for ch_idx in sorted(seen):
            conn.execute(
                """
                INSERT OR IGNORE INTO reading_opened_chapters
                    (space_id, book_id, version_id, round_number, chapter_index,
                     opened_by_kind, opened_by_id, first_opened_at, last_opened_at)
                VALUES (?, ?, ?, ?, ?, 'user', 'owner', ?, ?)
                """,
                (str(space_id), str(book_id), str(ver_id), int(round_no or 1), ch_idx, ts, ts),
            )


def _exec_ddl(conn: sqlite3.Connection, sql: str) -> None:
    for chunk in sql.split(";"):
        stmt = chunk.strip()
        if stmt:
            conn.execute(stmt)


def upgrade(db_path: Path) -> str:
    path = Path(db_path)
    if not path.exists():
        raise RuntimeError(f"数据库不存在：{path}")
    conn = sqlite3.connect(path, isolation_level=None)
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 5000")
        row = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
        version = str(row[0]) if row else ""
        if version == TARGET_VERSION:
            _validate(conn)
            return "already_v153"
        if version != SOURCE_VERSION:
            raise RuntimeError(
                f"仅支持从 v{SOURCE_VERSION} 升级到 v{TARGET_VERSION}，当前为 v{version or '未知'}（禁止跳版）"
            )
        conn.execute("BEGIN IMMEDIATE")
        try:
            for tbl, col, spec in COLUMN_ADDITIONS:
                if col not in _table_columns(conn, tbl):
                    conn.execute(f"ALTER TABLE {tbl} ADD COLUMN {col} {spec}")
            _exec_ddl(conn, DDL_STATEMENTS)
            _backfill_opened_chapters(conn, _utcnow_iso())
            conn.execute(
                "INSERT INTO meta (key, value, updated_at) VALUES ('schema_version', ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                (TARGET_VERSION, _utcnow_iso()),
            )
            _validate(conn)
            conn.execute("COMMIT")
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        return "upgraded"
    finally:
        conn.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Upgrade Aevora SQLite database from schema v152 to v153.")
    parser.add_argument("db_path", type=Path)
    args = parser.parse_args()
    print(upgrade(args.db_path))


if __name__ == "__main__":
    main()
