"""Batch 2 tests: atomic quota/lock/auto-disable admission & terminal updates,
pause vs queued/running/interrupt turn binding, executor creations boundary,
and pause/resume event & wake handoff."""
from __future__ import annotations

import json
import threading
import time
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from app.api.deps import settings_dep
from app.db import connect, tx
from app.errors import Conflict, ServiceUnavailable
from app.ids import new_id
from app.services import (
    daily_autonomy_config,
    daily_autonomy_scheduler,
    daily_autonomy_wakeups,
    daily_executor,
    daily_studio_tools,
    daily_tool_loop,
    daily_turn_run,
    studio_codex,
    studio_controls,
    studio_creations,
    studio_events,
)


@pytest.fixture(autouse=True)
def _isolated_exec_root(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(daily_executor, "ENV_ROOT", tmp_path / "aevora-env")


def _make_persona_with_conv(client, label: str) -> tuple[str, str]:
    p = client.post("/api/daily/personas", json={"label": label})
    assert p.status_code == 201, p.text
    pid = p.json()["id"]
    c = client.post("/api/daily/conversations", json={"persona_id": pid, "title": f"{label}会话"})
    assert c.status_code == 201, c.text
    return pid, c.json()["id"]


def _ok_runner(**kwargs):
    return {"reply": "ok", "thread_id": "th_ok", "interrupted": False}


def _fail_runner(**kwargs):
    raise RuntimeError("synthetic_codex_failure")


def test_b2_quota_9_10_failure_restore_lowering_limit_and_replay(client, settings):
    pid, _ = _make_persona_with_conv(client, "额度边界人格")
    s_on = replace(settings, studio_codex_enabled=True)
    studio_controls.update_persona_studio_controls(s_on, pid, daily_delegation_limit=10)
    cid = studio_creations.create_creation(s_on, pid, title="额度作品")["id"]

    # 1st accepted -> remaining 9/10
    r1 = studio_codex.ask_codex(
        s_on, cid, persona_id=pid, message="m1", request_id="q1", background=False, runner=_ok_runner,
    )
    assert r1["persona_controls"]["daily_used"] == 1
    assert r1["persona_controls"]["daily_remaining"] == 9
    assert r1["quota_summary"] == "当日剩余次数（9/10）"

    # Idempotent replay does NOT consume quota
    r1_dup = studio_codex.ask_codex(
        s_on, cid, persona_id=pid, message="m1", request_id="q1", background=False, runner=_ok_runner,
    )
    assert r1_dup["deduplicated"] is True
    assert r1_dup["persona_controls"]["daily_used"] == 1

    # Reach 9 used (remaining 1/10)
    for i in range(2, 10):
        studio_codex.ask_codex(
            s_on, cid, persona_id=pid, message=f"m{i}", request_id=f"q{i}", background=False, runner=_ok_runner,
        )
    st9 = studio_controls.get_persona_studio_status(s_on, pid, include_host_check=False)
    assert st9["daily_used"] == 9 and st9["daily_remaining"] == 1
    assert st9["quota_summary"] == "当日剩余次数（1/10）"

    # 10th fails -> restores remaining back to 1/10 (does not consume quota)
    r_fail = studio_codex.ask_codex(
        s_on, cid, persona_id=pid, message="m10-fail", request_id="q10f", background=False, runner=_fail_runner,
    )
    assert r_fail["turn"]["status"] == "failed"
    assert r_fail["persona_controls"]["daily_used"] == 9
    assert r_fail["persona_controls"]["daily_remaining"] == 1

    # Lowering limit to 5 while 9 already used -> remaining clamps to 0 (not negative), next rejected
    st_low = studio_controls.update_persona_studio_controls(s_on, pid, daily_delegation_limit=5)
    assert st_low["daily_remaining"] == 0
    assert st_low["can_delegate"] is False
    with pytest.raises(Conflict) as ei:
        studio_codex.ask_codex(
            s_on, cid, persona_id=pid, message="over", request_id="q11", background=False, runner=_ok_runner,
        )
    assert ei.value.detail["code_hint"] == "studio_codex_quota_exceeded"


def test_b2_cross_creation_3_fail_lock_6_fail_atomic_disable_and_thread_start_fail(client, settings, monkeypatch):
    pid_a, _ = _make_persona_with_conv(client, "连败人格甲")
    pid_b, _ = _make_persona_with_conv(client, "健康人格乙")
    s_on = replace(settings, studio_codex_enabled=True)
    studio_controls.update_persona_studio_controls(s_on, pid_a, daily_delegation_limit=10)
    studio_controls.update_persona_studio_controls(s_on, pid_b, daily_delegation_limit=10)

    c1 = studio_creations.create_creation(s_on, pid_a, title="甲作品1")["id"]
    c2 = studio_creations.create_creation(s_on, pid_a, title="甲作品2")["id"]
    c3 = studio_creations.create_creation(s_on, pid_a, title="甲作品3")["id"]
    cb = studio_creations.create_creation(s_on, pid_b, title="乙作品")["id"]

    # 3 consecutive failures across 3 different creations -> Round 1: 2-hour lock
    for idx, cid in enumerate((c1, c2, c3), start=1):
        res = studio_codex.ask_codex(
            s_on, cid, persona_id=pid_a, message=f"fail {idx}", request_id=f"f{idx}",
            background=False, runner=_fail_runner,
        )
        assert res["turn"]["status"] == "failed"

    st_locked = studio_controls.get_persona_studio_status(s_on, pid_a, include_host_check=False)
    assert st_locked["enabled"] is True
    assert st_locked["locked"] is True
    assert st_locked["failure_rounds_today"] == 1
    assert st_locked["consecutive_failures"] == 0

    # Next delegation for A rejected while locked; B is completely unaffected!
    with pytest.raises(Conflict) as ei_lock:
        studio_codex.ask_codex(
            s_on, c1, persona_id=pid_a, message="blocked", request_id="f4-blocked",
            background=False, runner=_ok_runner,
        )
    assert ei_lock.value.detail["code_hint"] == "delegation_locked"

    rb = studio_codex.ask_codex(
        s_on, cb, persona_id=pid_b, message="b ok", request_id="b1", background=False, runner=_ok_runner,
    )
    assert rb["turn"]["status"] == "completed"

    # Expire A's 2-hour lock in DB -> 2 more failures + 1 background thread-start failure (= 6th failure -> Round 2 auto-disable!)
    conn = connect(s_on.db_path)
    try:
        past = (datetime.now(timezone.utc) - timedelta(minutes=1)).replace(microsecond=0).isoformat().replace("+00:00", "Z")
        with tx(conn):
            conn.execute("UPDATE studio_persona_controls SET locked_until=? WHERE persona_id=?", (past, pid_a))
    finally:
        conn.close()

    for idx in (4, 5):
        studio_codex.ask_codex(
            s_on, c1, persona_id=pid_a, message=f"fail {idx}", request_id=f"f{idx}",
            background=False, runner=_fail_runner,
        )

    # 6th failure via Thread.start() raising RuntimeError -> MUST count as failure & atomically auto-disable!
    monkeypatch.setattr(threading.Thread, "start", lambda self: (_ for _ in ()).throw(RuntimeError("cannot_spawn")))
    with pytest.raises(ServiceUnavailable):
        studio_codex.ask_codex(
            s_on, c2, persona_id=pid_a, message="fail 6 thread", request_id="f6-th",
            background=True, runner=_ok_runner,
        )

    st_off = studio_controls.get_persona_studio_status(s_on, pid_a, include_host_check=False)
    assert st_off["enabled"] is False
    assert st_off["disabled_reason"] == "auto_failure_guard"
    assert st_off["failure_rounds_today"] == 2
    assert st_off["daily_used"] == 0  # all 6 failed -> 0 quota consumed

    # Immediate next request gets ZERO acceptance!
    with pytest.raises(Conflict) as ei_off:
        studio_codex.ask_codex(
            s_on, c1, persona_id=pid_a, message="after auto disable", request_id="f7",
            background=False, runner=_ok_runner,
        )
    assert ei_off.value.detail["code_hint"] == "persona_studio_disabled_auto"


def test_b2_pause_cancels_queued_allows_running_and_stale_interrupt_ignored(client, settings):
    pid, _ = _make_persona_with_conv(client, "暂停与中断人格")
    s_on = replace(settings, studio_codex_enabled=True)
    cid = studio_creations.create_creation(s_on, pid, title="进行中作品")["id"]

    # 1. Pause cancels queued turn before start (runner never called, quota released, 0 failures)
    started_ev = threading.Event()
    release_ev = threading.Event()
    runner_calls = [0]

    def blocking_runner(**kwargs):
        runner_calls[0] += 1
        started_ev.set()
        release_ev.wait(timeout=5)
        return {"reply": "finished safely", "thread_id": "th_safe", "interrupted": False}

    r_run = studio_codex.ask_codex(
        s_on, cid, persona_id=pid, message="long task", request_id="run1",
        notify_when_finished=True, background=True, runner=blocking_runner,
    )
    t1_id = r_run["turn"]["id"]
    assert started_ev.wait(timeout=3)

    # Pause while running -> running_task_count == 1, running turn finishes safely!
    st_paused = studio_controls.update_persona_studio_controls(s_on, pid, enabled=False)
    assert st_paused["enabled"] is False
    assert st_paused["running_task_count"] == 1
    assert st_paused["running_tasks"][0]["turn_id"] == t1_id

    # Stale turn_id interrupt MUST NOT interrupt t1_id
    r_stale = studio_codex.interrupt_codex(s_on, cid, persona_id=pid, actor="owner", turn_id="cturn_stale_old")
    assert r_stale["interrupted"] is False
    assert r_stale["reason"] == "turn_mismatch"

    # Let running turn complete safely while paused
    release_ev.set()
    for _ in range(50):
        st_check = studio_controls.get_persona_studio_status(s_on, pid, include_host_check=False)
        if st_check["running_task_count"] == 0:
            break
        time.sleep(0.05)

    st_after = studio_controls.get_persona_studio_status(s_on, pid, include_host_check=False)
    assert st_after["enabled"] is False  # completion NEVER re-enables!
    assert st_after["running_task_count"] == 0
    assert st_after["pending_delivery_count"] == 1  # notify_when_finished event held!


def test_b2_disabled_blocks_tools_creations_writes_and_studio_wake_but_preserves_workspace_and_scheduled(
    client, settings, monkeypatch
):
    pid, conv_id = _make_persona_with_conv(client, "边界隔离人格")
    daily_autonomy_config.update_config(settings, pid, {"natural_wake_enabled": False, "quiet_hours_enabled": False})
    s_on = replace(settings, studio_codex_enabled=True, autonomous_wake_enabled=True)
    cid = studio_creations.create_creation(s_on, pid, title="受保护作品")["id"]

    # Insert 2 notify events + 1 ordinary event -> pending_delivery_count MUST be 2 (not 3)
    conn = connect(s_on.db_path)
    try:
        with tx(conn):
            for idx, (notify, et) in enumerate([(True, "codex.completed"), (True, "codex.failed"), (False, "preview.failed")]):
                conn.execute(
                    "INSERT INTO studio_events (id, creation_id, persona_id, event_type, dedupe_key, payload_json, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (new_id("cevt"), cid, pid, et, f"b2-ev-{idx}", json.dumps({"notify_when_finished": notify}), f"2026-12-20T05:0{idx}:00Z"),
                )
    finally:
        conn.close()

    # Pause persona
    st = studio_controls.update_persona_studio_controls(s_on, pid, enabled=False)
    assert st["pending_delivery_count"] == 2

    # 1. Persona write tools rejected; read-only tools allowed (including get_codex_status with no creation_id)
    for write_tool, targs in [
        ("create_creation", {"title": "新作品"}),
        ("ask_codex", {"creation_id": cid, "message": "hi"}),
        ("share_creation", {"creation_id": cid}),
    ]:
        with pytest.raises(Conflict) as ei:
            daily_studio_tools.execute_tool(s_on, pid, write_tool, targs)
        assert "自主创作已由用户暂停" in str(ei.value)

    assert isinstance(daily_studio_tools.execute_tool(s_on, pid, "list_creations", {}), dict)
    st_tool = daily_studio_tools.execute_tool(s_on, pid, "get_codex_status", {})
    assert st_tool["enabled"] is False and st_tool["pending_delivery_count"] == 2

    # 2. Executor boundary: write_file inside creations/ blocked; write_file outside creations/ allowed; run_shell passes ro_subpaths=['creations']
    with pytest.raises(Conflict):
        studio_creations.assert_executor_write_allowed(s_on, pid, "write_file", {"path": f"creations/{cid}/index.html"})
    studio_creations.assert_executor_write_allowed(s_on, pid, "write_file", {"path": "notes/diary.md"})

    captured_payloads: list[dict] = []
    monkeypatch.setattr(daily_executor, "enabled", lambda _s: True)
    monkeypatch.setattr(daily_executor, "_broker_request", lambda payload, timeout=60: (captured_payloads.append(payload), {"ok": True, "exit_code": 0, "stdout": "", "stderr": ""})[1])
    daily_executor.call(s_on, pid, conv_id, "run_shell", {"command": "ls"})
    assert captured_payloads[-1].get("ro_subpaths") == ["creations"]

    # 3. Studio notification dispatch skipped without consuming events; direct API studio-notify wake rejected (409) without consuming events!
    now = datetime(2026, 12, 20, 6, 0, 0, tzinfo=timezone.utc)
    disp_res = studio_events.dispatch_pending_studio_notifications(s_on, pid, now=now)
    assert disp_res["status"] == "skipped" and disp_res["reason"] == "persona_studio_disabled"

    client.app.dependency_overrides[settings_dep] = lambda: s_on
    monkeypatch.setattr(
        daily_turn_run,
        "get_chat_profile",
        lambda _s, role="assistant_primary": {
            "base_url": "https://synthetic.invalid/v1", "model": "test", "api_key": "k",
            "max_input_tokens": 200000, "_output_tokens": 4000,
        },
    )
    async def _no_action(*a, **kw):
        return "[NO_ACTION]"
    monkeypatch.setattr(daily_tool_loop, "_reply_with_memory_tools", _no_action)
    try:
        r_late = client.post(
            f"/api/daily/conversations/{conv_id}/wake",
            json={"source": "scheduled", "reason": "工作室完成通知（合并 2 条）：受保护作品", "idempotency_key": "studio-notify-late-batch"},
        )
        assert r_late.status_code == 409, r_late.text
        assert studio_controls.get_persona_studio_status(s_on, pid, include_host_check=False)["pending_delivery_count"] == 2

        # Due scheduled wakeup still runs normally and does NOT consume held studio events!
        daily_autonomy_wakeups.schedule_self_wakeup(
            s_on, pid, reason="日常普通预约", repeat_kind="once", wake_at="2026-12-20T05:30:00Z",
            now=datetime(2026, 12, 20, 5, 0, 0, tzinfo=timezone.utc),
        )
        r_sched = daily_autonomy_scheduler.run_wake_round(
            s_on, now=now, dispatch_fn=lambda s, c, **kw: client.post(f"/api/daily/conversations/{c}/wake", json=kw).json(),
        )
        assert any(t["source"] == "scheduled" for t in r_sched["triggered"])
        # All 3 studio events (2 notify + 1 ordinary) STILL unconsumed!
        assert len(studio_events.list_pending_events(s_on, pid, limit=20)) == 3
        assert studio_controls.get_persona_studio_status(s_on, pid, include_host_check=False)["pending_delivery_count"] == 2

        # Re-enable persona -> pending notifications deliver cleanly, pending_delivery_count drops to 0!
        studio_controls.update_persona_studio_controls(s_on, pid, enabled=True)
        r_resume = daily_autonomy_scheduler.run_wake_round(
            s_on, now=now, dispatch_fn=lambda s, c, **kw: client.post(f"/api/daily/conversations/{c}/wake", json=kw).json(),
        )
        assert any(t["source"] == "studio_notification" for t in r_resume["triggered"])
        assert studio_controls.get_persona_studio_status(s_on, pid, include_host_check=False)["pending_delivery_count"] == 0
    finally:
        client.app.dependency_overrides.pop(settings_dep, None)


@pytest.fixture(autouse=True)
def _configure_test_studio_codex_model(monkeypatch):
    """Test-only fixture: provide a synthetic Codex catalog and configure (codex_model, codex_reasoning_effort)
    for personas created during non-model-config regression tests."""
    from app.services import studio_codex as _sc_fix, studio_controls as _sctrl_fix, studio_creations as _scr_fix

    monkeypatch.setattr(
        _sc_fix,
        "STUDIO_CATALOG_PROVIDER",
        lambda _s, refresh=False: {
            "available": True,
            "models": [{"id": "test-codex", "name": "Test Codex", "reasoning_efforts": ["medium", "high"]}],
            "error": "",
        },
    )
    _orig_create = _scr_fix.create_creation

    def _wrapped_create(settings, persona_id, *args, **kwargs):
        st = _sctrl_fix.get_persona_studio_status(settings, persona_id, include_host_check=False)
        if not st.get("codex_model") or not st.get("codex_reasoning_effort"):
            _sctrl_fix.update_persona_studio_controls(
                settings, persona_id, codex_model="test-codex", codex_reasoning_effort="medium",
            )
        return _orig_create(settings, persona_id, *args, **kwargs)

    monkeypatch.setattr(_scr_fix, "create_creation", _wrapped_create)
