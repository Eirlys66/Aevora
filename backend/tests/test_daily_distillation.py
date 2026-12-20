"""原子整理（T0 → 原子产物 → 上下文切换）的端到端行为。

全部用可控 fake 模型验证编排逻辑；不调用真实模型。
"""

from __future__ import annotations

from app.services import daily_chat_context
from app.services import daily_external_tools
from app.services import daily_toolset

from app.services import daily_tool_dispatch
from app.services import daily_model_io
from app.services import daily_tool_definitions

import json
import sqlite3

import pytest

from app.db import connect, tx
from distill_seed_fixtures import seed_completed_turns
from app.errors import Conflict, UpstreamFailure
from app.services import daily_distillation as dd


def _persona(client, label: str = "蒸馏测试人格"):
    response = client.post("/api/daily/personas", json={"label": label, "ai_persona": "温和、准确"})
    assert response.status_code == 201, response.text
    return response.json()


def _conversation(client, persona_id: str):
    response = client.post("/api/daily/conversations", json={"persona_id": persona_id})
    assert response.status_code == 201, response.text
    return response.json()


def _configure(client, role, max_input_tokens=None):
    body = {"base_url": "https://provider.invalid/v1", "model": f"test-{role}", "api_key": "secret"}
    if max_input_tokens is None and role == "assistant_primary":
        # 蒸馏套件不测预算；预算用例显式传小容量。
        max_input_tokens = 2_000_000
    if max_input_tokens is not None:
        body["max_input_tokens"] = max_input_tokens
    body["hard_input_tokens"] = max(900_000, int(body.get("max_input_tokens") or 200_000))
    response = client.put(f"/api/daily/model-profiles/{role}", json=body)
    assert response.status_code == 200, response.text


def _make_model(*, recall: bool = False, fail_distill: bool = False, calls: list | None = None):
    """按 system 提示词特征分发；调用记录追加进 calls 供断言。"""
    def fake(profile, messages, tools=None):
        system = messages[0]["content"] if messages else ""
        if calls is not None:
            calls.append({"role": profile.get("role"), "model":profile.get("model"), "system": system, "messages": messages})
        if profile.get("model") == "test-memory_processing":
            if fail_distill:
                raise TimeoutError("provider unavailable")
            payload = json.loads(messages[1]["content"])
            return {"content": json.dumps({"items": [{
                "domain":"life", "content":f"本批蒸馏覆盖 {len(payload['messages'])} 条原文。",
                "sources":[{"kind":"user" if m['role']=='user' else "assistant", "message_id":m['message_id']}
                           for m in payload['messages'][:8]],
                "event_date_precision":"unknown", "epistemic_status":"reported",
            }]}, ensure_ascii=False), "usage":{"prompt_tokens":100,"completion_tokens":50,"total_tokens":150}}
        if "重排器" in system:
            candidates = json.loads(messages[1]["content"])["candidates"]
            return {"content": json.dumps({
                "scores": [{"ref": index, "score": 0.99} for index, _ in enumerate(candidates, 1)]
            })}
        if "该人格过去的经历" in system:
            return {"content": json.dumps({"recall": recall})}
        return {"content": "收到。", "tool_calls": []}
    return fake


def _send(client, conversation_id: str, content: str, *, key: str, skip: bool = False):
    return client.post(
        f"/api/daily/conversations/{conversation_id}/turns",
        json={"content": content, "idempotency_key": key, "skip_distillation_check": skip},
    )


def _chat_calls(calls: list[dict]) -> list[dict]:
    """聊天主模型的调用（排除蒸馏/重排/路由等注入类提示词）。"""
    return [
        call for call in calls
        if not (call["model"] == "test-memory_processing")
        and "重排器" not in call["system"]
        and "该人格过去的经历" not in call["system"]
    ]


def _chat_history(messages: list[dict]) -> list[dict]:
    return [m for m in messages if m["role"] in {"user", "assistant"}]


def _set_lock(settings, conversation_id: str, *, expires_at: str | None, status_: str | None):
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conn.execute(
                "UPDATE daily_conversations SET distill_status=?, distill_expires_at=?, "
                "distill_batch_id=? WHERE id=?",
                (status_, expires_at, "distill-fake" if status_ else None, conversation_id),
            )
    finally:
        conn.close()


def test_retain_count_defaults_validation_and_isolation(client, settings):
    persona = _persona(client)
    conv_a = _conversation(client, persona["id"])
    conv_b = _conversation(client, persona["id"])

    detail = client.get(f"/api/daily/conversations/{conv_a['id']}").json()
    assert detail["retain_count"] is None, "默认不写值，由服务端按 40 处理"

    # 上限 500（v119 CHECK 放宽 + schemas 同步）；9/501/非整数都拒绝。
    for bad in ("9", "501", "abc", "40.5"):
        response = client.patch(
            f"/api/daily/conversations/{conv_a['id']}", json={"retain_count": bad}
        )
        assert response.status_code == 422, (bad, response.text)

    response = client.patch(f"/api/daily/conversations/{conv_a['id']}", json={"retain_count": 25})
    assert response.status_code == 200, response.text
    assert response.json()["retain_count"] == 25

    # 会话隔离：A 的配置不影响 B。
    detail_b = client.get(f"/api/daily/conversations/{conv_b['id']}").json()
    assert detail_b["retain_count"] is None

    # null 恢复默认。
    response = client.patch(f"/api/daily/conversations/{conv_a['id']}", json={"retain_count": None})
    assert response.status_code == 200 and response.json()["retain_count"] is None


def test_full_context_lifecycle_count_fallback_and_token_tail(client, settings, monkeypatch):
    _configure(client, "assistant_primary")
    _configure(client, "memory_processing")
    calls = []
    monkeypatch.setattr(daily_model_io, "_request_model", _make_model(calls=calls))
    persona = _persona(client)
    conv = _conversation(client, persona["id"])
    seed_completed_turns(settings, conv["id"], (f"msg-{index:02d}" for index in range(50)), key_prefix="key-idx")
    response = _send(client, conv["id"], "msg-50", key="key-idx-50")
    assert response.status_code == 409
    conn = connect(settings.db_path)
    try:
        state = dd.pending_state(conn, conv["id"], 40)
    finally:
        conn.close()
    pending_count, retained_count = len(state["pending"]), len(state["retained"])
    assert pending_count + retained_count == 100
    assert pending_count > retained_count > 0
    result = client.post(f"/api/daily/conversations/{conv['id']}/distillations").json()
    assert result["status"] == "succeeded" and result["message_count"] == pending_count
    assert result["output_kind"] == "atomic"
    assert sum(b["message_count"] for b in result["batches"]) == pending_count
    assert _send(client, conv["id"], "msg-50", key="key-idx-50").status_code == 200
    chat = _chat_calls(calls)[-1]
    assert len(_chat_history(chat["messages"])) == retained_count + 1
    assert "本批蒸馏覆盖" in chat["messages"][0]["content"]
    for index in range(51, 56):
        assert _send(client, conv["id"], f"msg-{index:02d}", key=f"key-idx-{index:02d}").status_code == 200
    assert len(_chat_history(_chat_calls(calls)[-1]["messages"])) == retained_count + 11
    status = client.get(f"/api/daily/conversations/{conv['id']}/distillations/latest").json()
    assert not status["triggered"]


@pytest.mark.parametrize('message_count, expected_status', [(99, 200), (100, 409)])
def test_count_threshold_checks_existing_messages_before_send(client, settings, monkeypatch, message_count, expected_status):
    """99 条仍可发送；达到 100 条在创建回合前要求整理，拒绝时零写入。"""
    from app.clock import utcnow_iso
    from memory_fixtures import _seed_turns

    _configure(client, 'assistant_primary')
    calls = []
    monkeypatch.setattr(daily_model_io, '_request_model', _make_model(calls=calls))
    persona = _persona(client)
    conv = _conversation(client, persona['id'])
    _seed_turns(settings, conv['id'], message_count // 2)
    conn = connect(settings.db_path)
    try:
        if message_count % 2:
            # 失败轮保存的用户原文同样参与未整理消息计数。
            now = utcnow_iso()
            with tx(conn):
                conn.execute(
                    "INSERT INTO daily_turns (id,conversation_id,idempotency_key,request_digest,status,"
                    "attempt_count,seq,user_message_id,created_at,updated_at) "
                    "VALUES ('boundary_failed',?,'boundary-failed','boundary','failed',1,50,'boundary_user',?,?)",
                    (conv['id'], now, now),
                )
                conn.execute(
                    "INSERT INTO daily_source_messages (id,conversation_id,turn_id,content,created_at) "
                    "VALUES ('boundary_user',?,'boundary_failed','补充一条原文',?)", (conv['id'], now),
                )
        state = dd.pending_state(conn, conv['id'], dd.DEFAULT_RETAIN_COUNT)
        assert len(state['undistilled']) == message_count
        assert state['count_triggered'] == (message_count >= 100)
        assert 40 <= len(state['retained']) <= 41  # 尾部按完整回合保留，不拆问答。
        assert not state['blocked']
        before = list(conn.iterdump())
    finally:
        conn.close()
    response = _send(client, conv['id'], '继续聊天', key='count-boundary-send')
    assert response.status_code == expected_status, response.text
    if expected_status == 409:
        assert response.json()['error']['code'] == 'distillation_required'
        assert calls == []
        conn = connect(settings.db_path)
        try:
            assert list(conn.iterdump()) == before
        finally:
            conn.close()
    else:
        assert _chat_calls(calls)


def test_soft_token_limit_notifies_without_blocking(client, settings, monkeypatch):
    _configure(client, "assistant_primary", max_input_tokens=200000)
    _configure(client, "memory_processing")
    monkeypatch.setattr(daily_model_io, "_request_model", _make_model())
    persona = _persona(client)
    conv = _conversation(client, persona["id"])
    for index in range(8):
        response = _send(client, conv["id"], "字" * 19000, key=f"soft-token-{index:02d}")
        assert response.status_code == 200, response.text
    conn = connect(settings.db_path)
    try:
        state = dd.pending_state(conn, conv["id"], 40)
    finally:
        conn.close()
    assert state["triggered"] and not state["blocked"]
    response = _send(client, conv["id"], "仍可继续", key="soft-token-continue")
    assert response.status_code == 200
    events = client.get(f"/api/daily/conversations/{conv['id']}/events").json()["events"]
    assert sum(e["type"] == "daily.context.notice" for e in events) == 1


def test_large_scope_batches_without_losing_text(client, settings, monkeypatch):
    _configure(client, "assistant_primary")
    _configure(client, "memory_processing")
    monkeypatch.setattr(daily_model_io, "_request_model", _make_model())
    persona = _persona(client)
    conv = _conversation(client, persona["id"])
    # 前置修正 v2：保留端按条数。把保留数压到 10，25 个回合里才有足够的
    # 待蒸范围切成多批（默认 40 会把 50 条几乎全部留在保留端）。
    patch = client.patch(f"/api/daily/conversations/{conv['id']}", json={"retain_count": 10})
    assert patch.status_code == 200, patch.text
    seed_completed_turns(settings, conv["id"], ("字" * 19000 for _ in range(25)), key_prefix="large-token")
    response = client.post(f"/api/daily/conversations/{conv['id']}/distillations", json={"intent":"manual"})
    assert response.status_code == 200, response.text
    assert len(response.json()["batches"]) > 1
    messages = client.get(f"/api/daily/conversations/{conv['id']}/messages").json()["messages"]
    assert len(messages) == 50
    assert all(m["content"] == "字" * 19000 for m in messages if m["role"] == "user")


def test_model_failure_keeps_state_then_retry_is_idempotent(client, settings, monkeypatch):
    """蒸馏失败：批次 failed、原文与进度不动；重试成功且只产出一份 T1。

    本测试考失败重试的幂等，不考分批：每条压在单批目标（30000 tokens）
    之内，保证重试成功时恰好一份 T1（阶段三均匀分批下 1000 字 × 75 条
    会切两批）。
    """
    _configure(client, "assistant_primary")
    _configure(client, "memory_processing")
    calls: list[dict] = []
    monkeypatch.setattr(daily_model_io, "_request_model", _make_model(calls=calls))
    persona = _persona(client)
    conv = _conversation(client, persona["id"])
    long_text = "字" * 400

    # 本用例验证 150 条冻结原文的失败恢复，直接等价种子化 75 轮已完成回合。
    seed_completed_turns(settings, conv["id"], (f"{long_text}-{index:02d}" for index in range(75)), key_prefix="key-idx")

    # 让蒸馏模型持续失败（保留原子链既有单次调用规则）。
    monkeypatch.setattr(daily_model_io, "_request_model", _make_model(fail_distill=True, calls=calls))
    response = client.post(f"/api/daily/conversations/{conv['id']}/distillations")
    assert response.status_code == 502, response.text

    status = client.get(f"/api/daily/conversations/{conv['id']}/distillations/latest").json()
    assert status["latest_batch"]["status"] == "failed"
    assert status["latest_batch"]["error_code"] == "model_failed"
    messages_now = client.get(f"/api/daily/conversations/{conv['id']}/messages").json()["messages"]
    assert len(messages_now) == 150, "失败后原文必须完整保留"

    # 失败期间上下文替换绝不发生：skip 继续聊天时 system 里没有 T1 block。
    response = _send(client, conv["id"], "先聊着", key="key-keep-chatting", skip=True)
    assert response.status_code == 200, response.text
    assert "蒸馏记忆" not in _chat_calls(calls)[-1]["messages"][0]["content"]

    # 恢复模型后重试整理：成功；同一范围只产出一份 T1。
    monkeypatch.setattr(daily_model_io, "_request_model", _make_model(calls=calls))
    response = client.post(f"/api/daily/conversations/{conv['id']}/distillations")
    assert response.status_code == 200, response.text
    first = response.json()
    assert first["status"] == "succeeded" and first["atomic_count"] >= 1

    response = client.post(f"/api/daily/conversations/{conv['id']}/distillations")
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "not_needed", "进度推进后同一范围不再触发"

    conn = connect(settings.db_path)
    try:
        counts = conn.execute("SELECT COUNT(*) FROM daily_atomic_memories WHERE persona_id=?", (persona['id'],)).fetchone()[0]
        assert counts >= 1
        assert conn.execute("SELECT COUNT(*) FROM daily_distillations WHERE persona_id=? AND status='succeeded' AND output_kind='atomic'", (persona['id'],)).fetchone()[0] == counts
    finally:
        conn.close()


def test_lock_blocks_concurrent_send_and_recovers_after_expiry(client, settings, monkeypatch):
    """蒸馏锁：整理期间同会话写入被明确挡回；锁过期可恢复；不整半轮。"""
    _configure(client, "assistant_primary")
    _configure(client, "memory_processing")
    monkeypatch.setattr(daily_model_io, "_request_model", _make_model())
    persona = _persona(client)
    conv = _conversation(client, persona["id"])
    for index in range(2):
        response = _send(client, conv["id"], f"hello-{index}", key=f"key-idx-{index}")
        assert response.status_code == 200, response.text

    # 伪造一个"回复生成中"的 pending turn：蒸馏必须拒绝，不能整理半轮。
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conn.execute(
                "INSERT INTO daily_turns (id,conversation_id,idempotency_key,request_digest,"
                "status,seq,user_message_id,created_at,updated_at) "
                "VALUES ('turn-pending-fake',?,?,?,'pending',99,'msg-fake',datetime('now'),datetime('now'))",
                (conv["id"], "pending-key-fake", "digest-fake"),
            )
            conn.execute(
                "INSERT INTO daily_source_messages (id,conversation_id,turn_id,content,created_at) "
                "VALUES ('msg-fake',?, 'turn-pending-fake','半轮消息',datetime('now'))",
                (conv["id"],),
            )
    finally:
        conn.close()
    response = client.post(f"/api/daily/conversations/{conv['id']}/distillations")
    assert response.status_code == 409, response.text
    assert "生成中" in response.json()["error"]["message"]

    # 清掉 pending turn，锁仍在租约内：同会话 send 被明确挡回（可重试状态）。
    conn = connect(settings.db_path)
    try:
        conn.execute("PRAGMA defer_foreign_keys = ON")
        with tx(conn):
            conn.execute("DELETE FROM daily_source_messages WHERE id='msg-fake'")
            conn.execute("DELETE FROM daily_turns WHERE id='turn-pending-fake'")
            conn.execute(
                "UPDATE daily_conversations SET distill_status='running', "
                "distill_expires_at='2099-01-01T00:00:00Z', distill_batch_id='distill-fake' "
                "WHERE id=?", (conv["id"],),
            )
    finally:
        conn.close()
    response = _send(client, conv["id"], "lock test", key="key-lock")
    assert response.status_code == 409, response.text
    assert "正在整理记忆" in response.json()["error"]["message"]

    # 锁过期（持有方崩溃）：可安全恢复。积累到触发条件后蒸馏正常完成。
    _set_lock(settings, conv["id"], expires_at="2000-01-01T00:00:00Z", status_="running")
    long_text = "字" * 1000
    # 首轮走真实 HTTP 确认过期锁不阻断发送，其余 74 轮直接等价种子化。
    first_resp = _send(client, conv["id"], f"{long_text}-00", key="key-lng-00", skip=True)
    assert first_resp.status_code == 200, (0, first_resp.text)
    seed_completed_turns(settings, conv["id"], (f"{long_text}-{index:02d}" for index in range(1, 75)), key_prefix="key-lng")
    response = client.post(f"/api/daily/conversations/{conv['id']}/distillations")
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "succeeded"

    detail = client.get(f"/api/daily/conversations/{conv['id']}").json()
    assert detail["distill_status"] is None, "完成后锁必须释放"


# ── 验收故障路径（2026-11-02 复验提出的五项）──────────────────────────




def test_context_budget_blocks_send_and_skip(client, settings, monkeypatch):
    """完整上下文超模型输入预算：413 明确报错；skip 不跳过预算；调大容量后恢复。"""
    persona = _persona(client)
    conv = _conversation(client, persona["id"])
    _configure(client, "assistant_primary", max_input_tokens=200000)
    _configure(client, "memory_processing")
    monkeypatch.setattr(daily_model_io, "_request_model", _make_model())
    original_estimator = daily_chat_context._payload_tokens
    monkeypatch.setattr(daily_chat_context, "_payload_tokens", lambda *a, **k: 180000)

    response = _send(client, conv["id"], "你好", key="key-idx-bud-01")
    assert response.status_code == 409, response.text
    conn = connect(settings.db_path)
    try:
        turn = conn.execute(
            "SELECT status, error_code FROM daily_turns WHERE conversation_id=? "
            "ORDER BY seq DESC LIMIT 1", (conv["id"],),
        ).fetchone()
    finally:
        conn.close()
    assert turn["status"] == "failed" and turn["error_code"] == "distillation_required"

    response = _send(client, conv["id"], "你好", key="key-idx-bud-02", skip=True)
    assert response.status_code == 409, "skip 只跳过整理触发，不跳过输入预算"

    _configure(client, "assistant_primary", max_input_tokens=2_000_000)
    monkeypatch.setattr(daily_chat_context, "_payload_tokens", original_estimator)
    response = _send(client, conv["id"], "你好", key="key-idx-bud-03")
    assert response.status_code == 200, response.text


# ── 复验二轮：恢复路径的三个缺口 ────────────────────────────


def test_oversized_external_context_blocks_send(client, settings, monkeypatch):
    """外部工具说明超固定注入上限：明确停止，不裁剪，也不照发。

    预算配置故意放大到 2,000,000：证明拦截不依赖配置值，而是注入内容本身
    有硬上限——否则这段说明能悄悄把请求顶过模型容量。
    """
    persona = _persona(client)
    conv = _conversation(client, persona["id"])
    _configure(client, "assistant_primary")
    _configure(client, "memory_processing")
    calls: list[dict] = []
    monkeypatch.setattr(daily_model_io, "_request_model", _make_model(calls=calls))
    # 批 2 起，工具说明由 ToolSet 产出（guides）；超限判定仍在出站前。
    empty_toolset = daily_toolset.build_toolset(
        settings, persona["id"], packages=[])
    monkeypatch.setattr(
        daily_external_tools, "_load_external_context",
        lambda *args, **kwargs: (empty_toolset, "external-tool-info " * 3000),
    )

    response = _send(client, conv["id"], "hello", key="key-ext-budget")
    assert response.status_code == 413, response.text
    assert calls == [], "超限的外部说明必须在出站前拦下"


def test_tool_loop_stops_when_tool_result_blows_budget(client, settings, monkeypatch):
    """工具循环中的后续请求同样核账：上一轮的工具结果会把上下文顶爆。"""
    persona = _persona(client)
    conv = _conversation(client, persona["id"])
    _configure(client, "assistant_primary", max_input_tokens=200000)
    _configure(client, "memory_processing")

    calls: list[dict] = []
    state = {"round": 0}

    def model(profile, messages, tools=None):
        calls.append({"messages": messages, "tools": tools})
        if tools and state["round"] == 0:
            state["round"] = 1
            return {"content": "", "tool_calls": [{
                "id": "call-1", "type": "function",
                "function": {"name": "list_memories", "arguments": "{}"},
            }]}
        return {"content": "不应到达这里", "tool_calls": []}

    monkeypatch.setattr(daily_model_io, "_request_model", model)
    monkeypatch.setattr(daily_tool_dispatch, "_run_memory_tool", lambda *args, **kwargs: "字" * 300000)

    response = _send(client, conv["id"], "hi", key="key-tool-loop-budget")
    assert response.status_code == 409, response.text
    assert len(calls) == 1, "第二轮超限必须在出站前拦下，不能再发一次"

    conn = connect(settings.db_path)
    try:
        turn = conn.execute(
            "SELECT status, error_code FROM daily_turns WHERE conversation_id=? "
            "ORDER BY seq DESC LIMIT 1", (conv["id"],),
        ).fetchone()
    finally:
        conn.close()
    assert turn["status"] == "failed" and turn["error_code"] == "distillation_required"


def test_payload_budget_counts_tool_definitions_and_tool_results():
    """核账口径：工具定义与已累积的工具结果都计入，不只是消息正文。"""
    profile = {"max_input_tokens": 18000}  # capacity = 16000（预留 20000 输出）
    messages = [{"role": "user", "content": "x" * 4000}]
    daily_chat_context._assert_payload_within_budget(profile, messages, None, phase="unit")

    with pytest.raises(dd.DistillationRequired):
        daily_chat_context._assert_payload_within_budget(
            profile, messages, daily_tool_definitions.MEMORY_TOOLS, phase="unit-tools",
        )

    with_tool_result = messages + [
        {"role": "tool", "tool_call_id": "call-1", "content": "y" * 20000},
    ]
    with pytest.raises(dd.DistillationRequired):
        daily_chat_context._assert_payload_within_budget(profile, with_tool_result, None, phase="unit-result")


# ── T1 正文的人称与称呼 ─────────────────────────────────────
