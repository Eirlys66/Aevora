#!/usr/bin/env python3
"""Explicit v134 -> v135: autonomous thoughts and todos tables.

Stop API/Worker and back up the database before running this script.
Supports --rollback to drop v135 tables and restore schema_version=134.
"""
import argparse
from pathlib import Path
import sqlite3

SOURCE_VERSION = "134"
TARGET_VERSION = "135"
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

UPGRADE_SQL = """
CREATE TABLE IF NOT EXISTS daily_thoughts (
    id              TEXT PRIMARY KEY,
    persona_id      TEXT NOT NULL REFERENCES daily_personas (id) ON DELETE CASCADE,
    conversation_id TEXT REFERENCES daily_conversations (id) ON DELETE SET NULL,
    source_turn_id  TEXT REFERENCES daily_turns (id) ON DELETE SET NULL,
    content         TEXT NOT NULL,
    status          TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'archived', 'deleted')),
    idempotency_key TEXT NOT NULL,
    decay_anchor_at TEXT NOT NULL,
    archived_at     TEXT,
    deleted_at      TEXT,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_daily_thoughts_persona_key
    ON daily_thoughts (persona_id, idempotency_key);
CREATE INDEX IF NOT EXISTS idx_daily_thoughts_persona_status
    ON daily_thoughts (persona_id, status, updated_at DESC);

CREATE TABLE IF NOT EXISTS daily_todos (
    id                      TEXT PRIMARY KEY,
    persona_id              TEXT NOT NULL REFERENCES daily_personas (id) ON DELETE CASCADE,
    conversation_id         TEXT REFERENCES daily_conversations (id) ON DELETE SET NULL,
    source_turn_id          TEXT REFERENCES daily_turns (id) ON DELETE SET NULL,
    title                   TEXT NOT NULL,
    detail                  TEXT NOT NULL DEFAULT '',
    status                  TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'done', 'abandoned', 'deleted')),
    idempotency_key         TEXT NOT NULL,
    decay_anchor_at         TEXT NOT NULL,
    today_confirmed_at      TEXT,
    today_confirm_count     INTEGER NOT NULL DEFAULT 0,
    last_confirmed_turn_id  TEXT,
    completed_at            TEXT,
    abandoned_at            TEXT,
    abandon_reason          TEXT,
    deleted_at              TEXT,
    created_at              TEXT NOT NULL,
    updated_at              TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_daily_todos_persona_key
    ON daily_todos (persona_id, idempotency_key);
CREATE INDEX IF NOT EXISTS idx_daily_todos_persona_status
    ON daily_todos (persona_id, status, updated_at DESC);
CREATE TABLE IF NOT EXISTS daily_self_wakeups (
    id                      TEXT PRIMARY KEY,
    persona_id              TEXT NOT NULL REFERENCES daily_personas (id) ON DELETE CASCADE,
    conversation_id         TEXT REFERENCES daily_conversations (id) ON DELETE SET NULL,
    source_turn_id          TEXT REFERENCES daily_turns (id) ON DELETE SET NULL,
    todo_id                 TEXT REFERENCES daily_todos (id) ON DELETE SET NULL,
    repeat_kind             TEXT NOT NULL DEFAULT 'once' CHECK (repeat_kind IN ('once', 'daily', 'weekly')),
    reason                  TEXT NOT NULL,
    timezone                TEXT NOT NULL,
    local_time              TEXT,
    weekday                 INTEGER CHECK (weekday IS NULL OR (weekday >= 0 AND weekday <= 6)),
    next_wake_at            TEXT NOT NULL,
    status                  TEXT NOT NULL DEFAULT 'scheduled' CHECK (status IN ('scheduled', 'triggered', 'cancelled')),
    idempotency_key         TEXT NOT NULL,
    trigger_count           INTEGER NOT NULL DEFAULT 0,
    last_triggered_at       TEXT,
    last_triggered_turn_id  TEXT,
    cancelled_at            TEXT,
    created_at              TEXT NOT NULL,
    updated_at              TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_daily_self_wakeups_persona_key
    ON daily_self_wakeups (persona_id, idempotency_key);
CREATE INDEX IF NOT EXISTS idx_daily_self_wakeups_due
    ON daily_self_wakeups (status, next_wake_at);
CREATE INDEX IF NOT EXISTS idx_daily_self_wakeups_persona_kind
    ON daily_self_wakeups (persona_id, repeat_kind, status);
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
            raise RuntimeError("仅支持 v134 -> v135，不允许跳版")
        if row[0] == SOURCE_VERSION:
            _check_idle(conn)
            for stmt in UPGRADE_SQL.strip().split(";"):
                s = stmt.strip()
                if s:
                    conn.execute(s)
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not {"daily_thoughts", "daily_todos", "daily_self_wakeups"} <= tables:
            raise RuntimeError("v135 自主意图基础表结构不完整")
        if conn.execute("PRAGMA integrity_check").fetchone()[0] != "ok" or conn.execute("PRAGMA foreign_key_check").fetchall():
            raise RuntimeError("v135 完整性校验失败")
        conn.execute("UPDATE meta SET value='135', updated_at=datetime('now') WHERE key='schema_version'")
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
            raise RuntimeError("仅支持 v135 -> v134 回滚")
        if row[0] == TARGET_VERSION:
            _check_idle(conn)
            conn.execute("DROP TABLE IF EXISTS daily_thoughts")
            conn.execute("DROP TABLE IF EXISTS daily_self_wakeups")
            conn.execute("DROP TABLE IF EXISTS daily_todos")
            conn.execute("UPDATE meta SET value='134', updated_at=datetime('now') WHERE key='schema_version'")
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
    parser.add_argument("--rollback", action="store_true", help="Rollback v135 back to v134")
    args = parser.parse_args()
    if args.rollback:
        rollback(args.db_path)
    else:
        upgrade(args.db_path)
