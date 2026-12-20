#!/usr/bin/env python3
"""Explicit v143 -> v144 persona studio, versions, persistent Codex sessions & events upgrade.

Stop writers and back up before use. All new tables, indexes, and schema_version bump
execute inside one explicit BEGIN IMMEDIATE transaction.
"""
import argparse
from pathlib import Path
import sqlite3

SOURCE_VERSION = "143"
TARGET_VERSION = "144"

NEW_DDL_STATEMENTS = ("CREATE TABLE IF NOT EXISTS studio_creations (\n    id                    TEXT PRIMARY KEY,\n    persona_id            TEXT NOT NULL REFERENCES daily_personas (id) ON DELETE RESTRICT,\n    title                 TEXT NOT NULL,\n    summary               TEXT NOT NULL DEFAULT '',\n    kind                  TEXT NOT NULL DEFAULT 'web'\n                          CHECK (kind IN ('web', 'interactive', 'animation', 'game', 'tool', 'ebook', 'visualization', 'other')),\n    lifecycle_status      TEXT NOT NULL DEFAULT 'active'\n                          CHECK (lifecycle_status IN ('active', 'paused', 'archived')),\n    delegation_status     TEXT NOT NULL DEFAULT 'idle'\n                          CHECK (delegation_status IN ('idle', 'running', 'needs_verification', 'failed', 'conflict')),\n    entry_path            TEXT NOT NULL DEFAULT 'index.html',\n    cover_path            TEXT NOT NULL DEFAULT '',\n    latest_version_id     TEXT,\n    published_version_id  TEXT,\n    published_at          TEXT,\n    write_lock_owner      TEXT,\n    write_lock_expires_at TEXT,\n    created_at            TEXT NOT NULL,\n    updated_at            TEXT NOT NULL,\n    archived_at           TEXT\n)", 'CREATE INDEX IF NOT EXISTS idx_studio_creations_persona\n    ON studio_creations (persona_id, updated_at DESC)', "CREATE INDEX IF NOT EXISTS idx_studio_creations_published\n    ON studio_creations (published_version_id, updated_at DESC)\n    WHERE published_version_id IS NOT NULL AND lifecycle_status = 'active'", "CREATE TABLE IF NOT EXISTS studio_versions (\n    id                TEXT PRIMARY KEY,\n    creation_id       TEXT NOT NULL REFERENCES studio_creations (id) ON DELETE RESTRICT,\n    persona_id        TEXT NOT NULL REFERENCES daily_personas (id) ON DELETE RESTRICT,\n    version_no        INTEGER NOT NULL CHECK (version_no >= 1),\n    source_kind       TEXT NOT NULL DEFAULT 'self'\n                      CHECK (source_kind IN ('self', 'codex', 'rollback')),\n    snapshot_rel_path TEXT NOT NULL,\n    entry_path        TEXT NOT NULL DEFAULT 'index.html',\n    content_sha256    TEXT NOT NULL,\n    file_count        INTEGER NOT NULL DEFAULT 0 CHECK (file_count >= 0),\n    total_bytes       INTEGER NOT NULL DEFAULT 0 CHECK (total_bytes >= 0),\n    check_status      TEXT NOT NULL DEFAULT 'pending'\n                      CHECK (check_status IN ('pending', 'passed', 'failed')),\n    check_report_json TEXT NOT NULL DEFAULT '{}'\n                      CHECK (json_valid(check_report_json) AND json_type(check_report_json) = 'object'),\n    review_status     TEXT NOT NULL DEFAULT 'unreviewed'\n                      CHECK (review_status IN ('unreviewed', 'accepted', 'rework', 'deferred')),\n    review_note       TEXT NOT NULL DEFAULT '',\n    reviewed_at       TEXT,\n    created_at        TEXT NOT NULL,\n    UNIQUE (creation_id, version_no)\n)", 'CREATE INDEX IF NOT EXISTS idx_studio_versions_creation\n    ON studio_versions (creation_id, version_no DESC)', "CREATE TABLE IF NOT EXISTS studio_sessions (\n    id                TEXT PRIMARY KEY,\n    creation_id       TEXT NOT NULL UNIQUE REFERENCES studio_creations (id) ON DELETE RESTRICT,\n    persona_id        TEXT NOT NULL REFERENCES daily_personas (id) ON DELETE RESTRICT,\n    active_thread_id  TEXT,\n    thread_generation INTEGER NOT NULL DEFAULT 0 CHECK (thread_generation >= 0),\n    status            TEXT NOT NULL DEFAULT 'ready'\n                      CHECK (status IN ('ready', 'running', 'needs_verification', 'archived')),\n    created_at        TEXT NOT NULL,\n    updated_at        TEXT NOT NULL\n)", "CREATE TABLE IF NOT EXISTS studio_session_threads (\n    id              TEXT PRIMARY KEY,\n    session_id      TEXT NOT NULL REFERENCES studio_sessions (id) ON DELETE RESTRICT,\n    creation_id     TEXT NOT NULL REFERENCES studio_creations (id) ON DELETE RESTRICT,\n    generation      INTEGER NOT NULL CHECK (generation >= 1),\n    codex_thread_id TEXT NOT NULL,\n    status          TEXT NOT NULL DEFAULT 'active'\n                    CHECK (status IN ('active', 'superseded', 'lost')),\n    handoff_reason  TEXT NOT NULL DEFAULT '',\n    handoff_summary TEXT NOT NULL DEFAULT '',\n    created_at      TEXT NOT NULL,\n    closed_at       TEXT,\n    UNIQUE (session_id, generation)\n)", "CREATE TABLE IF NOT EXISTS studio_turns (\n    id                TEXT PRIMARY KEY,\n    session_id        TEXT NOT NULL REFERENCES studio_sessions (id) ON DELETE RESTRICT,\n    creation_id       TEXT NOT NULL REFERENCES studio_creations (id) ON DELETE RESTRICT,\n    persona_id        TEXT NOT NULL REFERENCES daily_personas (id) ON DELETE RESTRICT,\n    seq               INTEGER NOT NULL CHECK (seq >= 1),\n    request_id        TEXT NOT NULL,\n    actor             TEXT NOT NULL DEFAULT 'persona'\n                      CHECK (actor IN ('persona', 'codex', 'observer', 'system')),\n    mode              TEXT NOT NULL DEFAULT 'discuss'\n                      CHECK (mode IN ('discuss', 'edit', 'system')),\n    prompt_text       TEXT NOT NULL DEFAULT '',\n    reply_text        TEXT NOT NULL DEFAULT '',\n    status            TEXT NOT NULL DEFAULT 'queued'\n                      CHECK (status IN ('queued', 'running', 'completed', 'interrupted', 'failed', 'needs_verification', 'conflict')),\n    codex_thread_id   TEXT,\n    base_sha256       TEXT,\n    result_version_id TEXT,\n    error_code        TEXT,\n    error_message     TEXT NOT NULL DEFAULT '',\n    events_json       TEXT NOT NULL DEFAULT '[]'\n                      CHECK (json_valid(events_json) AND json_type(events_json) = 'array'),\n    created_at        TEXT NOT NULL,\n    updated_at        TEXT NOT NULL,\n    finished_at       TEXT,\n    UNIQUE (session_id, seq),\n    UNIQUE (creation_id, request_id)\n)", 'CREATE INDEX IF NOT EXISTS idx_studio_turns_session\n    ON studio_turns (session_id, seq DESC)', "CREATE TABLE IF NOT EXISTS studio_events (\n    id           TEXT PRIMARY KEY,\n    creation_id  TEXT NOT NULL REFERENCES studio_creations (id) ON DELETE RESTRICT,\n    persona_id   TEXT NOT NULL REFERENCES daily_personas (id) ON DELETE RESTRICT,\n    turn_id      TEXT REFERENCES studio_turns (id) ON DELETE RESTRICT,\n    version_id   TEXT REFERENCES studio_versions (id) ON DELETE RESTRICT,\n    event_type   TEXT NOT NULL,\n    dedupe_key   TEXT NOT NULL UNIQUE,\n    payload_json TEXT NOT NULL DEFAULT '{}'\n                 CHECK (json_valid(payload_json) AND json_type(payload_json) = 'object'),\n    consumed_at  TEXT,\n    created_at   TEXT NOT NULL\n)", 'CREATE INDEX IF NOT EXISTS idx_studio_events_persona_unconsumed\n    ON studio_events (persona_id, created_at ASC)\n    WHERE consumed_at IS NULL')

REQUIRED_TABLES = (
    "studio_creations",
    "studio_versions",
    "studio_sessions",
    "studio_session_threads",
    "studio_turns",
    "studio_events",
)

REQUIRED_INDEXES = (
    "idx_studio_creations_persona",
    "idx_studio_creations_published",
    "idx_studio_versions_creation",
    "idx_studio_turns_session",
    "idx_studio_events_persona_unconsumed",
)


def _validate(conn: sqlite3.Connection) -> None:
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    missing_tables = [t for t in REQUIRED_TABLES if t not in tables]
    if missing_tables:
        raise RuntimeError(f"v144 结构不完整，缺少表：{', '.join(missing_tables)}")
    indexes = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")}
    missing_indexes = [i for i in REQUIRED_INDEXES if i not in indexes]
    if missing_indexes:
        raise RuntimeError(f"v144 结构不完整，缺少索引：{', '.join(missing_indexes)}")
    fk_issues = conn.execute("PRAGMA foreign_key_check").fetchall()
    if fk_issues:
        raise RuntimeError(f"v144 外键检查失败：{fk_issues[:3]}")
    integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
    if integrity != "ok":
        raise RuntimeError(f"v144 完整性检查失败：{integrity}")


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
            return "already_v144"
        if version != SOURCE_VERSION:
            raise RuntimeError(f"仅支持从 v{SOURCE_VERSION} 升级到 v{TARGET_VERSION}，当前为 v{version or '未知'}（禁止跳版）")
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
    parser = argparse.ArgumentParser(description="Upgrade Aevora SQLite database from schema v143 to v144.")
    parser.add_argument("db_path", type=Path)
    args = parser.parse_args()
    print(upgrade(args.db_path))


if __name__ == "__main__":
    main()
