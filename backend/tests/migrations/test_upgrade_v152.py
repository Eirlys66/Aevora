"""Frozen schema_v151 -> v152 explicit upgrade script test."""
from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from app.db import init_db
from migration_fixtures import load_upgrade, open_frozen_schema

FROZEN_V151_SHA = "42000f2f6a37e650e513536b7b023420192f97414a4aab5e23bae430cf8b88e4"
mod = load_upgrade(152)


@pytest.fixture
def old_v151(tmp_path: Path) -> Path:
    path = tmp_path / "v151.db"
    with open_frozen_schema("schema_v151.sql", path, expected_sha256=FROZEN_V151_SHA) as conn:
        conn.execute("INSERT INTO meta (key, value, updated_at) VALUES ('schema_version', '151', '2026-12-27T00:00:00Z')")
        conn.execute(
            "INSERT INTO reading_books (id, title, format, source_sha256, import_status, created_at, updated_at) "
            "VALUES ('bk_151', '收尾测试', 'txt', 'sha151', 'ready', '2026-12-27T00:00:00Z', '2026-12-27T00:00:00Z')"
        )
        conn.execute(
            "INSERT INTO reading_book_versions (id, book_id, version_number, source_sha256, created_at) "
            "VALUES ('ver_151', 'bk_151', 1, 'sha151', '2026-12-27T00:00:00Z')"
        )
        conn.execute(
            "INSERT INTO reading_spaces (id, book_id, space_kind, persona_id, status, persona_access_allowed, boundary_mode, current_round, perm_version, created_at, updated_at) "
            "VALUES ('sp_151', 'bk_151', 'solo', NULL, 'active', 0, 'accompany', 1, 1, '2026-12-27T00:00:00Z', '2026-12-27T00:00:00Z')"
        )
    return path


def test_upgrade_v151_to_v152_idempotent_and_matches_fresh_schema(old_v151: Path, tmp_path: Path):
    assert mod.upgrade(old_v151) == "upgraded"
    assert mod.upgrade(old_v151) == "already_v152"

    assert load_upgrade(153).upgrade(old_v151) == "upgraded"
    assert load_upgrade(154).upgrade(old_v151) == "upgraded"
    assert load_upgrade(155).upgrade(old_v151) == "upgraded"
    assert load_upgrade(156).upgrade(old_v151) == "upgraded"
    assert load_upgrade(157).upgrade(old_v151) == "upgraded"
    assert load_upgrade(158).upgrade(old_v151) == "upgraded"
    fresh = tmp_path / "fresh_v153.db"
    init_db(fresh)

    conn = sqlite3.connect(old_v151)
    fresh_conn = sqlite3.connect(fresh)
    conn.row_factory = sqlite3.Row
    try:
        assert conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()["value"] == "158"
        assert conn.execute("SELECT auto_organize_enabled FROM reading_spaces WHERE id='sp_151'").fetchone()[0] == 0
        for tbl in ("reading_organize_jobs", "reading_spaces", "reading_bookmarks", "reading_journals"):
            old_cols = {r[1]: (r[2], r[3], r[5]) for r in conn.execute(f"PRAGMA table_info({tbl})")}
            new_cols = {r[1]: (r[2], r[3], r[5]) for r in fresh_conn.execute(f"PRAGMA table_info({tbl})")}
            assert old_cols == new_cols, f"column mismatch on {tbl}"
    finally:
        conn.close()
        fresh_conn.close()

    init_db(old_v151)


def test_upgrade_v152_rejects_wrong_source_version(old_v151: Path):
    with sqlite3.connect(old_v151) as conn:
        conn.execute("UPDATE meta SET value='150' WHERE key='schema_version'")
        conn.commit()
    with pytest.raises(RuntimeError, match="禁止跳版"):
        mod.upgrade(old_v151)
