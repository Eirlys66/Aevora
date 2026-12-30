"""Frozen in-repo v139 input, preservation, exact target and atomic/no-write replay."""
from pathlib import Path
import hashlib
import importlib.util
import sqlite3

import pytest

ROOT = Path(__file__).parents[3]
spec = importlib.util.spec_from_file_location('upgrade140', ROOT / 'scripts/upgrade_v140.py')
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
FROZEN_SHA = 'fe7fdcf50538e5fae0a0ebdbb4c83d5bf4d9f8aa4776b70cccdfe33b0856cf3f'  # test 6227471 snapshot


@pytest.fixture
def old139(tmp_path):
    from migration_fixtures import open_frozen_schema
    path = tmp_path / 'v139.db'
    with open_frozen_schema('schema_v139.sql', path, expected_sha256=FROZEN_SHA) as conn:
        conn.execute("INSERT INTO meta VALUES ('schema_version','139','original')")
        conn.execute("INSERT INTO meta VALUES ('keep','原样保全','before')")
        conn.execute("INSERT INTO daily_personas(id,label,user_persona,created_at,updated_at) VALUES('p','A','固定用户资料','before','before')")
    return path


def test_preservation_structure_parity_and_no_write_replay(old139, tmp_path):
    from app.db import init_db
    with pytest.raises(RuntimeError, match='v139'):
        init_db(old139)
    mod.upgrade(old139)
    with sqlite3.connect(old139) as conn:
        assert conn.execute("SELECT value FROM meta WHERE key='keep'").fetchone() == ('原样保全',)
        assert conn.execute('SELECT user_persona FROM daily_personas').fetchone() == ('固定用户资料',)
        conn.execute("INSERT INTO daily_user_profile_document(id,updated_at) VALUES(1,'before')")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO daily_user_profile_document(id,updated_at) VALUES(2,'before')")
        conn.commit()
        before = list(conn.iterdump())
    mod.upgrade(old139)
    with sqlite3.connect(old139) as conn:
        assert list(conn.iterdump()) == before
        actual = list(conn.execute("SELECT name,type,sql FROM sqlite_master WHERE name LIKE '%user_profile%' ORDER BY name"))
    fresh = tmp_path/'fresh.db'; init_db(fresh)
    with sqlite3.connect(fresh) as conn:
        expected = list(conn.execute("SELECT name,type,sql FROM sqlite_master WHERE name LIKE '%user_profile%' ORDER BY name"))
    assert actual == expected
    from test_upgrade_v141 import mod as upgrade141
    upgrade141.upgrade(old139)
    from test_upgrade_v142 import mod as upgrade142
    upgrade142.upgrade(old139)
    from migration_fixtures import load_upgrade
    load_upgrade(143).upgrade(old139)
    load_upgrade(144).upgrade(old139)
    load_upgrade(145).upgrade(old139)
    load_upgrade(146).upgrade(old139)
    load_upgrade(147).upgrade(old139)
    load_upgrade(148).upgrade(old139)
    from migration_fixtures import upgrade_after_v148
    upgrade_after_v148(old139)
    init_db(old139)


def test_wrong_version_failure_guard_and_damaged_target(old139, monkeypatch):
    with sqlite3.connect(old139) as conn:
        conn.execute("UPDATE meta SET value='138' WHERE key='schema_version'")
        before = list(conn.iterdump())
    with pytest.raises(RuntimeError, match='跳版'):
        mod.upgrade(old139)
    with sqlite3.connect(old139) as conn:
        assert list(conn.iterdump()) == before
        conn.execute("UPDATE meta SET value='139' WHERE key='schema_version'")
        before = list(conn.iterdump())
    validate = mod._validate
    monkeypatch.setattr(mod,'_validate',lambda conn: (_ for _ in ()).throw(RuntimeError('injected')))
    with pytest.raises(RuntimeError, match='injected'):
        mod.upgrade(old139)
    with sqlite3.connect(old139) as conn:
        assert list(conn.iterdump()) == before
    monkeypatch.setattr(mod,'_validate',validate)
    mod.upgrade(old139)
    with sqlite3.connect(old139) as conn:
        conn.execute('DROP INDEX idx_user_profile_jobs_queue')
    with pytest.raises(RuntimeError, match='结构'):
        mod.upgrade(old139)


def test_active_turn_refuses_migration(old139):
    with sqlite3.connect(old139) as conn:
        conn.execute("INSERT INTO daily_conversations(id,persona_id,title,created_at,updated_at) VALUES('c','p','','before','before')")
        conn.execute("INSERT INTO daily_turns(id,conversation_id,idempotency_key,request_digest,status,seq,user_message_id,created_at,updated_at) VALUES('t','c','k','d','pending',1,'m','before','before')")
        before = list(conn.iterdump())
    with pytest.raises(RuntimeError, match='活动'):
        mod.upgrade(old139)
    with sqlite3.connect(old139) as conn:
        assert list(conn.iterdump()) == before
