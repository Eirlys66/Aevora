"""Upgrade the actual committed v122 schema; preserve rows and fail atomically."""
import importlib.util
from pathlib import Path
import sqlite3
import subprocess
import pytest

ROOT=Path(__file__).resolve().parents[2]
spec=importlib.util.spec_from_file_location('upgrade123',ROOT/'scripts/upgrade_v123.py')
migration=importlib.util.module_from_spec(spec);spec.loader.exec_module(migration)

@pytest.fixture
def old(tmp_path):
    schema=subprocess.check_output(['git','-C',str(ROOT),'show','be68537b0f8a03db14418b2b6d7e9966da001633:backend/app/schema.sql'],text=True)
    db=tmp_path/'v122.db';conn=sqlite3.connect(db);conn.executescript(schema)
    conn.execute("INSERT INTO meta VALUES('schema_version','122','now')")
    conn.execute("INSERT INTO daily_personas(id,label,ai_persona,created_at,updated_at) VALUES('persona','保留原人格','{}','now','now')")
    conn.commit();conn.close();return db


def test_upgrade_preserves_rows_and_matches_fresh_schema(old):
    migration.upgrade(old);migration.upgrade(old)
    conn=sqlite3.connect(old)
    assert conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0]=='123'
    assert conn.execute('SELECT label FROM daily_personas').fetchone()[0]=='保留原人格'
    fresh=sqlite3.connect(':memory:');fresh.executescript((ROOT/'backend/app/schema.sql').read_text())
    assert conn.execute('PRAGMA table_info(daily_memory_prompts)').fetchall()==fresh.execute('PRAGMA table_info(daily_memory_prompts)').fetchall()
    assert conn.execute("SELECT sql FROM sqlite_master WHERE name='daily_memory_prompts'").fetchone()==fresh.execute("SELECT sql FROM sqlite_master WHERE name='daily_memory_prompts'").fetchone()
    assert conn.execute('SELECT count(*) FROM daily_memory_prompts').fetchone()[0]==0
    assert not conn.execute('PRAGMA foreign_key_check').fetchall();conn.close();fresh.close()


def test_upgrade_commit_failure_rolls_back_schema_and_version(old,monkeypatch):
    real=sqlite3.connect
    class Failing(sqlite3.Connection):
        def execute(self,sql,*args,**kwargs):
            if sql=='COMMIT':raise sqlite3.OperationalError('injected commit failure')
            return super().execute(sql,*args,**kwargs)
    monkeypatch.setattr(migration.sqlite3,'connect',lambda *a,**k:real(*a,**k,factory=Failing))
    with pytest.raises(sqlite3.OperationalError):migration.upgrade(old)
    conn=real(old);assert conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0]=='122'
    assert not conn.execute("SELECT 1 FROM sqlite_master WHERE name='daily_memory_prompts'").fetchone();conn.close()


def test_upgrade_refuses_wrong_version_and_incomplete_target(old):
    conn=sqlite3.connect(old);conn.execute("UPDATE meta SET value='121'");conn.commit();conn.close()
    with pytest.raises(RuntimeError,match='不允许跳版'):migration.upgrade(old)
    conn=sqlite3.connect(old);conn.execute("UPDATE meta SET value='123'");conn.commit();conn.close()
    with pytest.raises(RuntimeError,match='结构不完整'):migration.upgrade(old)


def test_upgrade_refuses_active_chat(old):
    conn=sqlite3.connect(old)
    conn.execute("INSERT INTO daily_conversations(id,persona_id,title,created_at,updated_at) VALUES('conv','persona','','now','now')")
    conn.execute("INSERT INTO daily_turns(id,conversation_id,idempotency_key,request_digest,status,user_message_id,created_at,updated_at) VALUES('turn','conv','key','digest','pending','absent','now','now')")
    conn.commit();conn.close()
    with pytest.raises(RuntimeError,match='活动处理'):migration.upgrade(old)
    conn=sqlite3.connect(old);assert conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0]=='122';conn.close()
