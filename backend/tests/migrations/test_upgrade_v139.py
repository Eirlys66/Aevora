"""Additive v139 migration preserves source rows, receipts and transaction rollback."""
from pathlib import Path
import importlib.util
import sqlite3

import pytest

from test_upgrade_v138 import old_v137, mod as upgrade138
from test_daily_nightly_execution import _persona, _domain, _run, _plan_item

ROOT = Path(__file__).parents[3]
spec = importlib.util.spec_from_file_location('upgrade139', ROOT / 'scripts/upgrade_v139.py')
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)


@pytest.fixture
def old_v138(old_v137):
    upgrade138.upgrade(old_v137)
    with sqlite3.connect(old_v137) as c:
        _persona(c); _domain(c); _run(c); _plan_item(c)
        c.execute("INSERT INTO starcore_notifications(dedupe_key,category,kind,source_kind,source_id,title,body,created_at,updated_at,read_at) VALUES ('old-read','recovered','test','batch','old','标题','正文','before','before','read-before')")
    return old_v137


def test_upgrade_preserves_source_and_read_state_and_replays_without_writes(old_v138):
    from app.db import init_db
    with pytest.raises(RuntimeError, match='v138'):
        init_db(old_v138)
    mod.upgrade(old_v138)
    with sqlite3.connect(old_v138) as c:
        assert c.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone() == ('139',)
        assert c.execute('SELECT created_topic FROM daily_nightly_plan_items').fetchone() == (None,)
        assert c.execute('SELECT read_at FROM starcore_notifications').fetchone() == ('read-before',)
        assert c.execute("SELECT value,updated_at FROM meta WHERE key='preserve-me'").fetchone() == ('data','original-time')
        c.execute("INSERT INTO starcore_activity_reads VALUES ('synthetic','read-once')")
        c.commit()
        before = list(c.iterdump())
    mod.upgrade(old_v138)
    with sqlite3.connect(old_v138) as c:
        assert list(c.iterdump()) == before
        with pytest.raises(sqlite3.IntegrityError):
            c.execute('UPDATE daily_nightly_plan_items SET created_topic=2')
    # The historical assertions above are complete; settle its synthetic active run before the new guard.
    with sqlite3.connect(old_v138) as c:
        c.execute("UPDATE daily_nightly_runs SET status='completed' WHERE id='run1'")
    from test_upgrade_v140 import mod as upgrade140
    upgrade140.upgrade(old_v138)
    from test_upgrade_v141 import mod as upgrade141
    upgrade141.upgrade(old_v138)
    from test_upgrade_v142 import mod as upgrade142
    upgrade142.upgrade(old_v138)
    from migration_fixtures import load_upgrade
    load_upgrade(143).upgrade(old_v138)
    load_upgrade(144).upgrade(old_v138)
    load_upgrade(145).upgrade(old_v138)
    load_upgrade(146).upgrade(old_v138)
    load_upgrade(147).upgrade(old_v138)
    load_upgrade(148).upgrade(old_v138)
    from migration_fixtures import upgrade_after_v148
    upgrade_after_v148(old_v138)
    init_db(old_v138)


def test_wrong_version_and_partial_migration_failure_roll_back(old_v138):
    with sqlite3.connect(old_v138) as c:
        c.execute("UPDATE meta SET value='137' WHERE key='schema_version'")
        before = list(c.iterdump())
    with pytest.raises(RuntimeError, match='跳版'):
        mod.upgrade(old_v138)
    with sqlite3.connect(old_v138) as c:
        assert list(c.iterdump()) == before
        c.execute("UPDATE meta SET value='138' WHERE key='schema_version'")
        c.execute('DROP TABLE daily_nightly_plan_items')
        before = list(c.iterdump())
    with pytest.raises(sqlite3.OperationalError):
        mod.upgrade(old_v138)
    with sqlite3.connect(old_v138) as c:
        assert list(c.iterdump()) == before


def test_replay_rejects_damaged_target(old_v138):
    mod.upgrade(old_v138)
    with sqlite3.connect(old_v138) as c:
        c.execute('DROP TABLE starcore_activity_reads')
    with pytest.raises(RuntimeError, match='结构'):
        mod.upgrade(old_v138)
