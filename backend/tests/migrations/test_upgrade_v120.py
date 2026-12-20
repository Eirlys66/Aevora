"""Use the real v119 source schema, never a reverse-edited current schema."""
from __future__ import annotations

import importlib.util
import sqlite3
from pathlib import Path

import pytest

from historical_schema_fixtures import read_historical_schema

ROOT = Path(__file__).resolve().parents[3]
spec = importlib.util.spec_from_file_location("upgrade_v120", ROOT / "scripts/upgrade_v120.py")
migration = importlib.util.module_from_spec(spec)
spec.loader.exec_module(migration)


@pytest.fixture
def old_db(tmp_path):
    schema = read_historical_schema(119)
    path = tmp_path / "v119.db"
    target = sqlite3.connect(path, isolation_level=None)
    target.executescript(schema)
    try:
        now = "2026-11-11T00:00:00Z"
        target.execute("PRAGMA foreign_keys=ON")
        work_root = str(tmp_path / "demo")
        target.execute(
            "INSERT INTO projects (id, name, goal, work_root, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?)",
            ("proj_v119", "demo", "验证迁移", work_root, now, now),
        )
        target.execute(
            "INSERT INTO tasks (id, project_id, title, goal, done_criteria, phase, current_proposal_id, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("task_v119", "proj_v119", "迁移任务", "测试", "通过", "authorized", "prop_v119", now, now),
        )
        target.execute(
            "INSERT INTO proposals (id, task_id, version, goal, scope, command_argv, capabilities, done_criteria, risk_notes, project_root, digest, status, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("prop_v119", "task_v119", 1, "目标", "范围", "[]", '["read_project_files"]', "完成", "无", work_root, "sha256:v119", "confirmed", now),
        )
        target.execute(
            "INSERT INTO authorizations (id, task_id, proposal_id, proposal_version, proposal_digest, kind, project_root, capabilities, source, confirmed_by, confirmed_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("auth_v119", "task_v119", "prop_v119", 1, "sha256:v119", "proposal_confirm", work_root, '["read_project_files"]', "ui_button", "owner", now),
        )
        target.execute(
            "INSERT INTO jobs (id, task_id, authorization_id, proposal_id, executor, status, idempotency_key, attempt, max_attempts, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("job_v119", "task_v119", "auth_v119", "prop_v119", "null", "queued", "idem_v119", 0, 3, now, now),
        )
        target.execute("INSERT INTO meta VALUES ('schema_version','119','2026-11-11T00:00:00Z')")
        assert not target.execute("PRAGMA foreign_key_check").fetchall()
    finally:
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
