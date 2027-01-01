"""Frozen schema_v149 -> v150 explicit upgrade script test."""
from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from app.db import init_db
from migration_fixtures import load_upgrade, open_frozen_schema

FROZEN_V149_SHA = "dfd1c6c065e711799a97cf6be7abe7518918bc114904c1c6caf0dbd208d52577"
mod = load_upgrade(150)


@pytest.fixture
def old_v149(tmp_path: Path) -> Path:
    path = tmp_path / "v149.db"
    with open_frozen_schema("schema_v149.sql", path, expected_sha256=FROZEN_V149_SHA) as conn:
        conn.execute("INSERT INTO meta (key, value, updated_at) VALUES ('schema_version', '149', '2026-12-26T00:00:00Z')")
        conn.execute(
            "INSERT INTO reading_books (id, title, format, source_sha256, import_status, created_at, updated_at) "
            "VALUES ('bk_149', '旧书', 'txt', 'sha', 'ready', '2026-12-26T00:00:00Z', '2026-12-26T00:00:00Z')"
        )
    return path


def test_upgrade_v149_to_v150_idempotent_and_matches_fresh_schema(old_v149: Path, tmp_path: Path):
    assert mod.upgrade(old_v149) == "upgraded"
    assert mod.upgrade(old_v149) == "already_v150"

    assert load_upgrade(151).upgrade(old_v149) == "upgraded"
    assert load_upgrade(152).upgrade(old_v149) == "upgraded"
    assert load_upgrade(153).upgrade(old_v149) == "upgraded"
    assert load_upgrade(154).upgrade(old_v149) == "upgraded"
    assert load_upgrade(155).upgrade(old_v149) == "upgraded"
    assert load_upgrade(156).upgrade(old_v149) == "upgraded"
    assert load_upgrade(157).upgrade(old_v149) == "upgraded"
    assert load_upgrade(158).upgrade(old_v149) == "upgraded"
    fresh = tmp_path / "fresh_v153.db"
    init_db(fresh)

    conn = sqlite3.connect(old_v149)
    fresh_conn = sqlite3.connect(fresh)
    conn.row_factory = sqlite3.Row
    try:
        assert conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()["value"] == "158"
        assert conn.execute("SELECT title FROM reading_books WHERE id='bk_149'").fetchone()["title"] == "旧书"
        for tbl in (*mod.REQUIRED_TABLES, "reading_progress"):
            old_cols = {r[1]: (r[2], r[3], r[5]) for r in conn.execute(f"PRAGMA table_info({tbl})")}
            new_cols = {r[1]: (r[2], r[3], r[5]) for r in fresh_conn.execute(f"PRAGMA table_info({tbl})")}
            assert old_cols == new_cols, f"column mismatch on {tbl}"
    finally:
        conn.close()
        fresh_conn.close()

    init_db(old_v149)


def test_upgrade_v150_rejects_wrong_source_version(old_v149: Path):
    with sqlite3.connect(old_v149) as conn:
        conn.execute("UPDATE meta SET value='148' WHERE key='schema_version'")
        conn.commit()
    with pytest.raises(RuntimeError, match="禁止跳版"):
        mod.upgrade(old_v149)
