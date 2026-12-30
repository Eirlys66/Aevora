"""v137 -> v138 per-source wake quota columns: preservation, backfill, replay."""
from pathlib import Path
import hashlib
import importlib.util
import sqlite3

import pytest

ROOT = Path(__file__).parents[3]
spec = importlib.util.spec_from_file_location('upgrade138', ROOT / 'scripts/upgrade_v138.py')
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
FROZEN_SHA = '1e4f2d66cdc6404079cd5c5e6ba3a9d012815c701caf04d91a2b07316054ac6c'  # scripts/migrations/schema_v137.sql


@pytest.fixture
def old_v137(tmp_path):
    from migration_fixtures import open_frozen_schema
    db = tmp_path / 'v137.db'
    with open_frozen_schema('schema_v137.sql', db, expected_sha256=FROZEN_SHA) as c:
        c.execute("INSERT INTO meta VALUES ('schema_version','137','original-time')")
        c.execute("INSERT INTO meta VALUES ('preserve-me','data','original-time')")
        c.execute(
            "INSERT INTO daily_personas (id, label, created_at, updated_at) "
            "VALUES ('persona_x','P1','2026-01-01T00:00:00Z','2026-01-01T00:00:00Z')"
        )
        c.execute(
            "INSERT INTO daily_autonomous_state (persona_id, daily_wake_date, daily_wake_count, "
            "last_wake_source, updated_at) VALUES ('persona_x','2026-12-09',3,'natural','2026-12-09T00:00:00Z')"
        )
    return db


def test_upgrade_backfills_per_source_counts_and_replay_is_noop(old_v137):
    from app.db import init_db
    with pytest.raises(RuntimeError):
        init_db(old_v137)
    mod.upgrade(old_v137)
    with sqlite3.connect(old_v137) as c:
        assert c.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0] == "138"
        assert c.execute("SELECT value,updated_at FROM meta WHERE key='preserve-me'").fetchone() == ('data', 'original-time')
        row = c.execute(
            "SELECT daily_scheduled_count, daily_natural_count, daily_wake_count FROM daily_autonomous_state"
        ).fetchone()
        assert row == (0, 3, 3)
        snapshot = list(c.iterdump())
    mod.upgrade(old_v137)
    with sqlite3.connect(old_v137) as c:
        assert list(c.iterdump()) == snapshot
    from test_upgrade_v139 import mod as upgrade139
    upgrade139.upgrade(old_v137)
    from test_upgrade_v140 import mod as upgrade140
    upgrade140.upgrade(old_v137)
    from test_upgrade_v141 import mod as upgrade141
    upgrade141.upgrade(old_v137)
    from test_upgrade_v142 import mod as upgrade142
    upgrade142.upgrade(old_v137)
    from migration_fixtures import load_upgrade
    load_upgrade(143).upgrade(old_v137)
    load_upgrade(144).upgrade(old_v137)
    load_upgrade(145).upgrade(old_v137)
    load_upgrade(146).upgrade(old_v137)
    load_upgrade(147).upgrade(old_v137)
    load_upgrade(148).upgrade(old_v137)
    from migration_fixtures import upgrade_after_v148
    upgrade_after_v148(old_v137)
    init_db(old_v137)
