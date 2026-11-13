"""Use the real v119 source schema, never a reverse-edited current schema."""
from __future__ import annotations

import importlib.util
import sqlite3
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
BASE_COMMIT = "d464d90876a6474a6ee431fd09c0c755e0397719"
spec = importlib.util.spec_from_file_location("upgrade_v120", ROOT / "scripts/upgrade_v120.py")
migration = importlib.util.module_from_spec(spec)
spec.loader.exec_module(migration)


@pytest.fixture
def old_db(tmp_path, client, low_risk_proposal, settings):
    client.post(f"/api/proposals/{low_risk_proposal['id']}/confirm")
    schema = subprocess.run(["git", "-C", str(ROOT), "show", f"{BASE_COMMIT}:backend/app/schema.sql"], capture_output=True, text=True, check=True).stdout
    path = tmp_path / "v119.db"
    target = sqlite3.connect(path, isolation_level=None)
    target.executescript(schema)
    source = sqlite3.connect(settings.db_path)
    try:
        target.execute("PRAGMA foreign_keys=OFF")
        for table in ("projects", "tasks", "proposals", "authorizations", "jobs"):
            columns = [r[1] for r in target.execute(f"PRAGMA table_info({table})")]
            names = ','.join(columns)
            for row in source.execute(f"SELECT {names} FROM {table}"):
                target.execute(f"INSERT INTO {table} ({names}) VALUES ({','.join('?' for _ in columns)})", row)
        target.execute("INSERT INTO meta VALUES ('schema_version','119','2026-11-11T00:00:00Z')")
        assert not target.execute("PRAGMA foreign_key_check").fetchall()
    finally:
        source.close()
        target.close()
    return path


def test_upgrade_preserves_data_constraints_and_is_idempotent(old_db):
    conn = sqlite3.connect(old_db)
    before = conn.execute("SELECT id,task_id,authorization_id,proposal_id,status,recovery_point FROM jobs").fetchall()
    conn.close()
    migration.upgrade(old_db)
    migration.upgrade(old_db)
    conn = sqlite3.connect(old_db)
    try:
        assert conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0] == '120'
        assert conn.execute("SELECT id,task_id,authorization_id,proposal_id,status,recovery_point FROM jobs").fetchall() == before
        assert conn.execute("SELECT lease_token FROM jobs").fetchone() == (None,)
        assert {r[1] for r in conn.execute("PRAGMA index_list(jobs)")} >= {'idx_jobs_status', 'idx_jobs_lease_until'}
        assert not conn.execute("PRAGMA foreign_key_check").fetchall()
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == 'ok'
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE jobs SET status='invalid'")
    finally:
        conn.close()


def test_upgrade_refuses_live_lease_and_keeps_old_schema(old_db):
    conn = sqlite3.connect(old_db)
    conn.execute("UPDATE jobs SET status='running',lease_owner='old-worker',lease_until='2099-01-01T00:00:00Z'")
    conn.commit()
    conn.close()
    with pytest.raises(RuntimeError, match="活动租约"):
        migration.upgrade(old_db)
    conn = sqlite3.connect(old_db)
    try:
        assert conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0] == '119'
        assert 'lease_token' not in {r[1] for r in conn.execute('PRAGMA table_info(jobs)')}
        assert conn.execute('SELECT status,lease_owner FROM jobs').fetchone() == ('running', 'old-worker')
    finally:
        conn.close()


def test_upgrade_failure_after_alter_rolls_back_everything(old_db):
    conn = sqlite3.connect(old_db)
    conn.execute("PRAGMA foreign_keys=OFF")
    conn.execute("UPDATE jobs SET task_id='missing-task'")
    conn.commit()
    conn.close()
    with pytest.raises(RuntimeError, match="外键"):
        migration.upgrade(old_db)
    conn = sqlite3.connect(old_db)
    try:
        assert 'lease_token' not in {r[1] for r in conn.execute('PRAGMA table_info(jobs)')}
        assert 'idx_jobs_lease_until' not in {r[1] for r in conn.execute('PRAGMA index_list(jobs)')}
        assert conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0] == '119'
    finally:
        conn.close()


def test_upgrade_rejects_unknown_version(old_db):
    conn = sqlite3.connect(old_db)
    conn.execute("UPDATE meta SET value='118'")
    conn.commit()
    conn.close()
    with pytest.raises(RuntimeError, match="仅支持"):
        migration.upgrade(old_db)
