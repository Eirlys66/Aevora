"""Explicit SQLite migration: v157 -> v158 (放宽 reading_bookshop.source 为 slug 格式校验)."""

from __future__ import annotations

import argparse
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

SOURCE_VERSION = "157"
TARGET_VERSION = "158"

REQUIRED_TABLES = ("reading_bookshop",)
REQUIRED_INDEXES = ("idx_reading_bookshop_persona", "idx_reading_bookshop_book")

REBUILD_DDL = """
CREATE TABLE reading_bookshop__v158 AS SELECT
    id, persona_id, title, author, edition, reason, url_hint,
    source, work_id, book_id, created_at, received_at
FROM reading_bookshop;
DROP TABLE reading_bookshop;
CREATE TABLE reading_bookshop (
    id TEXT PRIMARY KEY,
    persona_id TEXT NOT NULL REFERENCES daily_personas(id) ON DELETE CASCADE,
    title TEXT NOT NULL DEFAULT '',
    author TEXT NOT NULL DEFAULT '',
    edition TEXT NOT NULL DEFAULT '',
    reason TEXT NOT NULL DEFAULT '',
    url_hint TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT '' CHECK (source = '' OR (length(source) <= 64 AND source NOT GLOB '*[^a-z0-9_-]*')),
    work_id TEXT NOT NULL DEFAULT '',
    book_id TEXT REFERENCES reading_books(id) ON DELETE SET NULL,
    created_at TEXT NOT NULL,
    received_at TEXT
);
INSERT INTO reading_bookshop (
    id, persona_id, title, author, edition, reason, url_hint,
    source, work_id, book_id, created_at, received_at
)
SELECT
    id, persona_id, title, author, edition, reason, url_hint,
    source, work_id, book_id, created_at, received_at
FROM reading_bookshop__v158;
DROP TABLE reading_bookshop__v158;
CREATE INDEX idx_reading_bookshop_persona ON reading_bookshop(persona_id, created_at DESC);
CREATE INDEX idx_reading_bookshop_book ON reading_bookshop(book_id);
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


def _validate(conn: sqlite3.Connection) -> None:
    tables = _object_names(conn, "table")
    missing_tables = [n for n in REQUIRED_TABLES if n not in tables]
    if missing_tables:
        raise RuntimeError(f"v158 缺少表：{', '.join(missing_tables)}")
    indexes = _object_names(conn, "index")
    missing_indexes = [n for n in REQUIRED_INDEXES if n not in indexes]
    if missing_indexes:
        raise RuntimeError(f"v158 缺少索引：{', '.join(missing_indexes)}")
    ddl_row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='reading_bookshop'"
    ).fetchone()
    ddl = str(ddl_row[0]) if ddl_row and ddl_row[0] else ""
    if "NOT GLOB '*[^a-z0-9_-]*'" not in ddl:
        raise RuntimeError("v158 reading_bookshop.source 约束未更新")
    fk_issues = conn.execute("PRAGMA foreign_key_check").fetchall()
    if fk_issues:
        raise RuntimeError(f"v158 外键检查失败：{fk_issues[:3]}")
    integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
    if integrity != "ok":
        raise RuntimeError(f"v158 完整性检查失败：{integrity}")


def _exec_ddl(conn: sqlite3.Connection, sql: str) -> None:
    for chunk in sql.split(";"):
        stmt = chunk.strip()
        if stmt and not all(ln.strip().startswith("--") or not ln.strip() for ln in stmt.splitlines()):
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
            return "already_v158"
        if version != SOURCE_VERSION:
            raise RuntimeError(
                f"仅支持从 v{SOURCE_VERSION} 升级到 v{TARGET_VERSION}，当前为 v{version or '未知'}（禁止跳版）"
            )
        conn.execute("BEGIN IMMEDIATE")
        try:
            _exec_ddl(conn, REBUILD_DDL)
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
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", required=True, help="SQLite database path")
    args = parser.parse_args()
    print(f"upgrade_v158: {upgrade(Path(args.db))}")


if __name__ == "__main__":
    main()
