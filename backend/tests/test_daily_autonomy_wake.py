"""Phase 2 tests: quiet hours config, wake turn, silent [NO_ACTION], approval refusal, and scheduler."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json

import pytest

from app.db import connect, tx
from app.services import (
    daily_autonomy_config as cfg_mod,
    daily_autonomy_scheduler as sched_mod,
    daily_autonomy_wake as wake_mod,
    daily_autonomy_wakeups as wakeups_mod,
    daily_conversations,
    daily_tool_loop,
)


def test_quiet_hours_config_api_and_midnight_boundary(client, settings):
    pid = client.post("/api/daily/personas", json={"label": "安静"}).json()["id"]
    r0 = client.get("/api/daily/autonomy/settings")
    assert r0.status_code == 200
    data = r0.json()[0]
    assert data["quiet_hours_enabled"] is True
    assert data["quiet_start"] == "23:00" and data["quiet_end"] == "08:00"
    assert data["cooldown_minutes"] == 120 and data["scheduled_wake_limit"] == 20 and data["natural_wake_limit"] == 5

    # 23:30 Asia/Shanghai (15:30 UTC) -> quiet; 09:00 Asia/Shanghai (01:00 UTC) -> not quiet
    assert cfg_mod.is_quiet_hours(data, datetime(2026, 12, 7, 15, 30, tzinfo=timezone.utc)) is True
    assert cfg_mod.is_quiet_hours(data, datetime(2026, 12, 7, 1, 0, tzinfo=timezone.utc)) is False

    r1 = client.put("/api/daily/autonomy/settings", params={"persona_id": pid}, json={"quiet_start": "01:00", "quiet_end": "06:30", "quiet_hours_enabled": True})
    assert r1.status_code == 200 and r1.json()["quiet_start"] == "01:00"
    assert cfg_mod.is_quiet_hours(r1.json(), datetime(2026, 12, 7, 15, 30, tzinfo=timezone.utc)) is False


def test_wake_turn_silent_no_action_and_spoken_reply(client, settings, monkeypatch):
    pid = client.post("/api/daily/personas", json={"label": "唤醒测试", "ai_persona": "温和"}).json()["id"]
    cid = client.post("/api/daily/conversations", json={"persona_id": pid, "title": "主会话"}).json()["id"]
    client.put("/api/daily/autonomy/settings", params={"persona_id": pid}, json={"quiet_hours_enabled": False})

    from app.services import daily_turn_run
    monkeypatch.setattr(
        daily_turn_run,
        "get_chat_profile",
        lambda _s, role="assistant_primary": {
            "base_url": "https://synthetic.invalid/v1",
            "model": "test-model",
            "api_key": "sk-test",
            "max_input_tokens": 200000,
            "_output_tokens": 4000,
        },
    )

    seen_contexts = []

    async def fake_reply(settings_, profile, persona, history, conv_id, persona_id, turn_id, **kwargs):
        seen_contexts.append((profile.get("_autonomous_wake"), kwargs.get("recall_context", "")))
        return wake_mod.NO_ACTION_MARKER if len(seen_contexts) == 1 else "刚醒来想到一件事，先记下来。"

    monkeypatch.setattr(daily_tool_loop, "_reply_with_memory_tools", fake_reply)

    # 1. Silent natural wake ([NO_ACTION]): notice line appears in messages, NO assistant bubble
    r1 = client.post(f"/api/daily/conversations/{cid}/wake", json={"source": "natural", "idempotency_key": "wake-silent-1"})
    assert r1.status_code == 200, r1.text
    assert r1.json()["turn"]["assistant_message_id"] is None
    assert seen_contexts[0][0] is True and "自然唤醒" in seen_contexts[0][1]

    msgs1 = daily_conversations.list_messages(settings, cid)
    assert len(msgs1) == 1
    assert msgs1[0]["role"] == "system" and msgs1[0]["source_kind"] == "autonomous_wake"
    assert "系统自然唤醒" in msgs1[0]["content"]

    # 2. Scheduled wake with spoken reply: both notice line and assistant reply appear
    w = wakeups_mod.schedule_self_wakeup(
        settings, pid, reason="回看昨天的待办", repeat_kind="once", delay_minutes=10, conversation_id=cid,
    )
    r2 = client.post(f"/api/daily/conversations/{cid}/wake", json={
        "source": "scheduled", "reason": "回看昨天的待办", "wakeup_id": w["id"], "idempotency_key": "wake-sched-1",
    })
    assert r2.status_code == 200, r2.text
    assert r2.json()["turn"]["assistant_message_id"] is not None

    msgs2 = daily_conversations.list_messages(settings, cid)
    assert len(msgs2) == 3
    assert msgs2[1]["role"] == "system" and "回看昨天的待办" in msgs2[1]["content"]
    assert msgs2[2]["role"] == "assistant" and "刚醒来想到一件事" in msgs2[2]["content"]

    # Verify once wakeup was marked triggered
    conn = connect(settings.db_path)
    try:
        row = conn.execute("SELECT status, trigger_count FROM daily_self_wakeups WHERE id=?", (w["id"],)).fetchone()
        assert row["status"] == "triggered" and row["trigger_count"] == 1
    finally:
        conn.close()


def test_scheduler_respects_quiet_hours_cooldown_daily_limit_and_due_wakeups(client, settings):
    settings = replace(settings, autonomous_wake_enabled=True)
    pid = client.post("/api/daily/personas", json={"label": "调度测试", "ai_persona": "温和"}).json()["id"]
    cfg_mod.update_config(settings, pid, {"natural_wake_enabled": True})
    cid = client.post("/api/daily/conversations", json={"persona_id": pid, "title": "主会话"}).json()["id"]

    dispatched = []

    def fake_dispatch(settings_, conversation_id, *, source, reason, wakeup_id, idempotency_key):
        dispatched.append((conversation_id, source, reason, wakeup_id, idempotency_key))
        return {"ok": True}

    # 1. Quiet hours (23:30 Asia/Shanghai = 15:30 UTC) -> skipped
    res_q = sched_mod.run_wake_round(settings, now=datetime(2026, 12, 7, 15, 30, tzinfo=timezone.utc), rand=lambda: 0.0, dispatch_fn=fake_dispatch)
    assert res_q["skipped"][0]["reason"] == "quiet_hours" and dispatched == []

    # 2. Daytime (10:00 Asia/Shanghai = 02:00 UTC), probability miss -> not triggered
    day = datetime(2026, 12, 7, 2, 0, tzinfo=timezone.utc)
    res_miss = sched_mod.run_wake_round(settings, now=day, rand=lambda: 0.99, dispatch_fn=fake_dispatch)
    assert res_miss["triggered"] == [] and res_miss["skipped"][0]["reason"] == "probability_miss"

    # 3. Within 15m check interval -> skipped
    res_gap = sched_mod.run_wake_round(settings, now=day + timedelta(minutes=5), rand=lambda: 0.0, dispatch_fn=fake_dispatch)
    assert res_gap["skipped"][0]["reason"] == "natural_check_interval"

    # 4. After 15m, probability hit -> natural wake triggered
    res_hit = sched_mod.run_wake_round(settings, now=day + timedelta(minutes=16), rand=lambda: 0.05, dispatch_fn=fake_dispatch)
    assert len(res_hit["triggered"]) == 1 and res_hit["triggered"][0]["source"] == "natural"

    # 5. Due scheduled wakeup overrides probability (even rand=0.99)
    w = wakeups_mod.schedule_self_wakeup(
        settings, pid, reason="提醒看看进度", repeat_kind="once", delay_minutes=5, now=day,
    )
    res_sched = sched_mod.run_wake_round(settings, now=day + timedelta(minutes=10), rand=lambda: 0.99, dispatch_fn=fake_dispatch)
    assert len(res_sched["triggered"]) == 1 and res_sched["triggered"][0]["wakeup_id"] == w["id"]

    # 6. Scheduled quota (20) full -> due wakeup skipped as scheduled_limit_reached
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conn.execute(
                "INSERT INTO daily_autonomous_state (persona_id, daily_wake_date, daily_scheduled_count, updated_at) "
                "VALUES (?, '2026-12-07', 20, '2026-12-07T02:00:00Z') "
                "ON CONFLICT(persona_id) DO UPDATE SET daily_wake_date='2026-12-07', daily_scheduled_count=20",
                (pid,),
            )
    finally:
        conn.close()
    res_lim = sched_mod.run_wake_round(settings, now=day + timedelta(minutes=21), rand=lambda: 0.0, dispatch_fn=fake_dispatch)
    assert res_lim["triggered"] == [] and res_lim["skipped"][0]["reason"] == "scheduled_limit_reached"
    assert res_lim["skipped"][0]["source"] == "scheduled"


def test_replay_of_same_wake_is_idempotent_in_response_and_accounting(client, settings, monkeypatch):
    from app.services import daily_turn_run

    pid = client.post("/api/daily/personas", json={"label": "幂等测试", "ai_persona": "温和"}).json()["id"]
    cid = client.post("/api/daily/conversations", json={"persona_id": pid, "title": "主会话"}).json()["id"]
    client.put("/api/daily/autonomy/settings", params={"persona_id": pid}, json={"quiet_hours_enabled": False})
    monkeypatch.setattr(daily_turn_run, "get_chat_profile", lambda _s, role="assistant_primary": {
        "base_url": "https://synthetic.invalid/v1", "model": "test-model", "api_key": "sk-test", "max_input_tokens": 200000, "_output_tokens": 4000,
    })
    calls = []
    async def fake_reply(*args, **kwargs):
        calls.append(1)
        return "醒来看看。"
    monkeypatch.setattr(daily_tool_loop, "_reply_with_memory_tools", fake_reply)

    # Natural wake replay: both 200, model called once, daily_natural_count == 1
    r1 = client.post(f"/api/daily/conversations/{cid}/wake", json={"source": "natural", "idempotency_key": "idem-nat-1"})
    r2 = client.post(f"/api/daily/conversations/{cid}/wake", json={"source": "natural", "idempotency_key": "idem-nat-1"})
    assert r1.status_code == 200 and r2.status_code == 200
    assert r1.json()["turn"]["id"] == r2.json()["turn"]["id"]
    assert len(calls) == 1

    # Scheduled wake replay: both 200, model called once more, daily_scheduled_count == 1
    w = wakeups_mod.schedule_self_wakeup(settings, pid, reason="预约测试", repeat_kind="once", delay_minutes=10, conversation_id=cid)
    s1 = client.post(f"/api/daily/conversations/{cid}/wake", json={"source": "scheduled", "reason": "预约测试", "wakeup_id": w["id"], "idempotency_key": "idem-sched-1"})
    s2 = client.post(f"/api/daily/conversations/{cid}/wake", json={"source": "scheduled", "reason": "预约测试", "wakeup_id": w["id"], "idempotency_key": "idem-sched-1"})
    assert s1.status_code == 200 and s2.status_code == 200
    assert len(calls) == 2

    conn = connect(settings.db_path)
    try:
        row = conn.execute(
            "SELECT daily_scheduled_count, daily_natural_count FROM daily_autonomous_state WHERE persona_id=?", (pid,)
        ).fetchone()
        assert row["daily_scheduled_count"] == 1 and row["daily_natural_count"] == 1
    finally:
        conn.close()


def test_wakeup_id_cannot_consume_other_personas_reservation(client, settings, monkeypatch):
    from app.services import daily_turn_run

    p_a = client.post("/api/daily/personas", json={"label": "A", "ai_persona": "A"}).json()["id"]
    p_b = client.post("/api/daily/personas", json={"label": "B", "ai_persona": "B"}).json()["id"]
    pid = p_a
    c_a = client.post("/api/daily/conversations", json={"persona_id": p_a, "title": "A会话"}).json()["id"]
    client.put("/api/daily/autonomy/settings", params={"persona_id": pid}, json={"quiet_hours_enabled": False})
    monkeypatch.setattr(daily_turn_run, "get_chat_profile", lambda _s, role="assistant_primary": {
        "base_url": "https://synthetic.invalid/v1", "model": "test-model", "api_key": "sk-test", "max_input_tokens": 200000, "_output_tokens": 4000,
    })

    w_b = wakeups_mod.schedule_self_wakeup(settings, p_b, reason="B的预约", repeat_kind="once", delay_minutes=10)
    resp = client.post(f"/api/daily/conversations/{c_a}/wake", json={
        "source": "scheduled", "reason": "跨人格尝试", "wakeup_id": w_b["id"], "idempotency_key": "cross-persona-1",
    })
    assert resp.status_code == 404

    conn = connect(settings.db_path)
    try:
        row = conn.execute("SELECT status, trigger_count FROM daily_self_wakeups WHERE id=?", (w_b["id"],)).fetchone()
        assert row["status"] == "scheduled" and row["trigger_count"] == 0
    finally:
        conn.close()


def test_persona_daily_cap_is_atomic_across_concurrent_conversations(client, settings, monkeypatch):
    import asyncio
    from app.services import daily_turn_run

    pid = client.post("/api/daily/personas", json={"label": "并发测试", "ai_persona": "温和"}).json()["id"]
    c1 = client.post("/api/daily/conversations", json={"persona_id": pid, "title": "会话1"}).json()["id"]
    c2 = client.post("/api/daily/conversations", json={"persona_id": pid, "title": "会话2"}).json()["id"]
    client.put("/api/daily/autonomy/settings", params={"persona_id": pid}, json={"quiet_hours_enabled": False})
    monkeypatch.setattr(daily_turn_run, "get_chat_profile", lambda _s, role="assistant_primary": {
        "base_url": "https://synthetic.invalid/v1", "model": "test-model", "api_key": "sk-test", "max_input_tokens": 200000, "_output_tokens": 4000,
    })

    now = datetime(2026, 12, 7, 2, 0, tzinfo=timezone.utc)
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conn.execute(
                "INSERT INTO daily_autonomous_state (persona_id, daily_wake_date, daily_natural_count, updated_at) "
                "VALUES (?, '2026-12-07', 4, '2026-12-07T00:00:00Z')",
                (pid,),
            )
    finally:
        conn.close()

    model_calls = []
    async def slow_reply(*args, **kwargs):
        model_calls.append(1)
        await asyncio.sleep(0.05)
        return wake_mod.NO_ACTION_MARKER
    monkeypatch.setattr(daily_tool_loop, "_reply_with_memory_tools", slow_reply)

    async def run_both():
        return await asyncio.gather(
            wake_mod.trigger_wake(settings, c1, source="natural", idempotency_key="conc-1", now=now),
            wake_mod.trigger_wake(settings, c2, source="natural", idempotency_key="conc-2", now=now),
            return_exceptions=True,
        )

    results = asyncio.run(run_both())
    ok_count = sum(1 for r in results if isinstance(r, dict))
    err_count = sum(1 for r in results if isinstance(r, Exception))
    assert ok_count == 1 and err_count == 1
    assert len(model_calls) == 1

    conn = connect(settings.db_path)
    try:
        cnt = conn.execute("SELECT daily_natural_count FROM daily_autonomous_state WHERE persona_id=?", (pid,)).fetchone()[0]
        assert cnt == 5
    finally:
        conn.close()


def test_wake_notice_is_not_real_user_material_for_distillation_or_history(client, settings, monkeypatch):
    from app.services import daily_distillation, daily_turn_run

    pid = client.post("/api/daily/personas", json={"label": "来源测试", "ai_persona": "温和"}).json()["id"]
    cid = client.post("/api/daily/conversations", json={"persona_id": pid, "title": "主会话"}).json()["id"]
    client.put("/api/daily/autonomy/settings", params={"persona_id": pid}, json={"quiet_hours_enabled": False})
    monkeypatch.setattr(daily_turn_run, "get_chat_profile", lambda _s, role="assistant_primary": {
        "base_url": "https://synthetic.invalid/v1", "model": "test-model", "api_key": "sk-test", "max_input_tokens": 200000, "_output_tokens": 4000,
    })

    seen_histories = []
    async def fake_reply(settings_, profile, persona, history, conv_id, persona_id, turn_id, **kwargs):
        seen_histories.append(list(history))
        return wake_mod.NO_ACTION_MARKER
    monkeypatch.setattr(daily_tool_loop, "_reply_with_memory_tools", fake_reply)

    r1 = client.post(f"/api/daily/conversations/{cid}/wake", json={"source": "natural", "idempotency_key": "src-wake-1"})
    assert r1.status_code == 200

    conn = connect(settings.db_path)
    try:
        tl = daily_distillation._timeline(conn, cid)
        assert not any(item["kind"] == "user" and "系统自然唤醒" in item["content"] for item in tl)
    finally:
        conn.close()

    # Next normal turn's model history must NOT contain role=user wake notice
    r2 = client.post(f"/api/daily/conversations/{cid}/turns", json={"content": "你好", "idempotency_key": "src-user-1"})
    assert r2.status_code == 200
    assert not any(m.get("role") == "user" and "系统自然唤醒" in str(m.get("content")) for m in seen_histories[-1])


def test_pre_turn_submit_failure_releases_once_wakeup_and_quota(client, settings, monkeypatch):
    from app.errors import ServiceUnavailable
    from app.services import daily_chat_stream, daily_turn_run

    pid = client.post("/api/daily/personas", json={"label": "恢复测试A", "ai_persona": "温和"}).json()["id"]
    cid = client.post("/api/daily/conversations", json={"persona_id": pid, "title": "主会话"}).json()["id"]
    client.put("/api/daily/autonomy/settings", params={"persona_id": pid}, json={"quiet_hours_enabled": False})
    monkeypatch.setattr(daily_turn_run, "get_chat_profile", lambda _s, role="assistant_primary": {
        "base_url": "https://synthetic.invalid/v1", "model": "test-model", "api_key": "sk-test", "max_input_tokens": 200000, "_output_tokens": 4000,
    })

    day = datetime(2026, 12, 7, 2, 0, tzinfo=timezone.utc)
    w = wakeups_mod.schedule_self_wakeup(settings, pid, reason="槽位满回滚测试", repeat_kind="once", delay_minutes=5, now=day)

    orig_submit = daily_chat_stream.submit
    async def fail_slots(*args, **kwargs):
        raise ServiceUnavailable("聊天执行槽位暂满")
    monkeypatch.setattr(daily_chat_stream, "submit", fail_slots)

    r_fail = client.post(f"/api/daily/conversations/{cid}/wake", json={
        "source": "scheduled", "reason": "槽位满回滚测试", "wakeup_id": w["id"], "idempotency_key": "r1-slot-1",
    })
    assert r_fail.status_code == 503

    # Wakeup must be restored to scheduled with trigger_count=0, quota back to 0, claim cleaned up
    conn = connect(settings.db_path)
    try:
        wrow = conn.execute("SELECT status, trigger_count FROM daily_self_wakeups WHERE id=?", (w["id"],)).fetchone()
        assert wrow["status"] == "scheduled" and wrow["trigger_count"] == 0
        srow = conn.execute("SELECT daily_scheduled_count FROM daily_autonomous_state WHERE persona_id=?", (pid,)).fetchone()
        assert srow["daily_scheduled_count"] == 0
        crow = conn.execute("SELECT * FROM daily_autonomous_wake_claims WHERE conversation_id=? AND idempotency_key='r1-slot-1'", (cid,)).fetchone()
        assert crow is None
    finally:
        conn.close()

    # Restore submit and retry with the same key -> succeeds and closes claim/state/wakeup cleanly
    monkeypatch.setattr(daily_chat_stream, "submit", orig_submit)
    async def fake_reply(*args, **kwargs):
        return "重试成功。"
    monkeypatch.setattr(daily_tool_loop, "_reply_with_memory_tools", fake_reply)

    r_ok = client.post(f"/api/daily/conversations/{cid}/wake", json={
        "source": "scheduled", "reason": "槽位满回滚测试", "wakeup_id": w["id"], "idempotency_key": "r1-slot-1",
    })
    assert r_ok.status_code == 200
    tid = r_ok.json()["turn"]["id"]

    conn = connect(settings.db_path)
    try:
        wrow = conn.execute("SELECT status, trigger_count, last_triggered_turn_id FROM daily_self_wakeups WHERE id=?", (w["id"],)).fetchone()
        assert wrow["status"] == "triggered" and wrow["trigger_count"] == 1 and wrow["last_triggered_turn_id"] == tid
        crow = conn.execute("SELECT status, turn_id FROM daily_autonomous_wake_claims WHERE conversation_id=? AND idempotency_key='r1-slot-1'", (cid,)).fetchone()
        assert crow["status"] == "completed" and crow["turn_id"] == tid
        srow = conn.execute("SELECT daily_scheduled_count, last_wake_turn_id FROM daily_autonomous_state WHERE persona_id=?", (pid,)).fetchone()
        assert srow["daily_scheduled_count"] == 1 and srow["last_wake_turn_id"] == tid
    finally:
        conn.close()


def test_failed_claim_closes_to_completed_on_successful_same_key_retry(client, settings, monkeypatch):
    from app.services import daily_turn_run

    pid = client.post("/api/daily/personas", json={"label": "恢复测试B", "ai_persona": "温和"}).json()["id"]
    cid = client.post("/api/daily/conversations", json={"persona_id": pid, "title": "主会话"}).json()["id"]
    client.put("/api/daily/autonomy/settings", params={"persona_id": pid}, json={"quiet_hours_enabled": False})
    monkeypatch.setattr(daily_turn_run, "get_chat_profile", lambda _s, role="assistant_primary": {
        "base_url": "https://synthetic.invalid/v1", "model": "test-model", "api_key": "sk-test", "max_input_tokens": 200000, "_output_tokens": 4000,
    })

    attempt = {"n": 0}
    async def fail_then_ok(*args, **kwargs):
        attempt["n"] += 1
        if attempt["n"] == 1:
            raise RuntimeError("transient provider error")
        return "第二次成功。"
    monkeypatch.setattr(daily_tool_loop, "_reply_with_memory_tools", fail_then_ok)

    r1 = client.post(f"/api/daily/conversations/{cid}/wake", json={"source": "natural", "idempotency_key": "r1-retry-1"})
    assert r1.status_code == 502

    r2 = client.post(f"/api/daily/conversations/{cid}/wake", json={"source": "natural", "idempotency_key": "r1-retry-1"})
    assert r2.status_code == 200
    tid = r2.json()["turn"]["id"]

    conn = connect(settings.db_path)
    try:
        crow = conn.execute("SELECT status, turn_id FROM daily_autonomous_wake_claims WHERE conversation_id=? AND idempotency_key='r1-retry-1'", (cid,)).fetchone()
        assert crow["status"] == "completed" and crow["turn_id"] == tid
        srow = conn.execute("SELECT daily_natural_count, last_wake_turn_id FROM daily_autonomous_state WHERE persona_id=?", (pid,)).fetchone()
        assert srow["daily_natural_count"] == 1 and srow["last_wake_turn_id"] == tid
    finally:
        conn.close()


def test_cancelled_wait_does_not_refund_accepted_wake_quota_or_reservation(client, settings, monkeypatch):
    import asyncio
    from app.services import daily_chat_stream

    pid = client.post("/api/daily/personas", json={"label": "取消测试", "ai_persona": "温和"}).json()["id"]
    cid = client.post("/api/daily/conversations", json={"persona_id": pid, "title": "主会话"}).json()["id"]
    client.put("/api/daily/autonomy/settings", params={"persona_id": pid}, json={"quiet_hours_enabled": False})
    day = datetime(2026, 12, 7, 2, 0, tzinfo=timezone.utc)
    w = wakeups_mod.schedule_self_wakeup(settings, pid, reason="取消等待不退额", repeat_kind="once", delay_minutes=5, now=day)

    async def slow_submit(*args, **kwargs):
        await asyncio.sleep(5)
        return {"turn": {"id": "never"}}
    monkeypatch.setattr(daily_chat_stream, "submit", slow_submit)

    async def run_and_cancel():
        task = asyncio.create_task(
            wake_mod.trigger_wake(settings, cid, source="scheduled", reason="取消等待不退额", wakeup_id=w["id"], idempotency_key="cancel-1", now=day)
        )
        await asyncio.sleep(0.02)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(run_and_cancel())

    conn = connect(settings.db_path)
    try:
        srow = conn.execute("SELECT daily_scheduled_count FROM daily_autonomous_state WHERE persona_id=?", (pid,)).fetchone()
        assert srow["daily_scheduled_count"] == 1
        wrow = conn.execute("SELECT status, trigger_count FROM daily_self_wakeups WHERE id=?", (w["id"],)).fetchone()
        assert wrow["status"] == "triggered" and wrow["trigger_count"] == 1
        crow = conn.execute("SELECT status FROM daily_autonomous_wake_claims WHERE conversation_id=? AND idempotency_key='cancel-1'", (cid,)).fetchone()
        assert crow is not None and crow["status"] == "claimed"
    finally:
        conn.close()


def test_stale_rollback_does_not_clobber_newer_wake_cooldown(client, settings, monkeypatch):
    import asyncio
    from app.errors import ServiceUnavailable
    from app.services import daily_chat_stream

    pid = client.post("/api/daily/personas", json={"label": "冷却保护", "ai_persona": "温和"}).json()["id"]
    c1 = client.post("/api/daily/conversations", json={"persona_id": pid, "title": "会话1"}).json()["id"]
    c2 = client.post("/api/daily/conversations", json={"persona_id": pid, "title": "会话2"}).json()["id"]
    client.put("/api/daily/autonomy/settings", params={"persona_id": pid}, json={"quiet_hours_enabled": False})

    t1 = datetime(2026, 12, 7, 2, 0, tzinfo=timezone.utc)
    t2 = datetime(2026, 12, 7, 2, 5, tzinfo=timezone.utc)
    w2 = wakeups_mod.schedule_self_wakeup(settings, pid, reason="更新的唤醒", repeat_kind="once", delay_minutes=5, now=t1)

    async def fake_submit(settings_, conv_id, *args, **kwargs):
        if conv_id == c1:
            await asyncio.sleep(0.05)
            raise ServiceUnavailable("旧请求提交前失败")
        return {"turn": {"id": "turn_newer"}}
    monkeypatch.setattr(daily_chat_stream, "submit", fake_submit)

    async def run_interleaved():
        task1 = asyncio.create_task(wake_mod.trigger_wake(settings, c1, source="natural", idempotency_key="old-fail", now=t1))
        await asyncio.sleep(0.01)
        r2 = await wake_mod.trigger_wake(settings, c2, source="scheduled", reason="更新的唤醒", wakeup_id=w2["id"], idempotency_key="new-ok", now=t2)
        assert r2["turn"]["id"] == "turn_newer"
        with pytest.raises(ServiceUnavailable):
            await task1

    asyncio.run(run_interleaved())

    conn = connect(settings.db_path)
    try:
        srow = conn.execute("SELECT daily_scheduled_count, last_wake_at, cooldown_until FROM daily_autonomous_state WHERE persona_id=?", (pid,)).fetchone()
        assert srow["daily_scheduled_count"] == 1
        assert srow["last_wake_at"] == "2026-12-07T02:05:00Z"
        assert srow["cooldown_until"] == "2026-12-07T04:05:00Z"
    finally:
        conn.close()


def test_same_second_stale_rollback_does_not_clobber_newer_wake_cooldown(client, settings, monkeypatch):
    import asyncio
    from app.errors import ServiceUnavailable
    from app.services import daily_chat_stream

    pid = client.post("/api/daily/personas", json={"label": "同秒冷却保护", "ai_persona": "温和"}).json()["id"]
    c1 = client.post("/api/daily/conversations", json={"persona_id": pid, "title": "会话1"}).json()["id"]
    c2 = client.post("/api/daily/conversations", json={"persona_id": pid, "title": "会话2"}).json()["id"]
    client.put("/api/daily/autonomy/settings", params={"persona_id": pid}, json={"quiet_hours_enabled": False})

    same_sec = datetime(2026, 12, 7, 2, 0, 0, tzinfo=timezone.utc)
    w2 = wakeups_mod.schedule_self_wakeup(settings, pid, reason="同秒新唤醒", repeat_kind="once", delay_minutes=5, now=same_sec)

    async def fake_submit(settings_, conv_id, *args, **kwargs):
        if conv_id == c1:
            await asyncio.sleep(0.05)
            raise ServiceUnavailable("同秒旧请求失败")
        return {"turn": {"id": "turn_same_sec"}}
    monkeypatch.setattr(daily_chat_stream, "submit", fake_submit)

    async def run_same_sec():
        task1 = asyncio.create_task(wake_mod.trigger_wake(settings, c1, source="natural", idempotency_key="same-sec-old", now=same_sec))
        await asyncio.sleep(0.01)
        r2 = await wake_mod.trigger_wake(settings, c2, source="scheduled", reason="同秒新唤醒", wakeup_id=w2["id"], idempotency_key="same-sec-new", now=same_sec)
        assert r2["turn"]["id"] == "turn_same_sec"
        with pytest.raises(ServiceUnavailable):
            await task1

    asyncio.run(run_same_sec())

    conn = connect(settings.db_path)
    try:
        srow = conn.execute("SELECT daily_scheduled_count, last_wake_at, cooldown_until, last_wake_source FROM daily_autonomous_state WHERE persona_id=?", (pid,)).fetchone()
        assert srow["daily_scheduled_count"] == 1
        assert srow["last_wake_at"] == "2026-12-07T02:00:00Z"
        assert srow["cooldown_until"] == "2026-12-07T04:00:00Z"
        assert srow["last_wake_source"] == "scheduled"
    finally:
        conn.close()


def test_cancelled_caller_claim_still_closes_when_background_turn_completes(client, settings, monkeypatch):
    import asyncio
    from app.services import daily_turn_run

    pid = client.post("/api/daily/personas", json={"label": "后台收口测试", "ai_persona": "温和"}).json()["id"]
    cid = client.post("/api/daily/conversations", json={"persona_id": pid, "title": "主会话"}).json()["id"]
    client.put("/api/daily/autonomy/settings", params={"persona_id": pid}, json={"quiet_hours_enabled": False})
    monkeypatch.setattr(daily_turn_run, "get_chat_profile", lambda _s, role="assistant_primary": {
        "base_url": "https://synthetic.invalid/v1", "model": "test-model", "api_key": "sk-test", "max_input_tokens": 200000, "_output_tokens": 4000,
    })

    async def slow_reply(*args, **kwargs):
        await asyncio.sleep(0.15)
        return "后台还是写完了。"
    monkeypatch.setattr(daily_tool_loop, "_reply_with_memory_tools", slow_reply)

    async def run_cancel_and_wait():
        task = asyncio.create_task(wake_mod.trigger_wake(settings, cid, source="natural", idempotency_key="bg-close-1"))
        await asyncio.sleep(0.03)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        for _ in range(150):
            c_poll = connect(settings.db_path)
            try:
                r_poll = c_poll.execute(
                    "SELECT status FROM daily_autonomous_wake_claims WHERE conversation_id=? AND idempotency_key='bg-close-1'",
                    (cid,),
                ).fetchone()
                if r_poll and r_poll["status"] == "completed":
                    break
            finally:
                c_poll.close()
            await asyncio.sleep(0.02)

    asyncio.run(run_cancel_and_wait())

    conn = connect(settings.db_path)
    try:
        crow = conn.execute("SELECT status, turn_id FROM daily_autonomous_wake_claims WHERE conversation_id=? AND idempotency_key='bg-close-1'", (cid,)).fetchone()
        assert crow is not None and crow["status"] == "completed" and crow["turn_id"]
        srow = conn.execute("SELECT last_wake_turn_id FROM daily_autonomous_state WHERE persona_id=?", (pid,)).fetchone()
        assert srow["last_wake_turn_id"] == crow["turn_id"]
    finally:
        conn.close()


def test_scheduler_natural_wake_end_to_end_not_rejected_by_own_check_time(client, settings, monkeypatch):
    settings = replace(settings, autonomous_wake_enabled=True)
    from app.services import daily_turn_run

    pid = client.post("/api/daily/personas", json={"label": "自然唤醒闭环", "ai_persona": "温和"}).json()["id"]
    cfg_mod.update_config(settings, pid, {"natural_wake_enabled": True})
    cid = client.post("/api/daily/conversations", json={"persona_id": pid, "title": "主会话"}).json()["id"]
    client.put("/api/daily/autonomy/settings", params={"persona_id": pid}, json={"quiet_hours_enabled": False})
    monkeypatch.setattr(daily_turn_run, "get_chat_profile", lambda _s, role="assistant_primary": {
        "base_url": "https://synthetic.invalid/v1", "model": "test-model", "api_key": "sk-test", "max_input_tokens": 200000, "_output_tokens": 4000,
    })
    async def fake_reply(*args, **kwargs):
        return "自然醒来看看。"
    monkeypatch.setattr(daily_tool_loop, "_reply_with_memory_tools", fake_reply)

    def api_dispatch(_s, conv_id, *, source, reason, wakeup_id, idempotency_key):
        resp = client.post(f"/api/daily/conversations/{conv_id}/wake", json={
            "source": source, "reason": reason, "wakeup_id": wakeup_id, "idempotency_key": idempotency_key,
        })
        assert resp.status_code == 200, resp.text
        return resp.json()

    day = datetime(2026, 12, 7, 2, 0, tzinfo=timezone.utc)
    res = sched_mod.run_wake_round(settings, now=day, rand=lambda: 0.05, dispatch_fn=api_dispatch)
    assert len(res["triggered"]) == 1 and res["errors"] == []


def test_double_failure_rollback_clears_cooldown_and_respects_cancelled_periodic_wakeup(client, settings, monkeypatch):
    import asyncio
    from app.errors import ServiceUnavailable
    from app.services import daily_chat_stream

    pid = client.post("/api/daily/personas", json={"label": "双失败测试", "ai_persona": "温和"}).json()["id"]
    c1 = client.post("/api/daily/conversations", json={"persona_id": pid, "title": "会话1"}).json()["id"]
    c2 = client.post("/api/daily/conversations", json={"persona_id": pid, "title": "会话2"}).json()["id"]
    client.put("/api/daily/autonomy/settings", params={"persona_id": pid}, json={"quiet_hours_enabled": False})

    t1 = datetime(2026, 12, 7, 2, 0, tzinfo=timezone.utc)
    t2 = datetime(2026, 12, 7, 2, 5, tzinfo=timezone.utc)
    wd = wakeups_mod.schedule_self_wakeup(settings, pid, reason="每日闹钟", repeat_kind="daily", local_time="10:00", now=t1)

    async def fail_both(settings_, conv_id, *args, **kwargs):
        if conv_id == c1:
            await asyncio.sleep(0.02)
            raise ServiceUnavailable("A失败")
        await asyncio.sleep(0.05)
        # Cancel the daily wakeup while B is in flight
        wakeups_mod.cancel_self_wakeup(settings, pid, wd["id"])
        raise ServiceUnavailable("B失败")
    monkeypatch.setattr(daily_chat_stream, "submit", fail_both)

    async def run_both():
        ta = asyncio.create_task(wake_mod.trigger_wake(settings, c1, source="natural", idempotency_key="df-a", now=t1))
        await asyncio.sleep(0.01)
        tb = asyncio.create_task(wake_mod.trigger_wake(settings, c2, source="scheduled", reason="每日闹钟", wakeup_id=wd["id"], idempotency_key="df-b", now=t2))
        return await asyncio.gather(ta, tb, return_exceptions=True)

    res = asyncio.run(run_both())
    assert all(isinstance(r, ServiceUnavailable) for r in res)

    conn = connect(settings.db_path)
    try:
        srow = conn.execute("SELECT daily_scheduled_count, daily_natural_count, last_wake_at, cooldown_until FROM daily_autonomous_state WHERE persona_id=?", (pid,)).fetchone()
        assert srow["daily_scheduled_count"] == 0 and srow["daily_natural_count"] == 0 and srow["last_wake_at"] is None and srow["cooldown_until"] is None
        wrow = conn.execute("SELECT status FROM daily_self_wakeups WHERE id=?", (wd["id"],)).fetchone()
        assert wrow["status"] == "cancelled"
    finally:
        conn.close()


def test_recall_query_excludes_wake_notice_and_yesterday_confirm_not_tagged_today(client, settings, monkeypatch):
    from app.services import daily_autonomy_todos as todos_mod, daily_recall_query, daily_turn_run

    pid = client.post("/api/daily/personas", json={"label": "召回与昨日测试", "ai_persona": "温和"}).json()["id"]
    cid = client.post("/api/daily/conversations", json={"persona_id": pid, "title": "主会话"}).json()["id"]
    client.put("/api/daily/autonomy/settings", params={"persona_id": pid}, json={"quiet_hours_enabled": False})
    monkeypatch.setattr(daily_turn_run, "get_chat_profile", lambda _s, role="assistant_primary": {
        "base_url": "https://synthetic.invalid/v1", "model": "test-model", "api_key": "sk-test", "max_input_tokens": 200000, "_output_tokens": 4000,
    })

    # Yesterday's confirm_todo_today must not be tagged （今天想做） today
    td = todos_mod.create_todo(settings, pid, title="昨天的待办")
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conn.execute("UPDATE daily_todos SET today_confirmed_at='2020-01-01T02:00:00Z', today_confirm_count=1 WHERE id=?", (td["id"],))
    finally:
        conn.close()
    ctx = wake_mod.build_wake_prompt_context(settings, pid, source="natural")
    assert "昨天的待办（今天想做）" not in ctx

    # Spoken autonomous wake must not enter recall_query._recent_turns as user content
    async def fake_reply(*args, **kwargs):
        return "我刚才自己想了一下。"
    monkeypatch.setattr(daily_tool_loop, "_reply_with_memory_tools", fake_reply)
    r = client.post(f"/api/daily/conversations/{cid}/wake", json={"source": "natural", "idempotency_key": "rq-wake-1"})
    assert r.status_code == 200

    conn = connect(settings.db_path)
    try:
        turns = daily_recall_query._recent_turns(conn, cid, "other_turn", 5)
        assert len(turns) == 1
        assert turns[0]["user"] == ""
        assert "我刚才自己想了一下" in turns[0]["assistant"]
    finally:
        conn.close()


def test_natural_quota_full_does_not_block_due_scheduled_wakeup(client, settings):
    settings = replace(settings, autonomous_wake_enabled=True)
    pid = client.post("/api/daily/personas", json={"label": "额度独立", "ai_persona": "温和"}).json()["id"]
    cfg_mod.update_config(settings, pid, {"natural_wake_enabled": True})
    cid = client.post("/api/daily/conversations", json={"persona_id": pid, "title": "主会话"}).json()["id"]
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conn.execute(
                "INSERT INTO daily_autonomous_state (persona_id, daily_wake_date, daily_natural_count, updated_at) "
                "VALUES (?, '2026-12-07', 5, '2026-12-07T00:00:00Z') "
                "ON CONFLICT(persona_id) DO UPDATE SET daily_wake_date='2026-12-07', daily_natural_count=5",
                (pid,),
            )
    finally:
        conn.close()

    dispatched = []
    def fake_dispatch(settings_, conversation_id, *, source, reason, wakeup_id, idempotency_key):
        dispatched.append((source, wakeup_id))
        return {"ok": True}

    day = datetime(2026, 12, 7, 2, 0, tzinfo=timezone.utc)
    w = wakeups_mod.schedule_self_wakeup(settings, pid, reason="额度独立验证", repeat_kind="once", delay_minutes=5, now=day)
    res = sched_mod.run_wake_round(settings, now=day + timedelta(minutes=6), rand=lambda: 0.0, dispatch_fn=fake_dispatch)
    assert len(res["triggered"]) == 1 and res["triggered"][0]["source"] == "scheduled"
    wakeups_mod.cancel_self_wakeup(settings, pid, w["id"])
    res2 = sched_mod.run_wake_round(settings, now=day + timedelta(minutes=7), rand=lambda: 0.0, dispatch_fn=fake_dispatch)
    assert res2["triggered"] == [] and res2["skipped"][0]["reason"] == "natural_limit_reached"
