"""Batch 3 tests: rework streak across distinct versions, Starcore notifications
(lock / auto-disable / quota-exhausted / rework), deduplication, deep links,
mark-read != reopen, and dynamic wake context status."""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from app.db import connect, tx
from app.services import (
    daily_executor,
    notifications,
    studio_codex,
    studio_controls,
    studio_creations,
    studio_events,
    studio_publish,
)


@pytest.fixture(autouse=True)
def _isolated_exec_root(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(daily_executor, "ENV_ROOT", tmp_path / "aevora-env")


def _make_persona(client, label: str) -> str:
    r = client.post("/api/daily/personas", json={"label": label})
    assert r.status_code == 201, r.text
    return r.json()["id"]


def _ok_runner(**kwargs):
    return {"reply": "ok", "thread_id": "th_b3", "interrupted": False}


def _fail_runner(**kwargs):
    raise RuntimeError("b3_synthetic_fail")


def test_b3_rework_streak_distinct_versions_accepted_reset_and_starcore_notice(client, settings):
    pid = _make_persona(client, "返工测试人格")
    s_on = replace(settings, studio_codex_enabled=True)
    c = studio_creations.create_creation(s_on, pid, title="返工作品")
    cid = c["id"]
    work_dir = daily_executor.workspace_path(pid) / "creations" / cid

    def _snap(idx: int) -> str:
        (work_dir / "index.html").write_text(f"<h1>v{idx}</h1>", encoding="utf-8")
        return studio_creations.create_snapshot(s_on, cid, persona_id=pid)["id"]

    v1 = _snap(1)
    # Clicking rework 3 times on the SAME version MUST keep streak == 1
    for _ in range(3):
        rv = studio_publish.review_creation(s_on, cid, v1, "rework", persona_id=pid, note="改一下")
        assert rv["rework_streak"] == 1
        assert rv["rework_warning"] is None

    # Deferred on v2 does not increment streak
    v2 = _snap(2)
    rv2 = studio_publish.review_creation(s_on, cid, v2, "deferred", persona_id=pid)
    assert rv2["rework_streak"] == 1

    # Distinct rework on v3 -> streak 2, still no warning
    v3 = _snap(3)
    rv3 = studio_publish.review_creation(s_on, cid, v3, "rework", persona_id=pid)
    assert rv3["rework_streak"] == 2
    assert rv3["rework_warning"] is None

    # Distinct rework on v4 -> streak 3 -> warning triggered!
    v4 = _snap(4)
    rv4 = studio_publish.review_creation(s_on, cid, v4, "rework", persona_id=pid)
    assert rv4["rework_streak"] == 3
    assert "已连续返工 3 次" in (rv4["rework_warning"] or "")

    # Visible in get_creation, get_codex_status, and ask_codex return (does NOT disable creation!)
    detail = studio_creations.get_creation(s_on, cid, persona_id=pid)
    assert detail["rework_streak"] == 3 and detail["rework_warning"] is not None
    st = studio_codex.get_codex_status(s_on, cid, persona_id=pid)
    assert st["rework_streak"] == 3 and st["rework_warning"] is not None
    ask_res = studio_codex.ask_codex(
        s_on, cid, persona_id=pid, message="rework", request_id="rw1", background=False, runner=_ok_runner,
    )
    assert "已连续返工 3 次" in (ask_res.get("rework_warning") or "")

    # Starcore rework notice exists once (deduped even if v4 rework is clicked again)
    studio_publish.review_creation(s_on, cid, v4, "rework", persona_id=pid, note="再次点击")
    feed = notifications.feed(s_on, category="recovered", limit=20)
    rw_items = [x for x in feed["items"] if x["kind"] == "studio_rework_warning" and x["persona_id"] == pid]
    assert len(rw_items) == 1
    assert f"/workspace?tab=studio&persona={pid}&creation={cid}" == rw_items[0]["target"]

    # Accepted on v5 resets streak to 0 and clears warning
    v5 = _snap(5)
    rv5 = studio_publish.review_creation(s_on, cid, v5, "accepted", persona_id=pid)
    assert rv5["rework_streak"] == 0
    assert rv5["rework_warning"] is None


def test_b3_starcore_lock_auto_disable_quota_and_mark_read_does_not_reopen(client, settings):
    pid = _make_persona(client, "星核通知人格")
    s_on = replace(settings, studio_codex_enabled=True)
    studio_controls.update_persona_studio_controls(s_on, pid, daily_delegation_limit=1)
    cid = studio_creations.create_creation(s_on, pid, title="星核作品")["id"]

    # 1. Quota exhausted -> low-disturbance Starcore notice (deduped)
    studio_codex.ask_codex(
        s_on, cid, persona_id=pid, message="q1", request_id="sq1", background=False, runner=_ok_runner,
    )
    rec_feed = notifications.feed(s_on, category="recovered", limit=20)
    q_items = [x for x in rec_feed["items"] if x["kind"] == "studio_quota_exhausted" and x["persona_id"] == pid]
    assert len(q_items) == 1
    assert f"/workspace?tab=studio&persona={pid}" in q_items[0]["target"]

    # Increase limit to 10 so we can trigger 3 + 3 failures
    studio_controls.update_persona_studio_controls(s_on, pid, daily_delegation_limit=10)
    for i in range(3):
        studio_codex.ask_codex(
            s_on, cid, persona_id=pid, message=f"f{i}", request_id=f"sf{i}", background=False, runner=_fail_runner,
        )

    # First-round lock action exists in Starcore & wake context shows lock status
    act1 = notifications.feed(s_on, category="action", limit=20)
    lock_items = [x for x in act1["items"] if x["kind"] == "studio_delegation_locked" and x["persona_id"] == pid]
    assert len(lock_items) == 1
    assert "当日剩余次数" in lock_items[0]["body"]
    wake_ctx = studio_events.build_studio_wake_context(s_on, pid)
    assert "当前委托锁定至" in wake_ctx

    # Expire lock -> 3 more failures -> Round 2 auto-disable action replaces lock action
    conn = connect(s_on.db_path)
    try:
        past = (datetime.now(timezone.utc) - timedelta(minutes=1)).replace(microsecond=0).isoformat().replace("+00:00", "Z")
        with tx(conn):
            conn.execute("UPDATE studio_persona_controls SET locked_until=? WHERE persona_id=?", (past, pid))
    finally:
        conn.close()

    for i in range(3, 6):
        studio_codex.ask_codex(
            s_on, cid, persona_id=pid, message=f"f{i}", request_id=f"sf{i}", background=False, runner=_fail_runner,
        )

    act2 = notifications.feed(s_on, category="action", limit=20)
    dis_items = [x for x in act2["items"] if x["kind"] == "studio_auto_disabled" and x["persona_id"] == pid]
    lock_items2 = [x for x in act2["items"] if x["kind"] == "studio_delegation_locked" and x["persona_id"] == pid]
    assert len(dis_items) == 1
    assert len(lock_items2) == 0
    assert "需你在工作室重新打开" in dis_items[0]["body"]
    assert f"/workspace?tab=studio&persona={pid}" in dis_items[0]["target"]

    # Marking Starcore notification read MUST NOT re-enable the persona!
    notifications.mark_read(s_on, [dis_items[0]["id"]])
    assert studio_controls.get_persona_studio_status(s_on, pid, include_host_check=False)["enabled"] is False

    # Explicit user reopen closes the open Starcore action item!
    studio_controls.update_persona_studio_controls(s_on, pid, enabled=True)
    act3 = notifications.feed(s_on, category="action", limit=20)
    dis_items3 = [x for x in act3["items"] if x["kind"] == "studio_auto_disabled" and x["persona_id"] == pid]
    assert len(dis_items3) == 0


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
