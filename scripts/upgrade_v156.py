"""Explicit SQLite migration: v155 -> v156 (Reading Room Phase 4D stats, memorial, completion records)."""

from __future__ import annotations

import argparse
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

SOURCE_VERSION = "155"
TARGET_VERSION = "156"

REQUIRED_TABLES = (
    "reading_activity_sessions",
    "reading_memorial_items",
    "reading_completion_records",
)
REQUIRED_INDEXES = (
    "idx_reading_activity_space_date",
    "idx_reading_activity_persona_date",
    "idx_reading_memorial_space",
)

DDL_STATEMENTS = """
-- ================= 列车读书室 · 第四期 D 统计、纪念页与共同完成记录（v156） =================

CREATE TABLE IF NOT EXISTS reading_activity_sessions (
    id                   TEXT PRIMARY KEY,
    space_id             TEXT NOT NULL REFERENCES reading_spaces (id) ON DELETE CASCADE,
    book_id              TEXT NOT NULL REFERENCES reading_books (id) ON DELETE CASCADE,
    persona_id           TEXT REFERENCES daily_personas (id) ON DELETE CASCADE,
    actor_kind           TEXT NOT NULL CHECK (actor_kind IN ('user', 'persona')),
    actor_id             TEXT NOT NULL,
    local_date           TEXT NOT NULL,
    engagement_kind      TEXT NOT NULL CHECK (engagement_kind IN ('deep_read', 'skimmed')),
    active_seconds       INTEGER NOT NULL DEFAULT 0 CHECK (active_seconds >= 0),
    chars_processed      INTEGER NOT NULL DEFAULT 0 CHECK (chars_processed >= 0),
    paragraphs_processed INTEGER NOT NULL DEFAULT 0 CHECK (paragraphs_processed >= 0),
    latency_ms           INTEGER NOT NULL DEFAULT 0 CHECK (latency_ms >= 0),
    chapter_index        INTEGER,
    created_at           TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_reading_activity_space_date
    ON reading_activity_sessions (space_id, local_date DESC);

CREATE INDEX IF NOT EXISTS idx_reading_activity_persona_date
    ON reading_activity_sessions (persona_id, local_date DESC);

CREATE TABLE IF NOT EXISTS reading_memorial_items (
    id                TEXT PRIMARY KEY,
    space_id          TEXT NOT NULL REFERENCES reading_spaces (id) ON DELETE CASCADE,
    book_id           TEXT NOT NULL REFERENCES reading_books (id) ON DELETE CASCADE,
    persona_id        TEXT REFERENCES daily_personas (id) ON DELETE CASCADE,
    kind              TEXT NOT NULL CHECK (kind IN ('favorite_quote', 'favorite_character', 'first_divergence', 'book_review', 'one_liner')),
    author_kind       TEXT NOT NULL CHECK (author_kind IN ('user', 'persona', 'both')),
    author_id         TEXT NOT NULL,
    title             TEXT NOT NULL DEFAULT '',
    body              TEXT NOT NULL,
    source_kind       TEXT NOT NULL DEFAULT '' CHECK (source_kind IN ('', 'highlight', 'annotation', 'journal', 'bookmark', 'invitation')),
    source_id         TEXT,
    anchor_para_index INTEGER,
    is_hidden         INTEGER NOT NULL DEFAULT 0 CHECK (is_hidden IN (0, 1)),
    created_at        TEXT NOT NULL,
    updated_at        TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_reading_memorial_space
    ON reading_memorial_items (space_id, is_hidden, kind, created_at DESC);

CREATE TABLE IF NOT EXISTS reading_completion_records (
    id            TEXT PRIMARY KEY,
    space_id      TEXT NOT NULL REFERENCES reading_spaces (id) ON DELETE CASCADE,
    book_id       TEXT NOT NULL REFERENCES reading_books (id) ON DELETE CASCADE,
    version_id    TEXT NOT NULL REFERENCES reading_book_versions (id) ON DELETE CASCADE,
    round_number  INTEGER NOT NULL DEFAULT 1 CHECK (round_number >= 1),
    reader_kind   TEXT NOT NULL CHECK (reader_kind IN ('user', 'persona')),
    reader_id     TEXT NOT NULL,
    completed_at  TEXT NOT NULL,
    evidence_note TEXT NOT NULL DEFAULT '',
    UNIQUE (space_id, round_number, reader_kind, reader_id)
);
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
        raise RuntimeError(f"v156 缺少表：{', '.join(missing_tables)}")
    indexes = _object_names(conn, "index")
    missing_indexes = [n for n in REQUIRED_INDEXES if n not in indexes]
    if missing_indexes:
        raise RuntimeError(f"v156 缺少索引：{', '.join(missing_indexes)}")
    fk_issues = conn.execute("PRAGMA foreign_key_check").fetchall()
    if fk_issues:
        raise RuntimeError(f"v156 外键检查失败：{fk_issues[:3]}")
    integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
    if integrity != "ok":
        raise RuntimeError(f"v156 完整性检查失败：{integrity}")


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
            return "already_v156"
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
    print(f"upgrade_v156: {status}")


if __name__ == "__main__":
    main()
