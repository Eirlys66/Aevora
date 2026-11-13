"""Real v120 source schema; credential migration is atomic with its references."""
from __future__ import annotations
import importlib.util
import json
from pathlib import Path
import sqlite3
import subprocess

import pytest

ROOT=Path(__file__).resolve().parents[2]
spec=importlib.util.spec_from_file_location('upgrade_v121',ROOT/'scripts/upgrade_v121.py')
migration=importlib.util.module_from_spec(spec);spec.loader.exec_module(migration)
SECRET='synthetic-v120-only-secret-value-12345'


@pytest.fixture
def old(tmp_path):
    schema=subprocess.check_output(['git','-C',str(ROOT),'show','3535986d6849f480dfcd8cf9dbc3866b3ad11cbf:backend/app/schema.sql'],text=True)
    path=tmp_path/'old.db';conn=sqlite3.connect(path,isolation_level=None)
    conn.execute('PRAGMA journal_mode=WAL');conn.executescript(schema)
    conn.execute("INSERT INTO meta VALUES ('schema_version','120','2026-11-11T00:00:00Z')")
    manifest=json.dumps({'command':'/usr/bin/python3','args':['server.py'],'env':{'TOOL_KEY':SECRET,'MODE':'normal'},'timeout':30})
    conn.execute("INSERT INTO daily_tool_packages(id,name,transport,runtime_manifest,status,created_at,updated_at) VALUES ('stdio','legacy','local_stdio',?,'ready','now','now')",(manifest,))
    conn.close()
    return path,manifest


def _row(path):
    conn=sqlite3.connect(path)
    try:return conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0],conn.execute("SELECT runtime_manifest FROM daily_tool_packages WHERE id='stdio'").fetchone()[0]
    finally:conn.close()


def test_migration_durable_before_commit_preserves_fields_and_is_idempotent(old,monkeypatch):
    path,raw=old;real=migration._stage
    def stage(*args):
        ref,location=real(*args)
        assert _row(path)==('120',raw)
        assert location.stat().st_mode&0o777==0o600
        assert location.parent.stat().st_mode&0o777==0o700
        return ref,location
    monkeypatch.setattr(migration,'_stage',stage)
    migration.upgrade(path)
    version,encoded=_row(path);manifest=json.loads(encoded)
    assert version=='121' and SECRET not in encoded and 'env' not in manifest
    assert manifest['command']=='/usr/bin/python3' and manifest['args']==['server.py'] and manifest['timeout']==30
    assert manifest['env_keys']==['MODE','TOOL_KEY']
    secret=json.loads((path.parent/'tool_secrets'/(manifest['env_ref']+'.json')).read_text())
    assert json.loads(secret['token'])==json.loads(raw)['env']
    migration.upgrade(path)
    assert _row(path)==(version,encoded)
    assert len(list((path.parent/'tool_secrets').glob('*.json')))==1
    assert SECRET.encode() not in path.read_bytes()
    assert not Path(str(path)+'-wal').exists() or Path(str(path)+'-wal').stat().st_size==0


def test_migration_commit_failure_keeps_old_values_and_cleans_new_files(old,monkeypatch):
    path,raw=old
    real=sqlite3.connect
    class FailCommit(sqlite3.Connection):
        def execute(self,statement,*args,**kwargs):
            if statement=='COMMIT':raise sqlite3.OperationalError('injected commit failure')
            return super().execute(statement,*args,**kwargs)
    monkeypatch.setattr(migration.sqlite3,'connect',lambda *args,**kwargs:real(*args,factory=FailCommit,**kwargs))
    with pytest.raises(sqlite3.OperationalError):migration.upgrade(path)
    assert _row(path)==('120',raw)
    assert not list((path.parent/'tool_secrets').glob('*.json'))


def test_migration_validation_failure_rolls_back_references(old):
    path,raw=old
    conn=sqlite3.connect(path)
    conn.execute('PRAGMA foreign_keys=OFF')
    conn.execute("INSERT INTO jobs(id,task_id,authorization_id,proposal_id,idempotency_key,status,created_at,updated_at) VALUES ('bad','absent','absent','absent','bad','queued','now','now')")
    conn.commit();conn.close()
    with pytest.raises(RuntimeError,match='外键'):migration.upgrade(path)
    assert _row(path)==('120',raw)
    assert not list((path.parent/'tool_secrets').glob('*.json'))


def test_migration_busy_checkpoint_keeps_committed_credentials_and_can_resume(old):
    path,_=old
    reader=sqlite3.connect(path,isolation_level=None)
    reader.execute('BEGIN');reader.execute('SELECT * FROM daily_tool_packages').fetchall()
    try:
        with pytest.raises(RuntimeError,match='已提交'):migration.upgrade(path)
        version,encoded=_row(path)
        assert version=='121'
        ref=json.loads(encoded)['env_ref']
        assert (path.parent/'tool_secrets'/(ref+'.json')).exists()
    finally:reader.execute('ROLLBACK');reader.close()
    migration.upgrade(path)
    assert SECRET.encode() not in path.read_bytes()


def test_migration_refuses_unrelated_versions(old):
    path,raw=old;conn=sqlite3.connect(path);conn.execute("UPDATE meta SET value='119'");conn.commit();conn.close()
    with pytest.raises(RuntimeError,match='仅支持'):migration.upgrade(path)
    assert _row(path)==('119',raw)
    assert not (path.parent/'tool_secrets').exists()
