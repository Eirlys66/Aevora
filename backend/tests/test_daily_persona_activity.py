"""人格空闲暂停，使用隔离库，无真实模型调用。"""
from contextlib import closing
from dataclasses import replace
from datetime import timedelta
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest

from test_daily_user_profile import configured, seed
from app.clock import utcnow, iso_utc, utcnow_iso
from app.db import connect
from app.services import (
    daily_persona_activity as gate, daily_autonomy_wakeups as reminders,
    daily_autonomy_scheduler, daily_recall_index, daily_nightly, daily_cognition_planner,
)


def create(client, label="测试"):
    pid = client.post("/api/daily/personas", json={"label": label}).json()["id"]
    cid = client.post("/api/daily/conversations", json={"persona_id": pid, "title": label}).json()["id"]
    return pid, cid


def change(client, pid, enabled):
    return client.put(f"/api/daily/personas/{pid}/activity", json={"enabled": enabled})


def test_pause_read_only_and_resume(client, settings):
    pid, cid = create(client)
    other, _ = create(client, "另一个")
    assert change(client, pid, "false").status_code == 422
    for _ in range(2):
        assert change(client, pid, False).json()["activity_enabled"] is False
    listed = client.get("/api/daily/personas").json()["personas"]
    assert {p["id"]: p["activity_enabled"] for p in listed} == {pid: False, other: True}
    base = f"/api/daily/conversations/{cid}"
    for suffix, payload in [
        ("/turns", {"content": "hi", "idempotency_key": "test-activity"}),
        ("/wake", {"source": "natural", "idempotency_key": "test-wake"}),
        ("/distillations", {"intent": "manual"}),
    ]:
        response = client.post(base + suffix, json=payload)
        assert response.status_code == 409 and "暂停" in response.text, response.text
    with closing(connect(settings.db_path)) as conn:
        assert not conn.execute("SELECT 1 FROM daily_turns").fetchone()
        assert not conn.execute("SELECT 1 FROM daily_distillations").fetchone()
    with gate.activity(settings, other, "chat") as allowed:
        assert allowed
    assert change(client, pid, True).json()["activity_enabled"]
    with gate.activity(settings, pid, "chat") as allowed:
        assert allowed


@pytest.mark.parametrize("kind", gate.KINDS)
def test_busy_does_not_schedule_a_pause(client, settings, kind):
    pid, _ = create(client)
    with gate.activity(settings, pid, kind) as allowed:
        assert allowed
        r = change(client, pid, False)
        assert r.status_code == 409 and gate.KINDS[kind] in r.text
    with closing(connect(settings.db_path)) as conn:
        assert gate.enabled(conn, pid)
    assert change(client, pid, False).status_code == 200


def test_worker_cannot_start_during_pause_commit(client, settings, monkeypatch):
    pid, _ = create(client)
    ready, release = Event(), Event()
    original = gate._busy

    def busy(*args):
        result = original(*args)
        ready.set()
        assert release.wait(5)
        return result

    monkeypatch.setattr(gate, "_busy", busy)
    with ThreadPoolExecutor(1) as pool:
        task = pool.submit(gate.set_enabled, settings, pid, False)
        try:
            assert ready.wait(5)
            with gate.activity(settings, pid, "wake") as allowed:
                assert not allowed
        finally:
            release.set()
        assert not task.result()["activity_enabled"]


def test_no_scheduled_work_and_no_catch_up(client, settings):
    pid, _ = create(client)
    now = utcnow()
    reminders.schedule_self_wakeup(settings, pid, reason="旧预约", delay_minutes=10, now=now - timedelta(hours=1))
    reminders.schedule_self_wakeup(settings, pid, reason="每天", repeat_kind="daily", local_time="12:00",
                                   now=now - timedelta(days=3))
    reminders.schedule_self_wakeup(settings, pid, reason="未来", repeat_kind="weekly", weekday=1, local_time="15:00")
    assert change(client, pid, False).status_code == 200
    cfg = replace(settings, autonomous_wake_enabled=True, nightly_consolidation_enabled=True)
    assert not daily_autonomy_scheduler.run_wake_round(cfg, dispatch_fn=lambda *a, **kw: pytest.fail())["triggered"]
    assert not daily_nightly.run_nightly_round(cfg, pid, force=True)["rounds"]
    assert not daily_cognition_planner.run_round(cfg, pid, force=True)["rounds"]
    with closing(connect(settings.db_path)) as conn:
        future = conn.execute("SELECT next_wake_at FROM daily_self_wakeups WHERE reason='未来'").fetchone()[0]
        assert change(client, pid, True).status_code == 200
        rows = {r["reason"]: r for r in conn.execute("SELECT * FROM daily_self_wakeups")}
        assert rows["旧预约"]["status"] == "cancelled"
        assert rows["每天"]["next_wake_at"] > iso_utc(now)
        assert rows["未来"]["next_wake_at"] == future
        assert all(not r["trigger_count"] for r in rows.values())


def test_index_worker_claim_and_pause_exclude_each_other(client, settings):
    first, _ = create(client)
    second, _ = create(client, "乙")
    with closing(connect(settings.db_path)) as conn:
        for pid in (first, second):
            conn.execute("""INSERT INTO daily_recall_index_jobs
                (id, persona_id, source_kind, entity_id, target_revision_id, body_sha256,
                 parser_version, generation, created_at, updated_at)
                VALUES(?,?,'atomic_memory',?,'r',lower(hex(zeroblob(32))),'v1',1,?,?)""", (pid, pid, pid, utcnow_iso(), utcnow_iso()))
    assert change(client, first, False).status_code == 200
    assert [j["persona_id"] for j in daily_recall_index.claim_jobs(settings, limit=1)] == [second]
    assert change(client, second, False).status_code == 409
    assert change(client, first, True).status_code == 200
    assert daily_recall_index.claim_jobs(settings)[0]["persona_id"] == first


def test_profile_queue_skips_only_paused_owner(configured):
    from app.services import daily_user_profile_jobs
    client, settings = configured
    pid, cid = create(client)
    other, cid2 = create(client, "乙")
    seed(client, settings, cid=cid)
    expected, _ = seed(client, settings, cid=cid2)
    assert change(client, pid, False).status_code == 200
    job = daily_user_profile_jobs.claim(settings)
    assert job["source_id"] == expected
    assert job["activity_owner"] == other
    assert change(client, other, False).status_code == 409


def test_preview_and_manual_reviews_are_not_backdoors(client):
    pid, _ = create(client)
    assert change(client, pid, False).status_code == 200
    for action in ("image-settings/preview", "cognition-review/run", "core-memories/review-residency",
                   "cognition-introspect/run"):
        r = client.post(f"/api/daily/personas/{pid}/{action}", json={"preview_token": "unused"})
        assert r.status_code == 409 and "暂停" in r.text


def test_busy_during_real_nightly_entry(client, settings, monkeypatch):
    pid, _ = create(client)
    started, release = Event(), Event()
    original = daily_nightly._recover_unfinished

    def hold(*args):
        started.set()
        assert release.wait(5)
        return original(*args)

    monkeypatch.setattr(daily_nightly, "_recover_unfinished", hold)
    cfg = replace(settings, nightly_consolidation_enabled=True)
    with ThreadPoolExecutor(1) as pool:
        task = pool.submit(daily_nightly.run_nightly_round, cfg, pid)
        try:
            assert started.wait(5)
            result = change(client, pid, False)
            assert result.status_code == 409 and "夜间巩固" in result.text
        finally:
            release.set()
        task.result()
    assert change(client, pid, False).status_code == 200


def test_worker_process_exit_releases_busy_state(client, settings):
    import subprocess
    import sys
    from pathlib import Path

    pid, _ = create(client)
    script = """
import sys
from pathlib import Path
from types import SimpleNamespace
from app.services.daily_persona_activity import activity
with activity(SimpleNamespace(db_path=Path(sys.argv[1])), sys.argv[2], "night") as allowed:
    print("entered" if allowed else "blocked", flush=True)
    sys.stdin.readline()
"""
    worker = subprocess.Popen([sys.executable, "-c", script, str(settings.db_path), pid],
                              cwd=Path(__file__).resolve().parents[1],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert worker.stdout.readline().strip() == "entered"
        assert change(client, pid, False).status_code == 409
    finally:
        worker.terminate()
        worker.communicate(timeout=5)
    assert change(client, pid, False).status_code == 200
