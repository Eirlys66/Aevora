#!/usr/bin/env python3
"""将 Aevora 数据库从 schema v150 升级到 v151（列车读书室第三期 · 长篇续读）。"""

from __future__ import annotations

import argparse
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

SOURCE_VERSION = "150"
TARGET_VERSION = "151"

REQUIRED_TABLES = (
    "reading_rounds",
    "reading_chapter_summaries",
    "reading_stage_summaries",
    "reading_fact_versions",
    "reading_annotation_digests",
    "reading_journals",
    "reading_processing_records",
)

REQUIRED_INDEXES = (
    "idx_reading_rounds_space",
    "idx_reading_ch_sum_lookup",
    "idx_reading_stage_sum_lookup",
    "idx_reading_facts_entity",
    "idx_reading_facts_pos",
    "idx_reading_ann_digest_unique",
    "idx_reading_journals_lookup",
    "idx_reading_proc_records_lookup",
)

DDL_STATEMENTS = """
-- ================= 列车读书室 · 第三期 长篇续读（v151） =================

CREATE TABLE IF NOT EXISTS reading_rounds (
    id            TEXT PRIMARY KEY,
    space_id      TEXT NOT NULL REFERENCES reading_spaces (id) ON DELETE CASCADE,
    book_id       TEXT NOT NULL REFERENCES reading_books (id) ON DELETE CASCADE,
    version_id    TEXT NOT NULL REFERENCES reading_book_versions (id) ON DELETE CASCADE,
    round_number  INTEGER NOT NULL CHECK (round_number >= 1),
    status        TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'completed')),
    snapshot_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(snapshot_json)),
    started_at    TEXT NOT NULL,
    completed_at  TEXT,
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL,
    UNIQUE (space_id, round_number)
);

CREATE INDEX IF NOT EXISTS idx_reading_rounds_space
    ON reading_rounds (space_id, round_number DESC);

CREATE TABLE IF NOT EXISTS reading_chapter_summaries (
    id                 TEXT PRIMARY KEY,
    space_id           TEXT NOT NULL REFERENCES reading_spaces (id) ON DELETE CASCADE,
    book_id            TEXT NOT NULL REFERENCES reading_books (id) ON DELETE CASCADE,
    version_id         TEXT NOT NULL REFERENCES reading_book_versions (id) ON DELETE CASCADE,
    round_number       INTEGER NOT NULL DEFAULT 1 CHECK (round_number >= 1),
    chapter_index      INTEGER NOT NULL CHECK (chapter_index >= 0),
    chapter_title      TEXT NOT NULL DEFAULT '',
    covered_end_para   INTEGER NOT NULL DEFAULT 0 CHECK (covered_end_para >= 0),
    covered_end_char   INTEGER NOT NULL DEFAULT 0 CHECK (covered_end_char >= 0),
    summary_text       TEXT NOT NULL,
    key_points_json    TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(key_points_json)),
    sources_json       TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(sources_json)),
    model_role         TEXT NOT NULL DEFAULT 'reading_processing',
    model_name         TEXT NOT NULL DEFAULT '',
    is_manual_override INTEGER NOT NULL DEFAULT 0 CHECK (is_manual_override IN (0, 1)),
    is_stale           INTEGER NOT NULL DEFAULT 0 CHECK (is_stale IN (0, 1)),
    generated_at       TEXT NOT NULL,
    updated_at         TEXT NOT NULL,
    UNIQUE (space_id, version_id, round_number, chapter_index)
);

CREATE INDEX IF NOT EXISTS idx_reading_ch_sum_lookup
    ON reading_chapter_summaries (space_id, round_number, chapter_index ASC);

CREATE TABLE IF NOT EXISTS reading_stage_summaries (
    id                  TEXT PRIMARY KEY,
    space_id            TEXT NOT NULL REFERENCES reading_spaces (id) ON DELETE CASCADE,
    book_id             TEXT NOT NULL REFERENCES reading_books (id) ON DELETE CASCADE,
    version_id          TEXT NOT NULL REFERENCES reading_book_versions (id) ON DELETE CASCADE,
    round_number        INTEGER NOT NULL DEFAULT 1 CHECK (round_number >= 1),
    stage_start_chapter INTEGER NOT NULL CHECK (stage_start_chapter >= 0),
    stage_end_chapter   INTEGER NOT NULL CHECK (stage_end_chapter >= stage_start_chapter),
    covered_end_para    INTEGER NOT NULL DEFAULT 0 CHECK (covered_end_para >= 0),
    covered_end_char    INTEGER NOT NULL DEFAULT 0 CHECK (covered_end_char >= 0),
    summary_text        TEXT NOT NULL,
    sources_json        TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(sources_json)),
    model_role          TEXT NOT NULL DEFAULT 'reading_processing',
    model_name          TEXT NOT NULL DEFAULT '',
    is_manual_override  INTEGER NOT NULL DEFAULT 0 CHECK (is_manual_override IN (0, 1)),
    is_stale            INTEGER NOT NULL DEFAULT 0 CHECK (is_stale IN (0, 1)),
    generated_at        TEXT NOT NULL,
    updated_at          TEXT NOT NULL,
    UNIQUE (space_id, version_id, round_number, stage_start_chapter, stage_end_chapter)
);

CREATE INDEX IF NOT EXISTS idx_reading_stage_sum_lookup
    ON reading_stage_summaries (space_id, round_number, stage_start_chapter ASC);

CREATE TABLE IF NOT EXISTS reading_fact_versions (
    id                 TEXT PRIMARY KEY,
    space_id           TEXT NOT NULL REFERENCES reading_spaces (id) ON DELETE CASCADE,
    book_id            TEXT NOT NULL REFERENCES reading_books (id) ON DELETE CASCADE,
    version_id         TEXT NOT NULL REFERENCES reading_book_versions (id) ON DELETE CASCADE,
    round_number       INTEGER NOT NULL DEFAULT 1 CHECK (round_number >= 1),
    entity_kind        TEXT NOT NULL DEFAULT 'character'
                       CHECK (entity_kind IN ('character', 'event', 'setting', 'relationship', 'clue')),
    entity_name        TEXT NOT NULL,
    fact_key           TEXT NOT NULL,
    fact_value         TEXT NOT NULL,
    known_at_chapter   INTEGER NOT NULL CHECK (known_at_chapter >= 0),
    known_at_para      INTEGER NOT NULL CHECK (known_at_para >= 0),
    known_at_char      INTEGER NOT NULL DEFAULT 0 CHECK (known_at_char >= 0),
    fact_version       INTEGER NOT NULL DEFAULT 1 CHECK (fact_version >= 1),
    supersedes_id      TEXT REFERENCES reading_fact_versions (id) ON DELETE SET NULL,
    source_excerpt     TEXT NOT NULL DEFAULT '',
    source_summary_id  TEXT,
    is_manual_override INTEGER NOT NULL DEFAULT 0 CHECK (is_manual_override IN (0, 1)),
    deleted_at         TEXT,
    created_at         TEXT NOT NULL,
    updated_at         TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_reading_facts_entity
    ON reading_fact_versions (space_id, version_id, round_number, entity_name, fact_key, fact_version DESC);

CREATE INDEX IF NOT EXISTS idx_reading_facts_pos
    ON reading_fact_versions (space_id, known_at_chapter, known_at_para, known_at_char);

CREATE TABLE IF NOT EXISTS reading_annotation_digests (
    id                 TEXT PRIMARY KEY,
    space_id           TEXT NOT NULL REFERENCES reading_spaces (id) ON DELETE CASCADE,
    book_id            TEXT NOT NULL REFERENCES reading_books (id) ON DELETE CASCADE,
    version_id         TEXT NOT NULL REFERENCES reading_book_versions (id) ON DELETE CASCADE,
    round_number       INTEGER NOT NULL DEFAULT 1 CHECK (round_number >= 1),
    scope_kind         TEXT NOT NULL DEFAULT 'space' CHECK (scope_kind IN ('space', 'chapter')),
    chapter_index      INTEGER,
    covered_end_para   INTEGER NOT NULL DEFAULT 0 CHECK (covered_end_para >= 0),
    covered_end_char   INTEGER NOT NULL DEFAULT 0 CHECK (covered_end_char >= 0),
    digest_text        TEXT NOT NULL,
    open_threads_json  TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(open_threads_json)),
    sources_json       TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(sources_json)),
    model_role         TEXT NOT NULL DEFAULT 'reading_processing',
    model_name         TEXT NOT NULL DEFAULT '',
    is_manual_override INTEGER NOT NULL DEFAULT 0 CHECK (is_manual_override IN (0, 1)),
    is_stale           INTEGER NOT NULL DEFAULT 0 CHECK (is_stale IN (0, 1)),
    generated_at       TEXT NOT NULL,
    updated_at         TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_reading_ann_digest_unique
    ON reading_annotation_digests (space_id, version_id, round_number, scope_kind, COALESCE(chapter_index, -1));

CREATE TABLE IF NOT EXISTS reading_journals (
    id                   TEXT PRIMARY KEY,
    space_id             TEXT NOT NULL REFERENCES reading_spaces (id) ON DELETE CASCADE,
    book_id              TEXT NOT NULL REFERENCES reading_books (id) ON DELETE CASCADE,
    version_id           TEXT NOT NULL REFERENCES reading_book_versions (id) ON DELETE CASCADE,
    round_number         INTEGER NOT NULL DEFAULT 1 CHECK (round_number >= 1),
    author_kind          TEXT NOT NULL CHECK (author_kind IN ('user', 'persona')),
    author_id            TEXT NOT NULL,
    visibility           TEXT NOT NULL DEFAULT 'space' CHECK (visibility IN ('private', 'space')),
    title                TEXT NOT NULL DEFAULT '',
    body                 TEXT NOT NULL,
    anchor_chapter_index INTEGER,
    anchor_para_index    INTEGER,
    anchor_char_offset   INTEGER NOT NULL DEFAULT 0 CHECK (anchor_char_offset >= 0),
    covered_end_para     INTEGER,
    covered_end_char     INTEGER,
    model_role           TEXT NOT NULL DEFAULT '',
    model_name           TEXT NOT NULL DEFAULT '',
    is_generated         INTEGER NOT NULL DEFAULT 0 CHECK (is_generated IN (0, 1)),
    deleted_at           TEXT,
    created_at           TEXT NOT NULL,
    updated_at           TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_reading_journals_lookup
    ON reading_journals (space_id, round_number, author_kind, updated_at DESC);

CREATE TABLE IF NOT EXISTS reading_processing_records (
    id              TEXT PRIMARY KEY,
    space_id        TEXT NOT NULL REFERENCES reading_spaces (id) ON DELETE CASCADE,
    book_id         TEXT NOT NULL REFERENCES reading_books (id) ON DELETE CASCADE,
    version_id      TEXT NOT NULL REFERENCES reading_book_versions (id) ON DELETE CASCADE,
    round_number    INTEGER NOT NULL DEFAULT 1 CHECK (round_number >= 1),
    actor_kind      TEXT NOT NULL CHECK (actor_kind IN ('user', 'persona', 'system')),
    actor_id        TEXT NOT NULL,
    engagement_kind TEXT NOT NULL CHECK (engagement_kind IN ('organized', 'skimmed', 'deep_read', 'disclosure_ack')),
    target_kind     TEXT NOT NULL DEFAULT '',
    target_id       TEXT NOT NULL DEFAULT '',
    chapter_index   INTEGER,
    detail_json     TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(detail_json)),
    created_at      TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_reading_proc_records_lookup
    ON reading_processing_records (space_id, engagement_kind, created_at DESC);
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
    missing_tables = [name for name in REQUIRED_TABLES if name not in tables]
    if missing_tables:
        raise RuntimeError(f"v151 缺少表：{', '.join(missing_tables)}")
    indexes = _object_names(conn, "index")
    missing_indexes = [name for name in REQUIRED_INDEXES if name not in indexes]
    if missing_indexes:
        raise RuntimeError(f"v151 缺少索引：{', '.join(missing_indexes)}")
    fk_issues = conn.execute("PRAGMA foreign_key_check").fetchall()
    if fk_issues:
        raise RuntimeError(f"v151 外键检查失败：{fk_issues[:3]}")
    integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
    if integrity != "ok":
        raise RuntimeError(f"v151 完整性检查失败：{integrity}")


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
            return "already_v151"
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
    parser = argparse.ArgumentParser(description="Upgrade Aevora SQLite database from schema v150 to v151.")
    parser.add_argument("db_path", type=Path)
    args = parser.parse_args()
    print(upgrade(args.db_path))


if __name__ == "__main__":
    main()
