"""Regression cases for the SQLite/lease review, on temporary databases only."""
from __future__ import annotations

import asyncio
import json
import sqlite3
import threading
import time
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path

import pytest

from app.db import connect, tx
from app.errors import Conflict
from app.executor import ExecutionRequest, ExecutorUnavailable
from app.services import artifacts, daily, daily_memories, jobs, sqlite_maintenance, tool_packages
from worker import main as worker


@pytest.fixture
def claimed(client, low_risk_proposal, settings):
    job = client.post(f"/api/proposals/{low_risk_proposal['id']}/confirm").json()["job"]
    result = jobs.claim_next_job(settings, "same-worker")
    assert result["id"] == job["id"]
    return result


def _current(settings, job):
    conn = connect(settings.db_path)
    try:
        return dict(conn.execute("SELECT * FROM jobs WHERE id=?", (job["id"],)).fetchone())
    finally:
        conn.close()


def _expire(settings, job):
    conn = connect(settings.db_path)
    try:
        conn.execute("UPDATE jobs SET lease_until='2000-01-01T00:00:00Z' WHERE id=?", (job["id"],))
    finally:
        conn.close()


def test_same_worker_id_does_not_allow_old_claim_to_write(settings, claimed):
    # Simulate a deliberate future administrative requeue; a reused label must
    # not allow the earlier execution to masquerade as this fresh claim.
    conn = connect(settings.db_path)
    try:
        conn.execute("UPDATE jobs SET status='queued' WHERE id=?", (claimed["id"],))
    finally:
        conn.close()
    w1 = worker.Worker(settings, worker_id="same-worker")
    w2 = worker.Worker(settings, worker_id="same-worker")
    assert w1.worker_id == w2.worker_id
    fresh = jobs.claim_next_job(settings, w2.worker_id)
    assert fresh["lease_token"] != claimed["lease_token"]
    assert len(fresh["lease_token"]) == 32
    with pytest.raises(Conflict):
        jobs.finish_job(settings, claimed["id"], "failed", lease_token=claimed["lease_token"])
    jobs.heartbeat(settings, fresh["id"], w2.worker_id, lease_token=fresh["lease_token"])
    assert _current(settings, fresh)["status"] == "leased"


def test_two_same_named_workers_concurrently_claim_once(client, low_risk_proposal, settings):
    client.post(f"/api/proposals/{low_risk_proposal['id']}/confirm")
    barrier = threading.Barrier(2)
    results = []
    errors = []
    def claim():
        try:
            barrier.wait(timeout=3)
            results.append(jobs.claim_next_job(settings, "same-worker"))
        except BaseException as exc:
            errors.append(exc)
    threads = [threading.Thread(target=claim) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5)
    assert not errors
    assert len(results) == 2
    assert sum(row is not None for row in results) == 1


@pytest.mark.parametrize("operation", ["heartbeat", "persist", "started", "output", "finish"])
@pytest.mark.parametrize("lease_state", ["wrong_token", "expired", "reclaimed"])
def test_expired_owner_cannot_write(settings, claimed, operation, lease_state):
    lease_token = "wrong-token" if lease_state == "wrong_token" else claimed["lease_token"]
    if lease_state != "wrong_token":
        _expire(settings, claimed)
    if lease_state == "reclaimed":
        assert len(jobs.reclaim_expired_leases(settings)) == 1
    before = _current(settings, claimed)
    with pytest.raises(Conflict):
        if operation == "heartbeat":
            jobs.heartbeat(settings, claimed["id"], "same-worker", lease_token=lease_token)
        elif operation == "persist":
            jobs.persist_recovery_point(settings, claimed["id"], "same-worker", {"bad": True}, lease_token=lease_token)
        elif operation == "started":
            jobs.record_process_started(settings, claimed["id"], "same-worker", lease_token=lease_token, payload={}, recovery_point={"bad": True})
        elif operation == "finish":
            jobs.finish_job(settings, claimed["id"], "succeeded", lease_token=lease_token)
        else:
            from io import BytesIO
            conn = connect(settings.db_path)
            try:
                project_id = conn.execute("SELECT project_id FROM tasks WHERE id=?", (claimed["task_id"],)).fetchone()[0]
            finally:
                conn.close()
            artifacts.save_upload(settings, project_id, stream=BytesIO(b"late"), filename="late.txt", task_id=claimed["task_id"], job_id=claimed["id"], kind="job_output", lease_token=lease_token)
    assert _current(settings, claimed) == before
    assert not list(settings.artifacts_dir.rglob("*.txt"))


def test_default_worker_identity_is_unique(settings):
    a, b = worker.Worker(settings), worker.Worker(settings)
    assert a.worker_id != b.worker_id
    assert str(worker.os.getpid()) in a.worker_id
    assert worker.socket.gethostname() in a.worker_id


def test_finish_merges_recovery_identity(settings, claimed):
    point = {"manifest": ["before"], "token": "process-token", "identity": {"pid": 123}, "project_root": "/example"}
    jobs.persist_recovery_point(settings, claimed["id"], "same-worker", point, lease_token=claimed["lease_token"])
    result = jobs.finish_job(settings, claimed["id"], "needs_verification", lease_token=claimed["lease_token"], recovery_point={"stage": "finished"})
    assert json.loads(result["recovery_point"]) == {**point, "stage": "finished"}


class FakeSandbox:
    def __init__(self):
        self.recovered = []
        self.cancelled = []
    def recover(self, job_id, point):
        self.recovered.append(point)
        return {"action": "manual_verification_required", "rerun": False}
    def cancel(self, handle):
        self.cancelled.append(handle)


def _sandbox(settings, claimed):
    conn = connect(settings.db_path)
    try:
        conn.execute("UPDATE jobs SET executor='sandbox' WHERE id=?", (claimed["id"],))
    finally:
        conn.close()
    claimed["executor"] = "sandbox"


def _reports(settings, claimed):
    conn = connect(settings.db_path)
    try:
        return [json.loads(row[0]) for row in conn.execute("SELECT payload FROM events WHERE task_id=? AND type='job.recovery_report'", (claimed["task_id"],))]
    finally:
        conn.close()


def test_heartbeat_give_up_preserves_manifest_and_recovers(settings, claimed, monkeypatch):
    _sandbox(settings, claimed)
    point = {"manifest": ["baseline"], "token": "process-token", "identity": {"pid": 42}, "project_root": "/example"}
    jobs.persist_recovery_point(settings, claimed["id"], "same-worker", point, lease_token=claimed["lease_token"])
    fake = FakeSandbox()
    monkeypatch.setattr(worker, "get_executor", lambda *_: fake)
    beat = worker.Heartbeat(settings, claimed["id"], "same-worker", 30, lease_token=claimed["lease_token"])
    beat._give_up(RuntimeError("heartbeat unavailable"))
    result = _current(settings, claimed)
    assert result["status"] == "needs_verification"
    assert json.loads(result["recovery_point"]) == point
    assert fake.recovered == [point]
    assert len(_reports(settings, claimed)) == 1


@pytest.mark.parametrize("error", [RuntimeError("after Popen"), ExecutorUnavailable("identity timed out")])
def test_sandbox_start_exception_recovers_and_never_claims_unexecuted(settings, claimed, monkeypatch, error):
    _sandbox(settings, claimed)
    fake = FakeSandbox()
    root = settings.projects_dir / "demo"
    request = ExecutionRequest(job_id=claimed["id"], task_id=claimed["task_id"], project_id="project", worker_id="same-worker", lease_token=claimed["lease_token"], project_root=str(root), goal="g", scope="s", argv=["true"], capabilities=[], done_criteria="d")
    def start(req):
        jobs.persist_recovery_point(settings, req.job_id, req.worker_id, {"token": "process-token", "identity": {"pid": 42}}, lease_token=req.lease_token)
        raise error
    fake.start = start
    monkeypatch.setattr(worker, "get_executor", lambda *_: fake)
    monkeypatch.setattr(worker, "build_request", lambda *_: request)
    worker.Worker(settings, worker_id="same-worker").execute(claimed)
    result = _current(settings, claimed)
    assert result["status"] == "needs_verification"
    point = json.loads(result["recovery_point"])
    assert point["token"] == "process-token" and point["identity"] == {"pid": 42}
    assert "manifest" in point and point["project_root"] == str(root)
    assert point["executed"] is None
    assert fake.recovered == [point]
    assert len(_reports(settings, claimed)) == 1


def test_heartbeat_runs_during_executor_start(settings, claimed, monkeypatch):
    hit = threading.Event()
    real = jobs.heartbeat
    def heartbeat(*args, **kwargs):
        result = real(*args, **kwargs)
        hit.set()
        return result
    monkeypatch.setattr(jobs, "heartbeat", heartbeat)
    fake = FakeSandbox()
    def start(_):
        assert hit.wait(2), "heartbeat must run before start returns"
        raise ExecutorUnavailable("test completed")
    fake.start = start
    monkeypatch.setattr(worker, "get_executor", lambda *_: fake)
    worker.Worker(replace(settings, lease_seconds=3), worker_id="same-worker").execute(claimed)
    assert hit.is_set()
    assert _current(settings, claimed)["status"] == "not_implemented"


def test_heartbeat_deadline_survives_blocked_database_call(settings, claimed, monkeypatch):
    blocked, release, lost = threading.Event(), threading.Event(), threading.Event()
    def heartbeat(*_args, **_kwargs):
        blocked.set()
        release.wait(2)
    monkeypatch.setattr(jobs, "heartbeat", heartbeat)
    beat = worker.Heartbeat(settings, claimed["id"], "same-worker", 0.3, lease_token=claimed["lease_token"], on_lost=lost.set, max_failures=100)
    beat.start()
    try:
        assert blocked.wait(1)
        assert lost.wait(0.8), "blocked renewal cannot postpone lease-loss cancellation"
        assert beat.lost_reason
    finally:
        release.set()
        beat.stop()


def test_slow_tx_warns_with_caller_and_rolls_back(settings, client, caplog):
    conn = connect(settings.db_path)
    try:
        with pytest.raises(RuntimeError), caplog.at_level("WARNING", logger="aevora.db"):
            with tx(conn):
                conn.execute("INSERT INTO meta VALUES ('rollback_probe','x','now')")
                time.sleep(0.21)
                raise RuntimeError("rollback")
        assert conn.execute("SELECT 1 FROM meta WHERE key='rollback_probe'").fetchone() is None
        assert "test_sqlite_lease_review.py" in caplog.text
        assert "slow transaction" in caplog.text
    finally:
        conn.close()


@pytest.mark.parametrize("operation", ["update", "import"])
def test_secret_commit_failure_keeps_old_file(settings, client, monkeypatch, operation):
    from test_tool_packages_sqlite import PACKAGE, TOOL_READ, _catalog
    _catalog(monkeypatch, [TOOL_READ])
    package = tool_packages.add_package(settings, dict(PACKAGE))
    old_file = tool_packages._secrets_path(settings)
    before = old_file.read_bytes()
    conn = connect(settings.db_path)
    old_ref = conn.execute("SELECT secret_ref FROM daily_tool_packages WHERE id=?", (package["id"],)).fetchone()[0]
    conn.close()
    @contextmanager
    def fail_commit(conn):
        with tx(conn):
            yield conn
            raise RuntimeError("injected before COMMIT")
    monkeypatch.setattr(tool_packages, "tx", fail_commit)
    if operation == "update":
        action = lambda: tool_packages.update_package(settings, package["id"], {"token": "new-test-token"})
    else:
        legacy = tool_packages._legacy_path(settings)
        legacy.write_text(json.dumps({"version": 1, "packages": {"legacy": {"label": "other", "endpoint": "https://example.invalid/mcp", "token": "new-test-token", "tools": [TOOL_READ]}}, "personas": {}}))
        action = lambda: tool_packages.import_legacy_json(settings)
    with pytest.raises(RuntimeError, match="injected"):
        action()
    assert old_file.read_bytes() == before
    assert tool_packages._load_secret(settings, old_ref) == PACKAGE["token"]
    assert not list((settings.db_path.parent / "tool_secrets").glob("secfile_*.json"))
    if operation == "import":
        assert legacy.exists()


def test_secret_update_commit_retires_old_only_after_commit(settings, client, monkeypatch):
    from test_tool_packages_sqlite import PACKAGE, TOOL_READ, _catalog
    _catalog(monkeypatch, [TOOL_READ])
    package = tool_packages.add_package(settings, dict(PACKAGE))
    active = []
    real_connect = tool_packages._connect
    def tracking_connect(settings):
        conn = real_connect(settings)
        active.append(conn)
        return conn
    real_atomic = tool_packages._atomic_write_private
    def atomic(path, value):
        assert not any(conn.in_transaction for conn in active)
        real_atomic(path, value)
    monkeypatch.setattr(tool_packages, "_connect", tracking_connect)
    monkeypatch.setattr(tool_packages, "_atomic_write_private", atomic)
    tool_packages.update_package(settings, package["id"], {"token": "new-test-token"})
    conn = connect(settings.db_path)
    try:
        ref = conn.execute("SELECT secret_ref FROM daily_tool_packages WHERE id=?", (package["id"],)).fetchone()[0]
    finally:
        conn.close()
    assert tool_packages._load_secret(settings, ref) == "new-test-token"
    assert tool_packages._staged_secret_path(settings, ref).stat().st_mode & 0o777 == 0o600


def test_memory_delete_rollback_keeps_body_and_validates_outside_tx(client, settings, monkeypatch):
    from test_daily_memory_safety import _persona_and_turn
    persona, _, turn = _persona_and_turn(client, monkeypatch)
    memory = daily_memories.create_memory(settings, persona["id"], "delete rollback", "keep body", [{"kind": "user", "id": turn["turn"]["user_message_id"]}], "delete-rollback-test")
    report = daily_memories.deletion_impact(settings, "memory", memory["id"])
    files = {p: p.read_bytes() for p in (settings.db_path.parent / "memories").rglob("*.md")}
    assert files
    inside = []
    @contextmanager
    def failing_tx(conn):
        with tx(conn):
            inside.append(True)
            try:
                yield conn
                raise RuntimeError("commit failed")
            finally:
                inside.pop()
    real = daily_memories._revision_files_for_delete
    def validate(*args):
        assert not inside
        return real(*args)
    monkeypatch.setattr(daily_memories, "tx", failing_tx)
    monkeypatch.setattr(daily_memories, "_revision_files_for_delete", validate)
    with pytest.raises(RuntimeError, match="commit failed"):
        daily_memories.delete_memory(settings, memory["id"], report["plan_digest"])
    assert all(path.read_bytes() == content for path, content in files.items())
    assert daily_memories.deletion_impact(settings, "memory", memory["id"])["plan_digest"] == report["plan_digest"]


def test_send_turn_sqlite_wait_does_not_block_api_event_loop(client, settings, monkeypatch):
    from test_daily_memory_safety import _persona_and_turn
    _, conversation, _ = _persona_and_turn(client, monkeypatch)
    conn = connect(settings.db_path)
    conn.execute("BEGIN IMMEDIATE")
    async def scenario():
        task = asyncio.create_task(daily.send_turn(settings, conversation["id"], "next turn", "async-sqlite-wait-test"))
        await asyncio.sleep(0.1)
        assert not task.done()
        conn.execute("ROLLBACK")
        return await asyncio.wait_for(task, timeout=5)
    try:
        result = asyncio.run(scenario())
        assert result["turn"]["status"] == "completed"
    finally:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        conn.close()


def test_idle_checkpoint_truncates_wal_and_panel_endpoint_reports_size(client, settings):
    conn = connect(settings.db_path)
    try:
        conn.execute("PRAGMA wal_autocheckpoint=0")
        conn.execute("INSERT INTO meta VALUES ('wal_probe','x','now')")
        assert sqlite_maintenance.wal_size(settings) > 0
        response = client.get("/api/maintenance")
        assert response.status_code == 200
        assert response.json()["wal_bytes"] > 0
        assert sqlite_maintenance.checkpoint_if_idle(settings)["status"] == "completed"
        assert sqlite_maintenance.wal_size(settings) == 0
    finally:
        conn.close()


def test_checkpoint_keeps_wal_when_reader_is_busy(client, settings):
    writer = connect(settings.db_path)
    reader = connect(settings.db_path)
    try:
        reader.execute("BEGIN")
        reader.execute("SELECT * FROM meta").fetchall()
        writer.execute("INSERT INTO meta VALUES ('wal_busy','x','now')")
        started = time.monotonic()
        result = sqlite_maintenance.checkpoint_if_idle(settings)
        assert result["status"] == "busy"
        assert time.monotonic() - started < 0.5
        assert sqlite_maintenance.wal_size(settings) > 0
    finally:
        reader.execute("ROLLBACK")
        reader.close()
        writer.close()


def test_checkpoint_skips_active_job(settings, claimed):
    assert sqlite_maintenance.checkpoint_if_idle(settings) == {"status": "skipped", "reason": "active_jobs"}


def test_claim_starts_lease_after_write_lock_is_acquired(settings, client, low_risk_proposal, monkeypatch):
    client.post(f"/api/proposals/{low_risk_proposal['id']}/confirm")
    clock_read = threading.Event()
    real_now = jobs._now_dt
    def now():
        clock_read.set()
        return real_now()
    monkeypatch.setattr(jobs, "_now_dt", now)
    conn = connect(settings.db_path)
    result, errors = [], []
    def claim():
        try:
            result.append(jobs.claim_next_job(settings, "locked-worker"))
        except BaseException as exc:
            errors.append(exc)
    conn.execute("BEGIN IMMEDIATE")
    thread = threading.Thread(target=claim)
    thread.start()
    try:
        assert not clock_read.wait(0.1), "write-lock waiting must not consume a new lease"
        conn.execute("COMMIT")
        thread.join(5)
        assert not errors and result[0] is not None
        assert clock_read.is_set()
    finally:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        conn.close()
        thread.join(5)


def test_system_lease_loss_cannot_retire_a_newer_claim(settings, claimed):
    conn = connect(settings.db_path)
    try:
        conn.execute("UPDATE jobs SET status='queued' WHERE id=?", (claimed["id"],))
    finally:
        conn.close()
    fresh = jobs.claim_next_job(settings, "same-worker")
    jobs.mark_lease_lost(settings, claimed["id"], claimed["lease_token"], "old heartbeat")
    assert _current(settings, fresh)["status"] == "leased"


def test_stream_failure_also_recovers_sandbox(settings, claimed, monkeypatch):
    _sandbox(settings, claimed)
    fake = FakeSandbox()
    root = settings.projects_dir / "demo"
    request = ExecutionRequest(job_id=claimed["id"], task_id=claimed["task_id"], project_id="project", worker_id="same-worker", lease_token=claimed["lease_token"], project_root=str(root), goal="g", scope="s", argv=["true"], capabilities=[], done_criteria="d")
    def start(req):
        jobs.record_process_started(settings, req.job_id, req.worker_id, lease_token=req.lease_token, payload={}, recovery_point={"token": "process-token", "identity": {"pid": 42}})
        return req.job_id
    def stream(_):
        raise RuntimeError("pipe disconnected")
    fake.start, fake.stream_events = start, stream
    monkeypatch.setattr(worker, "get_executor", lambda *_: fake)
    monkeypatch.setattr(worker, "build_request", lambda *_: request)
    worker.Worker(settings, worker_id="same-worker").execute(claimed)
    current = _current(settings, claimed)
    point = json.loads(current["recovery_point"])
    assert current["status"] == "needs_verification"
    assert point["manifest"] == [] and point["token"] == "process-token"
    assert point["identity"] == {"pid": 42}
    assert len(fake.recovered) == len(_reports(settings, claimed)) == 1


def test_timestamp_writers_use_utc_seconds(settings):
    from datetime import datetime
    from app.clock import iso_utc
    from app.services import daily_executor, daily_materials, daily_recall_index, daily_topic_digests
    assert iso_utc(datetime.fromisoformat('2026-11-11T08:00:00.123456+08:00')) == '2026-11-11T00:00:00Z'
    assert daily_topic_digests._iso_after('2026-11-11T08:00:00.123456+08:00', 60) == '2026-11-11T00:01:00Z'
    assert daily_recall_index._lease_until('2026-11-11T00:00:00.123456Z').endswith('Z')
    assert '.' not in daily_executor._now()
    assert '.' not in daily_materials._lease_cutoff(settings)
