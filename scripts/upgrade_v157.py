"""Explicit SQLite migration: v156 -> v157 (沿途书店)."""

from __future__ import annotations

import argparse
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

SOURCE_VERSION = "156"
TARGET_VERSION = "157"

REQUIRED_TABLES = ("reading_bookshop",)
REQUIRED_INDEXES = ("idx_reading_bookshop_persona", "idx_reading_bookshop_book")

DDL_STATEMENTS = """
-- 沿途书店 · 一张书单可关联一次本地带回，来源只由服务端写入
CREATE TABLE IF NOT EXISTS reading_bookshop (
    id TEXT PRIMARY KEY,
    persona_id TEXT NOT NULL REFERENCES daily_personas(id) ON DELETE CASCADE,
    title TEXT NOT NULL DEFAULT '',
    author TEXT NOT NULL DEFAULT '',
    edition TEXT NOT NULL DEFAULT '',
    reason TEXT NOT NULL DEFAULT '',
    url_hint TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT '' CHECK (source IN ('', 'local', 'zh_wikisource')),
    work_id TEXT NOT NULL DEFAULT '',
    book_id TEXT REFERENCES reading_books(id) ON DELETE SET NULL,
    created_at TEXT NOT NULL,
    received_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_reading_bookshop_persona ON reading_bookshop(persona_id, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_reading_bookshop_book ON reading_bookshop(book_id);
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
        raise RuntimeError(f"v157 缺少表：{', '.join(missing_tables)}")
    indexes = _object_names(conn, "index")
    missing_indexes = [n for n in REQUIRED_INDEXES if n not in indexes]
    if missing_indexes:
        raise RuntimeError(f"v157 缺少索引：{', '.join(missing_indexes)}")
    fk_issues = conn.execute("PRAGMA foreign_key_check").fetchall()
    if fk_issues:
        raise RuntimeError(f"v157 外键检查失败：{fk_issues[:3]}")
    integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
    if integrity != "ok":
        raise RuntimeError(f"v157 完整性检查失败：{integrity}")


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
            return "already_v157"
        if version != SOURCE_VERSION:
            raise RuntimeError(
                f"仅支持从 v{SOURCE_VERSION} 升级到 v{TARGET_VERSION}，当前为 v{version or '未知'}（禁止跳版）"
            )
        conn.execute("BEGIN IMMEDIATE")
        try:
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
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", required=True, help="SQLite database path")
    args = parser.parse_args()
    status = upgrade(Path(args.db))
    print(f"upgrade_v157: {status}")


if __name__ == "__main__":
    main()
