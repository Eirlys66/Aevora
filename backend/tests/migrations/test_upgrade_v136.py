"""Explicit v135 -> v136 migration and rollback verification against frozen published v135 schema."""
import importlib.util
from pathlib import Path
import sqlite3

import pytest

ROOT = Path(__file__).parents[3]
spec = importlib.util.spec_from_file_location("upgrade136", ROOT / "scripts/upgrade_v136.py")
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)


@pytest.fixture
def old_v135(tmp_path):
    from migration_fixtures import open_frozen_schema
    path = tmp_path / "v135.db"
    with open_frozen_schema("schema_v135.sql", path) as c:
        c.execute("INSERT INTO meta(key,value,updated_at) VALUES ('schema_version','135','now')")
    return path


def test_published_v135_is_rejected_before_upgrade_and_usable_after_v136(old_v135):
    from app.db import init_db

    # Unmigrated v135 must be rejected by init_db (never silently opened with missing turn_kind)
    with pytest.raises(RuntimeError, match="v135"):
        init_db(old_v135)

    mod.upgrade(old_v135)
    with sqlite3.connect(old_v135) as c:
        tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert {"daily_autonomous_state", "daily_autonomous_wake_claims"} <= tables
        turn_cols = {r[1] for r in c.execute("PRAGMA table_info(daily_turns)")}
        assert {"turn_kind", "wake_meta_json"} <= turn_cols
        assert c.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0] == "136"
        assert c.execute("PRAGMA foreign_key_check").fetchall() == []
        snapshot = list(c.iterdump())

    # Idempotent repeatable upgrade
    mod.upgrade(old_v135)
    with sqlite3.connect(old_v135) as c:
        assert list(c.iterdump()) == snapshot

    # Current code requires the next explicit migration too.
    from test_upgrade_v137 import mod as upgrade137
    upgrade137.upgrade(old_v135)
    from test_upgrade_v138 import mod as upgrade138
    upgrade138.upgrade(old_v135)
    from test_upgrade_v139 import mod as upgrade139
    upgrade139.upgrade(old_v135)
    from test_upgrade_v140 import mod as upgrade140
    upgrade140.upgrade(old_v135)
    from test_upgrade_v141 import mod as upgrade141
    upgrade141.upgrade(old_v135)
    from test_upgrade_v142 import mod as upgrade142
    upgrade142.upgrade(old_v135)
    from migration_fixtures import load_upgrade
    load_upgrade(143).upgrade(old_v135)
    load_upgrade(144).upgrade(old_v135)
    load_upgrade(145).upgrade(old_v135)
    load_upgrade(146).upgrade(old_v135)
    load_upgrade(147).upgrade(old_v135)
    load_upgrade(148).upgrade(old_v135)
    from migration_fixtures import upgrade_after_v148
    upgrade_after_v148(old_v135)
    init_db(old_v135)


def test_rollback_v136_to_v135_and_rejects_version_jump(old_v135):
    mod.upgrade(old_v135)
    mod.rollback(old_v135)
    with sqlite3.connect(old_v135) as c:
        tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert "daily_autonomous_state" not in tables
        assert "daily_autonomous_wake_claims" not in tables
        assert c.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0] == "135"

    with sqlite3.connect(old_v135) as c:
        c.execute("UPDATE meta SET value='134' WHERE key='schema_version'")
    with pytest.raises(RuntimeError, match="跳版"):
        mod.upgrade(old_v135)
