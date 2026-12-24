"""Live switches persist across readers and control the actual scheduling entrypoints."""
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from app.db import connect
from app.services import daily_background_settings as switches
from app.services import daily_autonomy_config, daily_autonomy_scheduler, daily_autonomy_wakeups
from app.services import daily_nightly, worker_heartbeat

URL = "/api/daily/background/settings"


def test_read_is_authenticated_readonly_and_patch_survives_new_reader(client, settings):
    with connect(settings.db_path) as conn:
        before = conn.execute("SELECT COUNT(*) FROM meta").fetchone()[0]
    assert client.get(URL, headers={"Authorization": "Bearer invalid"}).status_code == 401
    defaults = client.get(URL).json()
    assert defaults == {"nightly_consolidation_enabled": settings.nightly_consolidation_enabled,
                        "cognition_review_enabled": settings.cognition_review_enabled,
                        "cognition_introspect_enabled": False}
    with connect(settings.db_path) as conn:
        assert conn.execute("SELECT COUNT(*) FROM meta").fetchone()[0] == before
    assert client.put(URL, json={"natural_wake_enabled": True}).status_code == 422
    assert client.put(URL, json={"nightly_consolidation_enabled": False}).json() == {
        "nightly_consolidation_enabled": False,
        "cognition_review_enabled": settings.cognition_review_enabled,
        "cognition_introspect_enabled": False}
    # A new settings instance (as in another process) reads the saved override.
    assert switches.get(replace(settings, autonomous_wake_enabled=False, nightly_consolidation_enabled=True)) == {
        "nightly_consolidation_enabled": False,
        "cognition_review_enabled": settings.cognition_review_enabled,
        "cognition_introspect_enabled": False}


@pytest.mark.parametrize("patch", [{"natural_wake_enabled": "false"}, {"natural_wake_enabled": None},
                                  {"nightly_consolidation_enabled": 1}, {"unknown": True}])
def test_invalid_patch_does_not_modify_saved_switches(client, settings, patch):
    saved = switches.update(settings, {"nightly_consolidation_enabled": False})
    assert client.put(URL, json=patch).status_code == 422
    assert switches.get(settings) == saved


def _persona(client):
    pid = client.post("/api/daily/personas", json={"label": "开关测试"}).json()["id"]
    client.post("/api/daily/conversations", json={"persona_id": pid})
    return pid


def test_natural_switch_can_enable_after_startup_and_disable_without_consuming_check(client, settings):
    settings = replace(settings, autonomous_wake_enabled=False)
    pid = _persona(client)
    daily_autonomy_config.update_config(settings, pid, {"quiet_hours_enabled": False})
    day = datetime(2026, 12, 10, 2, tzinfo=timezone.utc)
    calls = []
    def dispatch(*args, **kwargs):
        calls.append(kwargs["source"])
        return {"ok": True}
    def run():
        return daily_autonomy_scheduler.run_wake_round(settings, now=day, rand=lambda: 0, dispatch_fn=dispatch)
    assert run()["reason"] == "disabled" and calls == []
    daily_autonomy_config.update_config(settings, pid, {"natural_wake_enabled": True})
    assert len(run()["triggered"]) == 1 and calls == ["natural"]
    with connect(settings.db_path) as conn:
        check = conn.execute("SELECT last_natural_check_at FROM daily_autonomous_state WHERE persona_id=?", (pid,)).fetchone()[0]
    daily_autonomy_config.update_config(settings, pid, {"natural_wake_enabled": False})
    assert run()["reason"] == "disabled" and calls == ["natural"]
    with connect(settings.db_path) as conn:
        assert conn.execute("SELECT last_natural_check_at FROM daily_autonomous_state WHERE persona_id=?", (pid,)).fetchone()[0] == check


def test_natural_off_keeps_due_reservations_and_quiet_hours(client, settings):
    settings = replace(settings, autonomous_wake_enabled=True)
    pid = _persona(client)
    daily_autonomy_config.update_config(settings, pid, {"natural_wake_enabled": False})
    day = datetime(2026, 12, 10, 2, tzinfo=timezone.utc)
    wakeup = daily_autonomy_wakeups.schedule_self_wakeup(settings, pid, reason="预约保留", repeat_kind="once", delay_minutes=5, now=day)
    calls = []
    def dispatch(*args, **kwargs):
        calls.append(kwargs["source"])
        return {"ok": True}
    result = daily_autonomy_scheduler.run_wake_round(settings, now=day + timedelta(minutes=6), rand=lambda: 0, dispatch_fn=dispatch)
    assert result["triggered"][0]["wakeup_id"] == wakeup["id"] and calls == ["scheduled"]
    quiet = daily_autonomy_scheduler.run_wake_round(settings, now=day.replace(hour=16), dispatch_fn=dispatch)
    assert quiet["skipped"][0]["reason"] == "quiet_hours" and calls == ["scheduled"]


def test_nightly_off_blocks_recovery_and_enable_uses_same_scheduler(client, settings, monkeypatch):
    pid = _persona(client)
    visited = []
    monkeypatch.setattr(daily_nightly, "_recover_unfinished", lambda *a: visited.append(pid) or {"attempted_runs": []})
    monkeypatch.setattr(daily_nightly, "_decide_new_run", lambda *a: {"action": "skip"})
    switches.update(settings, {"nightly_consolidation_enabled": False})
    assert daily_nightly.run_nightly_round(settings)["enabled"] is False and visited == []
    switches.update(settings, {"nightly_consolidation_enabled": True})
    assert daily_nightly.run_nightly_round(settings)["enabled"] is True and visited == [pid]
    switches.update(settings, {"nightly_consolidation_enabled": False})
    assert daily_nightly.run_nightly_round(settings)["enabled"] is False and visited == [pid]


def test_heartbeat_reports_live_switches_not_startup_flags(client, settings):
    pid = _persona(client)
    heartbeat = worker_heartbeat.Heartbeat(settings, loops={"nightly_consolidation": False, "autonomous_wake": False})
    daily_autonomy_config.update_config(settings, pid, {"natural_wake_enabled": True})
    switches.update(settings, {"nightly_consolidation_enabled": True})
    heartbeat._write()
    assert worker_heartbeat.read(settings)["loops"] == {"nightly_consolidation": True, "autonomous_wake": True}
    daily_autonomy_config.update_config(settings, pid, {"natural_wake_enabled": False})
    switches.update(settings, {"nightly_consolidation_enabled": False})
    heartbeat._write()
    assert worker_heartbeat.read(settings)["loops"] == {"nightly_consolidation": False,
                                                      "autonomous_wake": settings.autonomous_wake_enabled}


def test_independent_wake_settings(client, settings):
    a, b = _persona(client), _persona(client)
    url = "/api/daily/autonomy/settings"
    def save(pid, **patch):
        return client.put(url, params={"persona_id": pid}, json=patch)
    assert not any(item["natural_wake_enabled"] for item in client.get(url).json())
    assert save(a, natural_wake_enabled=True, natural_wake_probability=1, cooldown_minutes=30,
                natural_check_interval_minutes=7, natural_wake_limit=2, quiet_hours_enabled=False).status_code == 200
    assert save(b, natural_wake_enabled=True, natural_wake_probability=0).status_code == 200
    for patch in ({"natural_wake_probability": 1.1}, {"natural_check_interval_minutes": 0},
                  {"natural_wake_enabled": 1}, {"natural_wake_limit": None}, {"scheduled_wake_limit": 100},
                  {"quiet_start": "24:30"}, {"cooldown_minutes": -1}):
        assert save(a, **patch).status_code >= 400
    assert save("missing", quiet_start="01:00").status_code >= 400
    day = datetime(2026, 12, 10, 15, 30, tzinfo=timezone.utc)
    def run(minutes):
        return daily_autonomy_scheduler.run_wake_round(
            settings, now=day + timedelta(minutes=minutes), rand=lambda: .95, dispatch_fn=lambda *a, **kw: {})
    result = run(0)
    assert result["triggered"][0]["persona_id"] == a
    assert result["skipped"] == [{"persona_id": b, "reason": "quiet_hours"}]
    assert save(b, quiet_hours_enabled=False).status_code == 200
    assert {r["persona_id"]: r["reason"] for r in run(6)["skipped"]} == {
        a: "natural_check_interval", b: "probability_miss"}
    assert run(7)["triggered"][0]["persona_id"] == a
    with connect(settings.db_path) as conn:
        assert daily_autonomy_config.wake_quota(conn, settings, a)["natural_limit"] == 2
        assert daily_autonomy_config.wake_quota(conn, settings, b)["natural_limit"] == 5


def test_inherit_once_then_new_persona_off(client, settings):
    pid = _persona(client)
    with connect(settings.db_path) as conn:
        conn.execute("DELETE FROM meta WHERE key=?", (daily_autonomy_config.PREFIX + pid,))
        conn.execute("INSERT OR REPLACE INTO meta VALUES(?,?,?)",
                     (switches.META_KEY, '{"natural_wake_enabled":true}', '2026-01-01'))
        conn.execute("INSERT OR REPLACE INTO meta VALUES(?,?,?)",
                     (daily_autonomy_config.META_KEY, '{"quiet_start":"20:15"}', '2026-01-01'))
    daily_autonomy_config.inherit_existing(settings)
    switches.update(settings, {"nightly_consolidation_enabled": False})
    new = _persona(client)
    daily_autonomy_config.inherit_existing(settings)
    saved = {item["persona_id"]: item for item in daily_autonomy_config.list_configs(settings)}
    assert saved[pid]["natural_wake_enabled"] and saved[pid]["quiet_start"] == "20:15"
    assert not saved[new]["natural_wake_enabled"] and saved[new]["quiet_start"] == "23:00"


def test_personal_cooldown_refresh_and_quiet_reservation(client, settings):
    from app.services import daily_autonomy_wake as wake
    settings = replace(settings, autonomous_wake_enabled=True)
    a, b = _persona(client), _persona(client)
    day = datetime(2026, 12, 10, 15, 30, tzinfo=timezone.utc)
    daily_autonomy_config.update_config(settings, a, {"quiet_hours_enabled": False, "cooldown_minutes": 30})
    with connect(settings.db_path) as conn:
        wake.record_wake_dispatched(conn, settings, a, now=day, source="natural", reason="", turn_id="")
        def check():
            return wake.check_eligibility(conn, settings, a, now=day + timedelta(minutes=10), source="natural")
        assert check() == (False, "cooldown")
        daily_autonomy_config.update_config(settings, a, {"cooldown_minutes": 5})
        assert check()[0]
    for pid in (a, b):
        daily_autonomy_wakeups.schedule_self_wakeup(settings, pid, reason="预约", repeat_kind="once", delay_minutes=5, now=day)
    def due(now):
        result = daily_autonomy_scheduler.run_wake_round(settings, now=now, dispatch_fn=lambda *a, **kw: {})
        return {item["persona_id"] for item in result["triggered"] if item["source"] == "scheduled"}
    assert due(day + timedelta(minutes=6)) == {a}
    # Synthetic dispatcher does not consume reservations.
    assert due(day + timedelta(hours=8, minutes=30)) == {a, b}


def test_scheduled_limit_is_personal_and_preserves_usage(client, settings):
    from app.services import daily_autonomy_wake as wake
    settings = replace(settings, autonomous_wake_enabled=True)
    a, b = _persona(client), _persona(client)
    url = f"/api/daily/autonomy/settings?persona_id={a}"

    def save(value):
        return client.put(url, json={"scheduled_wake_limit": value})

    for invalid in (0, -1, 100, 1.5, True, "99"):
        assert save(invalid).status_code == 422
    assert save(1).json()["scheduled_wake_limit"] == 1
    day = datetime(2026, 12, 16, 2, tzinfo=timezone.utc)
    with connect(settings.db_path) as conn:
        wake.record_wake_dispatched(conn, settings, a, now=day, source="scheduled", reason="", turn_id="")
        assert daily_autonomy_config.wake_quota(conn, settings, b, now=day)["scheduled_limit"] == 20
    item = daily_autonomy_wakeups.schedule_self_wakeup(
        settings, a, reason="额度测试", repeat_kind="once", delay_minutes=5, now=day)
    assert "1/1" in item["quota_notice"]
    assert item["quota"]["scheduled_remaining"] == 0

    def run():
        return daily_autonomy_scheduler.run_wake_round(
            settings, now=day + timedelta(minutes=6), dispatch_fn=lambda *args, **kw: {})

    assert any(r["persona_id"] == a and r["reason"] == "scheduled_limit_reached" for r in run()["skipped"])
    assert save(99).json()["scheduled_wake_limit"] == 99
    with connect(settings.db_path) as conn:
        quota = daily_autonomy_config.wake_quota(conn, settings, a, now=day)
        assert quota["scheduled_remaining"] == 98 and quota["natural_limit"] == 5
    assert run()["triggered"][0]["wakeup_id"] == item["id"]


def test_put_cognition_introspect_enabled_via_http(client):
    r0 = client.get("/api/daily/background/settings")
    assert r0.status_code == 200
    assert r0.json()["cognition_introspect_enabled"] is False

    r1 = client.put("/api/daily/background/settings", json={"cognition_introspect_enabled": True})
    assert r1.status_code == 200, r1.text
    assert r1.json()["cognition_introspect_enabled"] is True

    r2 = client.put("/api/daily/background/settings", json={"cognition_introspect_enabled": False})
    assert r2.status_code == 200, r2.text
    assert r2.json()["cognition_introspect_enabled"] is False
