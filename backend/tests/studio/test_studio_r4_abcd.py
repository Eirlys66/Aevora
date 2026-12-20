"""Review-4 regression tests covering A, B, C, D:
- A (P1): Strict studio_codex_home isolation checks (rejects host HOME, persona workspace,
  symlink alias, parent/child of forbidden trees, repair socket dir, world-writable dir;
  accepts clean dedicated dir).
- B (P1): Receipt-lost retry over REAL FastAPI /wake + REAL SQLite turn idempotency —
  model executes ONCE, original turn unchanged, old events consumed, NEW event arriving
  between lost receipt and retry stays UNCONSUMED!
- C (P2): Tool catalog, get_codex_status, and wake summary distinguish `enabled` vs `ready`
  (hides ask_codex when enabled=True & ready=False, keeps self-creation/history/interrupt).
- D (P2): Studio completion notifications display real source ("工作室完成通知") instead of
  "此前预约的自唤醒（ID: 未知）", while keeping regular scheduled and natural wakes intact.
"""
from __future__ import annotations

import json
import os
import stat
import sys
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

import pytest

from app.api.deps import settings_dep
from app.db import connect, tx
from app.ids import new_id
from app.services import (
    daily_autonomy_config,
    daily_autonomy_scheduler,
    daily_autonomy_wake,
    daily_executor,
    daily_tool_definitions,
    daily_tool_loop,
    daily_turn_run,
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


def _write_fake_cli(path: Path) -> Path:
    path.write_text(f"#!{sys.executable}\nimport sys; sys.exit(0)\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


# ---------------------------------------------------------------------------
# A: Strict Codex HOME overlap & permission checks
# ---------------------------------------------------------------------------

def test_r4_a_rejects_host_home_persona_workspace_symlink_parent_child_repair_and_world_writable(
    client, settings, tmp_path: Path, monkeypatch
):
    p1, _ = _make_persona_with_conv(client, "HOME校验")
    cid = studio_creations.create_creation(settings, p1, title="校验作品")["id"]
    ws_dir = studio_creations.creation_workspace_dir(p1, cid)
    fake_cli = _write_fake_cli(tmp_path / "codex-bin")

    sim_host_home = tmp_path / "sim-host-home"
    sim_host_home.mkdir()
    monkeypatch.setenv("HOME", str(sim_host_home))

    # 1. Same as host HOME -> rejected
    av_home = studio_codex.check_codex_availability(
        replace(settings, studio_codex_bin=str(fake_cli), studio_codex_home=str(sim_host_home))
    )
    assert av_home["ready"] is False and av_home["isolated_home"] is False

    # 2. Subdirectory of host HOME -> rejected
    sub_home = sim_host_home / "sub"
    sub_home.mkdir()
    av_sub = studio_codex.check_codex_availability(
        replace(settings, studio_codex_bin=str(fake_cli), studio_codex_home=str(sub_home))
    )
    assert av_sub["ready"] is False and av_sub["isolated_home"] is False

    # 3. Symlink alias pointing to persona workspace -> rejected
    alias_ws = tmp_path / "alias-to-ws"
    alias_ws.symlink_to(ws_dir)
    av_ws = studio_codex.check_codex_availability(
        replace(settings, studio_codex_bin=str(fake_cli), studio_codex_home=str(alias_ws))
    )
    assert av_ws["ready"] is False and av_ws["isolated_home"] is False

    # 4. Repair-zone codex socket directory -> rejected
    repair_dir = tmp_path / "repair-state"
    repair_dir.mkdir()
    av_rep = studio_codex.check_codex_availability(
        replace(
            settings,
            studio_codex_bin=str(fake_cli),
            studio_codex_home=str(repair_dir),
            codex_socket=str(repair_dir / "bridge.sock"),
        )
    )
    assert av_rep["ready"] is False and av_rep["isolated_home"] is False

    # 5. World-writable directory -> rejected
    ww_dir = tmp_path / "world-writable"
    ww_dir.mkdir()
    os.chmod(ww_dir, 0o777)
    av_ww = studio_codex.check_codex_availability(
        replace(settings, studio_codex_bin=str(fake_cli), studio_codex_home=str(ww_dir))
    )
    assert av_ww["ready"] is False and av_ww["isolated_home"] is False

    # 6. Clean dedicated 0700 directory outside all forbidden trees -> accepted!
    good_dir = tmp_path / "dedicated-studio-codex"
    good_dir.mkdir()
    os.chmod(good_dir, 0o700)
    av_ok = studio_codex.check_codex_availability(
        replace(settings, studio_codex_bin=str(fake_cli), studio_codex_home=str(good_dir))
    )
    assert av_ok["ready"] is True, av_ok
    assert av_ok["isolated_home"] is True


# ---------------------------------------------------------------------------
# B: Lost receipt replay consumes ONLY persisted original turn's event IDs
# ---------------------------------------------------------------------------

def test_r4_b_lost_receipt_replay_consumes_only_original_turn_events_without_rerunning_model(
    client, settings, monkeypatch
):
    p1, conv1 = _make_persona_with_conv(client, "丢回执重放")
    c1 = studio_creations.create_creation(settings, p1, title="回执作品")["id"]

    ord1_id = new_id("cevt")
    notify1_id = new_id("cevt")
    ord2_id = new_id("cevt")

    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conn.execute(
                "INSERT INTO studio_events "
                "(id, creation_id, persona_id, turn_id, version_id, event_type, dedupe_key, payload_json, created_at) "
                "VALUES (?, ?, ?, NULL, NULL, 'preview.failed', 'b:ord1', ?, '2026-12-20T04:00:01Z')",
                (ord1_id, c1, p1, json.dumps({"notify_when_finished": False})),
            )
            conn.execute(
                "INSERT INTO studio_events "
                "(id, creation_id, persona_id, turn_id, version_id, event_type, dedupe_key, payload_json, created_at) "
                "VALUES (?, ?, ?, NULL, NULL, 'codex.turn.completed', 'b:notify1', ?, '2026-12-20T04:00:02Z')",
                (notify1_id, c1, p1, json.dumps({"notify_when_finished": True})),
            )
    finally:
        conn.close()

    daily_autonomy_config.update_config(settings, p1, {"natural_wake_enabled": False, "quiet_hours_enabled": False})
    s_wake = replace(settings, autonomous_wake_enabled=True)
    now = datetime(2026, 12, 20, 5, 0, 0, tzinfo=timezone.utc)

    # Override API settings_dep so /wake uses autonomous_wake_enabled=True, and stub ONLY the LLM reply
    client.app.dependency_overrides[settings_dep] = lambda: s_wake
    monkeypatch.setattr(
        daily_turn_run,
        "get_chat_profile",
        lambda _s, role="assistant_primary": {
            "base_url": "https://synthetic.invalid/v1",
            "model": "test-model",
            "api_key": "test",
            "max_input_tokens": 200000,
            "_output_tokens": 4000,
        },
    )
    model_runs = [0]

    async def fake_llm(*args, **kwargs):
        model_runs[0] += 1
        return "[NO_ACTION]"

    monkeypatch.setattr(daily_tool_loop, "_reply_with_memory_tools", fake_llm)

    attempt = [0]
    try:
        def real_http_with_first_receipt_lost(s, cid, **kwargs):
            attempt[0] += 1
            body = {
                "source": kwargs["source"],
                "reason": kwargs["reason"],
                "wakeup_id": kwargs.get("wakeup_id"),
                "idempotency_key": kwargs["idempotency_key"],
                "studio_event_ids": kwargs.get("studio_event_ids"),
            }
            resp = client.post(f"/api/daily/conversations/{cid}/wake", json=body)
            assert resp.status_code == 200, resp.text
            if attempt[0] == 1:
                raise TimeoutError("simulated_lost_receipt_after_200")
            return resp.json()

        # 1. First scheduler run: real API runs model ONCE and completes turn, but Worker loses receipt
        r1 = daily_autonomy_scheduler.run_wake_round(s_wake, now=now, dispatch_fn=real_http_with_first_receipt_lost)
        assert model_runs[0] == 1
        assert any(e["source"] == "studio_notification" for e in r1["errors"])
        assert len(studio_events.list_pending_events(s_wake, p1, limit=20)) == 2

        # 2. A brand-new ordinary event `ord2_id` arrives BEFORE Worker retries
        conn2 = connect(settings.db_path)
        try:
            with tx(conn2):
                conn2.execute(
                    "INSERT INTO studio_events "
                    "(id, creation_id, persona_id, turn_id, version_id, event_type, dedupe_key, payload_json, created_at) "
                    "VALUES (?, ?, ?, NULL, NULL, 'preview.failed', 'b:ord2', ?, '2026-12-20T05:00:05Z')",
                    (ord2_id, c1, p1, json.dumps({"notify_when_finished": False})),
                )
        finally:
            conn2.close()

        # 3. Second scheduler run: reuses idempotency key -> real API replays completed turn WITHOUT re-running model!
        r2 = daily_autonomy_scheduler.run_wake_round(s_wake, now=now, dispatch_fn=real_http_with_first_receipt_lost)
        assert model_runs[0] == 1, "model MUST NOT be called a second time on replay!"
        assert any(t["source"] == "studio_notification" for t in r2["triggered"])

        # Old events (ord1 + notify1) are consumed; NEW event (ord2) MUST remain pending!
        assert studio_events.list_pending_events(s_wake, p1, limit=20, notify_only=True) == []
        remaining_ord = studio_events.list_pending_events(s_wake, p1, limit=20, non_notify_only=True)
        assert [ev["id"] for ev in remaining_ord] == [ord2_id]

        # Original turn in DB remains single completed turn and did NOT include ord2_id
        c_chk = connect(settings.db_path)
        try:
            rows = c_chk.execute(
                "SELECT status, wake_meta_json FROM daily_turns WHERE conversation_id=?",
                (conv1,),
            ).fetchall()
            assert len(rows) == 1
            assert rows[0]["status"] == "completed"
            meta = json.loads(rows[0]["wake_meta_json"])
            assert ord1_id in meta["studio_event_ids"]
            assert ord2_id not in meta["studio_event_ids"]
        finally:
            c_chk.close()
    finally:
        client.app.dependency_overrides.pop(settings_dep, None)


# ---------------------------------------------------------------------------
# C: Distinguish enabled vs ready across catalog, status API, and wake summary
# ---------------------------------------------------------------------------

def test_r4_c_enabled_but_unready_hides_ask_codex_and_reports_readiness_clearly(client, settings, tmp_path: Path):
    p1, _ = _make_persona_with_conv(client, "开关与就绪区分")
    cid = studio_creations.create_creation(settings, p1, title="就绪状态作品")["id"]

    # enabled=True, studio_codex_home="" -> ready=False
    s_unready = replace(settings, studio_codex_enabled=True, studio_codex_home="")

    cat = daily_tool_definitions.builtin_catalog(s_unready)
    assert "ask_codex" not in cat
    # Self-creation, history, and interrupt MUST remain available
    assert "create_creation" in cat
    assert "read_codex_chat" in cat
    assert "get_codex_status" in cat
    assert "interrupt_codex" in cat

    st = studio_codex.get_codex_status(s_unready, cid, persona_id=p1)
    assert st["codex_enabled"] is True
    assert st["codex_ready"] is False
    assert st["codex_issues"]

    wake_ctx = studio_events.build_studio_wake_context(s_unready, p1)
    assert "尚未就绪" in wake_ctx
    assert "也可通过 studio 分组向编程助手讨论或委托" not in wake_ctx


# ---------------------------------------------------------------------------
# D: Studio completion notification shows real wake source (not unknown scheduled ID)
# ---------------------------------------------------------------------------

def test_r4_d_studio_completion_notification_displays_real_wake_source(client, settings):
    p1, _ = _make_persona_with_conv(client, "来源文案校验")

    ctx_studio = daily_autonomy_wake.build_wake_prompt_context(
        settings,
        p1,
        source="scheduled",
        reason="工作室完成通知（合并 1 条）：星图[creation_1](codex.turn.completed)",
        wakeup_id=None,
    )
    assert "唤醒来源：工作室完成通知" in ctx_studio
    assert "此前预约的自唤醒" not in ctx_studio
    assert "ID: 未知" not in ctx_studio

    # Regular scheduled wake and natural wake remain unchanged
    ctx_sched = daily_autonomy_wake.build_wake_prompt_context(
        settings, p1, source="scheduled", reason="检查待办", wakeup_id="wk_123"
    )
    assert "你此前预约的自唤醒（ID: wk_123）" in ctx_sched

    ctx_nat = daily_autonomy_wake.build_wake_prompt_context(settings, p1, source="natural", reason="")
    assert "唤醒来源：自然唤醒" in ctx_nat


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
