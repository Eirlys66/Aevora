"""记忆整理模式（v115）：现有 / 空闲 / 手动。

全部用可控 fake 模型，不调用真实模型。三组断言对应三件事：
**什么时候允许整理**、**一次整理多少**、**失败之后怎么办**。
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from app.services import daily_model_io
from app.db import connect, tx
from distill_seed_fixtures import seed_completed_turns
from app.errors import Conflict, UpstreamFailure
from app.services import daily_distillation as dd
from app.services import daily_distill_scheduler as scheduler


# ── 夹具 ────────────────────────────────────────────────────
def _persona(client, label: str = "整理模式人格"):
    response = client.post("/api/daily/personas", json={"label": label, "ai_persona": "温和、准确"})
    assert response.status_code == 201, response.text
    return response.json()


def _conversation(client, persona_id: str, **options):
    body = {"persona_id": persona_id, **options}
    response = client.post("/api/daily/conversations", json=body)
    assert response.status_code == 201, response.text
    return response.json()


def _configure(client, role: str, max_input_tokens: int | None = None):
    body = {"base_url": "https://provider.invalid/v1", "model": f"test-{role}", "api_key": "secret"}
    if max_input_tokens is None and role == "assistant_primary":
        body["max_input_tokens"] = 2_000_000
    if max_input_tokens is not None:
        body["max_input_tokens"] = max_input_tokens
    body["hard_input_tokens"] = max(900_000, int(body.get("max_input_tokens") or 200_000))
    response = client.put(f"/api/daily/model-profiles/{role}", json=body)
    assert response.status_code == 200, response.text


def _make_model(*, fail_distill: bool = False, calls: list | None = None):
    def fake(profile, messages, tools=None):
        system = messages[0]["content"] if messages else ""
        if calls is not None:
            calls.append({"role": profile.get("role"), "system": system, "messages": messages})
        if profile.get("model") == "test-memory_processing":
            payload = json.loads(messages[-1]["content"])
            if "current_message" in payload:
                return {"content": json.dumps({"recall": False})}
            frozen = payload["messages"]
            if fail_distill:
                raise TimeoutError("provider unavailable")
            return {"content": json.dumps({"items": [{
                "domain": "life",
                "content": f"本批整理覆盖 {len(frozen)} 条原文。",
                "sources": [{"kind": item["role"], "message_id": item["message_id"]}
                            for item in frozen],
            }]}, ensure_ascii=False)}
        assert profile.get("model") == "test-assistant_primary", profile
        return {"content": "收到。", "tool_calls": []}

    return fake


def _send(client, conversation_id: str, content: str, *, key: str, skip: bool = False):
    return client.post(
        f"/api/daily/conversations/{conversation_id}/turns",
        json={"content": content, "idempotency_key": key, "skip_distillation_check": skip},
    )


def _chat(client, settings, conversation_id: str, rounds: int, *, prefix: str = "消息", extra: int = 0, skip: bool = False):
    """始终走真实 HTTP 聊 rounds 轮（每轮 2 条消息）；extra 用于加长正文。"""
    for index in range(rounds):
        body = f"{prefix}第{index + 1}轮：今天聊了露营装备和周末安排" + ("啊" * extra)
        response = _send(client, conversation_id, body, key=f"key-{index:03d}-{prefix}", skip=skip)
        assert response.status_code == 200, response.text


def _seed_chat(settings, conversation_id: str, rounds: int, *, prefix: str = "消息", extra: int = 0) -> None:
    """显式调用：为长历史批量准备直接等价种子化已完成回合，避免无意义重复 HTTP 循环。"""
    seed_completed_turns(
        settings,
        conversation_id,
        (f"{prefix}第{index + 1}轮：今天聊了露营装备和周末安排" + ("啊" * extra) for index in range(rounds)),
        key_prefix=f"key-{prefix}",
    )


def _iso_ago(seconds: int) -> str:
    moment = datetime.now(timezone.utc) - timedelta(seconds=seconds)
    return moment.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _age_anchor(settings, conversation_id: str, seconds: int) -> None:
    """把空闲锚点往前拨：模拟"已经安静了这么久"。

    只动这一列，不动任何消息——测的是计时判据，不是数据。
    """
    stamp = _iso_ago(seconds)
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conn.execute(
                "UPDATE daily_conversations SET distill_idle_anchor_at=? WHERE id=?",
                (stamp, conversation_id),
            )
    finally:
        conn.close()


def _conversation_row(settings, conversation_id: str):
    conn = connect(settings.db_path)
    try:
        return conn.execute(
            "SELECT * FROM daily_conversations WHERE id=?", (conversation_id,)
        ).fetchone()
    finally:
        conn.close()


def _batches(settings, conversation_id: str) -> list[dict]:
    conn = connect(settings.db_path)
    try:
        rows = conn.execute(
            "SELECT * FROM daily_distillations WHERE conversation_id=? ORDER BY created_at, id",
            (conversation_id,),
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


def _undistilled_count(settings, conversation_id: str) -> int:
    conn = connect(settings.db_path)
    try:
        return dd.pending_state(conn, conversation_id, 0)["pending_messages"]
    finally:
        conn.close()


def _mark_last_turn_pending(settings, conversation_id: str) -> None:
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conn.execute(
                "UPDATE daily_turns SET status='pending' WHERE id=("
                "SELECT id FROM daily_turns WHERE conversation_id=? ORDER BY seq DESC LIMIT 1)",
                (conversation_id,),
            )
    finally:
        conn.close()


def _run_manual(settings, conversation_id: str, calls: list | None = None):
    return dd.run_distillation(
        settings, conversation_id, request_model=_make_model(calls=calls), intent="manual",
    )


# ── 一、现有模式不回归 ─────────────────────────────────────
def test_mode_switch_keeps_window_retain_count(client, settings):
    """切到空闲、再切回来：窗口的保留数量原样还在，没被改成 0。"""
    _configure(client, "assistant_primary")
    persona = _persona(client)
    conv = _conversation(client, persona["id"])

    response = client.patch(
        f"/api/daily/conversations/{conv['id']}", json={"retain_count": 25}
    )
    assert response.status_code == 200
    assert response.json()["retain_count"] == 25

    response = client.patch(
        f"/api/daily/conversations/{conv['id']}", json={"distill_mode": "idle"}
    )
    assert response.status_code == 200, response.text
    detail = response.json()
    assert detail["distill_mode"] == "idle"
    assert detail["retain_count"] == 25, "切模式不许改写窗口设置"

    status = client.get(f"/api/daily/conversations/{conv['id']}/distillations/latest").json()
    assert status["mode"] == "idle"
    assert status["effective_retain"] == 0, "本批有效保留是 0"
    assert status["retain_count"] == 25, "窗口设置仍是 25"

    response = client.patch(
        f"/api/daily/conversations/{conv['id']}", json={"distill_mode": "retain"}
    )
    assert response.status_code == 200
    assert response.json()["retain_count"] == 25
    assert response.json()["distill_mode"] == "retain"


def test_new_conversation_requires_mode_and_defaults_to_retain(client):
    persona = _persona(client)
    default = _conversation(client, persona["id"])
    assert default["distill_mode"] == "retain"
    assert default["retain_count"] is None

    idle = _conversation(
        client, persona["id"], distill_mode="idle",
        distill_idle_minutes=30, distill_idle_min_messages=20,
    )
    assert idle["distill_mode"] == "idle"
    assert idle["distill_idle_minutes"] == 30
    assert idle["distill_idle_min_messages"] == 20

    for bad in ({"distill_mode": "auto"}, {"distill_idle_minutes": 9},
                {"distill_idle_min_messages": 101}):
        response = client.post(
            "/api/daily/conversations", json={"persona_id": persona["id"], **bad}
        )
        assert response.status_code == 422, (bad, response.text)


# ── 二、空闲资格：时间与条数必须同时满足 ──────────────────
def test_idle_needs_both_time_and_message_floor(client, settings, monkeypatch):
    _configure(client, "assistant_primary")
    monkeypatch.setattr(daily_model_io, "_request_model", _make_model())
    persona = _persona(client)
    conv = _conversation(client, persona["id"], distill_mode="idle")

    # 3 轮 = 6 条，低于默认下限 10 条；即使安静一整晚也不整理。
    _chat(client, settings, conv["id"], 3)
    _age_anchor(settings, conv["id"], 8 * 3600)

    scan = scheduler.scan_candidates(settings)
    assert scan["candidates"] == []
    with pytest.raises(Conflict) as excinfo:
        dd.run_distillation(settings, conv["id"], request_model=_make_model())
    assert excinfo.value.detail["reason"] == "below_min_messages"
    assert _batches(settings, conv["id"]) == []

    # 再聊 2 轮补到 10 条；此时仍要看空闲时长。
    _chat(client, settings, conv["id"], 2, prefix="补")
    assert _undistilled_count(settings, conv["id"]) == 10
    _age_anchor(settings, conv["id"], 15 * 60)  # 15 分钟 < 默认 20 分钟

    with pytest.raises(Conflict) as excinfo:
        dd.run_distillation(settings, conv["id"], request_model=_make_model())
    assert excinfo.value.detail["reason"] == "idle_too_short"

    _age_anchor(settings, conv["id"], 21 * 60)
    assert [item["conversation_id"] for item in scheduler.scan_candidates(settings)["candidates"]] \
        == [conv["id"]]


def test_idle_waits_while_reply_is_running(client, settings, monkeypatch):
    _configure(client, "assistant_primary")
    monkeypatch.setattr(daily_model_io, "_request_model", _make_model())
    persona = _persona(client)
    conv = _conversation(client, persona["id"], distill_mode="idle")
    _chat(client, settings, conv["id"], 5)
    _age_anchor(settings, conv["id"], 60 * 60)

    _mark_last_turn_pending(settings, conv["id"])
    assert scheduler.scan_candidates(settings)["candidates"] == []
    with pytest.raises(Conflict) as excinfo:
        dd.run_distillation(settings, conv["id"], request_model=_make_model())
    assert "回复生成中" in str(excinfo.value)


def test_new_message_resets_idle_clock(client, settings, monkeypatch):
    _configure(client, "assistant_primary")
    monkeypatch.setattr(daily_model_io, "_request_model", _make_model())
    persona = _persona(client)
    conv = _conversation(client, persona["id"], distill_mode="idle")
    _chat(client, settings, conv["id"], 5)
    _age_anchor(settings, conv["id"], 60 * 60)
    assert scheduler.scan_candidates(settings)["eligible"] == 1

    # 来了一条新消息：旧资格作废，回复结束后重新计时。
    _chat(client, settings, conv["id"], 1, prefix="打断")
    assert _conversation_row(settings, conv["id"])["distill_idle_anchor_at"] is not None
    assert scheduler.scan_candidates(settings)["candidates"] == []


def test_idle_runs_without_browser(client, settings, monkeypatch):
    """关掉网页也能整理：调度只看库里的锚点，不看任何前端连接。"""
    _configure(client, "assistant_primary")
    _configure(client, "memory_processing")
    monkeypatch.setattr(daily_model_io, "_request_model", _make_model())
    persona = _persona(client)
    conv = _conversation(client, persona["id"], distill_mode="idle")
    _chat(client, settings, conv["id"], 5)
    _age_anchor(settings, conv["id"], 25 * 60)

    import dataclasses

    enabled = dataclasses.replace(settings, distill_idle_enabled=True)
    summary = scheduler.run_idle_round(enabled)
    assert summary["enabled"] is True
    assert [item["status"] for item in summary["results"]] == ["succeeded"]

    batches = _batches(settings, conv["id"])
    assert len(batches) == 1
    assert batches[0]["trigger_source"] == "idle_auto"
    assert batches[0]["retain_count"] == 0, "空闲批次如实记 0 条保留"
    assert batches[0]["message_count"] == 10


# ── 三、手动模式：不自动启动，但一条也能整理 ──────────────
def test_manual_mode_never_starts_by_itself(client, settings, monkeypatch):
    _configure(client, "assistant_primary")
    _configure(client, "memory_processing")
    monkeypatch.setattr(daily_model_io, "_request_model", _make_model())
    persona = _persona(client)
    conv = _conversation(client, persona["id"], distill_mode="manual")
    # 显式预置 50 轮（100 条消息，达到保留模式的 100 条数量触发门槛），
    # 再走 1 次真实 HTTP 发送（合计 102 条），确认手动模式依然不自动触发整理。
    _seed_chat(settings, conv["id"], 50)
    _chat(client, settings, conv["id"], 1, prefix="末轮")

    assert scheduler.scan_candidates(settings)["candidates"] == []
    with pytest.raises(Conflict) as excinfo:
        dd.run_distillation(settings, conv["id"], request_model=_make_model())
    assert excinfo.value.detail.get("code_hint") == "manual_mode_requires_intent"
    assert _batches(settings, conv["id"]) == []

    outcome = _run_manual(settings, conv["id"])
    assert outcome["status"] == "succeeded"
    assert outcome["message_count"] == 102


def test_manual_mode_one_turn_is_enough(client, settings, monkeypatch):
    _configure(client, "assistant_primary")
    _configure(client, "memory_processing")
    monkeypatch.setattr(daily_model_io, "_request_model", _make_model())
    persona = _persona(client)
    conv = _conversation(client, persona["id"], distill_mode="manual")
    _chat(client, settings, conv["id"], 1)  # 2 条，远低于任何自动门槛

    outcome = _run_manual(settings, conv["id"])
    assert outcome["status"] == "succeeded"
    assert outcome["message_count"] == 2
    assert _undistilled_count(settings, conv["id"]) == 0


def test_manual_mode_with_nothing_to_do_says_so(client, settings, monkeypatch):
    _configure(client, "assistant_primary")
    _configure(client, "memory_processing")
    monkeypatch.setattr(daily_model_io, "_request_model", _make_model())
    persona = _persona(client)
    conv = _conversation(client, persona["id"], distill_mode="manual")

    with pytest.raises(Conflict) as excinfo:
        _run_manual(settings, conv["id"])
    assert excinfo.value.detail.get("code_hint") == "nothing_to_distill"


# ── 四、竞争：到期与发送之间来了新消息 ────────────────────
def test_mode_switch_races_with_send(client, settings, monkeypatch):
    """扫描时够格，真正开始前来了新消息：必须放弃，不能按旧快照开挖。"""
    _configure(client, "assistant_primary")
    calls: list[dict] = []
    monkeypatch.setattr(daily_model_io, "_request_model", _make_model(calls=calls))
    persona = _persona(client)
    conv = _conversation(client, persona["id"], distill_mode="idle")
    _chat(client, settings, conv["id"], 5)
    _age_anchor(settings, conv["id"], 30 * 60)
    assert scheduler.scan_candidates(settings)["eligible"] == 1

    _chat(client, settings, conv["id"], 1, prefix="插队")
    calls.clear()

    with pytest.raises(Conflict) as excinfo:
        dd.run_distillation(settings, conv["id"], request_model=_make_model(calls=calls))
    assert excinfo.value.detail["reason"] in {"idle_too_short", "below_min_messages"}
    assert calls == [], "失去资格时不许调模型"
    assert _batches(settings, conv["id"]) == [], "不许留下批次"
    assert _undistilled_count(settings, conv["id"]) == 12


# ── 五、失败：不推进、不反复调模型、重试沿用原范围 ────────
def test_idle_failure_pauses_auto_retry(client, settings, monkeypatch):
    _configure(client, "assistant_primary")
    _configure(client, "memory_processing")
    monkeypatch.setattr(daily_model_io, "_request_model", _make_model())
    persona = _persona(client)
    conv = _conversation(client, persona["id"], distill_mode="idle")
    _chat(client, settings, conv["id"], 5)
    _age_anchor(settings, conv["id"], 30 * 60)

    import dataclasses

    enabled = dataclasses.replace(settings, distill_idle_enabled=True)
    with pytest.raises(UpstreamFailure):
        dd.run_distillation(
            enabled, conv["id"], request_model=_make_model(fail_distill=True), intent="auto",
        )

    batches = _batches(settings, conv["id"])
    assert len(batches) == 1 and batches[0]["status"] == "failed"
    assert _undistilled_count(settings, conv["id"]) == 10, "失败不推进进度"
    row = _conversation_row(settings, conv["id"])
    assert row["distill_auto_paused"] == 1, "自动失败要暂停后台重试"
    assert row["distill_auto_error"] == "model_failed"

    # 后台再扫：暂停位挡住了它，模型一次都不该被调。
    calls: list[dict] = []
    monkeypatch.setattr(daily_model_io, "_request_model", _make_model(calls=calls))
    summary = scheduler.run_idle_round(enabled)
    assert summary["scanned"] == 0
    assert calls == []


def test_failed_idle_batch_retries_same_frozen_scope(client, settings, monkeypatch):
    """失败后改参数、继续聊天，再重试仍按原冻结范围，不另建一份不同范围的任务。"""
    _configure(client, "assistant_primary")
    _configure(client, "memory_processing")
    monkeypatch.setattr(daily_model_io, "_request_model", _make_model())
    persona = _persona(client)
    conv = _conversation(client, persona["id"], distill_mode="idle")
    _chat(client, settings, conv["id"], 5)
    _age_anchor(settings, conv["id"], 30 * 60)

    with pytest.raises(UpstreamFailure):
        dd.run_distillation(settings, conv["id"], request_model=_make_model(fail_distill=True))
    first = _batches(settings, conv["id"])[0]
    assert first["message_count"] == 10

    # 改参数 + 继续聊天：都不许把失败现场换掉。
    response = client.patch(
        f"/api/daily/conversations/{conv['id']}", json={"distill_idle_minutes": 40}
    )
    assert response.status_code == 200
    _chat(client, settings, conv["id"], 2, prefix="失败后")
    assert _conversation_row(settings, conv["id"])["distill_auto_paused"] == 1
    assert _undistilled_count(settings, conv["id"]) == 14

    outcome = _run_manual(settings, conv["id"])
    assert outcome["status"] == "succeeded"
    batches = _batches(settings, conv["id"])
    assert len(batches) == 1, "重试复用原批次，不新建"
    assert batches[0]["id"] == first["id"]
    assert batches[0]["message_count"] == 10, "仍是原冻结的 10 条，不是现在的 14 条"
    assert _undistilled_count(settings, conv["id"]) == 4, "新聊的 4 条原样留着"
    assert _conversation_row(settings, conv["id"])["distill_auto_paused"] == 0, \
        "用户明确重试才清暂停位"


# ── 六、容量：有限取材，不截断、不跳过 ────────────────────
def test_manual_batches_process_all_complete_prefixes(client, settings, monkeypatch):
    _configure(client, "assistant_primary")
    _configure(client, "memory_processing", max_input_tokens=14000)
    monkeypatch.setattr(daily_model_io, "_request_model", _make_model())
    persona = _persona(client)
    conv = _conversation(client, persona["id"], distill_mode="manual")
    _chat(client, settings, conv["id"], 8, extra=2000)
    outcome = _run_manual(settings, conv["id"])
    assert outcome["status"] == "succeeded"
    assert outcome["message_count"] == 16 and outcome.get("partial", False) is False
    assert outcome["remainder_messages"] == 0
    assert len(outcome["batches"]) > 1
    assert _undistilled_count(settings, conv["id"]) == 0
    assert all(batch["message_count"] % 2 == 0 for batch in _batches(settings, conv["id"]))


def test_single_turn_too_large_blocks_without_model_call(client, settings, monkeypatch):
    _configure(client, "assistant_primary")
    _configure(client, "memory_processing", max_input_tokens=8500)
    monkeypatch.setattr(daily_model_io, "_request_model", _make_model())
    persona = _persona(client)
    conv = _conversation(client, persona["id"], distill_mode="manual")
    calls: list[dict] = []
    response = _send(client, conv["id"], "很长的一轮" + ("啊" * 5000), key="key-long-0000")
    assert response.status_code == 200, response.text

    for _ in range(2):
        result = dd.run_distillation(
            settings, conv["id"], request_model=_make_model(calls=calls), intent="manual",
        )
        assert result["status"] == "blocked"
        assert result["reason"] == "single_turn_too_large"
        assert result["remainder_messages"] == 2
    assert calls == [], "阻断发生在调模型之前，且不重试"
    assert _batches(settings, conv["id"]) == [], "不建批次，不留半个任务"
    assert _undistilled_count(settings, conv["id"]) == 2


def test_retain_mode_batches_large_sources(client, settings, monkeypatch):
    _configure(client, "assistant_primary")
    _configure(client, "memory_processing", max_input_tokens=2_000_000)
    monkeypatch.setattr(daily_model_io, "_request_model", _make_model())
    persona = _persona(client)
    conv = _conversation(client, persona["id"])
    _seed_chat(settings, conv["id"], 40, extra=16000)
    outcome = _run_manual(settings, conv["id"])
    assert outcome["status"] == "succeeded" and len(outcome["batches"]) > 1
    assert outcome["remainder_messages"] == 0


# ── 七、隔离与部分成功后的节律 ────────────────────────────
def test_conversation_settings_are_isolated(client, settings):
    _configure(client, "assistant_primary")
    persona = _persona(client)
    first = _conversation(client, persona["id"], distill_mode="idle", distill_idle_minutes=30)
    second = _conversation(client, persona["id"], distill_mode="manual")

    client.patch(f"/api/daily/conversations/{first['id']}", json={"distill_idle_min_messages": 30})
    client.patch(f"/api/daily/conversations/{second['id']}", json={"retain_count": 60})

    detail_first = client.get(f"/api/daily/conversations/{first['id']}").json()
    detail_second = client.get(f"/api/daily/conversations/{second['id']}").json()
    assert detail_first["distill_mode"] == "idle"
    assert detail_first["distill_idle_minutes"] == 30
    assert detail_first["distill_idle_min_messages"] == 30
    assert detail_second["distill_mode"] == "manual"
    assert detail_second["retain_count"] == 60
    assert detail_second["distill_idle_minutes"] is None


def test_idle_round_batches_then_waits_for_next_idle_period(client, settings, monkeypatch):
    _configure(client, "assistant_primary")
    _configure(client, "memory_processing", max_input_tokens=14000)
    monkeypatch.setattr(daily_model_io, "_request_model", _make_model())
    persona = _persona(client)
    conv = _conversation(client, persona["id"], distill_mode="idle")
    _chat(client, settings, conv["id"], 8, extra=2000)
    _age_anchor(settings, conv["id"], 30 * 60)
    import dataclasses
    enabled = dataclasses.replace(settings, distill_idle_enabled=True)
    first = scheduler.run_idle_round(enabled)
    assert [item["status"] for item in first["results"]] == ["succeeded"]
    assert _undistilled_count(settings, conv["id"]) == 0
    count = len(_batches(settings, conv["id"]))
    assert count > 1
    second = scheduler.run_idle_round(enabled)
    assert second["eligible"] == 0
    assert len(_batches(settings, conv["id"])) == count


def test_idle_mode_does_not_block_chat(client, settings, monkeypatch):
    """空闲/手动模式不拿条数把消息顶回去：整理不是发送的前置条件。"""
    _configure(client, "assistant_primary")
    monkeypatch.setattr(daily_model_io, "_request_model", _make_model())
    persona = _persona(client)
    conv = _conversation(client, persona["id"], distill_mode="idle")
    _seed_chat(settings, conv["id"], 95)  # 190 条，已超过保留模式的 100 条门槛；下方走真实 HTTP 发送验证不阻断
    assert _undistilled_count(settings, conv["id"]) == 190

    response = _send(client, conv["id"], "继续聊", key="still-chatting")
    assert response.status_code == 200, response.text


# ── 八、自审补的两条边界 ──────────────────────────────────
def test_idle_scope_too_large_pauses_and_stops_scanning(client, settings, monkeypatch):
    """最早那轮就装不下 → 停下并说明原因，而不是每轮扫描都再撞一次。

    裁决原文：「单个轮次已超容量则停止并说明原因，不跳过、不截断、不无限重试」。
    只抛异常不置暂停位的话，锚点不会推进，调度器每 60 秒又会选中它——那就是
    无限重试，只是没烧 token 而已。
    """
    _configure(client, "assistant_primary")
    _configure(client, "memory_processing", max_input_tokens=8500)
    monkeypatch.setattr(daily_model_io, "_request_model", _make_model())
    persona = _persona(client)
    conv = _conversation(client, persona["id"], distill_mode="idle")

    response = _send(client, conv["id"], "很长的一轮" + ("啊" * 5000), key="key-long-0000")
    assert response.status_code == 200, response.text
    _chat(client, settings, conv["id"], 4, prefix="普通")  # 合计 5 轮 10 条，够条数下限
    _age_anchor(settings, conv["id"], 30 * 60)

    import dataclasses

    enabled = dataclasses.replace(settings, distill_idle_enabled=True)
    summary = scheduler.run_idle_round(enabled)
    assert [item["status"] for item in summary["results"]] == ["blocked"]

    row = _conversation_row(settings, conv["id"])
    assert row["distill_auto_paused"] == 1, "自动整理必须停下来"
    assert row["distill_auto_error"] == "single_turn_too_large"
    assert _batches(settings, conv["id"]) == [], "阻断发生在建批次之前"

    assert scheduler.scan_candidates(settings)["candidates"] == [], "暂停后不再被扫到"

    # 用户手动点仍然可以试，并且会替他清掉暂停位——清它的只能是用户。
    assert _run_manual(settings, conv["id"])["status"] == "blocked"
    assert _conversation_row(settings, conv["id"])["distill_auto_paused"] == 0


def test_stale_remainder_is_not_reported_after_reselect(client, settings, monkeypatch):
    """恢复失败后按现有模式重新选材：余数必须归零，不能报出不存在的"尚余 N 条"。"""
    _configure(client, "assistant_primary")
    _configure(client, "memory_processing", max_input_tokens=2_000_000)
    monkeypatch.setattr(daily_model_io, "_request_model", _make_model())
    persona = _persona(client)
    conv = _conversation(client, persona["id"])
    _seed_chat(settings, conv["id"], 75, extra=1000)  # 待蒸 20 条、超 150000 字

    # 造一条"上个进程崩了、锁已过期、但批次还 running 且带着旧余数"的记录。
    row = _conversation_row(settings, conv["id"])
    expanded = _iso_ago(3600)
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conn.execute(
                "UPDATE daily_conversations SET distill_status='running', distill_expires_at=? "
                "WHERE id=?",
                (expanded, conv["id"]),
            )
            conn.execute(
                "INSERT INTO daily_distillations "
                "(id,conversation_id,persona_id,status,retain_count,trigger_source,"
                "pending_before,remainder_messages,first_turn_seq,last_turn_seq,message_count,"
                "char_count,digest,scope_json,owner_token,attempt_count,created_at,updated_at) "
                "VALUES (?,?,?,'running',0,'idle_auto',10,7,1,10,10,1000,'stale-digest',"
                "'{\"messages\": []}','dlown_stale',1,?,?)",
                ("distill_stale", conv["id"], row["persona_id"], expanded, expanded),
            )
    finally:
        conn.close()

    outcome = dd.run_distillation(settings, conv["id"], request_model=_make_model())
    assert outcome["status"] == "succeeded"

    batches = _batches(settings, conv["id"])
    stale = next(item for item in batches if item["id"] == "distill_stale")
    assert stale["status"] == "failed", "范围不可信就不该被复用"
    assert stale["error_code"] in ("scope_changed", "scope_corrupt")

    fresh = sorted(
        (item for item in batches if item["id"] != "distill_stale"),
        key=lambda item: (item["first_turn_seq"] is None, item["first_turn_seq"]))
    assert all(item["status"] == "succeeded" for item in fresh)
    assert fresh[0]["trigger_source"] == "existing_auto"
    # 阶段三均匀分批：一次 run 内串行多批，中间批自然带着"后面还有多少"
    # 的余数；run 结束时末批余数必须归零——"现有模式整批取完"指 run 级
    # 取完，不是单批吞下全部。（_batches 的 created_at 秒级精度会把同秒
    # 两批按 id 乱序，这里按覆盖位置排序。）
    assert fresh[-1]["remainder_messages"] == 0, "现有模式整批取完，没有余数"
    assert outcome.get("partial", False) is False


def test_idle_later_batch_failure_pauses_auto_and_preserves_completed_batches(client, settings, monkeypatch):
    _configure(client, 'assistant_primary')
    _configure(client, 'memory_processing', max_input_tokens=14000)
    monkeypatch.setattr(daily_model_io, '_request_model', _make_model())
    persona = _persona(client)
    conv = _conversation(client, persona['id'], distill_mode='idle')
    _chat(client, settings, conv['id'], 8, extra=2000)
    _age_anchor(settings, conv['id'], 30*60)
    import dataclasses
    enabled = dataclasses.replace(settings, distill_idle_enabled=True)
    fake = _make_model()
    state = {'distill_calls':0}
    def fail_later(profile, messages, tools=None):
        if profile.get('model') == 'test-memory_processing' and 'messages' in json.loads(messages[-1]['content']):
            state['distill_calls'] += 1
            if state['distill_calls'] >= 2:
                raise TimeoutError('later batch failed')
        return fake(profile, messages, tools)
    monkeypatch.setattr(daily_model_io, '_request_model', fail_later)
    result = scheduler.run_idle_round(enabled)
    assert result['results'][0]['status'] == 'skipped'
    batches = _batches(settings, conv['id'])
    assert any(row['status']=='succeeded' for row in batches)
    assert any(row['status']=='failed' for row in batches)
    assert _conversation_row(settings, conv['id'])['distill_auto_paused'] == 1


def test_stale_failed_scope_already_committed_moves_aside_and_distills_new(client, settings, monkeypatch):
    """失败行残留且原范围已被其他批次提交时：作废失败行，继续整理新原文。

    线上 2026-12-14 手动整理失效回归：中午自动整理失败（model_failed）后，
    同范围的重试已成功提交，失败行残留；此后每次手动点击都在恢复入口
    短路返回 already_committed，新原文永远轮不到整理。
    """
    _configure(client, "assistant_primary")
    _configure(client, "memory_processing")
    monkeypatch.setattr(daily_model_io, "_request_model", _make_model())
    persona = _persona(client)
    conv = _conversation(client, persona["id"], distill_mode="manual")
    _chat(client, settings, conv["id"], 5)

    # 造现场：一次失败 + 一次同范围成功提交。
    with pytest.raises(UpstreamFailure):
        dd.run_distillation(settings, conv["id"], request_model=_make_model(fail_distill=True),
                            intent="manual")
    outcome = _run_manual(settings, conv["id"])
    assert outcome["status"] == "succeeded"
    committed = next(b for b in _batches(settings, conv["id"]) if b["status"] == "succeeded")

    # 复制一条同 digest 的失败行，模拟生产事故残留。
    conn = connect(settings.db_path)
    try:
        row = dict(conn.execute("SELECT * FROM daily_distillations WHERE id=?",
                                (committed["id"],)).fetchone())
        row.update({"id": "distill_stale_residual", "status": "failed",
                    "error_code": "model_failed", "trigger_source": "existing_auto"})
        cols = ", ".join(row.keys())
        marks = ", ".join("?" for _ in row)
        with tx(conn):
            conn.execute(f"INSERT INTO daily_distillations ({cols}) VALUES ({marks})",
                         list(row.values()))
    finally:
        conn.close()

    _chat(client, settings, conv["id"], 2, prefix="事故后新聊")
    outcome = _run_manual(settings, conv["id"])
    assert outcome["status"] == "succeeded"
    assert outcome.get("already_committed") is not True, "过期失败行不能吞掉本次点击"
    assert outcome["message_count"] == 4, "新聊的 4 条原文要被整理"
    conn = connect(settings.db_path)
    try:
        stale = dict(conn.execute(
            "SELECT status,error_code FROM daily_distillations WHERE id='distill_stale_residual'"
        ).fetchone())
    finally:
        conn.close()
    assert stale["status"] == "failed" and stale["error_code"] == "scope_superseded",         "失败行标记作废，不再被恢复"
