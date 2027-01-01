"""Frozen schema_v148 -> v149 explicit upgrade script test."""
from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from app.db import init_db
from migration_fixtures import load_upgrade, open_frozen_schema

FROZEN_V148_SHA = "5fa663935243d5ebb22239ae854c80c54ca8d1bee94b7fbd066437f5b91ed5ce"
mod = load_upgrade(149)


@pytest.fixture
def old_v148(tmp_path: Path) -> Path:
    path = tmp_path / "v148.db"
    with open_frozen_schema("schema_v148.sql", path, expected_sha256=FROZEN_V148_SHA) as conn:
        conn.execute("INSERT INTO meta (key, value, updated_at) VALUES ('schema_version', '148', '2026-12-26T00:00:00Z')")
        conn.execute(
            "INSERT INTO daily_personas (id, label, ai_persona, user_persona, status, created_at, updated_at, core_revision) "
            "VALUES ('p_148', '鸯青', '', '', 'active', '2026-12-26T00:00:00Z', '2026-12-26T00:00:00Z', 1)"
        )
    return path


def test_upgrade_v148_to_v149_idempotent_and_matches_fresh_schema(old_v148: Path, tmp_path: Path):
    assert mod.upgrade(old_v148) == "upgraded"
    assert mod.upgrade(old_v148) == "already_v149"

    fresh = tmp_path / "fresh_v149.db"
    init_db(fresh)

    conn = sqlite3.connect(old_v148)
    fresh_conn = sqlite3.connect(fresh)
    conn.row_factory = sqlite3.Row
    try:
        assert conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()["value"] == "149"
        assert conn.execute("SELECT label FROM daily_personas WHERE id='p_148'").fetchone()["label"] == "鸯青"

        old_tables = {
            r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")
        }
        new_tables = {
            r[0] for r in fresh_conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")
        }
        assert set(mod.REQUIRED_TABLES) <= old_tables

        for table in mod.REQUIRED_TABLES:
            old_cols = [(r[1], r[2], r[3], r[5]) for r in conn.execute(f"PRAGMA table_info({table})")]
            new_cols = [(r[1], r[2], r[3], r[5]) for r in fresh_conn.execute(f"PRAGMA table_info({table})")]
            assert set(old_cols) <= set(new_cols), f"column mismatch on {table}"
    finally:
        conn.close()
        fresh_conn.close()

    assert load_upgrade(150).upgrade(old_v148) == "upgraded"
    assert load_upgrade(151).upgrade(old_v148) == "upgraded"
    assert load_upgrade(152).upgrade(old_v148) == "upgraded"
    assert load_upgrade(153).upgrade(old_v148) == "upgraded"
    assert load_upgrade(154).upgrade(old_v148) == "upgraded"
    assert load_upgrade(155).upgrade(old_v148) == "upgraded"
    assert load_upgrade(156).upgrade(old_v148) == "upgraded"
    assert load_upgrade(157).upgrade(old_v148) == "upgraded"
    assert load_upgrade(158).upgrade(old_v148) == "upgraded"
    init_db(old_v148)


def test_upgrade_v149_rejects_wrong_source_version(old_v148: Path):
    with sqlite3.connect(old_v148) as conn:
        conn.execute("UPDATE meta SET value='147' WHERE key='schema_version'")
        conn.commit()

    with pytest.raises(RuntimeError, match="禁止跳版"):
        mod.upgrade(old_v148)
