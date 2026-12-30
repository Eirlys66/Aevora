#!/usr/bin/env python3
"""Explicit v149 -> v150 upgrade: Train Reading Room phase 2 (co-reading, char-level spans, bookmarks, door locks, notifications).

Stop writers and back up before use. Runs inside one BEGIN IMMEDIATE transaction.
"""
import argparse
from datetime import datetime, timezone
from pathlib import Path
import sqlite3

SOURCE_VERSION = "149"
TARGET_VERSION = "150"

REQUIRED_TABLES = (
    "reading_annotations",
    "reading_bookmarks",
    "reading_door_locks",
    "reading_notifications",
    "reading_chat_links",
)

DDL_STATEMENTS = """
CREATE TABLE IF NOT EXISTS reading_annotations (
    id                     TEXT PRIMARY KEY,
    highlight_id           TEXT NOT NULL REFERENCES reading_highlights (id) ON DELETE CASCADE,
    space_id               TEXT NOT NULL REFERENCES reading_spaces (id) ON DELETE CASCADE,
    book_id                TEXT NOT NULL REFERENCES reading_books (id) ON DELETE CASCADE,
    round_number           INTEGER NOT NULL DEFAULT 1 CHECK (round_number >= 1),
    parent_id              TEXT REFERENCES reading_annotations (id) ON DELETE CASCADE,
    author_kind            TEXT NOT NULL CHECK (author_kind IN ('user', 'persona')),
    author_id              TEXT NOT NULL,
    body                   TEXT NOT NULL,
    interaction_mode       TEXT NOT NULL DEFAULT 'note'
                           CHECK (interaction_mode IN ('note', 'leave_for_partner', 'ask_now', 'partner_reply')),
    visibility             TEXT NOT NULL DEFAULT 'space'
                           CHECK (visibility IN ('private', 'space')),
    reply_state            TEXT NOT NULL DEFAULT 'none'
                           CHECK (reply_state IN ('none', 'pending_partner', 'replied', 'seen')),
    pending_for_persona_id TEXT,
    idempotency_key        TEXT,
    deleted_at             TEXT,
    created_at             TEXT NOT NULL,
    updated_at             TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_reading_annotations_idemp
    ON reading_annotations (space_id, idempotency_key)
    WHERE idempotency_key IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_reading_annotations_thread
    ON reading_annotations (highlight_id, deleted_at, created_at ASC);

CREATE INDEX IF NOT EXISTS idx_reading_annotations_pending
    ON reading_annotations (pending_for_persona_id, reply_state, deleted_at);

CREATE TABLE IF NOT EXISTS reading_bookmarks (
    id                  TEXT PRIMARY KEY,
    space_id            TEXT NOT NULL REFERENCES reading_spaces (id) ON DELETE CASCADE,
    book_id             TEXT NOT NULL REFERENCES reading_books (id) ON DELETE CASCADE,
    version_id          TEXT NOT NULL REFERENCES reading_book_versions (id) ON DELETE CASCADE,
    kind                TEXT NOT NULL DEFAULT 'wait' CHECK (kind IN ('wait', 'note')),
    proposer_kind       TEXT NOT NULL CHECK (proposer_kind IN ('user', 'persona')),
    proposer_id         TEXT NOT NULL,
    waiting_for_kind    TEXT NOT NULL DEFAULT 'persona'
                        CHECK (waiting_for_kind IN ('user', 'persona', 'both')),
    chapter_index       INTEGER NOT NULL CHECK (chapter_index >= 0),
    para_index          INTEGER NOT NULL CHECK (para_index >= 0),
    char_offset         INTEGER NOT NULL DEFAULT 0 CHECK (char_offset >= 0),
    quote_preview       TEXT NOT NULL DEFAULT '',
    message             TEXT NOT NULL DEFAULT '',
    status              TEXT NOT NULL DEFAULT 'active'
                        CHECK (status IN ('active', 'partner_arrived', 'both_arrived', 'released', 'cancelled')),
    arrived_notified_at TEXT,
    released_by_kind    TEXT,
    released_at         TEXT,
    idempotency_key     TEXT,
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_reading_bookmarks_idemp
    ON reading_bookmarks (space_id, idempotency_key)
    WHERE idempotency_key IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_reading_bookmarks_active
    ON reading_bookmarks (space_id, kind, status, para_index ASC, char_offset ASC);

CREATE TABLE IF NOT EXISTS reading_door_locks (
    scope_key       TEXT PRIMARY KEY,
    is_locked       INTEGER NOT NULL DEFAULT 0 CHECK (is_locked IN (0, 1)),
    lock_kind       TEXT NOT NULL DEFAULT 'open'
                    CHECK (lock_kind IN ('open', 'manual', 'scheduled_pause')),
    reason          TEXT NOT NULL DEFAULT '',
    resume_at       TEXT,
    resume_timezone TEXT NOT NULL DEFAULT 'Asia/Shanghai',
    lock_version    INTEGER NOT NULL DEFAULT 1 CHECK (lock_version >= 1),
    updated_by      TEXT NOT NULL DEFAULT 'owner',
    updated_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS reading_notifications (
    id                 TEXT PRIMARY KEY,
    space_id           TEXT NOT NULL REFERENCES reading_spaces (id) ON DELETE CASCADE,
    book_id            TEXT NOT NULL REFERENCES reading_books (id) ON DELETE CASCADE,
    persona_id         TEXT,
    thread_key         TEXT NOT NULL,
    kind               TEXT NOT NULL CHECK (kind IN ('reply', 'bookmark_arrived', 'note')),
    highlight_id       TEXT,
    bookmark_id        TEXT,
    event_count        INTEGER NOT NULL DEFAULT 1 CHECK (event_count >= 1),
    status             TEXT NOT NULL DEFAULT 'unread'
                       CHECK (status IN ('unread', 'seen', 'replied', 'dismissed')),
    preview_hidden     INTEGER NOT NULL DEFAULT 0 CHECK (preview_hidden IN (0, 1)),
    latest_actor_label TEXT NOT NULL DEFAULT '',
    latest_snippet     TEXT NOT NULL DEFAULT '',
    opened_at          TEXT,
    created_at         TEXT NOT NULL,
    updated_at         TEXT NOT NULL,
    UNIQUE (space_id, thread_key)
);

CREATE INDEX IF NOT EXISTS idx_reading_notifications_status
    ON reading_notifications (status, updated_at DESC);

CREATE TABLE IF NOT EXISTS reading_chat_links (
    id              TEXT PRIMARY KEY,
    space_id        TEXT NOT NULL REFERENCES reading_spaces (id) ON DELETE CASCADE,
    book_id         TEXT NOT NULL REFERENCES reading_books (id) ON DELETE CASCADE,
    highlight_id    TEXT NOT NULL REFERENCES reading_highlights (id) ON DELETE CASCADE,
    persona_id      TEXT NOT NULL,
    conversation_id TEXT NOT NULL,
    message_id      TEXT NOT NULL,
    chapter_index   INTEGER NOT NULL CHECK (chapter_index >= 0),
    para_index      INTEGER NOT NULL CHECK (para_index >= 0),
    char_offset     INTEGER NOT NULL DEFAULT 0 CHECK (char_offset >= 0),
    quote_text      TEXT NOT NULL DEFAULT '',
    created_at      TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_reading_chat_links_conv
    ON reading_chat_links (conversation_id, created_at DESC);
"""


def _utcnow_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _table_names(conn: sqlite3.Connection) -> set[str]:
    return {str(r[0]) for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {str(r[1]) for r in conn.execute(f"PRAGMA table_info({table})")}


def _validate(conn: sqlite3.Connection) -> None:
    tables = _table_names(conn)
    missing = [name for name in REQUIRED_TABLES if name not in tables]
    if missing:
        raise RuntimeError(f"v150 缺少表：{', '.join(missing)}")
    if "read_spans_json" not in _table_columns(conn, "reading_progress"):
        raise RuntimeError("v150 reading_progress 缺少 read_spans_json 列")
    fk_issues = conn.execute("PRAGMA foreign_key_check").fetchall()
    if fk_issues:
        raise RuntimeError(f"v150 外键检查失败：{fk_issues[:3]}")
    integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
    if integrity != "ok":
        raise RuntimeError(f"v150 完整性检查失败：{integrity}")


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
            return "already_v150"
        if version != SOURCE_VERSION:
            raise RuntimeError(
                f"仅支持从 v{SOURCE_VERSION} 升级到 v{TARGET_VERSION}，当前为 v{version or '未知'}（禁止跳版）"
            )
        conn.execute("BEGIN IMMEDIATE")
        try:
            if "read_spans_json" not in _table_columns(conn, "reading_progress"):
                conn.execute(
                    "ALTER TABLE reading_progress ADD COLUMN read_spans_json TEXT NOT NULL DEFAULT '[]' "
                    "CHECK (json_valid(read_spans_json) AND json_type(read_spans_json) = 'array')"
                )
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
    parser = argparse.ArgumentParser(description="Upgrade Aevora SQLite database from schema v149 to v150.")
    parser.add_argument("db_path", type=Path)
    args = parser.parse_args()
    print(upgrade(args.db_path))


if __name__ == "__main__":
    main()
