"""A6: Studio persistent events, wake prompt context injection, merged notification dispatch,
wake-switch/busy/quota/dedupe guardrails, and loop protection.
"""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
import pytest

from app.db import connect, tx
from app.services import (
    daily_autonomy_config,
    daily_autonomy_thoughts,
    daily_autonomy_wake,
    daily_executor,
    studio_codex,
    studio_creations,
    studio_events,
    studio_preview,
)


@pytest.fixture(autouse=True)
def _isolated_exec_root(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(daily_executor, "ENV_ROOT", tmp_path / "aevora-env")


def _setup_persona_and_conv(client, label: str = "阿青唤醒"):
    p = client.post("/api/daily/personas", json={"label": label}).json()
    c = client.post("/api/daily/conversations", json={"persona_id": p["id"]}).json()
    return p["id"], c["id"]


def test_wake_prompt_context_includes_studio_summary_without_auto_converting_thoughts(client, settings):
    pid, _ = _setup_persona_and_conv(client, "构思测试")
    # Adding a thought MUST NOT auto-create a studio creation
    daily_autonomy_thoughts.create_thought(settings, pid, content="以后也许可以画一个雨夜车站")
    assert studio_creations.list_creations(settings, persona_id=pid)["total"] == 0

    c = studio_creations.create_creation(settings, pid, title="雨夜的车站")
    studio_events.record_preview_failed_event(
        settings, creation_id=c["id"], persona_id=pid, version_id=None, errors=["missing.png"]
    )
    # Duplicate preview.failed for same creation/version is deduplicated!
    studio_events.record_preview_failed_event(
        settings, creation_id=c["id"], persona_id=pid, version_id=None, errors=["missing.png"]
    )
    pending = studio_events.list_pending_events(settings, pid)
    assert len(pending) == 1

    ctx = daily_autonomy_wake.build_wake_prompt_context(settings, pid, source="natural")
    assert "创作工作室（studio 分组）" in ctx
    assert "雨夜的车站" in ctx
    assert "preview.failed" in ctx
    assert "不会自动把念头变成项目" in ctx


def test_preview_failure_emits_deduplicated_studio_event(client, settings):
    pid, _ = _setup_persona_and_conv(client, "预览失败事件")
    c = studio_creations.create_creation(settings, pid, title="坏资源作品")
    ws_dir = studio_creations.creation_workspace_dir(pid, c["id"])
    (ws_dir / "index.html").write_text("<html><body><img src='nope.png'></body></html>", encoding="utf-8")

    res = studio_preview.preview_creation(settings, c["id"], persona_id=pid)
    assert res["check_status"] == "failed"
    pending = studio_events.list_pending_events(settings, pid)
    assert any(ev["event_type"] == "preview.failed" and ev["version_id"] == res["version_id"] for ev in pending)


def test_notification_dispatch_respects_switch_busy_quota_merge_and_loop_guard(client, settings):
    pid, conv_id = _setup_persona_and_conv(client, "唤醒护栏")
    c1 = studio_creations.create_creation(settings, pid, title="作品一")
    c2 = studio_creations.create_creation(settings, pid, title="作品二")

    def ok_runner(**_):
        return {"reply": "完成", "thread_id": "thr_ok", "interrupted": False}

    # Emit 2 notify_when_finished completion events
    studio_codex.ask_codex(settings, c1["id"], persona_id=pid, message="讨论1", mode="discuss", request_id="n1", notify_when_finished=True, background=False, runner=ok_runner)
    studio_codex.ask_codex(settings, c2["id"], persona_id=pid, message="讨论2", mode="discuss", request_id="n2", notify_when_finished=True, background=False, runner=ok_runner)

    dispatched_calls: list[dict] = []

    def fake_dispatch(**kwargs):
        dispatched_calls.append(kwargs)
        return {"ok": True}

    now = datetime(2026, 12, 19, 10, 0, tzinfo=timezone.utc)

    # 1. Wake switch disabled -> skipped, never bypasses switch, events stay unconsumed
    off_settings = replace(settings, autonomous_wake_enabled=False)
    daily_autonomy_config.update_config(off_settings, pid, {"natural_wake_enabled": False, "quiet_hours_enabled": False})
    r_off = studio_events.dispatch_pending_studio_notifications(off_settings, pid, now=now, dispatch_fn=fake_dispatch)
    assert r_off["status"] == "skipped" and r_off["reason"] == "wake_disabled"
    assert dispatched_calls == []
    assert len(studio_events.list_pending_events(off_settings, pid)) == 2

    # Enable wake for persona
    on_settings = replace(settings, autonomous_wake_enabled=True)
    daily_autonomy_config.update_config(on_settings, pid, {"natural_wake_enabled": True, "quiet_hours_enabled": False})

    # 2. Conversation busy (pending turn) -> deferred, events stay unconsumed
    conn = connect(on_settings.db_path)
    try:
        with tx(conn):
            conn.execute("PRAGMA defer_foreign_keys = ON")
            conn.execute(
                "INSERT INTO daily_turns(id, conversation_id, idempotency_key, request_digest, status, seq, user_message_id, created_at, updated_at) "
                "VALUES ('turn_busy', ?, 'k_busy', 'd_busy', 'pending', 1, 'm_busy', '2026-12-19T10:00:00Z', '2026-12-19T10:00:00Z')",
                (conv_id,),
            )
            conn.execute(
                "INSERT INTO daily_source_messages(id, conversation_id, turn_id, content, created_at) "
                "VALUES ('m_busy', ?, 'turn_busy', 'hi', '2026-12-19T10:00:00Z')",
                (conv_id,),
            )
    finally:
        conn.close()
    r_busy = studio_events.dispatch_pending_studio_notifications(on_settings, pid, now=now, dispatch_fn=fake_dispatch)
    assert r_busy["status"] == "deferred" and r_busy["reason"] == "conversation_busy"
    assert dispatched_calls == []

    # Clear pending turn
    conn = connect(on_settings.db_path)
    try:
        with tx(conn):
            conn.execute("UPDATE daily_turns SET status='completed' WHERE id='turn_busy'")
    finally:
        conn.close()

    # 3. Eligible -> merges BOTH events into ONE single wake dispatch and consumes them!
    r_ok = studio_events.dispatch_pending_studio_notifications(on_settings, pid, now=now, dispatch_fn=fake_dispatch)
    assert r_ok["status"] == "dispatched"
    assert len(r_ok["event_ids"]) == 2
    assert len(dispatched_calls) == 1
    assert "合并 2 条" in dispatched_calls[0]["reason"]
    # Second call is noop (events already consumed -> zero duplicate wake!)
    r_dup = studio_events.dispatch_pending_studio_notifications(on_settings, pid, now=now, dispatch_fn=fake_dispatch)
    assert r_dup["status"] == "noop"

    # 4. Loop guard: after MAX_NOTIFY_PER_CREATION_PER_HOUR dispatches for c1 in 1h, suppress further auto-wake!
    for i in range(studio_events.MAX_NOTIFY_PER_CREATION_PER_HOUR):
        conn = connect(on_settings.db_path)
        try:
            with tx(conn):
                conn.execute(
                    "INSERT INTO studio_events(id, creation_id, persona_id, event_type, dedupe_key, payload_json, consumed_at, created_at) "
                    "VALUES (?, ?, ?, 'studio.notify_dispatched', ?, '{}', '2026-12-19T10:01:00Z', '2026-12-19T10:01:00Z')",
                    (f"cevt_lg_{i}", c1["id"], pid, f"lg:{c1['id']}:{i}"),
                )
        finally:
            conn.close()

    # Add a fresh notify_when_finished event on c1
    conn = connect(on_settings.db_path)
    try:
        with tx(conn):
            conn.execute(
                "INSERT INTO studio_events(id, creation_id, persona_id, event_type, dedupe_key, payload_json, created_at) "
                "VALUES ('cevt_after_lg', ?, ?, 'codex.completed', 'after-lg-1', '{\"notify_when_finished\":true}', '2026-12-19T10:02:00Z')",
                (c1["id"], pid),
            )
    finally:
        conn.close()

    r_guard = studio_events.dispatch_pending_studio_notifications(on_settings, pid, now=now, dispatch_fn=fake_dispatch)
    assert r_guard["status"] == "suppressed_loop_guard"
    assert c1["id"] in r_guard["suppressed_creations"]
    assert len(dispatched_calls) == 1  # No extra wake dispatched!
    # Event stays readable via HTTP API for next normal turn
    api_events = client.get("/api/studio/events", params={"persona_id": pid})
    assert api_events.status_code == 200
    assert any(ev["id"] == "cevt_after_lg" for ev in api_events.json()["events"])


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
