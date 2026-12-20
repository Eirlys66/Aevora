"""Regression cases for the SQLite/WAL/secret/timestamp review, on temporary databases only."""
from __future__ import annotations

import asyncio
import json
import logging
import time
from contextlib import contextmanager

import pytest

from app.db import connect, tx
from app.services import daily, sqlite_maintenance, tool_packages
from worker import main as worker


def test_default_worker_identity_is_unique(settings):
    a, b = worker.Worker(settings), worker.Worker(settings)
    assert a.worker_id != b.worker_id
    assert str(worker.os.getpid()) in a.worker_id
    assert worker.socket.gethostname() in a.worker_id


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


def test_timestamp_writers_use_utc_seconds(settings):
    from datetime import datetime
    from app.clock import iso_utc
    from app.services import daily_executor, daily_recall_index
    assert iso_utc(datetime.fromisoformat('2026-11-11T08:00:00.123456+08:00')) == '2026-11-11T00:00:00Z'
    assert daily_recall_index._lease_until('2026-11-11T00:00:00.123456Z').endswith('Z')
    assert '.' not in daily_executor._now()


def test_slow_tx_splits_lock_wait_and_exec_timing(settings, caplog):
    import re
    import threading

    # Case 1: Slow work inside transaction -> exec dominates, lock_wait small
    conn = connect(settings.db_path)
    try:
        with caplog.at_level("WARNING", logger="aevora.db"):
            with tx(conn):
                time.sleep(0.23)
    finally:
        conn.close()
    m1 = re.search(r"slow transaction ([0-9.]+) ms \(lock_wait=([0-9.]+) ms, exec=([0-9.]+) ms\)", caplog.text)
    assert m1 is not None, caplog.text
    assert float(m1.group(3)) >= 200.0
    assert float(m1.group(2)) < 150.0

    # Case 2: Competing write lock -> lock_wait dominates, exec small
    caplog.clear()
    waiter = connect(settings.db_path)
    locked = threading.Event()

    def hold_lock():
        holder = connect(settings.db_path)
        try:
            holder.execute("BEGIN IMMEDIATE")
            locked.set()
            time.sleep(0.25)
            holder.execute("COMMIT")
        finally:
            holder.close()

    t = threading.Thread(target=hold_lock)
    t.start()
    try:
        assert locked.wait(timeout=2)
        with caplog.at_level("WARNING", logger="aevora.db"):
            with tx(waiter):
                waiter.execute("SELECT 1")
    finally:
        t.join(timeout=3)
        waiter.close()
    m2 = re.search(r"slow transaction ([0-9.]+) ms \(lock_wait=([0-9.]+) ms, exec=([0-9.]+) ms\)", caplog.text)
    assert m2 is not None, caplog.text
    assert float(m2.group(2)) >= 180.0
    assert float(m2.group(3)) < 150.0
