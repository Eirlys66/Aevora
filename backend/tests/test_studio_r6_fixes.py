"""Review-6 regression tests covering all 4 items (3 P2 + 1 P3):
A (P2): Reconcile lost-receipt completed studio turns BEFORE freezing the studio event snapshot
        so Round 2's "待查看的工作室结果事件" contains ONLY newly arrived events (neither old
        notified work1 nor old delivered ordinary work0), for BOTH studio-notification and
        due-scheduled-wakeup paths.
B (P2): Deploy doc separates mandatory preview ReadWritePaths (shared by Method A & B) from
        optional Codex ReadWritePaths (only added AFTER creating /srv/aevora-studio-codex),
        with explicit acceptance checklists for preview-only and preview+codex deployments.
C (P2): Idle run_wake_round connection count in studio_events stays constant (no O(N) history
        scan) with 0 vs 20 historical completed studio-notify claims.
D (P3): Direct POST /api/daily/conversations/{cid}/wake omitting studio_event_ids confirms
        ONLY the exact ordinary events rendered into the wake prompt, even if a new event
        arrives immediately after build_studio_wake_context returns.
"""
from __future__ import annotations

import json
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
    daily_autonomy_wakeups,
    daily_executor,
    daily_tool_loop,
    daily_turn_run,
    studio_creations,
    studio_events,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
DEPLOY_DOC = REPO_ROOT / "docs" / "proposals" / "工作区A3独立预览与图片依赖部署操作单.md"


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


def _insert_event(
    settings,
    *,
    creation_id: str,
    persona_id: str,
    notify: bool,
    dedupe: str,
    created_at: str,
    event_type: str | None = None,
) -> str:
    eid = new_id("cevt")
    et = event_type or ("codex.turn.completed" if notify else "preview.failed")
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conn.execute(
                "INSERT INTO studio_events "
                "(id, creation_id, persona_id, turn_id, version_id, event_type, dedupe_key, payload_json, created_at) "
                "VALUES (?, ?, ?, NULL, NULL, ?, ?, ?, ?)",
                (eid, creation_id, persona_id, et, dedupe, json.dumps({"notify_when_finished": notify}), created_at),
            )
    finally:
        conn.close()
    return eid


def _setup_capturing_wake_llm_stub(client, s_wake, monkeypatch):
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
    captured_prompts: list[str] = []

    async def fake_llm(*args, **kwargs):
        parts: list[str] = []
        for a in args:
            if isinstance(a, str):
                parts.append(a)
        for v in kwargs.values():
            if isinstance(v, str):
                parts.append(v)
        history = kwargs.get("history")
        if history is None and len(args) >= 4:
            history = args[3]
        if isinstance(history, list):
            for m in history:
                if isinstance(m, dict):
                    parts.append(str(m.get("content") or ""))
        captured_prompts.append("\n".join(parts))
        return "[NO_ACTION]"

    monkeypatch.setattr(daily_tool_loop, "_reply_with_memory_tools", fake_llm)
    return captured_prompts


def _extract_pending_events_section(prompt_text: str) -> str:
    marker = "待查看的工作室结果事件："
    if marker not in prompt_text:
        return ""
    after = prompt_text.split(marker, 1)[1].lstrip("\r\n")
    lines: list[str] = []
    for ln in after.splitlines():
        if ln.startswith("- ["):
            lines.append(ln)
        else:
            break
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# A (P2): Lost receipt -> Round 2 prompt pending list excludes old work1 & work0
# ---------------------------------------------------------------------------

def test_r6_a_lost_receipt_reconciles_before_snapshot_for_notify_and_scheduled(client, settings, monkeypatch):
    p1, _ = _make_persona_with_conv(client, "补确认前置测试")
    daily_autonomy_config.update_config(settings, p1, {"natural_wake_enabled": False, "quiet_hours_enabled": False})
    s_wake = replace(settings, autonomous_wake_enabled=True)
    now = datetime(2026, 12, 20, 6, 0, 0, tzinfo=timezone.utc)

    c0 = studio_creations.create_creation(settings, p1, title="旧普通作品W0")["id"]
    c1 = studio_creations.create_creation(settings, p1, title="旧通知作品W1")["id"]
    c2 = studio_creations.create_creation(settings, p1, title="新通知作品W2")["id"]
    _insert_event(settings, creation_id=c0, persona_id=p1, notify=False, dedupe="r6-a-w0", created_at="2026-12-20T05:10:00Z")
    _insert_event(settings, creation_id=c1, persona_id=p1, notify=True, dedupe="r6-a-w1", created_at="2026-12-20T05:11:00Z")

    captured_prompts = _setup_capturing_wake_llm_stub(client, s_wake, monkeypatch)
    attempt = [0]

    try:
        def post_drop_first(s, cid, **kw):
            attempt[0] += 1
            r = client.post(f"/api/daily/conversations/{cid}/wake", json=kw)
            assert r.status_code == 200, r.text
            if attempt[0] == 1:
                raise TimeoutError("simulated_lost_receipt")
            return r.json()

        r1 = daily_autonomy_scheduler.run_wake_round(s_wake, now=now, dispatch_fn=post_drop_first)
        assert any(e["source"] == "studio_notification" for e in r1["errors"])
        assert len(captured_prompts) == 1
        sec1 = _extract_pending_events_section(captured_prompts[0])
        assert "旧普通作品W0" in sec1 and "旧通知作品W1" in sec1

        # New work2 arrives before next tick
        _insert_event(settings, creation_id=c2, persona_id=p1, notify=True, dedupe="r6-a-w2", created_at="2026-12-20T05:12:00Z")

        r2 = daily_autonomy_scheduler.run_wake_round(s_wake, now=now, dispatch_fn=post_drop_first)
        assert any(t["source"] == "studio_notification" for t in r2["triggered"])
        assert len(captured_prompts) == 2
        sec2 = _extract_pending_events_section(captured_prompts[1])
        assert "新通知作品W2" in sec2
        assert "旧通知作品W1" not in sec2, f"old notified work1 leaked into Round 2 pending section:\n{sec2}"
        assert "旧普通作品W0" not in sec2, f"old ordinary work0 leaked into Round 2 pending section:\n{sec2}"
        # Current creations list still shows all creations
        assert "旧普通作品W0" in captured_prompts[1]
        assert "旧通知作品W1" in captured_prompts[1]

        # Now also verify the due-scheduled-wakeup path reconciles before snapshot!
        c3 = studio_creations.create_creation(settings, p1, title="丢回执作品W3")["id"]
        c4 = studio_creations.create_creation(settings, p1, title="新预约可见W4")["id"]
        _insert_event(settings, creation_id=c3, persona_id=p1, notify=True, dedupe="r6-a-w3", created_at="2026-12-20T05:13:00Z")

        def post_always_drop(s, cid, **kw):
            r = client.post(f"/api/daily/conversations/{cid}/wake", json=kw)
            assert r.status_code == 200, r.text
            raise TimeoutError("simulated_lost_receipt_2")

        daily_autonomy_scheduler.run_wake_round(s_wake, now=now, dispatch_fn=post_always_drop)
        _insert_event(settings, creation_id=c4, persona_id=p1, notify=False, dedupe="r6-a-w4", created_at="2026-12-20T05:14:00Z")
        daily_autonomy_wakeups.schedule_self_wakeup(
            s_wake,
            p1,
            reason="检查普通预约",
            repeat_kind="once",
            wake_at="2026-12-20T05:30:00Z",
            now=datetime(2026, 12, 20, 5, 0, 0, tzinfo=timezone.utc),
        )

        def post_ok(s, cid, **kw):
            r = client.post(f"/api/daily/conversations/{cid}/wake", json=kw)
            assert r.status_code == 200, r.text
            return r.json()

        r4 = daily_autonomy_scheduler.run_wake_round(s_wake, now=now, dispatch_fn=post_ok)
        assert any(t["source"] == "scheduled" for t in r4["triggered"])
        sec4 = _extract_pending_events_section(captured_prompts[-1])
        assert "新预约可见W4" in sec4
        assert "丢回执作品W3" not in sec4, f"old lost-receipt work3 leaked into scheduled wake:\n{sec4}"
    finally:
        client.app.dependency_overrides.pop(settings_dep, None)


# ---------------------------------------------------------------------------
# B (P2): Deploy doc separates preview-only ReadWritePaths vs optional Codex
# ---------------------------------------------------------------------------

def test_r6_b_deploy_doc_separates_preview_and_codex_read_write_paths():
    text = DEPLOY_DOC.read_text(encoding="utf-8")
    assert "ProtectSystem=strict" in text
    assert "EnvironmentFile" in text
    # Section 5 (preview-only) must NOT bundle /srv/aevora-studio-codex into studio-preview.conf
    s5_part, s6_part = text.split("## 六、", 1)
    assert "ReadWritePaths=/srv/aevora-preview/exchange/in /srv/aevora-preview/exchange/out\n" in s5_part
    assert "ReadWritePaths=/srv/aevora-preview/exchange/in /srv/aevora-preview/exchange/out /srv/aevora-studio-codex" not in text
    assert "方式 A 与方式 B 共用" in s5_part
    assert "场景一验收：仅开启独立预览" in s5_part
    # Section 6 (optional Codex) creates /srv/aevora-studio-codex BEFORE adding ReadWritePaths=/srv/aevora-studio-codex
    mkdir_pos = s6_part.index("sudo mkdir -p /srv/aevora-studio-codex")
    rwp_pos = s6_part.index("ReadWritePaths=/srv/aevora-studio-codex")
    assert mkdir_pos < rwp_pos
    assert "场景二验收：同时开启独立预览 + Codex 委托" in s6_part


# ---------------------------------------------------------------------------
# C (P2): Idle poll SQLite connection count does NOT grow with 20 historical claims
# ---------------------------------------------------------------------------

def test_r6_c_idle_poll_connection_count_constant_with_20_completed_claims(client, settings, monkeypatch):
    p1, conv1 = _make_persona_with_conv(client, "空闲轮询开销测试")
    daily_autonomy_config.update_config(settings, p1, {"natural_wake_enabled": False, "quiet_hours_enabled": False})
    s_wake = replace(settings, autonomous_wake_enabled=True)
    now = datetime(2026, 12, 20, 6, 0, 0, tzinfo=timezone.utc)

    orig_connect = studio_events.connect
    conn_count = [0]

    def counting_connect(*args, **kwargs):
        conn_count[0] += 1
        return orig_connect(*args, **kwargs)

    monkeypatch.setattr(studio_events, "connect", counting_connect)

    # Baseline: 0 historical claims, 0 pending events
    conn_count[0] = 0
    daily_autonomy_scheduler.run_wake_round(s_wake, now=now, dispatch_fn=lambda *a, **kw: {"ok": True})
    baseline_conns = conn_count[0]
    assert baseline_conns <= 4

    # Seed 20 historical completed studio-notify claims + completed turns
    c_seed = orig_connect(settings.db_path)
    try:
        with tx(c_seed):
            for i in range(20):
                tid = new_id("turn")
                umid = new_id("smsg")
                ts = f"2026-12-20T04:{i:02d}:00Z"
                c_seed.execute(
                    "INSERT INTO daily_turns (id, conversation_id, idempotency_key, request_digest, status, user_message_id, turn_kind, wake_meta_json, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, 'completed', ?, 'autonomous_wake', ?, ?, ?)",
                    (
                        tid,
                        conv1,
                        f"studio-notify-hist-{i}",
                        f"digest-{i}",
                        umid,
                        json.dumps({"studio_notify_event_ids": [f"cevt_old_{i}"], "delivered_studio_event_ids": []}),
                        ts,
                        ts,
                    ),
                )
                c_seed.execute(
                    "INSERT INTO daily_source_messages (id, conversation_id, turn_id, content, created_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (umid, conv1, tid, f"hist-notice-{i}", ts),
                )
                c_seed.execute(
                    "INSERT INTO daily_autonomous_wake_claims "
                    "(conversation_id, persona_id, idempotency_key, source, reason, status, turn_id, created_at, updated_at) "
                    "VALUES (?, ?, ?, 'scheduled', '工作室完成通知', 'completed', ?, ?, ?)",
                    (conv1, p1, f"studio-notify-hist-{i}", tid, ts, ts),
                )
    finally:
        c_seed.close()

    # Measure idle poll again with 20 historical claims
    conn_count[0] = 0
    daily_autonomy_scheduler.run_wake_round(s_wake, now=now, dispatch_fn=lambda *a, **kw: {"ok": True})
    with_20_conns = conn_count[0]
    assert with_20_conns == baseline_conns, (
        f"Idle poll connections grew with history: baseline={baseline_conns}, with_20={with_20_conns}"
    )


# ---------------------------------------------------------------------------
# D (P3): Direct wake API omitting studio_event_ids only confirms rendered events
# ---------------------------------------------------------------------------

def test_r6_d_direct_wake_api_without_event_ids_only_confirms_rendered_events(client, settings, monkeypatch):
    p1, conv1 = _make_persona_with_conv(client, "直接唤醒边界测试")
    daily_autonomy_config.update_config(settings, p1, {"natural_wake_enabled": False, "quiet_hours_enabled": False})
    s_wake = replace(settings, autonomous_wake_enabled=True)

    c3 = studio_creations.create_creation(settings, p1, title="先到作品W3")["id"]
    c4 = studio_creations.create_creation(settings, p1, title="并发后到作品W4")["id"]
    e3 = _insert_event(settings, creation_id=c3, persona_id=p1, notify=False, dedupe="r6-d-w3", created_at="2026-12-20T05:00:00Z")

    inserted_e4: list[str] = []
    orig_build = studio_events.build_studio_wake_context

    def wrapped_build(s, pid, *, event_ids=None, rendered_events_out=None):
        res = orig_build(s, pid, event_ids=event_ids, rendered_events_out=rendered_events_out)
        if not inserted_e4:
            e4 = _insert_event(s, creation_id=c4, persona_id=pid, notify=False, dedupe="r6-d-w4", created_at="2026-12-20T05:01:00Z")
            inserted_e4.append(e4)
        return res

    monkeypatch.setattr(studio_events, "build_studio_wake_context", wrapped_build)
    captured = _setup_capturing_wake_llm_stub(client, s_wake, monkeypatch)
    try:
        r = client.post(
            f"/api/daily/conversations/{conv1}/wake",
            json={"source": "natural", "reason": "", "idempotency_key": "r6-d-direct-no-ids"},
        )
        assert r.status_code == 200, r.text
        data = r.json()
        assert len(inserted_e4) == 1
        e4 = inserted_e4[0]
        # Prompt rendered ONLY W3, NOT W4
        sec = _extract_pending_events_section(captured[0])
        assert "先到作品W3" in sec
        assert "并发后到作品W4" not in sec
        # Confirmed list must match ONLY rendered W3, NEVER include W4
        assert data["confirmed_studio_event_ids"] == [e3]
        assert e4 not in data["confirmed_studio_event_ids"]
    finally:
        client.app.dependency_overrides.pop(settings_dep, None)
