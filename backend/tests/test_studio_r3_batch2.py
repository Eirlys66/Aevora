"""Review-3 Batch 2 regression tests:
- #2 (P1 · R3): Exact shared event snapshot between prompt assembly and consumption —
  when event #6 arrives AFTER dispatch starts but BEFORE prompt assembly runs, the prompt
  renders ONLY the frozen snapshot (0..4 + notify #5), event #6 is NOT shown AND NOT consumed,
  and events 0..4 ARE both shown and consumed!
- #5 (P2 · R3): 5 creations with 110-char titles produce a merged notification reason strictly
  <= 500 chars (passing real AutonomyWakeRequest validation), consuming ONLY the events included
  in the batch while leaving overflow events for subsequent dispatch.
"""
from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

import pytest

from app.api.routes_daily_autonomy import AutonomyWakeRequest
from app.db import connect, tx
from app.ids import new_id
from app.services import (
    daily_autonomy_config,
    daily_autonomy_scheduler,
    daily_autonomy_wake,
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
    return pid, c_resp.json()["id"]


def test_r3_2_prompt_and_consumption_use_same_frozen_snapshot_when_event_arrives_before_prompt_build(
    client, settings
):
    p1, _ = _make_persona_with_conv(client, "共享快照测试")
    # Create 7 distinct creations so each event has a unique recognizable title in the prompt!
    c_ids = [studio_creations.create_creation(settings, p1, title=f"作品_{i}")["id"] for i in range(7)]

    ev_ids: list[str] = []
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            # 0..4 ordinary events + 5 notify event (6 total in frozen snapshot)
            for i in range(5):
                eid = new_id("cevt")
                ev_ids.append(eid)
                conn.execute(
                    "INSERT INTO studio_events "
                    "(id, creation_id, persona_id, turn_id, version_id, event_type, dedupe_key, payload_json, created_at) "
                    "VALUES (?, ?, ?, NULL, NULL, 'preview.failed', ?, ?, ?)",
                    (
                        eid, c_ids[i], p1, f"snap-ord:{i}",
                        json.dumps({"notify_when_finished": False}),
                        f"2026-12-20T02:00:{i:02d}Z",
                    ),
                )
            notify_eid = new_id("cevt")
            ev_ids.append(notify_eid)
            conn.execute(
                "INSERT INTO studio_events "
                "(id, creation_id, persona_id, turn_id, version_id, event_type, dedupe_key, payload_json, created_at) "
                "VALUES (?, ?, ?, NULL, NULL, 'codex.turn.completed', ?, ?, ?)",
                (
                    notify_eid, c_ids[5], p1, "snap-notify:5",
                    json.dumps({"notify_when_finished": True}),
                    "2026-12-20T02:00:05Z",
                ),
            )
    finally:
        conn.close()

    daily_autonomy_config.update_config(settings, p1, {"natural_wake_enabled": False, "quiet_hours_enabled": False})
    s_wake = replace(settings, autonomous_wake_enabled=True)
    now = datetime(2026, 12, 20, 4, 0, 0, tzinfo=timezone.utc)

    late_eid = new_id("cevt")
    captured_prompt: list[str] = []

    def dispatcher_insert_before_prompt_build(s, cid, **kwargs):
        # Exact audit reproduction: insert event #6 AFTER dispatch starts but BEFORE prompt assembly runs!
        c2 = connect(s.db_path)
        try:
            with tx(c2):
                c2.execute(
                    "INSERT INTO studio_events "
                    "(id, creation_id, persona_id, turn_id, version_id, event_type, dedupe_key, payload_json, created_at) "
                    "VALUES (?, ?, ?, NULL, NULL, 'preview.failed', ?, ?, ?)",
                    (
                        late_eid, c_ids[6], p1, "snap-late:6",
                        json.dumps({"notify_when_finished": False}),
                        "2026-12-20T02:00:06Z",
                    ),
                )
        finally:
            c2.close()

        # Now assemble the REAL wake prompt using the passed studio_event_ids snapshot
        ctx = daily_autonomy_wake.build_wake_prompt_context(
            s,
            p1,
            source=kwargs["source"],
            reason=kwargs["reason"],
            wakeup_id=kwargs.get("wakeup_id"),
            studio_event_ids=kwargs.get("studio_event_ids"),
        )
        captured_prompt.append(ctx)
        return {"ok": True}

    res = daily_autonomy_scheduler.run_wake_round(s_wake, now=now, dispatch_fn=dispatcher_insert_before_prompt_build)
    assert any(t["persona_id"] == p1 and t["source"] == "studio_notification" for t in res["triggered"])
    assert len(captured_prompt) == 1
    prompt_text = captured_prompt[0]

    # Prompt MUST contain 0..5 (the frozen snapshot), and MUST NOT contain event #6 ("作品_6：preview.failed")
    for i in range(5):
        assert f"作品_{i}：preview.failed" in prompt_text, prompt_text
    assert "作品_5：codex.turn.completed" in prompt_text, prompt_text
    assert "作品_6：preview.failed" not in prompt_text, prompt_text

    # Unconsumed ordinary events remaining MUST be EXACTLY [late_eid] (event #6)!
    remaining = studio_events.list_pending_events(s_wake, p1, limit=20, non_notify_only=True)
    assert [ev["id"] for ev in remaining] == [late_eid]


def test_r3_5_long_titles_merged_notification_respects_500_char_api_limit(client, settings):
    p1, _ = _make_persona_with_conv(client, "超长标题通知")
    # 5 creations with 110-char titles (previously produced 655 chars and failed AutonomyWakeRequest!)
    long_cids = [
        studio_creations.create_creation(settings, p1, title=f"超长作品_{i}_" + ("字" * 100))["id"]
        for i in range(5)
    ]

    conn = connect(settings.db_path)
    try:
        with tx(conn):
            for i, cid in enumerate(long_cids):
                conn.execute(
                    "INSERT INTO studio_events "
                    "(id, creation_id, persona_id, turn_id, version_id, event_type, dedupe_key, payload_json, created_at) "
                    "VALUES (?, ?, ?, NULL, NULL, 'codex.turn.completed', ?, ?, ?)",
                    (
                        new_id("cevt"), cid, p1, f"long-notify:{i}",
                        json.dumps({"notify_when_finished": True}),
                        f"2026-12-20T03:00:{i:02d}Z",
                    ),
                )
    finally:
        conn.close()

    daily_autonomy_config.update_config(settings, p1, {"natural_wake_enabled": False, "quiet_hours_enabled": False})
    s_wake = replace(settings, autonomous_wake_enabled=True)
    now = datetime(2026, 12, 20, 4, 0, 0, tzinfo=timezone.utc)

    reasons: list[str] = []

    def validating_dispatcher(s, cid, **kwargs):
        # Validate against the REAL Pydantic request model (max_length=500)!
        req = AutonomyWakeRequest(
            source=kwargs["source"],
            reason=kwargs["reason"],
            wakeup_id=kwargs.get("wakeup_id"),
            idempotency_key=kwargs.get("idempotency_key"),
            studio_event_ids=kwargs.get("studio_event_ids"),
        )
        assert len(req.reason) <= 500
        reasons.append(req.reason)
        return {"ok": True}

    res = daily_autonomy_scheduler.run_wake_round(s_wake, now=now, dispatch_fn=validating_dispatcher)
    assert any(t["persona_id"] == p1 and t["source"] == "studio_notification" for t in res["triggered"])
    assert len(reasons) == 1
    assert len(reasons[0]) <= 500
    assert studio_events.list_pending_events(s_wake, p1, limit=20, notify_only=True) == []

