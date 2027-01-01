"""Frozen schema_v150 -> v151 explicit upgrade script test."""
from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from app.db import init_db
from migration_fixtures import load_upgrade, open_frozen_schema

FROZEN_V150_SHA = "64b8f43c33b1b984ed2c649d37a5f617fd3e2ab0b4f268444eb53741b678b373"
mod = load_upgrade(151)


@pytest.fixture
def old_v150(tmp_path: Path) -> Path:
    path = tmp_path / "v150.db"
    with open_frozen_schema("schema_v150.sql", path, expected_sha256=FROZEN_V150_SHA) as conn:
        conn.execute("INSERT INTO meta (key, value, updated_at) VALUES ('schema_version', '150', '2026-12-27T00:00:00Z')")
        conn.execute(
            "INSERT INTO reading_books (id, title, format, source_sha256, import_status, created_at, updated_at) "
            "VALUES ('bk_150', '长篇测试', 'txt', 'sha150', 'ready', '2026-12-27T00:00:00Z', '2026-12-27T00:00:00Z')"
        )
        conn.execute(
            "INSERT INTO reading_book_versions (id, book_id, version_number, source_sha256, created_at) "
            "VALUES ('ver_150', 'bk_150', 1, 'sha150', '2026-12-27T00:00:00Z')"
        )
        conn.execute(
            "INSERT INTO reading_spaces (id, book_id, space_kind, persona_id, status, persona_access_allowed, boundary_mode, current_round, perm_version, created_at, updated_at) "
            "VALUES ('sp_150', 'bk_150', 'solo', NULL, 'active', 0, 'accompany', 1, 1, '2026-12-27T00:00:00Z', '2026-12-27T00:00:00Z')"
        )
    return path


def test_upgrade_v150_to_v151_idempotent_and_matches_fresh_schema(old_v150: Path, tmp_path: Path):
    assert mod.upgrade(old_v150) == "upgraded"
    assert mod.upgrade(old_v150) == "already_v151"

    assert load_upgrade(152).upgrade(old_v150) == "upgraded"
    assert load_upgrade(153).upgrade(old_v150) == "upgraded"
    assert load_upgrade(154).upgrade(old_v150) == "upgraded"
    assert load_upgrade(155).upgrade(old_v150) == "upgraded"
    assert load_upgrade(156).upgrade(old_v150) == "upgraded"
    assert load_upgrade(157).upgrade(old_v150) == "upgraded"
    assert load_upgrade(158).upgrade(old_v150) == "upgraded"
    fresh = tmp_path / "fresh_v153.db"
    init_db(fresh)

    conn = sqlite3.connect(old_v150)
    fresh_conn = sqlite3.connect(fresh)
    conn.row_factory = sqlite3.Row
    try:
        assert conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()["value"] == "158"
        assert conn.execute("SELECT title FROM reading_books WHERE id='bk_150'").fetchone()["title"] == "长篇测试"
        for tbl in mod.REQUIRED_TABLES:
            old_cols = {r[1]: (r[2], r[3], r[5]) for r in conn.execute(f"PRAGMA table_info({tbl})")}
            new_cols = {r[1]: (r[2], r[3], r[5]) for r in fresh_conn.execute(f"PRAGMA table_info({tbl})")}
            assert old_cols == new_cols, f"column mismatch on {tbl}"
        conn.execute(
            "INSERT INTO reading_annotation_digests "
            "(id, space_id, book_id, version_id, round_number, scope_kind, chapter_index, digest_text, generated_at, updated_at) "
            "VALUES ('d1', 'sp_150', 'bk_150', 'ver_150', 1, 'space', NULL, '摘要1', '2026-12-27T00:00:00Z', '2026-12-27T00:00:00Z')"
        )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO reading_annotation_digests "
                "(id, space_id, book_id, version_id, round_number, scope_kind, chapter_index, digest_text, generated_at, updated_at) "
                "VALUES ('d2', 'sp_150', 'bk_150', 'ver_150', 1, 'space', NULL, '摘要2', '2026-12-27T00:00:00Z', '2026-12-27T00:00:00Z')"
            )
    finally:
        conn.close()
        fresh_conn.close()

    init_db(old_v150)


def test_upgrade_v151_rejects_wrong_source_version(old_v150: Path):
    with sqlite3.connect(old_v150) as conn:
        conn.execute("UPDATE meta SET value='149' WHERE key='schema_version'")
        conn.commit()
    with pytest.raises(RuntimeError, match="禁止跳版"):
        mod.upgrade(old_v150)
