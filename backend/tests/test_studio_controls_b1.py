"""Batch 1 tests: per-persona studio controls persistence, API validation, quota clamp,
failure guard state machine, midnight persistence, and persona isolation."""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from app.api.deps import settings_dep
from app.db import connect, tx
from app.services import studio_controls


def _make_persona(client, label: str) -> str:
    r = client.post("/api/daily/personas", json={"label": label})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def test_b1_zero_creations_get_controls_is_readonly_and_clamps_legacy_env(client, settings):
    pid = _make_persona(client, "零作品人格")

    # GET works with 0 creations and does NOT create a row in studio_persona_controls
    r = client.get(f"/api/studio/personas/{pid}/controls")
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["persona_id"] == pid
    assert data["enabled"] is True
    assert data["daily_limit"] == 3
    assert data["daily_used"] == 0
    assert data["daily_remaining"] == 3
    assert data["quota_summary"] == "当日剩余次数（3/3）"
    assert data["reset_at"].endswith("T00:00:00Z")
    assert data["running_task_count"] == 0
    assert data["pending_delivery_count"] == 0
    assert data["consecutive_failures"] == 0
    assert data["failure_rounds_today"] == 0
    assert data["locked"] is False

    conn = connect(settings.db_path)
    try:
        cnt = conn.execute("SELECT COUNT(*) FROM studio_persona_controls WHERE persona_id=?", (pid,)).fetchone()[0]
        assert cnt == 0, "Read-only GET must not mutate DB"
    finally:
        conn.close()

    # Legacy env value > 10 is clamped to 10
    s_high = replace(settings, studio_codex_daily_limit=25)
    client.app.dependency_overrides[settings_dep] = lambda: s_high
    try:
        r2 = client.get(f"/api/studio/personas/{pid}/controls")
        assert r2.status_code == 200
        assert r2.json()["daily_limit"] == 10
    finally:
        client.app.dependency_overrides.pop(settings_dep, None)


def test_b1_strict_api_validation_and_persona_isolation(client):
    p_a = _make_persona(client, "人格甲")
    p_b = _make_persona(client, "人格乙")

    # Reject invalid limits: 0, 11, -1, bool, float, string, null
    for bad in (0, 11, -2, True, False, 3.5, "5", None):
        r = client.patch(f"/api/studio/personas/{p_a}/controls", json={"daily_delegation_limit": bad})
        assert r.status_code == 422, f"Expected 422 for {bad!r}, got {r.status_code}: {r.text}"

    # Reject non-bool enabled & unknown field
    for bad_en in (1, 0, "true", None):
        r = client.patch(f"/api/studio/personas/{p_a}/controls", json={"enabled": bad_en})
        assert r.status_code == 422, f"Expected 422 for enabled={bad_en!r}"
    r_unk = client.patch(f"/api/studio/personas/{p_a}/controls", json={"enabled": True, "extra": 1})
    assert r_unk.status_code == 422

    # Valid limits 1, 3, 10
    for good in (1, 3, 10):
        r = client.patch(f"/api/studio/personas/{p_a}/controls", json={"daily_delegation_limit": good})
        assert r.status_code == 200, r.text
        assert r.json()["daily_limit"] == good

    # Pause persona A -> persona B untouched
    r_pause = client.patch(f"/api/studio/personas/{p_a}/controls", json={"enabled": False})
    assert r_pause.status_code == 200
    assert r_pause.json()["enabled"] is False
    assert r_pause.json()["disabled_reason"] == "user_paused"
    assert r_pause.json()["can_delegate"] is False

    r_b = client.get(f"/api/studio/personas/{p_b}/controls")
    assert r_b.status_code == 200
    assert r_b.json()["enabled"] is True
    assert r_b.json()["daily_limit"] == 3

    # Saving quota alone on disabled persona A MUST NOT re-enable persona A
    r_quota_only = client.patch(f"/api/studio/personas/{p_a}/controls", json={"daily_delegation_limit": 7})
    assert r_quota_only.status_code == 200
    assert r_quota_only.json()["enabled"] is False
    assert r_quota_only.json()["disabled_reason"] == "user_paused"
    assert r_quota_only.json()["daily_limit"] == 7


def test_b1_failure_guard_state_machine_lock_midnight_and_reopen(client, settings):
    pid = _make_persona(client, "保护状态机人格")
    t0 = datetime(2026, 12, 20, 9, 20, 0, tzinfo=timezone.utc)

    def _fail_at(moment: datetime):
        conn = connect(settings.db_path)
        try:
            with tx(conn):
                return studio_controls.record_turn_terminal_outcome_locked(
                    conn, settings, pid, outcome_status="failed", now=moment,
                )
        finally:
            conn.close()

    def _complete_at(moment: datetime):
        conn = connect(settings.db_path)
        try:
            with tx(conn):
                return studio_controls.record_turn_terminal_outcome_locked(
                    conn, settings, pid, outcome_status="completed", now=moment,
                )
        finally:
            conn.close()

    # 2 failures + 1 completed -> resets streak to 0 (no lock)
    assert _fail_at(t0)["guard_event"] is None
    assert _fail_at(t0 + timedelta(seconds=10))["guard_event"] is None
    _complete_at(t0 + timedelta(seconds=20))
    st = studio_controls.get_persona_studio_status(settings, pid, now=t0 + timedelta(seconds=25))
    assert st["consecutive_failures"] == 0
    assert st["failure_rounds_today"] == 0
    assert st["locked"] is False

    # 3 consecutive failures -> Round 1: 2-hour lock until 11:20:00Z
    _fail_at(t0)
    _fail_at(t0)
    ev1 = _fail_at(t0)
    assert ev1["guard_event"] == "first_round_locked"
    assert ev1["locked_until"] == "2026-12-20T11:20:00Z"

    # At 11:19:59 still locked; at 11:20:00 unlocked
    st_before = studio_controls.get_persona_studio_status(
        settings, pid, now=datetime(2026, 12, 20, 11, 19, 59, tzinfo=timezone.utc),
    )
    assert st_before["locked"] is True
    assert st_before["locked_until"] == "2026-12-20T11:20:00Z"

    # Manual off + on during active lock MUST NOT bypass unexpired 2-hour lock!
    studio_controls.update_persona_studio_controls(
        settings, pid, enabled=False, now=datetime(2026, 12, 20, 10, 0, 0, tzinfo=timezone.utc),
    )
    st_reopen = studio_controls.update_persona_studio_controls(
        settings, pid, enabled=True, now=datetime(2026, 12, 20, 10, 1, 0, tzinfo=timezone.utc),
    )
    assert st_reopen["enabled"] is True
    assert st_reopen["locked"] is True
    assert st_reopen["locked_until"] == "2026-12-20T11:20:00Z"

    st_after = studio_controls.get_persona_studio_status(
        settings, pid, now=datetime(2026, 12, 20, 11, 20, 0, tzinfo=timezone.utc),
    )
    assert st_after["locked"] is False

    # 3 more consecutive failures on same day -> Round 2: IMMEDIATE auto-disable
    t2 = datetime(2026, 12, 20, 12, 0, 0, tzinfo=timezone.utc)
    _fail_at(t2)
    _fail_at(t2)
    ev2 = _fail_at(t2)
    assert ev2["guard_event"] == "auto_disabled"
    assert ev2["failure_rounds_today"] == 2

    # Next day (cross-midnight): STILL disabled until explicit user reopen!
    t_next = datetime(2026, 12, 21, 1, 0, 0, tzinfo=timezone.utc)
    st_next = studio_controls.get_persona_studio_status(settings, pid, now=t_next)
    assert st_next["enabled"] is False
    assert st_next["disabled_reason"] == "auto_failure_guard"
    assert st_next["failure_rounds_today"] == 0

    # Updating quota alone on auto-disabled persona MUST NOT re-enable!
    st_q = studio_controls.update_persona_studio_controls(settings, pid, daily_delegation_limit=8, now=t2)
    assert st_q["enabled"] is False
    assert st_q["disabled_reason"] == "auto_failure_guard"

    # Explicit reopen on SAME day -> enabled, streak=0, rounds_today stays 2 -> 3 more failures IMMEDIATELY auto-disable again!
    st_open = studio_controls.update_persona_studio_controls(settings, pid, enabled=True, now=t2 + timedelta(minutes=5))
    assert st_open["enabled"] is True
    assert st_open["disabled_reason"] is None
    assert st_open["failure_rounds_today"] == 2
    _fail_at(t2 + timedelta(minutes=6))
    _fail_at(t2 + timedelta(minutes=7))
    ev3 = _fail_at(t2 + timedelta(minutes=8))
    assert ev3["guard_event"] == "auto_disabled"
    assert ev3["failure_rounds_today"] == 3
