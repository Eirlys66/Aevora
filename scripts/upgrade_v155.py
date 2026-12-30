"""Explicit SQLite migration: v154 -> v155 (Reading Room Phase 4C bidirectional invitations)."""

from __future__ import annotations

import argparse
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

SOURCE_VERSION = "154"
TARGET_VERSION = "155"

REQUIRED_TABLES = ("reading_invitations", "reading_invitation_events")
REQUIRED_INDEXES = (
    "idx_reading_invitations_persona_time",
    "idx_reading_invitations_book_persona",
    "idx_reading_invitations_chat_msg",
    "idx_reading_invitations_idem",
    "idx_reading_inv_events_inv",
)

DDL_STATEMENTS = """
CREATE TABLE IF NOT EXISTS reading_invitations (
    id                  TEXT PRIMARY KEY,
    book_id             TEXT REFERENCES reading_books (id) ON DELETE SET NULL,
    book_version_id     TEXT,
    persona_id          TEXT NOT NULL REFERENCES daily_personas (id) ON DELETE CASCADE,
    sender_kind         TEXT NOT NULL CHECK (sender_kind IN ('user', 'persona')),
    sender_id           TEXT NOT NULL,
    recipient_kind      TEXT NOT NULL CHECK (recipient_kind IN ('user', 'persona')),
    recipient_id        TEXT NOT NULL,
    status              TEXT NOT NULL DEFAULT 'pending'
                        CHECK (status IN ('pending', 'later', 'accepted', 'declined')),
    invitation_text     TEXT NOT NULL,
    book_snapshot_json  TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(book_snapshot_json)),
    conversation_id     TEXT REFERENCES daily_conversations (id) ON DELETE SET NULL,
    chat_message_id     TEXT,
    chat_message_role   TEXT CHECK (chat_message_role IS NULL OR chat_message_role IN ('user', 'assistant')),
    space_id            TEXT REFERENCES reading_spaces (id) ON DELETE SET NULL,
    idempotency_key     TEXT,
    accepted_at         TEXT,
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_reading_invitations_persona_time
    ON reading_invitations (persona_id, created_at DESC, id DESC);

CREATE INDEX IF NOT EXISTS idx_reading_invitations_book_persona
    ON reading_invitations (persona_id, book_id, created_at ASC);

CREATE INDEX IF NOT EXISTS idx_reading_invitations_chat_msg
    ON reading_invitations (conversation_id, chat_message_id);

CREATE UNIQUE INDEX IF NOT EXISTS idx_reading_invitations_idem
    ON reading_invitations (sender_kind, persona_id, idempotency_key)
    WHERE idempotency_key IS NOT NULL AND idempotency_key <> '';

CREATE TABLE IF NOT EXISTS reading_invitation_events (
    id              TEXT PRIMARY KEY,
    invitation_id   TEXT NOT NULL REFERENCES reading_invitations (id) ON DELETE CASCADE,
    actor_kind      TEXT NOT NULL CHECK (actor_kind IN ('user', 'persona')),
    actor_id        TEXT NOT NULL,
    action          TEXT NOT NULL CHECK (action IN ('sent', 'accepted', 'later', 'declined')),
    note            TEXT NOT NULL DEFAULT '',
    created_at      TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_reading_inv_events_inv
    ON reading_invitation_events (invitation_id, created_at ASC, id ASC);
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
        raise RuntimeError(f"v155 缺少表：{', '.join(missing_tables)}")
    indexes = _object_names(conn, "index")
    missing_indexes = [n for n in REQUIRED_INDEXES if n not in indexes]
    if missing_indexes:
        raise RuntimeError(f"v155 缺少索引：{', '.join(missing_indexes)}")
    fk_issues = conn.execute("PRAGMA foreign_key_check").fetchall()
    if fk_issues:
        raise RuntimeError(f"v155 外键检查失败：{fk_issues[:3]}")
    integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
    if integrity != "ok":
        raise RuntimeError(f"v155 完整性检查失败：{integrity}")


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
            return "already_v155"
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
    print(f"upgrade_v155: {status}")


if __name__ == "__main__":
    main()
