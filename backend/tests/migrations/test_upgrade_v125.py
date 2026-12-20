import importlib.util
from pathlib import Path
import sqlite3

import pytest

from historical_schema_fixtures import read_historical_schema

ROOT = Path(__file__).resolve().parents[3]
spec = importlib.util.spec_from_file_location('upgrade125', ROOT / 'scripts/upgrade_v125.py')
migration = importlib.util.module_from_spec(spec)
spec.loader.exec_module(migration)


@pytest.fixture
def old(tmp_path):
    schema = read_historical_schema(124)
    db = tmp_path / 'v124.db'
    conn = sqlite3.connect(db)
    conn.executescript(schema)
    conn.execute("INSERT INTO meta VALUES('schema_version','124','now')")
    conn.execute("INSERT INTO daily_personas(id,label,ai_persona,created_at,updated_at) VALUES('p','原人格','{}','now','now')")
    conn.execute("INSERT INTO daily_conversations(id,persona_id,title,created_at,updated_at) VALUES('c','p','原会话','now','now')")
    conn.execute("INSERT INTO daily_distillations(id,conversation_id,persona_id,status,retain_count,first_turn_seq,last_turn_seq,message_count,char_count,digest,scope_json,created_at,updated_at) VALUES('old','c','p','failed',0,1,1,1,10,'digest','{}','now','now')")
    conn.commit()
    conn.close()
    return db


def test_upgrade_preserves_history_is_idempotent_and_matches_new_cache(old):
    migration.upgrade(old)
    migration.upgrade(old)
    conn = sqlite3.connect(old)
    assert conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0] == '125'
    assert conn.execute('SELECT id,status,operation_id FROM daily_distillations').fetchone() == ('old', 'failed', None)
    assert conn.execute('SELECT COUNT(*) FROM daily_conversation_tool_loads').fetchone()[0] == 0
    fresh = sqlite3.connect(':memory:')
    fresh.executescript((ROOT / 'backend/app/schema.sql').read_text())
    assert conn.execute('PRAGMA table_info(daily_conversation_tool_loads)').fetchall() == fresh.execute('PRAGMA table_info(daily_conversation_tool_loads)').fetchall()
    assert conn.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
    assert not conn.execute('PRAGMA foreign_key_check').fetchall()
    conn.close()
    fresh.close()


def test_wrong_version_incomplete_target_and_active_processing_are_rejected(old):
    conn = sqlite3.connect(old)
    conn.execute("UPDATE meta SET value='123'")
    conn.commit()
    conn.close()
    with pytest.raises(RuntimeError, match='不允许跳版'):
        migration.upgrade(old)
    conn = sqlite3.connect(old)
    conn.execute("UPDATE meta SET value='124'")
    conn.execute("UPDATE daily_distillations SET status='running'")
    conn.commit()
    conn.close()
    with pytest.raises(RuntimeError, match='活动处理'):
        migration.upgrade(old)
    conn = sqlite3.connect(old)
    conn.execute("UPDATE meta SET value='125'")
    conn.execute("UPDATE daily_distillations SET status='failed'")
    conn.commit()
    conn.close()
    with pytest.raises(RuntimeError, match='结构不完整'):
        migration.upgrade(old)


def test_migration_commit_failure_rolls_back(old, monkeypatch):
    real = sqlite3.connect
    class Failing(sqlite3.Connection):
        def execute(self, sql, *args, **kwargs):
            if sql == 'COMMIT':
                raise sqlite3.OperationalError('injected commit failure')
            return super().execute(sql, *args, **kwargs)
    monkeypatch.setattr(migration.sqlite3, 'connect', lambda *a, **kw: real(*a, **kw, factory=Failing))
    with pytest.raises(sqlite3.OperationalError):
        migration.upgrade(old)
    conn = real(old)
    assert conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0] == '124'
    assert 'operation_id' not in {r[1] for r in conn.execute('PRAGMA table_info(daily_distillations)')}
    conn.close()
