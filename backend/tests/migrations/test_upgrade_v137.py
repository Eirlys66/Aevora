"""v136 -> v137 data preservation, constraints, rollback and no-write replay."""
from pathlib import Path
import hashlib
import importlib.util
import sqlite3

import pytest

ROOT = Path(__file__).parents[3]
spec = importlib.util.spec_from_file_location('upgrade137', ROOT / 'scripts/upgrade_v137.py')
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
FROZEN_SHA = 'f9f1e104b8635496dc72791c28322ad9d65457e7de4df2135fb31adc5908520c'  # 447be60b740aac956b9d6a14c146334ec94ff06a:backend/app/schema.sql


@pytest.fixture
def old_v136(tmp_path):
    from migration_fixtures import open_frozen_schema
    db = tmp_path / 'v136.db'
    with open_frozen_schema('schema_v136.sql', db, expected_sha256=FROZEN_SHA) as c:
        c.execute("INSERT INTO meta VALUES ('schema_version','136','original-time')")
        c.execute("INSERT INTO meta VALUES ('preserve-me','data','original-time')")
    return db


def test_upgrade_and_repeat_preserve_data(old_v136):
    from app.db import init_db
    with pytest.raises(RuntimeError): init_db(old_v136)
    mod.upgrade(old_v136)
    with sqlite3.connect(old_v136) as c:
        assert c.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0] == "137"
        assert c.execute("SELECT value,updated_at FROM meta WHERE key='preserve-me'").fetchone() == ('data', 'original-time')
        snapshot = list(c.iterdump())
    mod.upgrade(old_v136)
    with sqlite3.connect(old_v136) as c: assert list(c.iterdump()) == snapshot
    from test_upgrade_v138 import mod as upgrade138
    upgrade138.upgrade(old_v136)
    from test_upgrade_v139 import mod as upgrade139
    upgrade139.upgrade(old_v136)
    from test_upgrade_v140 import mod as upgrade140
    upgrade140.upgrade(old_v136)
    from test_upgrade_v141 import mod as upgrade141
    upgrade141.upgrade(old_v136)
    from test_upgrade_v142 import mod as upgrade142
    upgrade142.upgrade(old_v136)
    from migration_fixtures import load_upgrade
    load_upgrade(143).upgrade(old_v136)
    load_upgrade(144).upgrade(old_v136)
    load_upgrade(145).upgrade(old_v136)
    load_upgrade(146).upgrade(old_v136)
    load_upgrade(147).upgrade(old_v136)
    load_upgrade(148).upgrade(old_v136)
    from migration_fixtures import upgrade_after_v148
    upgrade_after_v148(old_v136)
    init_db(old_v136)


def test_wrong_version_and_broken_schema_roll_back(old_v136):
    with sqlite3.connect(old_v136) as c:
        c.execute("UPDATE meta SET value='135' WHERE key='schema_version'")
    with pytest.raises(RuntimeError, match='跳版'): mod.upgrade(old_v136)
    with sqlite3.connect(old_v136) as c:
        c.execute("UPDATE meta SET value='136' WHERE key='schema_version'")
        c.execute('DROP TABLE daily_emotion_card_revisions')
        before = list(c.iterdump())
    with pytest.raises(sqlite3.OperationalError): mod.upgrade(old_v136)
    with sqlite3.connect(old_v136) as c: assert list(c.iterdump()) == before


def test_repeat_rejects_damaged_v137(old_v136):
    mod.upgrade(old_v136)
    with sqlite3.connect(old_v136) as c: c.execute('DROP INDEX idx_daily_digest_file_sources_revision')
    with pytest.raises(RuntimeError, match='结构不匹配'): mod.upgrade(old_v136)


def test_business_rows_constraints_and_idle_guard(old_v136):
    from test_daily_nightly_execution import _persona, _domain
    with sqlite3.connect(old_v136) as c:
        _persona(c); _domain(c)
        c.execute("INSERT INTO daily_topics(id,persona_id,domain_id,name,normalized_name,status,origin,created_at,updated_at) VALUES ('t1','p1','d1','旧主题','旧主题','active','model','old','old')")
        c.execute("INSERT INTO daily_topic_digests(id,persona_id,topic_id,current_revision_id,created_at,updated_at) VALUES ('d1','p1','t1','r1','old','old')")
        c.execute("INSERT INTO daily_topic_digest_revisions(id,digest_id,persona_id,topic_id,revision_no,title,relative_path,sha256,body_chars,model_role,created_at) VALUES ('r1','d1','p1','t1',1,'旧标题','old.md',?,3,'nightly_processing','old')", ('a' * 64,))
        c.execute("INSERT INTO daily_nightly_runs(id,persona_id,run_date,status,created_at,updated_at) VALUES ('busy','p1','2026-12-08','planning','old','old')")
        before = list(c.iterdump())
    with pytest.raises(RuntimeError, match='活动处理'): mod.upgrade(old_v136)
    with sqlite3.connect(old_v136) as c:
        assert list(c.iterdump()) == before
        c.execute("UPDATE daily_nightly_runs SET status='completed' WHERE id='busy'")
        columns = [r[1] for r in c.execute('PRAGMA table_info(daily_topic_digest_revisions)')]
        old_row = c.execute('SELECT '+','.join(columns)+' FROM daily_topic_digest_revisions').fetchone()
    mod.upgrade(old_v136)
    with sqlite3.connect(old_v136) as c:
        assert c.execute('SELECT '+','.join(columns)+' FROM daily_topic_digest_revisions').fetchone() == old_row
        assert c.execute("SELECT edit_actor FROM daily_topic_digest_revisions WHERE id='r1'").fetchone()[0] == 'nightly'
        assert c.execute("SELECT nightly_locked FROM daily_topics WHERE id='t1'").fetchone()[0] == 0
        with pytest.raises(sqlite3.IntegrityError): c.execute("UPDATE daily_topic_digest_revisions SET edit_actor='fake' WHERE id='r1'")
        c.execute("UPDATE daily_topics SET nightly_locked=1 WHERE id='t1'")
        with pytest.raises(sqlite3.IntegrityError): c.execute("UPDATE daily_topics SET nightly_locked=0 WHERE id='t1'")
        assert c.execute('PRAGMA foreign_key_check').fetchall() == []


def test_fresh_schema_and_upgraded_schema_have_same_objects(old_v136):
    mod.upgrade(old_v136)
    reference = sqlite3.connect(':memory:')
    try:
        reference.executescript((ROOT/'backend/app/schema.sql').read_text())
        with sqlite3.connect(old_v136) as c:
            # ALTER preserves column order, so compare declarations by column name.
            for table in (*mod.ACTOR_TABLES, 'daily_topics', 'daily_imported_topic_receipts', 'daily_topic_digest_file_sources'):
                actual = {r[1]: r[2:6] for r in c.execute(f'PRAGMA table_info({table})')}
                expected = {r[1]: r[2:6] for r in reference.execute(f'PRAGMA table_info({table})')}
                assert actual == expected, table
    finally:
        reference.close()
