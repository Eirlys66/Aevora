"""Batch 4 regression tests: P1-11 (real scheduler dispatch, 20+1 filter-before-limit,
failure retry without premature consumption, idempotency, summary consumption, cross-persona isolation).
"""
from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

import pytest

from app.db import connect, tx
from app.ids import new_id
from app.services import (
    daily_autonomy_config,
    daily_autonomy_scheduler,
    daily_executor,
    studio_creations,
    studio_events,
)


@pytest.fixture(autouse=True)
def _isolated_exec_root(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(daily_executor, "ENV_ROOT", tmp_path / "aevora-env")


def _make_persona_with_conv(client, label: str) -> tuple[str, str]:
    p_resp = client.post("/api/daily/personas", json={"label": label})
    assert p_resp.status_code == 201, p_resp.text
    pid = p_resp.json()["id"]
    c_resp = client.post("/api/daily/conversations", json={"persona_id": pid, "title": f"{label}会话"})
    assert c_resp.status_code == 201, c_resp.text
    cid = c_resp.json()["id"]
    return pid, cid


def test_p1_11_real_scheduler_handles_20_plus_1_retry_consumption_and_cross_persona_isolation(client, settings):
    p1, conv1 = _make_persona_with_conv(client, "通知人格甲")
    p2, conv2 = _make_persona_with_conv(client, "通知人格乙")
    c1 = studio_creations.create_creation(settings, p1, title="星图作品")["id"]

    # Insert 20 ordinary non-notify events FIRST, then the 21st completion notification event
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            for i in range(20):
                eid = new_id("cevt")
                conn.execute(
                    "INSERT INTO studio_events "
                    "(id, creation_id, persona_id, turn_id, version_id, event_type, dedupe_key, payload_json, created_at) "
                    "VALUES (?, ?, ?, NULL, NULL, 'preview.failed', ?, ?, ?)",
                    (
                        eid, c1, p1, f"ord:{c1}:{i}",
                        json.dumps({"notify_when_finished": False, "idx": i}),
                        f"2026-12-19T10:00:{i:02d}Z",
                    ),
                )
            notify_eid = new_id("cevt")
            conn.execute(
                "INSERT INTO studio_events "
                "(id, creation_id, persona_id, turn_id, version_id, event_type, dedupe_key, payload_json, created_at) "
                "VALUES (?, ?, ?, NULL, NULL, 'codex.turn.completed', ?, ?, ?)",
                (
                    notify_eid, c1, p1, f"notify:{c1}:21",
                    json.dumps({"notify_when_finished": True, "summary": "第21条完成通知"}),
                    "2026-12-19T10:05:00Z",
                ),
            )
    finally:
        conn.close()

    # Ensure quiet hours won't block at 12:00 UTC (20:00 Asia/Shanghai)
    daily_autonomy_config.update_config(settings, p1, {"natural_wake_enabled": False, "quiet_hours_enabled": False})
    daily_autonomy_config.update_config(settings, p2, {"natural_wake_enabled": False, "quiet_hours_enabled": False})

    s_wake = replace(settings, autonomous_wake_enabled=True)
    now = datetime(2026, 12, 19, 12, 0, 0, tzinfo=timezone.utc)

    # 1. Dispatch failure MUST NOT consume the 21st notification event
    def failing_dispatcher(*args, **kwargs):
        raise RuntimeError("simulated_dispatch_error")

    res1 = daily_autonomy_scheduler.run_wake_round(s_wake, now=now, dispatch_fn=failing_dispatcher)
    assert any(e["source"] == "studio_notification" and e["persona_id"] == p1 for e in res1["errors"]), res1
    pending_notify = studio_events.list_pending_events(s_wake, p1, limit=20, notify_only=True)
    assert [ev["id"] for ev in pending_notify] == [notify_eid]

    # 2. Successful dispatch via real scheduler consumes notification + ordinary summary events, only for p1
    dispatched_calls: list[dict] = []

    def ok_dispatcher(s, cid, **kwargs):
        dispatched_calls.append({"conversation_id": cid, **kwargs})
        return {"ok": True}

    res2 = daily_autonomy_scheduler.run_wake_round(s_wake, now=now, dispatch_fn=ok_dispatcher)
    assert len(dispatched_calls) == 1, dispatched_calls
    assert dispatched_calls[0]["conversation_id"] == conv1
    assert "星图作品" in dispatched_calls[0]["reason"]
    assert any(t["persona_id"] == p1 and t["source"] == "studio_notification" for t in res2["triggered"])
    assert not any(t["persona_id"] == p2 for t in res2["triggered"])

    # Notification AND ordinary summary events are now consumed
    assert studio_events.list_pending_events(s_wake, p1, limit=20, notify_only=True) == []
    # R3: Only the 5 ordinary events actually shown in the 6-item wake context slice are consumed (15 older remain)
    assert len(studio_events.list_pending_events(s_wake, p1, limit=25, non_notify_only=True)) == 15

    # 3. Subsequent scheduler tick does NOT re-dispatch
    res3 = daily_autonomy_scheduler.run_wake_round(s_wake, now=now, dispatch_fn=ok_dispatcher)
    assert len(dispatched_calls) == 1
    assert res3["triggered"] == []

