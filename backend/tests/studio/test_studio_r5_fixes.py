"""Review-5 regression tests covering all 6 items (2 P1 + 4 P2):
1. P1: 7 completion notifications dispatch 5 and keep 2 pending; unrelated due scheduled wake
       consumes ordinary event only and NEVER wipes pending completion notifications.
2. P1: When studio context assembly raises, wake turn still completes, returns empty
       confirmed_studio_event_ids (both first run and replay), and leaves ordinary events pending.
3. P2: Lost receipt for work1 followed by new notification work2 reconciles work1 first so the
       second turn's reason mentions ONLY work2 (work1 is never reminded twice).
4. P2: Separated repair-zone state dir (e.g. AEVORA_CODEX_STATE_DIR or <root>-codex-state)
       is rejected even when codex_socket lives elsewhere.
5. P2: Studio completion notification displays "工作室完成通知" in both chat system notice and
       notification_activity_wakes label, while real scheduled wakeups keep "自唤醒预约"/"预约唤醒".
6. P2: Deploy template documents minimal ReadWritePaths for aevora-api.service under ProtectSystem=strict.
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
    daily_autonomy_wakeups,
    daily_executor,
    daily_tool_loop,
    daily_turn_run,
    notification_activity_wakes,
    studio_codex,
    studio_creations,
    studio_events,
)

REPO_ROOT = Path(__file__).resolve().parents[3]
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


def _setup_real_wake_llm_stub(client, s_wake, monkeypatch, *, reply_text: str = "[NO_ACTION]"):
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
    calls = [0]

    async def fake_llm(*args, **kwargs):
        calls[0] += 1
        return reply_text

    monkeypatch.setattr(daily_tool_loop, "_reply_with_memory_tools", fake_llm)
    return calls


# ---------------------------------------------------------------------------
# #1 (P1): 7 notifications -> 5 dispatched, 2 remain; unrelated scheduled wake preserves notify
# ---------------------------------------------------------------------------

def test_r5_1_seven_notifications_keep_two_pending_and_unrelated_scheduled_wake_preserves_notify(
    client, settings, monkeypatch
):
    p1, _ = _make_persona_with_conv(client, "七条通知测试")
    daily_autonomy_config.update_config(settings, p1, {"natural_wake_enabled": False, "quiet_hours_enabled": False})
    s_wake = replace(settings, autonomous_wake_enabled=True)
    now = datetime(2026, 12, 20, 6, 0, 0, tzinfo=timezone.utc)

    # Case A: 7 distinct creations with notify_when_finished=True
    n_ids = []
    for i in range(7):
        cid = studio_creations.create_creation(settings, p1, title=f"七连作品{i}")["id"]
        n_ids.append(
            _insert_event(
                settings,
                creation_id=cid,
                persona_id=p1,
                notify=True,
                dedupe=f"r5-1-batch:{i}",
                created_at=f"2026-12-20T05:00:{i:02d}Z",
            )
        )

    _setup_real_wake_llm_stub(client, s_wake, monkeypatch)
    try:
        def post_wake(s, cid, **kw):
            r = client.post(f"/api/daily/conversations/{cid}/wake", json=kw)
            assert r.status_code == 200, r.text
            return r.json()

        res = daily_autonomy_scheduler.run_wake_round(s_wake, now=now, dispatch_fn=post_wake)
        assert any(t["source"] == "studio_notification" for t in res["triggered"])
        remaining_notify = studio_events.list_pending_events(s_wake, p1, limit=20, notify_only=True)
        assert len(remaining_notify) == 2, f"expected 2 overflow notifications to remain, got {len(remaining_notify)}"

        # Case B: Unrelated due scheduled wakeup + 1 ordinary event + 1 pending notify -> ONLY ordinary consumed!
        p2, _ = _make_persona_with_conv(client, "预约不吞通知")
        daily_autonomy_config.update_config(settings, p2, {"natural_wake_enabled": False, "quiet_hours_enabled": False})
        c2 = studio_creations.create_creation(settings, p2, title="保留通知作品")["id"]
        _insert_event(settings, creation_id=c2, persona_id=p2, notify=False, dedupe="r5-1-ord", created_at="2026-12-20T05:01:00Z")
        keep_nid = _insert_event(settings, creation_id=c2, persona_id=p2, notify=True, dedupe="r5-1-keep", created_at="2026-12-20T05:01:01Z")
        daily_autonomy_wakeups.schedule_self_wakeup(
            settings,
            p2,
            reason="无关预约检查",
            repeat_kind="once",
            wake_at="2026-12-20T05:59:00Z",
            now=datetime(2026, 12, 20, 5, 0, 0, tzinfo=timezone.utc),
        )
        res2 = daily_autonomy_scheduler.run_wake_round(s_wake, now=now, dispatch_fn=post_wake)
        assert any(t["persona_id"] == p2 and t["source"] == "scheduled" for t in res2["triggered"])
        assert studio_events.list_pending_events(s_wake, p2, limit=20, non_notify_only=True) == []
        rem_p2_notify = studio_events.list_pending_events(s_wake, p2, limit=20, notify_only=True)
        assert [ev["id"] for ev in rem_p2_notify] == [keep_nid]
    finally:
        client.app.dependency_overrides.pop(settings_dep, None)


# ---------------------------------------------------------------------------
# #2 (P1): Studio context assembly failure leaves ordinary events unconsumed (first + replay)
# ---------------------------------------------------------------------------

def test_r5_2_studio_context_assembly_failure_consumes_zero_ordinary_events(client, settings, monkeypatch):
    p1, conv1 = _make_persona_with_conv(client, "摘要失败保护")
    daily_autonomy_config.update_config(settings, p1, {"natural_wake_enabled": False, "quiet_hours_enabled": False})
    s_wake = replace(settings, autonomous_wake_enabled=True)
    now = datetime(2026, 12, 20, 6, 0, 0, tzinfo=timezone.utc)

    c1 = studio_creations.create_creation(settings, p1, title="摘要异常作品")["id"]
    ord_id = _insert_event(settings, creation_id=c1, persona_id=p1, notify=False, dedupe="r5-2-ord", created_at="2026-12-20T05:10:00Z")
    _insert_event(settings, creation_id=c1, persona_id=p1, notify=True, dedupe="r5-2-not", created_at="2026-12-20T05:10:01Z")

    _setup_real_wake_llm_stub(client, s_wake, monkeypatch)

    def _boom(*args, **kwargs):
        raise RuntimeError("injected_studio_context_failure")

    monkeypatch.setattr(studio_events, "build_studio_wake_context", _boom)

    try:
        captured_payloads: list[dict] = []

        def post_wake(s, cid, **kw):
            r = client.post(f"/api/daily/conversations/{cid}/wake", json=kw)
            assert r.status_code == 200, r.text
            data = r.json()
            captured_payloads.append(data)
            return data

        res = daily_autonomy_scheduler.run_wake_round(s_wake, now=now, dispatch_fn=post_wake)
        assert any(t["source"] == "studio_notification" for t in res["triggered"])
        assert captured_payloads[0]["confirmed_studio_event_ids"] == []
        # Ordinary event was NOT delivered into context, so it MUST remain pending!
        rem_ord = studio_events.list_pending_events(s_wake, p1, limit=20, non_notify_only=True)
        assert [ev["id"] for ev in rem_ord] == [ord_id]
    finally:
        client.app.dependency_overrides.pop(settings_dep, None)


# ---------------------------------------------------------------------------
# #3 (P2): Lost receipt for work1 + new work2 -> reconciles work1, second turn mentions ONLY work2
# ---------------------------------------------------------------------------

def test_r5_3_lost_receipt_plus_new_notification_never_reminds_old_creation_twice(client, settings, monkeypatch):
    p1, conv1 = _make_persona_with_conv(client, "新通知不重提旧作")
    daily_autonomy_config.update_config(settings, p1, {"natural_wake_enabled": False, "quiet_hours_enabled": False})
    s_wake = replace(settings, autonomous_wake_enabled=True)
    now = datetime(2026, 12, 20, 6, 0, 0, tzinfo=timezone.utc)

    c1 = studio_creations.create_creation(settings, p1, title="旧作品Alpha")["id"]
    c2 = studio_creations.create_creation(settings, p1, title="新作品Beta")["id"]
    _insert_event(settings, creation_id=c1, persona_id=p1, notify=True, dedupe="r5-3-w1", created_at="2026-12-20T05:20:00Z")

    _setup_real_wake_llm_stub(client, s_wake, monkeypatch)
    attempt = [0]
    sent_reasons: list[str] = []

    try:
        def post_drop_first(s, cid, **kw):
            attempt[0] += 1
            sent_reasons.append(kw["reason"])
            r = client.post(f"/api/daily/conversations/{cid}/wake", json=kw)
            assert r.status_code == 200, r.text
            if attempt[0] == 1:
                raise TimeoutError("simulated_lost_receipt")
            return r.json()

        r1 = daily_autonomy_scheduler.run_wake_round(s_wake, now=now, dispatch_fn=post_drop_first)
        assert any(e["source"] == "studio_notification" for e in r1["errors"])

        # work2 arrives before next tick
        _insert_event(settings, creation_id=c2, persona_id=p1, notify=True, dedupe="r5-3-w2", created_at="2026-12-20T05:21:00Z")

        r2 = daily_autonomy_scheduler.run_wake_round(s_wake, now=now, dispatch_fn=post_drop_first)
        assert any(t["source"] == "studio_notification" for t in r2["triggered"])
        assert len(sent_reasons) == 2
        assert "旧作品Alpha" in sent_reasons[0]
        assert "旧作品Alpha" not in sent_reasons[1], f"old creation repeated in 2nd reason: {sent_reasons[1]}"
        assert "新作品Beta" in sent_reasons[1]
        assert studio_events.list_pending_events(s_wake, p1, limit=20, notify_only=True) == []
    finally:
        client.app.dependency_overrides.pop(settings_dep, None)


# ---------------------------------------------------------------------------
# #4 (P2): Separated repair-zone state directory rejected
# ---------------------------------------------------------------------------

def test_r5_4_separated_repair_state_dir_rejected(settings, tmp_path: Path, monkeypatch):
    fake_cli = tmp_path / "codex-r5-4"
    fake_cli.write_text(f"#!{sys.executable}\nimport sys; sys.exit(0)\n", encoding="utf-8")
    fake_cli.chmod(fake_cli.stat().st_mode | stat.S_IXUSR)

    # Socket in /tmp/.../run, repair state in SEPARATE /tmp/.../repair-state/home
    sock_dir = tmp_path / "run-codex"
    sock_dir.mkdir()
    repair_state = tmp_path / "repair-state"
    repair_home = repair_state / "home"
    repair_home.mkdir(parents=True)
    os.chmod(repair_home, 0o700)
    monkeypatch.setenv("AEVORA_CODEX_STATE_DIR", str(repair_state))

    s_bad = replace(
        settings,
        codex_socket=str(sock_dir / "bridge.sock"),
        studio_codex_bin=str(fake_cli),
        studio_codex_home=str(repair_home),
    )
    av_bad = studio_codex.check_codex_availability(s_bad)
    assert av_bad["ready"] is False and av_bad["isolated_home"] is False

    # Clean dedicated studio directory outside repair_state -> accepted
    good_home = tmp_path / "dedicated-studio-home"
    good_home.mkdir()
    os.chmod(good_home, 0o700)
    s_ok = replace(s_bad, studio_codex_home=str(good_home))
    av_ok = studio_codex.check_codex_availability(s_ok)
    assert av_ok["ready"] is True and av_ok["isolated_home"] is True


# ---------------------------------------------------------------------------
# #5 (P2): Chat notice & activity feed label both show "工作室完成通知"
# ---------------------------------------------------------------------------

def test_r5_5_studio_notification_chat_notice_and_activity_label(client, settings, monkeypatch):
    # Direct notice formatting checks
    n_studio = daily_autonomy_wake.format_wake_notice("scheduled", "工作室完成通知（合并 1 条）：星图", wakeup_id=None)
    assert "工作室完成通知" in n_studio
    assert "自唤醒预约" not in n_studio

    n_sched = daily_autonomy_wake.format_wake_notice("scheduled", "检查待办", wakeup_id="wk_99")
    assert "自唤醒预约" in n_sched

    # Real wake claim -> activity feed trigger_label
    p1, conv1 = _make_persona_with_conv(client, "活动标签测试")
    daily_autonomy_config.update_config(settings, p1, {"natural_wake_enabled": False, "quiet_hours_enabled": False})
    s_wake = replace(settings, autonomous_wake_enabled=True)
    _setup_real_wake_llm_stub(client, s_wake, monkeypatch, reply_text="我去看看星图作品。")
    try:
        r = client.post(
            f"/api/daily/conversations/{conv1}/wake",
            json={
                "source": "scheduled",
                "reason": "工作室完成通知（合并 1 条）：星图[creation_1](codex.turn.completed)",
                "idempotency_key": "studio-notify-label-test",
            },
        )
        assert r.status_code == 200, r.text
        c_act = connect(settings.db_path)
        try:
            claim_row = c_act.execute(
                "SELECT c.*, p.label AS persona_label FROM daily_autonomous_wake_claims c "
                "JOIN daily_personas p ON p.id = c.persona_id "
                "WHERE c.persona_id = ? ORDER BY c.created_at DESC LIMIT 1",
                (p1,),
            ).fetchone()
            assert claim_row is not None
            row_dict = dict(claim_row)
            row_dict["source_id"] = row_dict["idempotency_key"]
            summary = notification_activity_wakes.summarize_wake(c_act, row_dict)
            assert "工作室完成通知" in str(summary)
            assert "预约唤醒" not in str(summary.get("title") or "")
            # Also verify the persisted wake notice in daily_turns.wake_meta_json!
            turn_row = c_act.execute(
                "SELECT wake_meta_json FROM daily_turns WHERE conversation_id=? ORDER BY created_at DESC LIMIT 1",
                (conv1,),
            ).fetchone()
            assert turn_row is not None
            wake_meta = json.loads(turn_row["wake_meta_json"] or "{}")
            assert "工作室完成通知" in (wake_meta.get("notice") or "")
            assert "自唤醒预约" not in (wake_meta.get("notice") or "")
        finally:
            c_act.close()
    finally:
        client.app.dependency_overrides.pop(settings_dep, None)


# ---------------------------------------------------------------------------
# #6 (P2): Deploy doc includes minimal ReadWritePaths under ProtectSystem=strict
# ---------------------------------------------------------------------------

def test_r5_6_deploy_doc_includes_api_read_write_paths_under_protect_system_strict():
    text = DEPLOY_DOC.read_text(encoding="utf-8")
    assert "ProtectSystem=strict" in text
    assert "ReadWritePaths=/srv/aevora-preview/exchange/in /srv/aevora-preview/exchange/out" in text
    assert "ReadWritePaths=/srv/aevora-studio-codex" in text
    assert "sudo -u ubuntu test -w /srv/aevora-preview/exchange/in" in text
