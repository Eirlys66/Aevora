#!/usr/bin/env python3
"""Explicit v144 -> v145 per-persona studio controls & delegation protection upgrade.

Stop writers and back up before use. All new tables, indexes, and schema_version bump
execute inside one explicit BEGIN IMMEDIATE transaction.
"""
import argparse
from pathlib import Path
import sqlite3

SOURCE_VERSION = "144"
TARGET_VERSION = "145"

NEW_DDL_STATEMENTS = (
    """CREATE TABLE IF NOT EXISTS studio_persona_controls (
    persona_id             TEXT PRIMARY KEY REFERENCES daily_personas (id) ON DELETE CASCADE,
    enabled                INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1)),
    daily_delegation_limit INTEGER NOT NULL DEFAULT 3 CHECK (daily_delegation_limit >= 1 AND daily_delegation_limit <= 10),
    consecutive_failures   INTEGER NOT NULL DEFAULT 0 CHECK (consecutive_failures >= 0),
    failure_rounds_date    TEXT,
    failure_rounds_today   INTEGER NOT NULL DEFAULT 0 CHECK (failure_rounds_today >= 0),
    locked_until           TEXT,
    disabled_reason        TEXT CHECK (disabled_reason IS NULL OR disabled_reason IN ('user_paused', 'auto_failure_guard')),
    disabled_at            TEXT,
    disabled_detail        TEXT NOT NULL DEFAULT '',
    updated_at             TEXT NOT NULL
)""",
    """CREATE INDEX IF NOT EXISTS idx_studio_persona_controls_disabled
    ON studio_persona_controls (enabled, updated_at DESC)""",
)

REQUIRED_TABLES = ("studio_persona_controls",)
REQUIRED_INDEXES = ("idx_studio_persona_controls_disabled",)


def _validate(conn: sqlite3.Connection) -> None:
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    missing_tables = [t for t in REQUIRED_TABLES if t not in tables]
    if missing_tables:
        raise RuntimeError(f"v145 结构不完整，缺少表：{', '.join(missing_tables)}")
    indexes = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")}
    missing_indexes = [i for i in REQUIRED_INDEXES if i not in indexes]
    if missing_indexes:
        raise RuntimeError(f"v145 结构不完整，缺少索引：{', '.join(missing_indexes)}")
    fk_issues = conn.execute("PRAGMA foreign_key_check").fetchall()
    if fk_issues:
        raise RuntimeError(f"v145 外键检查失败：{fk_issues[:3]}")
    integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
    if integrity != "ok":
        raise RuntimeError(f"v145 完整性检查失败：{integrity}")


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
            return "already_v145"
        if version != SOURCE_VERSION:
            raise RuntimeError(
                f"仅支持从 v{SOURCE_VERSION} 升级到 v{TARGET_VERSION}，当前为 v{version or '未知'}（禁止跳版）"
            )
        conn.execute("BEGIN IMMEDIATE")
        try:
            for stmt in NEW_DDL_STATEMENTS:
                conn.execute(stmt)
            conn.execute(
                "INSERT INTO meta (key, value, updated_at) VALUES ('schema_version', ?, datetime('now')) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                (TARGET_VERSION,),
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
    parser = argparse.ArgumentParser(description="Upgrade Aevora SQLite database from schema v144 to v145.")
    parser.add_argument("db_path", type=Path)
    args = parser.parse_args()
    print(upgrade(args.db_path))


if __name__ == "__main__":
    main()
