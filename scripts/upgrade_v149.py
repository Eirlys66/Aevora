#!/usr/bin/env python3
"""Explicit v148 -> v149 upgrade: add Train Reading Room phase 1 tables.

Stop writers and back up before use. All new tables, indexes and schema_version bump
execute inside one explicit BEGIN IMMEDIATE transaction. Existing rows are preserved.
"""
import argparse
from datetime import datetime, timezone
from pathlib import Path
import sqlite3

SOURCE_VERSION = "148"
TARGET_VERSION = "149"

REQUIRED_TABLES = (
    "reading_books",
    "reading_book_versions",
    "reading_chapters",
    "reading_paragraphs",
    "reading_resources",
    "reading_spaces",
    "reading_progress",
    "reading_highlights",
    "reading_preferences",
    "reading_recommendations",
    "reading_custom_fonts",
)

DDL_STATEMENTS = """
CREATE TABLE IF NOT EXISTS reading_books (
    id                  TEXT PRIMARY KEY,
    title               TEXT NOT NULL,
    author              TEXT NOT NULL DEFAULT '',
    format              TEXT NOT NULL CHECK (format IN ('epub', 'txt')),
    source_sha256       TEXT NOT NULL,
    source_filename     TEXT NOT NULL DEFAULT '',
    source_file_relpath TEXT,
    current_version_id  TEXT,
    cover_relpath       TEXT,
    cover_mime_type     TEXT,
    owner_status        TEXT NOT NULL DEFAULT 'want_to_read'
                        CHECK (owner_status IN ('want_to_read', 'reading', 'paused', 'finished')),
    category            TEXT NOT NULL DEFAULT '',
    tags_json           TEXT NOT NULL DEFAULT '[]'
                        CHECK (json_valid(tags_json) AND json_type(tags_json) = 'array'),
    description         TEXT NOT NULL DEFAULT '',
    import_status       TEXT NOT NULL DEFAULT 'ready'
                        CHECK (import_status IN ('pending', 'ready', 'failed')),
    import_error        TEXT NOT NULL DEFAULT '',
    txt_encoding        TEXT,
    txt_chapter_pattern TEXT,
    visibility          TEXT NOT NULL DEFAULT 'private'
                        CHECK (visibility IN ('private', 'shared')),
    deleted_at          TEXT,
    created_at          TEXT NOT NULL,
    updated_at          TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_reading_books_sha256
    ON reading_books (source_sha256)
    WHERE deleted_at IS NULL;

CREATE INDEX IF NOT EXISTS idx_reading_books_updated
    ON reading_books (deleted_at, updated_at DESC);

CREATE TABLE IF NOT EXISTS reading_book_versions (
    id                 TEXT PRIMARY KEY,
    book_id            TEXT NOT NULL REFERENCES reading_books (id) ON DELETE CASCADE,
    version_number     INTEGER NOT NULL CHECK (version_number >= 1),
    source_sha256      TEXT NOT NULL,
    parse_options_json TEXT NOT NULL DEFAULT '{}'
                       CHECK (json_valid(parse_options_json) AND json_type(parse_options_json) = 'object'),
    chapter_count      INTEGER NOT NULL DEFAULT 0 CHECK (chapter_count >= 0),
    paragraph_count    INTEGER NOT NULL DEFAULT 0 CHECK (paragraph_count >= 0),
    total_chars        INTEGER NOT NULL DEFAULT 0 CHECK (total_chars >= 0),
    toc_json           TEXT NOT NULL DEFAULT '[]'
                       CHECK (json_valid(toc_json) AND json_type(toc_json) = 'array'),
    created_at         TEXT NOT NULL,
    UNIQUE (book_id, version_number)
);

CREATE INDEX IF NOT EXISTS idx_reading_versions_book
    ON reading_book_versions (book_id, version_number DESC);

CREATE TABLE IF NOT EXISTS reading_chapters (
    id              TEXT PRIMARY KEY,
    version_id      TEXT NOT NULL REFERENCES reading_book_versions (id) ON DELETE CASCADE,
    book_id         TEXT NOT NULL REFERENCES reading_books (id) ON DELETE CASCADE,
    chapter_index   INTEGER NOT NULL CHECK (chapter_index >= 0),
    title           TEXT NOT NULL,
    href            TEXT NOT NULL DEFAULT '',
    paragraph_start INTEGER NOT NULL CHECK (paragraph_start >= 0),
    paragraph_count INTEGER NOT NULL CHECK (paragraph_count >= 0),
    char_count      INTEGER NOT NULL DEFAULT 0 CHECK (char_count >= 0),
    UNIQUE (version_id, chapter_index)
);

CREATE INDEX IF NOT EXISTS idx_reading_chapters_version
    ON reading_chapters (version_id, chapter_index ASC);

CREATE TABLE IF NOT EXISTS reading_paragraphs (
    id                 TEXT PRIMARY KEY,
    version_id         TEXT NOT NULL REFERENCES reading_book_versions (id) ON DELETE CASCADE,
    chapter_id         TEXT NOT NULL REFERENCES reading_chapters (id) ON DELETE CASCADE,
    book_id            TEXT NOT NULL REFERENCES reading_books (id) ON DELETE CASCADE,
    chapter_index      INTEGER NOT NULL CHECK (chapter_index >= 0),
    para_index         INTEGER NOT NULL CHECK (para_index >= 0),
    chapter_para_index INTEGER NOT NULL CHECK (chapter_para_index >= 0),
    block_type         TEXT NOT NULL DEFAULT 'p'
                       CHECK (block_type IN ('p', 'h1', 'h2', 'h3', 'blockquote', 'image', 'hr')),
    text               TEXT NOT NULL DEFAULT '',
    char_count         INTEGER NOT NULL DEFAULT 0 CHECK (char_count >= 0),
    resource_id        TEXT,
    image_alt          TEXT NOT NULL DEFAULT '',
    UNIQUE (version_id, para_index)
);

CREATE INDEX IF NOT EXISTS idx_reading_paragraphs_chapter
    ON reading_paragraphs (version_id, chapter_index ASC, chapter_para_index ASC);

CREATE INDEX IF NOT EXISTS idx_reading_paragraphs_book
    ON reading_paragraphs (book_id, version_id, para_index ASC);

CREATE TABLE IF NOT EXISTS reading_resources (
    id         TEXT PRIMARY KEY,
    book_id    TEXT NOT NULL REFERENCES reading_books (id) ON DELETE CASCADE,
    version_id TEXT NOT NULL REFERENCES reading_book_versions (id) ON DELETE CASCADE,
    orig_href  TEXT NOT NULL,
    mime_type  TEXT NOT NULL,
    rel_path   TEXT NOT NULL,
    byte_size  INTEGER NOT NULL CHECK (byte_size >= 0),
    sha256     TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_reading_resources_version
    ON reading_resources (version_id, orig_href);

CREATE TABLE IF NOT EXISTS reading_spaces (
    id                       TEXT PRIMARY KEY,
    book_id                  TEXT NOT NULL REFERENCES reading_books (id) ON DELETE CASCADE,
    space_kind               TEXT NOT NULL CHECK (space_kind IN ('solo', 'coread', 'persona_own')),
    persona_id               TEXT REFERENCES daily_personas (id) ON DELETE CASCADE,
    status                   TEXT NOT NULL DEFAULT 'active'
                             CHECK (status IN ('active', 'revoked', 'archived')),
    reading_status           TEXT NOT NULL DEFAULT 'want_to_read'
                             CHECK (reading_status IN ('want_to_read', 'reading', 'paused', 'finished')),
    persona_access_allowed   INTEGER NOT NULL DEFAULT 0 CHECK (persona_access_allowed IN (0, 1)),
    boundary_mode            TEXT NOT NULL DEFAULT 'accompany'
                             CHECK (boundary_mode IN ('accompany', 'independent')),
    allow_ahead              INTEGER NOT NULL DEFAULT 0 CHECK (allow_ahead IN (0, 1)),
    persona_visible_in_shelf INTEGER NOT NULL DEFAULT 0 CHECK (persona_visible_in_shelf IN (0, 1)),
    current_round            INTEGER NOT NULL DEFAULT 1 CHECK (current_round >= 1),
    perm_version             INTEGER NOT NULL DEFAULT 1 CHECK (perm_version >= 1),
    created_at               TEXT NOT NULL,
    updated_at               TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_reading_spaces_solo
    ON reading_spaces (book_id)
    WHERE space_kind = 'solo';

CREATE UNIQUE INDEX IF NOT EXISTS idx_reading_spaces_persona
    ON reading_spaces (book_id, persona_id)
    WHERE persona_id IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_reading_spaces_lookup
    ON reading_spaces (space_kind, persona_id, status, updated_at DESC);

CREATE TABLE IF NOT EXISTS reading_progress (
    id                     TEXT PRIMARY KEY,
    space_id               TEXT NOT NULL REFERENCES reading_spaces (id) ON DELETE CASCADE,
    book_id                TEXT NOT NULL REFERENCES reading_books (id) ON DELETE CASCADE,
    version_id             TEXT NOT NULL REFERENCES reading_book_versions (id) ON DELETE CASCADE,
    reader_kind            TEXT NOT NULL CHECK (reader_kind IN ('user', 'persona')),
    reader_id              TEXT NOT NULL,
    chapter_index          INTEGER NOT NULL DEFAULT 0 CHECK (chapter_index >= 0),
    para_index             INTEGER NOT NULL DEFAULT 0 CHECK (para_index >= 0),
    char_offset            INTEGER NOT NULL DEFAULT 0 CHECK (char_offset >= 0),
    quote_preview          TEXT NOT NULL DEFAULT '',
    prefix_context         TEXT NOT NULL DEFAULT '',
    suffix_context         TEXT NOT NULL DEFAULT '',
    anchor_status          TEXT NOT NULL DEFAULT 'exact'
                           CHECK (anchor_status IN ('exact', 'relocated', 'unmatched')),
    furthest_chapter_index INTEGER NOT NULL DEFAULT 0 CHECK (furthest_chapter_index >= 0),
    furthest_para_index    INTEGER NOT NULL DEFAULT 0 CHECK (furthest_para_index >= 0),
    furthest_char_offset   INTEGER NOT NULL DEFAULT 0 CHECK (furthest_char_offset >= 0),
    read_ranges_json       TEXT NOT NULL DEFAULT '[]'
                           CHECK (json_valid(read_ranges_json) AND json_type(read_ranges_json) = 'array'),
    progress_ratio         REAL NOT NULL DEFAULT 0.0 CHECK (progress_ratio >= 0.0 AND progress_ratio <= 1.0),
    revision               INTEGER NOT NULL DEFAULT 1 CHECK (revision >= 1),
    updated_at             TEXT NOT NULL,
    UNIQUE (space_id, reader_kind, reader_id)
);

CREATE INDEX IF NOT EXISTS idx_reading_progress_space
    ON reading_progress (space_id, updated_at DESC);

CREATE TABLE IF NOT EXISTS reading_highlights (
    id                TEXT PRIMARY KEY,
    space_id          TEXT NOT NULL REFERENCES reading_spaces (id) ON DELETE CASCADE,
    book_id           TEXT NOT NULL REFERENCES reading_books (id) ON DELETE CASCADE,
    version_id        TEXT NOT NULL REFERENCES reading_book_versions (id) ON DELETE CASCADE,
    round_number      INTEGER NOT NULL DEFAULT 1 CHECK (round_number >= 1),
    author_kind       TEXT NOT NULL CHECK (author_kind IN ('user', 'persona')),
    author_id         TEXT NOT NULL,
    style             TEXT NOT NULL DEFAULT 'highlight'
                      CHECK (style IN ('highlight', 'underline', 'wavy')),
    color_key         TEXT NOT NULL DEFAULT 'brass',
    is_excerpt        INTEGER NOT NULL DEFAULT 0 CHECK (is_excerpt IN (0, 1)),
    visibility        TEXT NOT NULL DEFAULT 'space'
                      CHECK (visibility IN ('private', 'space')),
    chapter_index     INTEGER NOT NULL CHECK (chapter_index >= 0),
    start_para_index  INTEGER NOT NULL CHECK (start_para_index >= 0),
    start_char_offset INTEGER NOT NULL CHECK (start_char_offset >= 0),
    end_para_index    INTEGER NOT NULL CHECK (end_para_index >= 0),
    end_char_offset   INTEGER NOT NULL CHECK (end_char_offset >= 0),
    quote_text        TEXT NOT NULL,
    quote_sha256      TEXT NOT NULL,
    prefix_context    TEXT NOT NULL DEFAULT '',
    suffix_context    TEXT NOT NULL DEFAULT '',
    note_text         TEXT NOT NULL DEFAULT '',
    anchor_status     TEXT NOT NULL DEFAULT 'exact'
                      CHECK (anchor_status IN ('exact', 'relocated', 'unmatched')),
    idempotency_key   TEXT,
    deleted_at        TEXT,
    created_at        TEXT NOT NULL,
    updated_at        TEXT NOT NULL
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_reading_highlights_idemp
    ON reading_highlights (space_id, idempotency_key)
    WHERE idempotency_key IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_reading_highlights_range
    ON reading_highlights (space_id, deleted_at, start_para_index, end_para_index);

CREATE INDEX IF NOT EXISTS idx_reading_highlights_excerpt
    ON reading_highlights (is_excerpt, deleted_at, created_at DESC);

CREATE TABLE IF NOT EXISTS reading_preferences (
    book_id                 TEXT PRIMARY KEY,
    theme_key               TEXT NOT NULL DEFAULT 'follow'
                            CHECK (theme_key IN ('follow', 'ember', 'parchment', 'moonlight', 'pine', 'deep_sea', 'ink_night')),
    layout_mode             TEXT NOT NULL DEFAULT 'scroll'
                            CHECK (layout_mode IN ('scroll', 'paged')),
    page_columns            INTEGER NOT NULL DEFAULT 1 CHECK (page_columns IN (1, 2)),
    font_family             TEXT NOT NULL DEFAULT 'serif',
    custom_font_id          TEXT,
    custom_font_name        TEXT NOT NULL DEFAULT '',
    font_size               INTEGER NOT NULL DEFAULT 18 CHECK (font_size >= 12 AND font_size <= 36),
    line_height             REAL NOT NULL DEFAULT 1.85 CHECK (line_height >= 1.2 AND line_height <= 3.0),
    paragraph_spacing       INTEGER NOT NULL DEFAULT 14 CHECK (paragraph_spacing >= 0 AND paragraph_spacing <= 48),
    page_margin             INTEGER NOT NULL DEFAULT 24 CHECK (page_margin >= 8 AND page_margin <= 96),
    brightness              REAL NOT NULL DEFAULT 1.0 CHECK (brightness >= 0.45 AND brightness <= 1.15),
    user_highlight_color    TEXT NOT NULL DEFAULT 'brass',
    persona_highlight_color TEXT NOT NULL DEFAULT 'sage',
    hide_annotations        INTEGER NOT NULL DEFAULT 0 CHECK (hide_annotations IN (0, 1)),
    hide_partner_position   INTEGER NOT NULL DEFAULT 0 CHECK (hide_partner_position IN (0, 1)),
    updated_at              TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS reading_recommendations (
    id         TEXT PRIMARY KEY,
    book_id    TEXT REFERENCES reading_books (id) ON DELETE SET NULL,
    title      TEXT NOT NULL,
    author     TEXT NOT NULL DEFAULT '',
    reason     TEXT NOT NULL DEFAULT '',
    from_kind  TEXT NOT NULL CHECK (from_kind IN ('user', 'persona')),
    from_id    TEXT NOT NULL,
    to_kind    TEXT NOT NULL CHECK (to_kind IN ('user', 'persona')),
    to_id      TEXT NOT NULL,
    status     TEXT NOT NULL DEFAULT 'pending'
               CHECK (status IN ('pending', 'accepted', 'dismissed')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_reading_recommendations_status
    ON reading_recommendations (status, created_at DESC);

CREATE TABLE IF NOT EXISTS reading_custom_fonts (
    id         TEXT PRIMARY KEY,
    name       TEXT NOT NULL,
    rel_path   TEXT NOT NULL,
    mime_type  TEXT NOT NULL,
    byte_size  INTEGER NOT NULL CHECK (byte_size > 0),
    created_at TEXT NOT NULL
);
"""


def _utcnow_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _table_names(conn: sqlite3.Connection) -> set[str]:
    return {
        str(r[0])
        for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")
    }


def _validate(conn: sqlite3.Connection) -> None:
    tables = _table_names(conn)
    missing = [name for name in REQUIRED_TABLES if name not in tables]
    if missing:
        raise RuntimeError(f"v149 缺少表：{', '.join(missing)}")
    fk_issues = conn.execute("PRAGMA foreign_key_check").fetchall()
    if fk_issues:
        raise RuntimeError(f"v149 外键检查失败：{fk_issues[:3]}")
    integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
    if integrity != "ok":
        raise RuntimeError(f"v149 完整性检查失败：{integrity}")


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
            return "already_v149"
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
    parser = argparse.ArgumentParser(description="Upgrade Aevora SQLite database from schema v148 to v149.")
    parser.add_argument("db_path", type=Path)
    args = parser.parse_args()
    print(upgrade(args.db_path))


if __name__ == "__main__":
    main()
