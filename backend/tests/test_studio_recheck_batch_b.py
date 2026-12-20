"""Recheck Batch B regression tests:
- R2: Creation in `needs_verification` WITHOUT any journal file on disk MUST block Codex edit
      delegation and write locks, allow read-only discuss while preserving `needs_verification`,
      keep sibling creations unaffected, and allow edit again ONLY after explicit human resolution.
- R3: Autonomous wake dispatch consumes ONLY the exact event IDs shown in this round's context
      (never unshown older events, never events arriving mid-dispatch, and merged notifications
      only consume the exact <=5 events listed in the summary).
"""
from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

import pytest

from app.db import connect, tx
from app.errors import Conflict
from app.ids import new_id
from app.services import (
    daily_autonomy_config,
    daily_autonomy_scheduler,
    daily_executor,
    studio_codex,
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


# ---------------------------------------------------------------------------
# R2: Journal-less needs_verification blocks edit, preserves state on discuss
# ---------------------------------------------------------------------------

def test_r2_journal_less_needs_verification_blocks_edit_preserves_state_on_discuss_and_resolves(client, settings):
    p1, _ = _make_persona_with_conv(client, "无日志待核实")
    c_bad = studio_creations.create_creation(settings, p1, title="无日志待核实作品")
    c_ok = studio_creations.create_creation(settings, p1, title="健康兄弟作品")
    cid_bad, cid_ok = c_bad["id"], c_ok["id"]

    ws_bad = studio_creations.creation_workspace_dir(p1, cid_bad)
    (ws_bad / "index.html").write_text("demo", encoding="utf-8")

    # Simulate running creation interrupted on restart WITHOUT any journal file on disk
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conn.execute("UPDATE studio_creations SET delegation_status='running' WHERE id=?", (cid_bad,))
    finally:
        conn.close()
    assert not studio_creations.has_unrecovered_journal(settings, cid_bad)
    studio_creations.recover_on_restart(settings)
    assert studio_creations.get_creation(settings, cid_bad)["delegation_status"] == "needs_verification"
    assert not studio_creations.has_unrecovered_journal(settings, cid_bad)

    # 1. Codex edit MUST be rejected; workspace file remains untouched ("demo")
    with pytest.raises(Conflict) as exc_edit:
        studio_codex.ask_codex(
            settings, cid_bad, persona_id=p1, message="改写文件", mode="edit", background=False,
            runner=lambda **kw: {"reply": "edited", "thread_id": "thr_x", "interrupted": False},
        )
    assert exc_edit.value.detail.get("code_hint") == "creation_recovery_blocked"
    assert (ws_bad / "index.html").read_text(encoding="utf-8") == "demo"

    # 2. Direct acquire_write_lock MUST also be rejected
    with pytest.raises(Conflict):
        studio_creations.acquire_write_lock(settings, cid_bad, "manual:test", persona_id=p1)

    # 3. Read-only discuss IS allowed, and MUST NOT clear `needs_verification` on completion/failure/interrupt!
    r_disc = studio_codex.ask_codex(
        settings, cid_bad, persona_id=p1, message="只读查看", mode="discuss", background=False,
        runner=lambda **kw: {"reply": "readonly ok", "thread_id": "thr_ro", "interrupted": False},
    )
    assert r_disc["turn"]["status"] == "completed"
    assert studio_creations.get_creation(settings, cid_bad)["delegation_status"] == "needs_verification"

    # Still blocked for edit after read-only discuss!
    with pytest.raises(Conflict):
        studio_codex.ask_codex(
            settings, cid_bad, persona_id=p1, message="讨论后再改写", mode="edit", background=False,
            runner=lambda **kw: {"reply": "edited", "thread_id": "thr_ro", "interrupted": False},
        )

    # 4. Healthy sibling creation is completely unaffected
    r_sib = studio_codex.ask_codex(
        settings, cid_ok, persona_id=p1, message="兄弟编辑", mode="edit", background=False,
        runner=lambda **kw: {"reply": "sibling ok", "thread_id": "thr_sib", "interrupted": False},
    )
    assert r_sib["turn"]["status"] == "completed"

    # 5. Explicit human verification resolution unlocks edit again
    studio_creations.resolve_unrecovered_journal(settings, cid_bad, note="无日志现场已核实")
    assert studio_creations.get_creation(settings, cid_bad)["delegation_status"] == "idle"
    r_after = studio_codex.ask_codex(
        settings, cid_bad, persona_id=p1, message="核实后编辑", mode="edit", background=False,
        runner=lambda **kw: {"reply": "after resolve", "thread_id": "thr_ro", "interrupted": False},
    )
    assert r_after["turn"]["status"] == "completed"


# ---------------------------------------------------------------------------
# R3: Only events actually shown in this wake round's context are consumed
# ---------------------------------------------------------------------------

def test_r3_scheduler_consumes_only_shown_context_events_not_older_or_mid_dispatch_new_events(client, settings):
    p1, conv1 = _make_persona_with_conv(client, "精准消费测试")
    c1 = studio_creations.create_creation(settings, p1, title="精准事件作品")["id"]

    # Insert 10 ordinary events (0..9) + 1 notify event (newest)
    # Context slice limit=6 newest_first will contain: [notify, ord_9, ord_8, ord_7, ord_6, ord_5]
    # So ONLY ord_5..ord_9 (5 ordinary events) are actually shown! ord_0..ord_4 MUST remain unconsumed!
    ord_ids: list[str] = []
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            for i in range(10):
                eid = new_id("cevt")
                ord_ids.append(eid)
                conn.execute(
                    "INSERT INTO studio_events "
                    "(id, creation_id, persona_id, turn_id, version_id, event_type, dedupe_key, payload_json, created_at) "
                    "VALUES (?, ?, ?, NULL, NULL, 'preview.failed', ?, ?, ?)",
                    (
                        eid, c1, p1, f"r3-ord:{c1}:{i}",
                        json.dumps({"notify_when_finished": False, "idx": i}),
                        f"2026-12-20T01:00:{i:02d}Z",
                    ),
                )
            notify_eid = new_id("cevt")
            conn.execute(
                "INSERT INTO studio_events "
                "(id, creation_id, persona_id, turn_id, version_id, event_type, dedupe_key, payload_json, created_at) "
                "VALUES (?, ?, ?, NULL, NULL, 'codex.turn.completed', ?, ?, ?)",
                (
                    notify_eid, c1, p1, f"r3-notify:{c1}",
                    json.dumps({"notify_when_finished": True}),
                    "2026-12-20T01:05:00Z",
                ),
            )
    finally:
        conn.close()

    daily_autonomy_config.update_config(settings, p1, {"natural_wake_enabled": False, "quiet_hours_enabled": False})
    s_wake = replace(settings, autonomous_wake_enabled=True)
    now = datetime(2026, 12, 20, 4, 0, 0, tzinfo=timezone.utc)

    mid_dispatch_eid = new_id("cevt")

    def dispatcher_with_mid_arrival(s, cid, **kwargs):
        # Simulate a brand-new ordinary event arriving WHILE dispatch is running
        c_mid = connect(s.db_path)
        try:
            with tx(c_mid):
                c_mid.execute(
                    "INSERT INTO studio_events "
                    "(id, creation_id, persona_id, turn_id, version_id, event_type, dedupe_key, payload_json, created_at) "
                    "VALUES (?, ?, ?, NULL, NULL, 'preview.failed', ?, ?, ?)",
                    (
                        mid_dispatch_eid, c1, p1, f"r3-mid:{c1}",
                        json.dumps({"notify_when_finished": False, "mid": True}),
                        "2026-12-20T01:06:00Z",
                    ),
                )
        finally:
            c_mid.close()
        return {"ok": True}

    res = daily_autonomy_scheduler.run_wake_round(s_wake, now=now, dispatch_fn=dispatcher_with_mid_arrival)
    assert any(t["persona_id"] == p1 and t["source"] == "studio_notification" for t in res["triggered"])

    # Notify event is consumed
    assert studio_events.list_pending_events(s_wake, p1, limit=20, notify_only=True) == []

    # Remaining unconsumed ordinary events MUST be EXACTLY: older unshown ord_0..ord_4 + mid_dispatch_eid (6 total)!
    remaining = studio_events.list_pending_events(s_wake, p1, limit=50, non_notify_only=True)
    remaining_ids = {ev["id"] for ev in remaining}
    expected_remaining = set(ord_ids[:5]) | {mid_dispatch_eid}
    assert remaining_ids == expected_remaining, f"expected {expected_remaining}, got {remaining_ids}"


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
