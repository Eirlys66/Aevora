"""Frozen schema_v152 -> v153 explicit upgrade script test."""
from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from app.db import init_db
from migration_fixtures import load_upgrade, open_frozen_schema

FROZEN_V152_SHA = "43d767df2527ad971932cf0f7a56866a99c41bbb202c576597898f9c2a5c883b"
mod = load_upgrade(153)


@pytest.fixture
def old_v152(tmp_path: Path) -> Path:
    path = tmp_path / "v152.db"
    with open_frozen_schema("schema_v152.sql", path, expected_sha256=FROZEN_V152_SHA) as conn:
        conn.execute("INSERT INTO meta (key, value, updated_at) VALUES ('schema_version', '152', '2026-12-27T00:00:00Z')")
        conn.execute(
            "INSERT INTO reading_books (id, title, format, source_sha256, import_status, created_at, updated_at) "
            "VALUES ('bk_152', '按章开放测试', 'txt', 'sha152', 'ready', '2026-12-27T00:00:00Z', '2026-12-27T00:00:00Z')"
        )
        conn.execute(
            "INSERT INTO reading_book_versions (id, book_id, version_number, source_sha256, created_at) "
            "VALUES ('ver_152', 'bk_152', 1, 'sha152', '2026-12-27T00:00:00Z')"
        )
        conn.execute(
            "INSERT INTO reading_spaces (id, book_id, space_kind, persona_id, status, persona_access_allowed, boundary_mode, current_round, perm_version, created_at, updated_at) "
            "VALUES ('sp_152', 'bk_152', 'solo', NULL, 'active', 0, 'accompany', 1, 1, '2026-12-27T00:00:00Z', '2026-12-27T00:00:00Z')"
        )
    return path


def test_upgrade_v152_to_v153_idempotent_and_matches_fresh_schema(old_v152: Path, tmp_path: Path):
    assert mod.upgrade(old_v152) == "upgraded"
    assert mod.upgrade(old_v152) == "already_v153"
    assert load_upgrade(154).upgrade(old_v152) == "upgraded"
    assert load_upgrade(155).upgrade(old_v152) == "upgraded"
    assert load_upgrade(156).upgrade(old_v152) == "upgraded"
    assert load_upgrade(157).upgrade(old_v152) == "upgraded"
    assert load_upgrade(158).upgrade(old_v152) == "upgraded"

    fresh = tmp_path / "fresh_v153.db"
    init_db(fresh)

    conn = sqlite3.connect(old_v152)
    fresh_conn = sqlite3.connect(fresh)
    conn.row_factory = sqlite3.Row
    try:
        assert conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()["value"] == "158"
        assert conn.execute("SELECT free_reading_enabled FROM reading_spaces WHERE id='sp_152'").fetchone()[0] == 0
        for tbl in ("reading_opened_chapters", "reading_spaces"):
            old_cols = {r[1]: (r[2], r[3], r[5]) for r in conn.execute(f"PRAGMA table_info({tbl})")}
            new_cols = {r[1]: (r[2], r[3], r[5]) for r in fresh_conn.execute(f"PRAGMA table_info({tbl})")}
            assert old_cols == new_cols, f"column mismatch on {tbl}"
    finally:
        conn.close()
        fresh_conn.close()

    init_db(old_v152)


def test_upgrade_v153_rejects_wrong_source_version(old_v152: Path):
    with sqlite3.connect(old_v152) as conn:
        conn.execute("UPDATE meta SET value='151' WHERE key='schema_version'")
        conn.commit()
    with pytest.raises(RuntimeError, match="禁止跳版"):
        mod.upgrade(old_v152)


def test_upgrade_v152_to_v153_backfills_only_trusted_current_version_chapters(tmp_path: Path):
    """P4A-02: v152→v153 一次性从同版本可信 read_spans/read_ranges 恢复开放章，排除 furthest_* 与 unmatched。"""
    repo_root = Path(__file__).resolve().parents[3]
    schema_v152 = (repo_root / "scripts/migrations/schema_v152.sql").read_text(encoding="utf-8")
    db_path = tmp_path / "v152_backfill.db"
    now = "2026-12-27T00:00:00Z"
    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute("PRAGMA foreign_keys = ON")
        conn.executescript(schema_v152)
        conn.execute("INSERT OR REPLACE INTO meta (key, value, updated_at) VALUES ('schema_version', '152', ?)", (now,))
        conn.executemany("INSERT INTO daily_personas (id, label, ai_persona, created_at, updated_at) VALUES (?, ?, 'p', ?, ?)", [('p1', '鸯青', now, now), ('p2', '星见', now, now), ('p3', '砚舟', now, now)])
        conn.execute("INSERT INTO reading_books (id, title, format, source_sha256, current_version_id, import_status, visibility, created_at, updated_at) VALUES ('bk1', '书1', 'txt', 's1', 'v1', 'ready', 'shared', ?, ?)", (now, now))
        conn.execute("INSERT INTO reading_book_versions (id, book_id, version_number, source_sha256, chapter_count, paragraph_count, total_chars, created_at) VALUES ('v0', 'bk1', 1, 's0', 2, 2, 20, ?)", (now,))
        conn.execute("INSERT INTO reading_book_versions (id, book_id, version_number, source_sha256, chapter_count, paragraph_count, total_chars, created_at) VALUES ('v1', 'bk1', 2, 's1', 2, 2, 20, ?)", (now,))
        conn.execute("INSERT INTO reading_chapters (id, version_id, book_id, chapter_index, title, paragraph_start, paragraph_count, char_count) VALUES ('c0', 'v1', 'bk1', 0, '第一章', 0, 1, 10), ('c1', 'v1', 'bk1', 1, '第二章', 1, 1, 10)")
        conn.execute("INSERT INTO reading_paragraphs (id, version_id, book_id, chapter_id, chapter_index, para_index, chapter_para_index, block_type, text, char_count) VALUES ('p0', 'v1', 'bk1', 'c0', 0, 0, 0, 'p', '十个字符的内容在这里', 10), ('p1', 'v1', 'bk1', 'c1', 1, 1, 0, 'p', '第二章十个字符内容！', 10)")
        conn.execute("INSERT INTO reading_spaces (id, book_id, space_kind, persona_id, status, persona_access_allowed, boundary_mode, allow_ahead, current_round, perm_version, created_at, updated_at) VALUES ('sp_ok', 'bk1', 'coread', 'p1', 'active', 1, 'accompany', 0, 1, 1, ?, ?)", (now, now))
        conn.execute("INSERT INTO reading_spaces (id, book_id, space_kind, persona_id, status, persona_access_allowed, boundary_mode, allow_ahead, current_round, perm_version, created_at, updated_at) VALUES ('sp_unmatched', 'bk1', 'coread', 'p2', 'active', 1, 'accompany', 0, 1, 1, ?, ?)", (now, now))
        conn.execute("INSERT INTO reading_spaces (id, book_id, space_kind, persona_id, status, persona_access_allowed, boundary_mode, allow_ahead, current_round, perm_version, created_at, updated_at) VALUES ('sp_oldver', 'bk1', 'coread', 'p3', 'active', 1, 'accompany', 0, 1, 1, ?, ?)", (now, now))
        # 可信同版本仅读 ch0；furthest_chapter_index=1 不得扩大
        conn.execute("INSERT INTO reading_progress (id, space_id, book_id, version_id, reader_kind, reader_id, chapter_index, para_index, char_offset, furthest_chapter_index, furthest_para_index, read_ranges_json, read_spans_json, anchor_status, revision, updated_at) VALUES ('pr1', 'sp_ok', 'bk1', 'v1', 'user', 'owner', 0, 0, 3, 1, 1, '[[0,0]]', '[[0,0,0,3]]', 'exact', 1, ?)", (now,))
        # unmatched 跳过
        conn.execute("INSERT INTO reading_progress (id, space_id, book_id, version_id, reader_kind, reader_id, chapter_index, para_index, char_offset, read_ranges_json, read_spans_json, anchor_status, revision, updated_at) VALUES ('pr2', 'sp_unmatched', 'bk1', 'v1', 'user', 'owner', 0, 0, 3, '[[0,1]]', '[[0,0,1,3]]', 'unmatched', 1, ?)", (now,))
        # 旧版进度跳过
        conn.execute("INSERT INTO reading_progress (id, space_id, book_id, version_id, reader_kind, reader_id, chapter_index, para_index, char_offset, read_ranges_json, read_spans_json, anchor_status, revision, updated_at) VALUES ('pr3', 'sp_oldver', 'bk1', 'v0', 'user', 'owner', 0, 0, 3, '[[0,1]]', '[[0,0,1,3]]', 'exact', 1, ?)", (now,))
        conn.commit()
    assert mod.upgrade(db_path) == "upgraded"
    with closing(sqlite3.connect(db_path)) as conn:
        rows = conn.execute("SELECT space_id, version_id, round_number, chapter_index FROM reading_opened_chapters ORDER BY space_id, chapter_index").fetchall()
    assert rows == [("sp_ok", "v1", 1, 0)]
