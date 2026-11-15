"""Upgrade from the actual committed v121 schema, including rollback evidence."""
import importlib.util
from pathlib import Path
import sqlite3
import subprocess
import pytest
ROOT=Path(__file__).resolve().parents[2]
spec=importlib.util.spec_from_file_location('upgrade122',ROOT/'scripts/upgrade_v122.py');migration=importlib.util.module_from_spec(spec);spec.loader.exec_module(migration)

@pytest.fixture
def old(tmp_path):
    schema=subprocess.check_output(['git','-C',str(ROOT),'show','b123bb358aef40ce5abbca0e77ff41c669c4da9e:backend/app/schema.sql'],text=True)
    p=tmp_path/'v121.db';c=sqlite3.connect(p);c.executescript(schema)
    c.execute("INSERT INTO meta VALUES('schema_version','121','now')")
    c.execute("INSERT INTO daily_personas(id,label,ai_persona,created_at,updated_at) VALUES('persona','保留我','{}','now','now')")
    c.commit();c.close();return p


def test_upgrade_preserves_old_rows_and_is_idempotent(old):
    migration.upgrade(old);migration.upgrade(old)
    c=sqlite3.connect(old);assert c.execute("select value from meta where key='schema_version'").fetchone()[0]=='122'
    assert c.execute('select label from daily_personas').fetchone()[0]=='保留我'
    assert c.execute('select count(*) from daily_chat_streams').fetchone()[0]==0
    assert not c.execute('pragma foreign_key_check').fetchall();c.close()


def test_upgrade_commit_failure_rolls_back_ddl_and_version(old,monkeypatch):
    real=sqlite3.connect
    class Fail(sqlite3.Connection):
        def execute(self,sql,*args,**kw):
            if sql=='COMMIT':raise sqlite3.OperationalError('injected')
            return super().execute(sql,*args,**kw)
    monkeypatch.setattr(migration.sqlite3,'connect',lambda *a,**kw:real(*a,**kw,factory=Fail))
    with pytest.raises(sqlite3.OperationalError):migration.upgrade(old)
    c=real(old);assert c.execute("select value from meta where key='schema_version'").fetchone()[0]=='121'
    assert not c.execute("select 1 from sqlite_master where name='daily_chat_streams'").fetchone();c.close()


def test_upgrade_refuses_active_chat_and_other_versions(old):
    c=sqlite3.connect(old);c.execute("UPDATE meta SET value='119'");c.commit();c.close()
    with pytest.raises(RuntimeError,match='仅支持'):migration.upgrade(old)
    c=sqlite3.connect(old);c.execute("UPDATE meta SET value='121'")
    c.execute("INSERT INTO daily_conversations(id,persona_id,title,created_at,updated_at) VALUES('conv','persona','','now','now')")
    c.execute("INSERT INTO daily_turns(id,conversation_id,idempotency_key,request_digest,status,user_message_id,created_at,updated_at) VALUES('turn','conv','key','digest','pending','absent','now','now')");c.commit();c.close()
    with pytest.raises(RuntimeError,match='活动聊天'):migration.upgrade(old)
