"""Actual committed v123 -> v124, rollback/idempotence and no old unread replies."""
import importlib.util
from pathlib import Path
import sqlite3,subprocess
import pytest
ROOT=Path(__file__).resolve().parents[2]
spec=importlib.util.spec_from_file_location('upgrade124',ROOT/'scripts/upgrade_v124.py');migration=importlib.util.module_from_spec(spec);spec.loader.exec_module(migration)
@pytest.fixture
def old(tmp_path):
    schema=subprocess.check_output(['git','-C',str(ROOT),'show','cf203575acce93da2e34f78371671b526095d971:backend/app/schema.sql'],text=True)
    db=tmp_path/'v123.db';conn=sqlite3.connect(db);conn.executescript(schema)
    conn.execute("INSERT INTO meta VALUES('schema_version','123','now')")
    conn.execute("INSERT INTO daily_personas(id,label,ai_persona,created_at,updated_at) VALUES('persona','原人格','{}','now','now')")
    conn.commit();conn.close();return db

def test_upgrade_preserves_and_matches_schema(old):
    migration.upgrade(old);migration.upgrade(old)
    conn=sqlite3.connect(old);assert conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0]=='124'
    assert conn.execute('SELECT label FROM daily_personas').fetchone()[0]=='原人格'
    assert conn.execute('SELECT COUNT(*) FROM starcore_notifications').fetchone()[0]==0
    fresh=sqlite3.connect(':memory:');fresh.executescript((ROOT/'backend/app/schema.sql').read_text())
    assert conn.execute('PRAGMA table_info(starcore_notifications)').fetchall()==fresh.execute('PRAGMA table_info(starcore_notifications)').fetchall()
    for name in ['starcore_notifications','starcore_one_open_issue','starcore_feed','starcore_reply']:
        assert conn.execute('SELECT sql FROM sqlite_master WHERE name=?',(name,)).fetchone()==fresh.execute('SELECT sql FROM sqlite_master WHERE name=?',(name,)).fetchone()
    assert conn.execute('PRAGMA integrity_check').fetchone()[0]=='ok';assert not conn.execute('PRAGMA foreign_key_check').fetchall()
    conn.close();fresh.close()

def test_rejects_wrong_version_and_incomplete_target(old):
    conn=sqlite3.connect(old);conn.execute("UPDATE meta SET value='122'");conn.commit();conn.close()
    with pytest.raises(RuntimeError,match='不允许跳版'):migration.upgrade(old)
    conn=sqlite3.connect(old);conn.execute("UPDATE meta SET value='124'");conn.commit();conn.close()
    with pytest.raises(RuntimeError,match='结构不完整'):migration.upgrade(old)

def test_commit_failure_rolls_back(old,monkeypatch):
    real=sqlite3.connect
    class Failing(sqlite3.Connection):
        def execute(self,sql,*a,**kw):
            if sql=='COMMIT':raise sqlite3.OperationalError('injected failure')
            return super().execute(sql,*a,**kw)
    monkeypatch.setattr(migration.sqlite3,'connect',lambda *a,**kw:real(*a,**kw,factory=Failing))
    with pytest.raises(sqlite3.OperationalError):migration.upgrade(old)
    conn=real(old);assert conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0]=='123';assert not conn.execute("SELECT 1 FROM sqlite_master WHERE name='starcore_notifications'").fetchone();conn.close()


def test_upgrade_refuses_active_processing(old):
    conn=sqlite3.connect(old)
    conn.execute("INSERT INTO daily_conversations(id,persona_id,title,created_at,updated_at) VALUES('conv','persona','原会话','now','now')")
    conn.execute("INSERT INTO daily_distillations(id,conversation_id,persona_id,status,retain_count,first_turn_seq,last_turn_seq,message_count,char_count,digest,scope_json,created_at,updated_at) VALUES('batch','conv','persona','running',0,1,1,1,10,'digest','{}','now','now')")
    conn.commit();conn.close()
    with pytest.raises(RuntimeError,match='存在活动处理'):migration.upgrade(old)
    conn=sqlite3.connect(old);assert conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0]=='123';assert not conn.execute("SELECT 1 FROM sqlite_master WHERE name='starcore_notifications'").fetchone();conn.close()
