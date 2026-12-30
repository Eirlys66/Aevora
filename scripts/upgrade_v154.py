#!/usr/bin/env python3
"""将 Aevora 数据库从 schema v153 升级到 v154（列车读书室第四期 B · 自主阅读、意愿与额度管理）。"""

from __future__ import annotations

import argparse
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

SOURCE_VERSION = "153"
TARGET_VERSION = "154"

REQUIRED_TABLES = ("reading_autonomy_policies", "reading_autonomy_usage")
REQUIRED_INDEXES = ("idx_reading_autonomy_usage_day",)
COLUMN_ADDITIONS = (
    ("reading_spaces", "allow_auto_note", "INTEGER NOT NULL DEFAULT 1 CHECK (allow_auto_note IN (0, 1))"),
    ("reading_spaces", "allow_auto_reply", "INTEGER NOT NULL DEFAULT 1 CHECK (allow_auto_reply IN (0, 1))"),
    (
        "reading_spaces",
        "persona_reading_state",
        "TEXT NOT NULL DEFAULT 'active' CHECK (persona_reading_state IN ('active', 'paused_by_persona', 'shelved_by_persona'))",
    ),
    ("reading_organize_jobs", "claimed_by", "TEXT NOT NULL DEFAULT ''"),
    ("reading_organize_jobs", "claimed_at", "TEXT"),
)

DDL_STATEMENTS = """-- ================= 列车读书室 · 第四期 B 自主阅读与额度（v154） =================

CREATE TABLE IF NOT EXISTS reading_autonomy_policies (
    persona_id              TEXT PRIMARY KEY REFERENCES daily_personas (id) ON DELETE CASCADE,
    enabled                 INTEGER NOT NULL DEFAULT 0 CHECK (enabled IN (0, 1)),
    allow_auto_note         INTEGER NOT NULL DEFAULT 1 CHECK (allow_auto_note IN (0, 1)),
    allow_auto_reply        INTEGER NOT NULL DEFAULT 1 CHECK (allow_auto_reply IN (0, 1)),
    allow_daily_mention     INTEGER NOT NULL DEFAULT 1 CHECK (allow_daily_mention IN (0, 1)),
    quiet_hours_respect     INTEGER NOT NULL DEFAULT 1 CHECK (quiet_hours_respect IN (0, 1)),
    allowed_window_enabled  INTEGER NOT NULL DEFAULT 0 CHECK (allowed_window_enabled IN (0, 1)),
    allowed_window_start    TEXT NOT NULL DEFAULT '08:00',
    allowed_window_end      TEXT NOT NULL DEFAULT '23:00',
    timezone                TEXT NOT NULL DEFAULT 'Asia/Shanghai',
    daily_session_limit     INTEGER NOT NULL DEFAULT 3 CHECK (daily_session_limit >= 0),
    daily_char_limit        INTEGER NOT NULL DEFAULT 30000 CHECK (daily_char_limit >= 0),
    per_session_char_limit  INTEGER NOT NULL DEFAULT 12000 CHECK (per_session_char_limit >= 0),
    daily_cost_limit_usd    REAL NOT NULL DEFAULT 0.50 CHECK (daily_cost_limit_usd >= 0),
    updated_at              TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS reading_autonomy_usage (
    id                  TEXT PRIMARY KEY,
    persona_id          TEXT NOT NULL REFERENCES daily_personas (id) ON DELETE CASCADE,
    local_date          TEXT NOT NULL,
    space_id            TEXT REFERENCES reading_spaces (id) ON DELETE SET NULL,
    wake_source         TEXT NOT NULL DEFAULT 'natural',
    action_kind         TEXT NOT NULL,
    chars_consumed      INTEGER NOT NULL DEFAULT 0 CHECK (chars_consumed >= 0),
    estimated_cost_usd  REAL NOT NULL DEFAULT 0.0 CHECK (estimated_cost_usd >= 0),
    session_key         TEXT NOT NULL DEFAULT '',
    detail_json         TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(detail_json)),
    created_at          TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_reading_autonomy_usage_day
    ON reading_autonomy_usage (persona_id, local_date, created_at DESC);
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
        raise RuntimeError(f"v154 缺少表：{', '.join(missing_tables)}")
    indexes = _object_names(conn, "index")
    missing_indexes = [n for n in REQUIRED_INDEXES if n not in indexes]
    if missing_indexes:
        raise RuntimeError(f"v154 缺少索引：{', '.join(missing_indexes)}")
    for tbl, col, _ in COLUMN_ADDITIONS:
        if col not in _table_columns(conn, tbl):
            raise RuntimeError(f"v154 表 {tbl} 缺少列 {col}")
    fk_issues = conn.execute("PRAGMA foreign_key_check").fetchall()
    if fk_issues:
        raise RuntimeError(f"v154 外键检查失败：{fk_issues[:3]}")
    integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
    if integrity != "ok":
        raise RuntimeError(f"v154 完整性检查失败：{integrity}")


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
            return "already_v154"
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
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", required=True, help="SQLite database path")
    args = parser.parse_args()
    status = upgrade(Path(args.db))
    print(f"upgrade_v154: {status}")


if __name__ == "__main__":
    main()
