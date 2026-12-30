#!/usr/bin/env python3
"""将 Aevora 数据库从 schema v151 升级到 v152（列车读书室第三期收尾）。"""

from __future__ import annotations

import argparse
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

SOURCE_VERSION = "151"
TARGET_VERSION = "152"

REQUIRED_TABLES = ("reading_organize_jobs",)
REQUIRED_INDEXES = ("idx_reading_org_jobs_lookup",)

COLUMN_ADDITIONS = (
    ("reading_spaces", "auto_organize_enabled", "INTEGER NOT NULL DEFAULT 0 CHECK (auto_organize_enabled IN (0, 1))"),
    ("reading_bookmarks", "round_number", "INTEGER NOT NULL DEFAULT 1 CHECK (round_number >= 1)"),
    ("reading_journals", "sources_json", "TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(sources_json))"),
)

DDL_STATEMENTS = """
-- ================= 列车读书室 · 第三期收尾（v152） =================

CREATE TABLE IF NOT EXISTS reading_organize_jobs (
    id             TEXT PRIMARY KEY,
    space_id       TEXT NOT NULL REFERENCES reading_spaces (id) ON DELETE CASCADE,
    book_id        TEXT NOT NULL REFERENCES reading_books (id) ON DELETE CASCADE,
    version_id     TEXT NOT NULL REFERENCES reading_book_versions (id) ON DELETE CASCADE,
    round_number   INTEGER NOT NULL DEFAULT 1 CHECK (round_number >= 1),
    chapter_index  INTEGER NOT NULL CHECK (chapter_index >= 0),
    status         TEXT NOT NULL DEFAULT 'queued'
                   CHECK (status IN ('queued', 'running', 'succeeded', 'failed', 'skipped_manual')),
    attempts       INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    last_error     TEXT NOT NULL DEFAULT '',
    summary_id     TEXT,
    created_at     TEXT NOT NULL,
    updated_at     TEXT NOT NULL,
    UNIQUE (space_id, version_id, round_number, chapter_index)
);

CREATE INDEX IF NOT EXISTS idx_reading_org_jobs_lookup
    ON reading_organize_jobs (space_id, round_number, status, chapter_index ASC);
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
        raise RuntimeError(f"v152 缺少表：{', '.join(missing_tables)}")
    indexes = _object_names(conn, "index")
    missing_indexes = [n for n in REQUIRED_INDEXES if n not in indexes]
    if missing_indexes:
        raise RuntimeError(f"v152 缺少索引：{', '.join(missing_indexes)}")
    for tbl, col, _ in COLUMN_ADDITIONS:
        if col not in _table_columns(conn, tbl):
            raise RuntimeError(f"v152 表 {tbl} 缺少列 {col}")
    fk_issues = conn.execute("PRAGMA foreign_key_check").fetchall()
    if fk_issues:
        raise RuntimeError(f"v152 外键检查失败：{fk_issues[:3]}")
    integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
    if integrity != "ok":
        raise RuntimeError(f"v152 完整性检查失败：{integrity}")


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
            return "already_v152"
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
    parser = argparse.ArgumentParser(description="Upgrade Aevora SQLite database from schema v151 to v152.")
    parser.add_argument("db_path", type=Path)
    args = parser.parse_args()
    print(upgrade(args.db_path))


if __name__ == "__main__":
    main()
