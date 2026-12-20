"""Autonomy Phase 1 migration v134 -> v135 and rollback verification."""
import importlib.util
from pathlib import Path
import sqlite3

import pytest

ROOT = Path(__file__).parents[2]
spec = importlib.util.spec_from_file_location("upgrade135", ROOT / "scripts/upgrade_v135.py")
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)


@pytest.fixture
def old_v134(tmp_path):
    from migration_fixtures import open_frozen_schema
    path = tmp_path / "v134.db"
    with open_frozen_schema("schema_v134.sql", path) as c:
        c.execute("INSERT INTO meta(key,value,updated_at) VALUES ('schema_version','134','now')")
    return path


def test_upgrade_v134_to_v135_is_idempotent_and_preserves_integrity(old_v134):
    mod.upgrade(old_v134)
    with sqlite3.connect(old_v134) as c:
        tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert {"daily_thoughts", "daily_todos", "daily_self_wakeups"} <= tables
        assert c.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0] == "135"
        assert c.execute("PRAGMA foreign_key_check").fetchall() == []
        snapshot = [line for line in c.iterdump() if not line.startswith('INSERT INTO "meta" VALUES(\'schema_version\'')]
    mod.upgrade(old_v134)
    with sqlite3.connect(old_v134) as c:
        assert c.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0] == "135"
        after = [line for line in c.iterdump() if not line.startswith('INSERT INTO "meta" VALUES(\'schema_version\'')]
        assert after == snapshot


def test_rollback_v135_to_v134(old_v134):
    mod.upgrade(old_v134)
    mod.rollback(old_v134)
    with sqlite3.connect(old_v134) as c:
        tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert "daily_thoughts" not in tables
        assert "daily_todos" not in tables
        assert "daily_self_wakeups" not in tables
        assert c.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0] == "134"


def test_rejects_active_writer_and_version_jump(old_v134):
    with sqlite3.connect(old_v134) as c:
        c.execute("UPDATE meta SET value='133' WHERE key='schema_version'")
    with pytest.raises(RuntimeError, match="跳版"):
        mod.upgrade(old_v134)
