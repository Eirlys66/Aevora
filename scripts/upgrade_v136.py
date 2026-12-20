#!/usr/bin/env python3
"""Explicit v135 -> v136: autonomous wake turn_kind/wake_meta_json, state and atomic wake claims.

Stop API/Worker and back up the database before running this script.
Supports --rollback to drop v136 tables and restore schema_version=135 (note: SQLite ALTER TABLE
columns on daily_turns remain harmlessly nullable/defaulted on rollback or restore from v135 backup).
"""
import argparse
from pathlib import Path
import sqlite3

SOURCE_VERSION = "135"
TARGET_VERSION = "136"
ACTIVE_GUARDS = (
    ("jobs", "status IN ('leased','running')"),
    ("daily_turns", "status='pending'"),
    ("daily_turn_attempts", "status='running'"),
    ("daily_distillations", "status='running'"),
    ("daily_reflection_reviews", "status='running'"),
    ("daily_cognition_review_runs", "status IN ('running','synthesizing')"),
    ("daily_nightly_runs", "status IN ('planning','executing')"),
    ("daily_recall_index_jobs", "status IN ('leased','running')"),
    ("daily_chat_streams", "state NOT IN ('completed','failed','interrupted')"),
    ("daily_tool_executions", "status='running'"),
)

UPGRADE_TABLES_SQL = """
CREATE TABLE IF NOT EXISTS daily_autonomous_state (
    persona_id              TEXT PRIMARY KEY REFERENCES daily_personas (id) ON DELETE CASCADE,
    last_wake_at            TEXT,
    cooldown_until          TEXT,
    daily_wake_date         TEXT,
    daily_wake_count        INTEGER NOT NULL DEFAULT 0,
    last_wake_source        TEXT,
    last_wake_reason        TEXT,
    last_wake_turn_id       TEXT,
    last_natural_check_at   TEXT,
    updated_at              TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS daily_autonomous_wake_claims (
    conversation_id TEXT NOT NULL REFERENCES daily_conversations (id) ON DELETE CASCADE,
    idempotency_key TEXT NOT NULL,
    persona_id      TEXT NOT NULL REFERENCES daily_personas (id) ON DELETE CASCADE,
    source          TEXT NOT NULL CHECK (source IN ('natural', 'scheduled')),
    reason          TEXT NOT NULL DEFAULT '',
    wakeup_id       TEXT REFERENCES daily_self_wakeups (id) ON DELETE SET NULL,
    expected_wake_at TEXT,
    status          TEXT NOT NULL DEFAULT 'claimed' CHECK (status IN ('claimed', 'completed', 'failed')),
    turn_id         TEXT,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL,
    PRIMARY KEY (conversation_id, idempotency_key)
);
"""


def _check_idle(conn: sqlite3.Connection) -> None:
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    for table, condition in ACTIVE_GUARDS:
        if table in tables and conn.execute(f"SELECT 1 FROM {table} WHERE {condition} LIMIT 1").fetchone():
            raise RuntimeError("存在活动处理，请结清并停服务后迁移：" + table)


def upgrade(db_path: Path) -> None:
    conn = sqlite3.connect(db_path.resolve().as_uri() + "?mode=rw", uri=True, isolation_level=None)
    try:
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
        if not row or row[0] not in {SOURCE_VERSION, TARGET_VERSION}:
            raise RuntimeError("仅支持 v135 -> v136，不允许跳版")
        if row[0] == SOURCE_VERSION:
            _check_idle(conn)
            turn_cols = {r[1] for r in conn.execute("PRAGMA table_info(daily_turns)")}
            if "turn_kind" not in turn_cols:
                conn.execute("ALTER TABLE daily_turns ADD COLUMN turn_kind TEXT NOT NULL DEFAULT 'user'")
            if "wake_meta_json" not in turn_cols:
                conn.execute("ALTER TABLE daily_turns ADD COLUMN wake_meta_json TEXT")
            for stmt in UPGRADE_TABLES_SQL.strip().split(";"):
                s = stmt.strip()
                if s:
                    conn.execute(s)
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        turn_cols = {r[1] for r in conn.execute("PRAGMA table_info(daily_turns)")}
        if not {"daily_autonomous_state", "daily_autonomous_wake_claims"} <= tables or not {"turn_kind", "wake_meta_json"} <= turn_cols:
            raise RuntimeError("v136 自主唤醒表或列结构不完整")
        if conn.execute("PRAGMA integrity_check").fetchone()[0] != "ok" or conn.execute("PRAGMA foreign_key_check").fetchall():
            raise RuntimeError("v136 完整性校验失败")
        if row[0] == SOURCE_VERSION:
            conn.execute("UPDATE meta SET value='136', updated_at=datetime('now') WHERE key='schema_version'")
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


def rollback(db_path: Path) -> None:
    conn = sqlite3.connect(db_path.resolve().as_uri() + "?mode=rw", uri=True, isolation_level=None)
    try:
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
        if not row or row[0] not in {SOURCE_VERSION, TARGET_VERSION}:
            raise RuntimeError("仅支持 v136 -> v135 回滚")
        if row[0] == TARGET_VERSION:
            _check_idle(conn)
            conn.execute("DROP TABLE IF EXISTS daily_autonomous_wake_claims")
            conn.execute("DROP TABLE IF EXISTS daily_autonomous_state")
            conn.execute("UPDATE meta SET value='135', updated_at=datetime('now') WHERE key='schema_version'")
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("db_path", type=Path)
    parser.add_argument("--rollback", action="store_true", help="Rollback v136 back to v135")
    args = parser.parse_args()
    if args.rollback:
        rollback(args.db_path)
    else:
        upgrade(args.db_path)
