"""批次蒸馏（T0 → 批次 T1 → 上下文替换）的端到端行为。

全部用可控 fake 模型验证编排逻辑；不调用真实模型。
"""

from __future__ import annotations

import json
import sqlite3

import pytest

from app.db import connect, tx
from app.errors import Conflict, UpstreamFailure
from app.services import daily as daily_svc
from app.services import daily_distillation as dd
from app.services import daily_memories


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
            calls.append({"role": profile.get("role"), "system": system, "messages": messages})
        if "记忆蒸馏器" in system:
            if fail_distill:
                raise TimeoutError("provider unavailable")
            payload = json.loads(messages[1]["content"])
            count = len(payload["messages"])
            return {"content": json.dumps({
                "title": f"蒸馏记忆（{count} 条）",
                "content": f"本批蒸馏覆盖 {count} 条原文；用户与 AI 就测试内容交换了意见。",
            }, ensure_ascii=False)}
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
        if "记忆蒸馏器" not in call["system"]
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
    monkeypatch.setattr(daily_svc, "_request_model", _make_model(calls=calls))
    persona = _persona(client)
    conv = _conversation(client, persona["id"])
    for index in range(75):
        assert _send(client, conv["id"], f"msg-{index:02d}", key=f"key-idx-{index:02d}").status_code == 200
    response = _send(client, conv["id"], "msg-75", key="key-idx-75")
    assert response.status_code == 409
    conn = connect(settings.db_path)
    try:
        state = dd.pending_state(conn, conv["id"], 40)
    finally:
        conn.close()
    pending_count, retained_count = len(state["pending"]), len(state["retained"])
    assert pending_count + retained_count == 150
    assert pending_count > retained_count > 0
    result = client.post(f"/api/daily/conversations/{conv['id']}/distillations").json()
    assert result["status"] == "succeeded" and result["message_count"] == pending_count
    memory = daily_memories.read_memory(settings, result["memory_id"])
    assert len(memory["sources"]) == pending_count
    assert _send(client, conv["id"], "msg-75", key="key-idx-75").status_code == 200
    chat = _chat_calls(calls)[-1]
    assert len(_chat_history(chat["messages"])) == retained_count + 1
    assert "蒸馏记忆" in chat["messages"][0]["content"]
    for index in range(76, 81):
        assert _send(client, conv["id"], f"msg-{index:02d}", key=f"key-idx-{index:02d}").status_code == 200
    assert len(_chat_history(_chat_calls(calls)[-1]["messages"])) == retained_count + 11
    status = client.get(f"/api/daily/conversations/{conv['id']}/distillations/latest").json()
    assert not status["triggered"]


def test_soft_token_limit_notifies_without_blocking(client, settings, monkeypatch):
    _configure(client, "assistant_primary", max_input_tokens=200000)
    _configure(client, "memory_processing")
    monkeypatch.setattr(daily_svc, "_request_model", _make_model())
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
    monkeypatch.setattr(daily_svc, "_request_model", _make_model())
    persona = _persona(client)
    conv = _conversation(client, persona["id"])
    # 前置修正 v2：保留端按条数。把保留数压到 10，25 个回合里才有足够的
    # 待蒸范围切成多批（默认 40 会把 50 条几乎全部留在保留端）。
    patch = client.patch(f"/api/daily/conversations/{conv['id']}", json={"retain_count": 10})
    assert patch.status_code == 200, patch.text
    for index in range(25):
        response = _send(client, conv["id"], "字" * 19000, key=f"large-token-{index:02d}", skip=True)
        assert response.status_code == 200, response.text
    response = client.post(f"/api/daily/conversations/{conv['id']}/distillations", json={"intent":"manual"})
    assert response.status_code == 200, response.text
    assert len(response.json()["batches"]) > 1
    messages = client.get(f"/api/daily/conversations/{conv['id']}/messages").json()["messages"]
    assert len(messages) == 50
    assert all(m["content"] == "字" * 19000 for m in messages if m["role"] == "user")


def test_distillation_input_excludes_recall_and_cognition(client, settings, monkeypatch):
    """蒸馏材料只有本批 T0 原文：召回内容、人格设定、旧记忆都不进材料。"""
    _configure(client, "assistant_primary")
    _configure(client, "memory_processing")
    calls: list[dict] = []
    monkeypatch.setattr(daily_svc, "_request_model", _make_model(recall=True, calls=calls))
    persona = _persona(client, label="边界测试人格")
    conv = _conversation(client, persona["id"])

    # 在另一个会话造真实来源消息，再据此建一条旧 T1（event 类，召回候选池成员）。
    seed_conv = _conversation(client, persona["id"])
    response = _send(client, seed_conv["id"], "这是构建旧记忆用的种子消息", key="key-seed")
    assert response.status_code == 200, response.text
    seeded = client.get(f"/api/daily/conversations/{seed_conv['id']}/messages").json()["messages"]
    # 必须是 batch：v2 召回池只收批次 T1 与主题摘要，event 类不进（docs/26 §一）。
    daily_memories.create_memory(
        settings, persona["id"], "旧记忆标题XYZ", "旧记忆正文QWERTY。",
        [{"kind": "user", "id": seeded[0]["id"]}], "legacy-key-0001",
        memory_kind="batch",
    )

    # 人格设定也要有标记内容：它属于系统提示词/认知层，不许出现在蒸馏材料里。
    response = client.patch(
        f"/api/daily/personas/{persona['id']}",
        json={"ai_persona": "人格设定标记 PERSONA_MARKER"},
    )
    assert response.status_code == 200, response.text

    # 28 轮长消息 = 56 条；保留 40 → pending 16 条（152024 字）越过字符软上限。
    for index in range(28):
        response = _send(
            client, conv["id"], "边界材料" + "字" * 18996, key=f"key-long-{index:02d}"
        )
        assert response.status_code == 200, (index, response.text)

    response = client.post(f"/api/daily/conversations/{conv['id']}/distillations", json={"intent":"manual"})
    assert response.status_code == 200, response.text

    distill_calls = [call for call in calls if "记忆蒸馏器" in call["system"]]
    assert len(distill_calls) >= 1
    material_text = distill_calls[0]["messages"][1]["content"]
    assert "旧记忆标题XYZ" not in material_text, "召回候选不能进入蒸馏材料"
    assert "旧记忆正文QWERTY" not in material_text
    assert "PERSONA_MARKER" not in material_text, "人格设定（系统提示词）不能进入蒸馏材料"

    # 蒸馏后再聊一轮：召回端旧 T1 仍是候选；最新批次 T1 被排除（已固定注入）。
    # 这句话必须和旧记忆有词面交集：v2 关键词路只收有分候选，没有 embedding 档案
    # 时零词面重叠就是零候选——那不是"没召回"，是"没东西可召"。
    response = _send(client, conv["id"], "还记得旧记忆标题XYZ吗", key="key-after-distill")
    assert response.status_code == 200, response.text
    rerank_calls = [call for call in calls if "重排器" in call["system"]]
    assert rerank_calls, "本测试召回路由为 true，必须发生重排"
    rerank_text = json.dumps(rerank_calls[-1]["messages"], ensure_ascii=False)
    assert "旧记忆标题XYZ" in rerank_text, "旧 T1 退出注入后仍可召回"
    assert response.status_code == 200  # 早批 T1 可召回，只有最新批次排除。


def test_model_failure_keeps_state_then_retry_is_idempotent(client, settings, monkeypatch):
    """蒸馏失败：批次 failed、原文与进度不动；重试成功且只产出一份 T1。

    本测试考失败重试的幂等，不考分批：每条压在单批目标（30000 tokens）
    之内，保证重试成功时恰好一份 T1（阶段三均匀分批下 1000 字 × 75 条
    会切两批）。
    """
    _configure(client, "assistant_primary")
    _configure(client, "memory_processing")
    calls: list[dict] = []
    monkeypatch.setattr(daily_svc, "_request_model", _make_model(calls=calls))
    persona = _persona(client)
    conv = _conversation(client, persona["id"])
    long_text = "字" * 400

    for index in range(75):
        response = _send(client, conv["id"], f"{long_text}-{index:02d}", key=f"key-idx-{index:02d}")
        assert response.status_code == 200, (index, response.text)

    # 让蒸馏模型持续失败（自动重试一次后仍失败）。
    monkeypatch.setattr(daily_svc, "_request_model", _make_model(fail_distill=True))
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
    monkeypatch.setattr(daily_svc, "_request_model", _make_model(calls=calls))
    response = client.post(f"/api/daily/conversations/{conv['id']}/distillations")
    assert response.status_code == 200, response.text
    first = response.json()
    assert first["status"] == "succeeded" and first["memory_id"]

    response = client.post(f"/api/daily/conversations/{conv['id']}/distillations")
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "not_needed", "进度推进后同一范围不再触发"

    memories = client.get(f"/api/daily/personas/{persona['id']}/memories").json()["memories"]
    batch_memories = [item for item in memories if item.get("memory_kind") == "batch"]
    assert len(batch_memories) == 1, "同一范围的重试不得重复成卡"


def test_lock_blocks_concurrent_send_and_recovers_after_expiry(client, settings, monkeypatch):
    """蒸馏锁：整理期间同会话写入被明确挡回；锁过期可恢复；不整半轮。"""
    _configure(client, "assistant_primary")
    _configure(client, "memory_processing")
    monkeypatch.setattr(daily_svc, "_request_model", _make_model())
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
    for index in range(75):
        response = _send(
            client, conv["id"], f"{long_text}-{index:02d}", key=f"key-lng-{index:02d}", skip=True
        )
        assert response.status_code == 200, (index, response.text)
    response = client.post(f"/api/daily/conversations/{conv['id']}/distillations")
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "succeeded"

    detail = client.get(f"/api/daily/conversations/{conv['id']}").json()
    assert detail["distill_status"] is None, "完成后锁必须释放"


# ── 验收故障路径（2026-11-02 复验提出的五项）──────────────────────────


def _setup_turns(client, settings, monkeypatch, conv: dict, turns: int = 75) -> None:
    _configure(client, "assistant_primary")
    _configure(client, "memory_processing")
    monkeypatch.setattr(daily_svc, "_request_model", _make_model())
    for index in range(turns):
        response = _send(client, conv["id"], f"message {index}", key=f"key-idx-{index:04d}")
        assert response.status_code == 200, (index, response.text)


def test_stale_worker_cannot_commit_after_losing_lease(client, settings, monkeypatch):
    """旧执行者租约过期且被接管后，不能再保存结果（提交按持有者身份核验）。"""
    persona = _persona(client)
    conv = _conversation(client, persona["id"])
    _setup_turns(client, settings, monkeypatch, conv)

    def old_worker(profile, messages):
        # 旧任务执行中：租约过期、保留配置改变，另一个任务接管并完成。
        conn = connect(settings.db_path)
        try:
            with tx(conn):
                conn.execute(
                    "UPDATE daily_conversations SET distill_expires_at='2000-01-01T00:00:00Z', "
                    "retain_count=20 WHERE id=?", (conv["id"],),
                )
        finally:
            conn.close()
        result = dd.run_distillation(settings, conv["id"], request_model=_make_model())
        assert result["status"] == "succeeded"
        return _make_model()(profile, messages)

    dd.run_distillation(settings, conv["id"], request_model=old_worker)

    conn = connect(settings.db_path)
    try:
        succeeded = conn.execute(
            "SELECT message_count, status FROM daily_distillations WHERE status='succeeded'"
        ).fetchall()
        batches = conn.execute("SELECT id, status FROM daily_distillations").fetchall()
        memories = conn.execute(
            "SELECT COUNT(*) FROM daily_memories WHERE memory_kind='batch'"
        ).fetchone()[0]
        lock = conn.execute(
            "SELECT distill_status, distill_owner FROM daily_conversations WHERE id=?", (conv["id"],)
        ).fetchone()
    finally:
        conn.close()
    assert len(succeeded) == 1, f"出现了多份成功批次：{[dict(r) for r in succeeded]}"
    assert len(batches) == 1, f"接管必须复用已冻结批次，不得新建重叠批次：{[dict(r) for r in batches]}"
    assert memories == 1
    assert lock["distill_status"] is None and lock["distill_owner"] is None


def test_staged_result_recovery_skips_model(client, settings, monkeypatch):
    """模型产物已暂存、T1 保存失败后：恢复直接用暂存结果；模型不可用也能完成。"""
    persona = _persona(client)
    conv = _conversation(client, persona["id"])
    _setup_turns(client, settings, monkeypatch, conv)

    original_create = daily_memories.create_memory

    def fail_create(*args, **kwargs):
        raise OSError("simulated file write failure")

    monkeypatch.setattr(daily_memories, "create_memory", fail_create)
    with pytest.raises(OSError):
        dd.run_distillation(settings, conv["id"], request_model=_make_model())

    conn = connect(settings.db_path)
    try:
        batch = conn.execute(
            "SELECT status, error_code, result_body FROM daily_distillations"
        ).fetchone()
        lock = conn.execute(
            "SELECT distill_status FROM daily_conversations WHERE id=?", (conv["id"],)
        ).fetchone()
    finally:
        conn.close()
    assert batch["status"] == "staged" and batch["result_body"], dict(batch)
    assert lock["distill_status"] is None, "提交失败必须进入可恢复状态并放锁，不能卡死会话"

    monkeypatch.setattr(daily_memories, "create_memory", original_create)
    model_calls: list[int] = []

    def unavailable(profile, messages, tools=None):
        model_calls.append(1)
        raise TimeoutError("provider offline")

    result = dd.run_distillation(settings, conv["id"], request_model=unavailable)
    assert result["status"] == "succeeded" and result["memory_id"]
    assert model_calls == [], "已暂存产物必须直接恢复保存，不得重新调用模型"

    conn = connect(settings.db_path)
    try:
        count = conn.execute(
            "SELECT COUNT(*) FROM daily_memories WHERE memory_kind='batch'"
        ).fetchone()[0]
    finally:
        conn.close()
    assert count == 1, "恢复重试不得重复成卡"


def test_recovery_uses_frozen_scope_not_current_config(client, settings, monkeypatch):
    """恢复遵守冻结范围：接管过期任务时按冻结范围继续，不按新配置重新选材。"""
    persona = _persona(client)
    conv = _conversation(client, persona["id"])
    _setup_turns(client, settings, monkeypatch, conv)
    frozen_conn = connect(settings.db_path)
    try:
        expected_count = len(dd.pending_state(frozen_conn, conv["id"], 40)["pending"])
    finally:
        frozen_conn.close()

    def crash_then_expire(profile, messages):
        conn = connect(settings.db_path)
        try:
            with tx(conn):
                conn.execute(
                    "UPDATE daily_conversations SET distill_expires_at='2000-01-01T00:00:00Z', "
                    "retain_count=20 WHERE id=?", (conv["id"],),
                )
        finally:
            conn.close()
        raise TimeoutError("worker crashed mid-flight")

    with pytest.raises(UpstreamFailure):
        dd.run_distillation(settings, conv["id"], request_model=crash_then_expire)

    # 模拟"崩溃的执行者没来得及标记失败"：批次停留 running、锁已过期。
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conn.execute(
                "UPDATE daily_distillations SET status='running', error_code=NULL "
                "WHERE conversation_id=?", (conv["id"],),
            )
    finally:
        conn.close()

    calls: list[dict] = []
    result = dd.run_distillation(settings, conv["id"], request_model=_make_model(calls=calls))
    assert result["status"] == "succeeded"
    distill_calls = [call for call in calls if "记忆蒸馏器" in call["system"]]
    assert len(distill_calls) == 1
    payload = json.loads(distill_calls[0]["messages"][1]["content"])
    contents = [item["content"] for item in payload["messages"]]
    assert len(contents) == expected_count, f"恢复必须使用冻结的 150 条范围，实际 {len(contents)} 条"
    assert contents[0] == "message 0", "恢复按冻结范围选材，而不是按新配置（保留 20 → 170 条）重选"

    conn = connect(settings.db_path)
    try:
        succeeded = conn.execute(
            "SELECT COUNT(*) FROM daily_distillations WHERE status='succeeded'"
        ).fetchone()[0]
    finally:
        conn.close()
    assert succeeded == 1


def test_latest_t1_unreadable_blocks_send(client, settings, monkeypatch):
    """最新 T1 读取失败：阻止发送并标记 turn，绝不静默丢上下文。"""
    persona = _persona(client)
    conv = _conversation(client, persona["id"])
    _setup_turns(client, settings, monkeypatch, conv)
    result = dd.run_distillation(settings, conv["id"], request_model=_make_model())
    memory_id = result["memory_id"]

    original_read = daily_memories.read_memory

    def unreadable(settings_arg, mid):
        if mid == memory_id:
            raise OSError("simulated missing summary file")
        return original_read(settings_arg, mid)

    monkeypatch.setattr(daily_memories, "read_memory", unreadable)
    calls: list[dict] = []
    monkeypatch.setattr(daily_svc, "_request_model", _make_model(calls=calls))
    response = _send(client, conv["id"], "continue", key="key-idx-after-t1")
    assert response.status_code == 503, response.text

    conn = connect(settings.db_path)
    try:
        turn = conn.execute(
            "SELECT status, error_code FROM daily_turns WHERE conversation_id=? "
            "ORDER BY seq DESC LIMIT 1", (conv["id"],),
        ).fetchone()
    finally:
        conn.close()
    assert turn["status"] == "failed" and turn["error_code"] == "latest_t1_unreadable"
    assert _chat_calls(calls) == [], "上下文不完整时不得调用聊天模型"


def test_deleted_latest_t1_restores_source_messages(client, settings, monkeypatch):
    """用户删除最新批次 T1：其覆盖的原文回到未蒸馏池，上下文不缺。"""
    persona = _persona(client)
    conv = _conversation(client, persona["id"])
    _setup_turns(client, settings, monkeypatch, conv)
    result = dd.run_distillation(settings, conv["id"], request_model=_make_model())

    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conn.execute("UPDATE daily_memories SET status='deleted' WHERE id=?", (result["memory_id"],))
    finally:
        conn.close()

    # 删除后 150 条原文全部回到待蒸馏端：普通发送被 409 挡回要求重新整理。
    response = _send(client, conv["id"], "继续", key="key-idx-after-del")
    assert response.status_code == 409, response.text
    assert response.json()["error"]["code"] == "distillation_required"

    # skip 继续聊天时：完整原文上下文（190 条）注入，不缺任何一段。
    calls: list[dict] = []
    monkeypatch.setattr(daily_svc, "_request_model", _make_model(calls=calls))
    response = _send(client, conv["id"], "继续", key="key-idx-after-del-2", skip=True)
    assert response.status_code == 200, response.text
    chat = _chat_calls(calls)[-1]
    history = _chat_history(chat["messages"])
    assert any(item["content"].split("［时间信息结束］\n\n", 1)[-1] == "message 0" for item in history), "T1 被删后原文必须回到上下文"
    assert "蒸馏记忆" not in chat["messages"][0]["content"]


def test_context_budget_blocks_send_and_skip(client, settings, monkeypatch):
    """完整上下文超模型输入预算：413 明确报错；skip 不跳过预算；调大容量后恢复。"""
    persona = _persona(client)
    conv = _conversation(client, persona["id"])
    _configure(client, "assistant_primary", max_input_tokens=200000)
    _configure(client, "memory_processing")
    monkeypatch.setattr(daily_svc, "_request_model", _make_model())
    original_estimator = daily_svc._payload_tokens
    monkeypatch.setattr(daily_svc, "_payload_tokens", lambda *a, **k: 180000)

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
    monkeypatch.setattr(daily_svc, "_payload_tokens", original_estimator)
    response = _send(client, conv["id"], "你好", key="key-idx-bud-03")
    assert response.status_code == 200, response.text


# ── 复验二轮：恢复路径的三个缺口 ────────────────────────────


def test_deleted_t1_is_rebuilt_not_reported_as_succeeded(client, settings, monkeypatch):
    """T1 被删除后重新整理必须真的重建，不能拿旧批次的成功状态糊弄。

    覆盖计算早已排除已删除记忆，但幂等查询没有：重试会返回 succeeded 并指向
    一条已删除的记忆，而 150 条原文永远停在待蒸池。
    """
    persona = _persona(client)
    conv = _conversation(client, persona["id"])
    _setup_turns(client, settings, monkeypatch, conv)
    first = dd.run_distillation(settings, conv["id"], request_model=_make_model())

    impact = daily_memories.deletion_impact(settings, "memory", first["memory_id"])
    daily_memories.delete_memory(settings, first["memory_id"], impact["plan_digest"])

    second = dd.run_distillation(settings, conv["id"], request_model=_make_model())
    assert second["status"] == "succeeded"
    assert second["memory_id"] != first["memory_id"], "重建必须产出新的 T1，不能复用已删除的记录"

    conn = connect(settings.db_path)
    try:
        rebuilt = conn.execute(
            "SELECT status FROM daily_memories WHERE id=?", (second["memory_id"],)
        ).fetchone()
        stale = conn.execute(
            "SELECT status, error_code FROM daily_distillations WHERE id=?", (first["batch_id"],)
        ).fetchone()
        state = dd.pending_state(conn, conv["id"], 40)
    finally:
        conn.close()
    assert rebuilt["status"] == "active"
    assert stale["status"] == "failed" and stale["error_code"] == "t1_invalidated", \
        "T1 已失效的旧批次必须退出成功态，否则唯一索引挡住重建"
    assert not state["triggered"], "重建成功后这 150 条原文必须已被覆盖"


def test_expired_lease_saves_generated_result(client, settings, monkeypatch):
    """租约过期但无人接管：产物必须真的保存，恢复时不再调模型。"""
    persona = _persona(client)
    conv = _conversation(client, persona["id"])
    _setup_turns(client, settings, monkeypatch, conv)

    def slow_model(profile, messages):
        conn = connect(settings.db_path)
        try:
            with tx(conn):
                conn.execute(
                    "UPDATE daily_conversations SET distill_expires_at='2000-01-01T00:00:00Z' "
                    "WHERE id=?", (conv["id"],),
                )
        finally:
            conn.close()
        return _make_model()(profile, messages)

    with pytest.raises(Conflict):
        dd.run_distillation(settings, conv["id"], request_model=slow_model)

    conn = connect(settings.db_path)
    try:
        batch = conn.execute("SELECT * FROM daily_distillations").fetchone()
    finally:
        conn.close()
    assert batch["status"] == "staged"
    assert batch["error_code"] == "lease_expired"
    assert batch["result_body"], "租约过期但无人接管时，刚生成的结果必须落库，不能只改状态"

    calls: list[dict] = []
    result = dd.run_distillation(settings, conv["id"], request_model=_make_model(calls=calls))
    assert result["status"] == "succeeded"
    assert [call for call in calls if "记忆蒸馏器" in call["system"]] == [], \
        "有暂存产物时恢复不得重复调用模型"


def test_taken_over_batch_is_not_overwritten_by_old_worker(client, settings, monkeypatch):
    """已被新持有者接管：旧执行者不能写状态，也不能写结果。"""
    persona = _persona(client)
    conv = _conversation(client, persona["id"])
    _setup_turns(client, settings, monkeypatch, conv)

    def old_worker(profile, messages):
        conn = connect(settings.db_path)
        try:
            with tx(conn):
                conn.execute(
                    "UPDATE daily_conversations SET distill_expires_at='2000-01-01T00:00:00Z' "
                    "WHERE id=?", (conv["id"],),
                )
                conn.execute(
                    "UPDATE daily_distillations SET owner_token='someone-else' WHERE status='running'"
                )
        finally:
            conn.close()
        return _make_model()(profile, messages)

    with pytest.raises(Conflict):
        dd.run_distillation(settings, conv["id"], request_model=old_worker)

    conn = connect(settings.db_path)
    try:
        batch = conn.execute("SELECT * FROM daily_distillations").fetchone()
    finally:
        conn.close()
    assert batch["status"] == "running", "接管者的批次状态不得被旧执行者改动"
    assert batch["result_body"] is None, "接管后旧执行者的产物不得写入"


def test_publish_holds_write_lock_so_save_cannot_be_interleaved(client, settings, monkeypatch):
    """发布事务期间外部写入拿不到写锁：接管插不进"核验"与"记忆可见"之间。"""
    persona = _persona(client)
    conv = _conversation(client, persona["id"])
    _setup_turns(client, settings, monkeypatch, conv)

    original_create = daily_memories.create_memory
    attempts: list[str] = []

    def create_with_racing_takeover(*args, **kwargs):
        # 记忆正在保存的这一刻，另一个执行者试图抢走处理权。
        conn = connect(settings.db_path)
        try:
            conn.execute("PRAGMA busy_timeout = 0")
            try:
                conn.execute(
                    "UPDATE daily_conversations SET distill_owner='replacement' WHERE id=?",
                    (conv["id"],),
                )
                attempts.append("written")
            except sqlite3.OperationalError:
                attempts.append("blocked")
        finally:
            conn.close()
        return original_create(*args, **kwargs)

    monkeypatch.setattr(daily_memories, "create_memory", create_with_racing_takeover)
    result = dd.run_distillation(settings, conv["id"], request_model=_make_model())
    assert result["status"] == "succeeded" and result["memory_id"]
    assert attempts == ["blocked"], "保存期间必须持有写锁，外部接管不能插进来"

    conn = connect(settings.db_path)
    try:
        batch = conn.execute("SELECT * FROM daily_distillations").fetchone()
        memories = conn.execute("SELECT id,status,memory_kind FROM daily_memories").fetchall()
        lock = conn.execute(
            "SELECT distill_status,distill_owner FROM daily_conversations WHERE id=?", (conv["id"],)
        ).fetchone()
    finally:
        conn.close()
    assert batch["status"] == "succeeded" and batch["t1_memory_id"] == result["memory_id"]
    assert [dict(row) for row in memories] == [
        {"id": result["memory_id"], "status": "active", "memory_kind": "batch"}
    ], "发布成功时恰好一张可见的 batch T1，类型与可见性同时落定"
    assert lock["distill_status"] is None and lock["distill_owner"] is None

    # 同一批次再次提交（重试/重放）：幂等返回已提交结果，不产生第二张 T1。
    again = dd._commit_batch(
        settings, conv["id"], batch["id"], "another-run", [], batch["digest"],
        "重复产物", "重复正文",
    )
    assert again["status"] == "succeeded" and again["already_committed"] is True
    assert again["memory_id"] == result["memory_id"]
    assert dd.run_distillation(settings, conv["id"], request_model=_make_model())["status"] \
        == "not_needed"
    conn = connect(settings.db_path)
    try:
        count = conn.execute("SELECT COUNT(*) FROM daily_memories").fetchone()[0]
    finally:
        conn.close()
    assert count == 1


def test_takeover_before_publish_leaves_nothing_then_replacement_publishes(
    client, settings, monkeypatch,
):
    """模型返回后、发布之前被接管：旧执行者连不可见的记忆都不留，接管方产出唯一一张 T1。"""
    persona = _persona(client)
    conv = _conversation(client, persona["id"])
    _setup_turns(client, settings, monkeypatch, conv)
    real_model = _make_model()

    def model_with_takeover(profile, messages):
        conn = connect(settings.db_path)
        try:
            with tx(conn):
                conn.execute(
                    "UPDATE daily_conversations SET distill_expires_at='2000-01-01T00:00:00Z', "
                    "distill_owner='replacement' WHERE id=?", (conv["id"],),
                )
                conn.execute(
                    "UPDATE daily_distillations SET owner_token='replacement' WHERE status='running'"
                )
        finally:
            conn.close()
        return real_model(profile, messages)

    with pytest.raises(Conflict) as error:
        dd.run_distillation(settings, conv["id"], request_model=model_with_takeover)
    assert "接管" in str(error.value)

    conn = connect(settings.db_path)
    try:
        memories = conn.execute("SELECT id,status,memory_kind FROM daily_memories").fetchall()
        batch = conn.execute("SELECT * FROM daily_distillations").fetchone()
        covered = conn.execute("SELECT status FROM daily_distillations WHERE status='succeeded'").fetchall()
    finally:
        conn.close()
    assert [dict(row) for row in memories] == [], "被接管的旧执行者不得留下任何记忆（含不可见的）"
    assert batch["status"] == "running" and batch["t1_memory_id"] is None
    assert batch["result_body"] is None, "旧执行者的产物不得写进接管方的批次"
    assert covered == [], "旧执行者不得推进进度"

    # 接管方恢复：按冻结范围继续，产出唯一一张 T1。
    replacement = dd.run_distillation(settings, conv["id"], request_model=_make_model())
    assert replacement["status"] == "succeeded"

    conn = connect(settings.db_path)
    try:
        memories = conn.execute(
            "SELECT id,status,memory_kind FROM daily_memories WHERE persona_id=?", (persona["id"],)
        ).fetchall()
        batch = conn.execute("SELECT * FROM daily_distillations").fetchone()
        memory_id = conn.execute(
            "SELECT t1_memory_id FROM daily_distillations WHERE status='succeeded'"
        ).fetchone()[0]
    finally:
        conn.close()
    assert [dict(row) for row in memories] == [
        {"id": memory_id, "status": "active", "memory_kind": "batch"}
    ], f"接管方恢复后恰好一张 batch T1：{[dict(r) for r in memories]}"
    assert batch["status"] == "succeeded" and batch["t1_memory_id"] == memory_id

    # 来源正确：T1 的每一条来源正好是被冻结范围的原文。
    scope = json.loads(batch["scope_json"])["messages"]
    expected = {item["message_id"] for item in scope}
    stored = daily_memories.read_memory(settings, memory_id)
    assert len(stored["sources"]) == len(expected)
    assert {source["id"] for source in stored["sources"]} == expected

    # 同批重试仍幂等：重放提交不新增记忆、不改归属。
    replay = dd._commit_batch(
        settings, conv["id"], batch["id"], "another-run", [], batch["digest"],
        "重复产物", "重复正文",
    )
    assert replay["status"] == "succeeded" and replay["already_committed"] is True
    assert replay["memory_id"] == memory_id
    assert dd.run_distillation(settings, conv["id"], request_model=_make_model())["status"] \
        == "not_needed"
    conn = connect(settings.db_path)
    try:
        count = conn.execute("SELECT COUNT(*) FROM daily_memories").fetchone()[0]
    finally:
        conn.close()
    assert count == 1


def test_failed_publish_rolls_back_memory_and_progress(client, settings, monkeypatch):
    """发布中途失败：记忆与进度一起回滚，连不可见的半成品都不留。"""
    persona = _persona(client)
    conv = _conversation(client, persona["id"])
    _setup_turns(client, settings, monkeypatch, conv)

    original_write = daily_memories._atomic_write

    def broken_write(*args, **kwargs):
        raise OSError("simulated markdown write failure")

    monkeypatch.setattr(daily_memories, "_atomic_write", broken_write)
    with pytest.raises(OSError):
        dd.run_distillation(settings, conv["id"], request_model=_make_model())

    conn = connect(settings.db_path)
    try:
        memories = conn.execute("SELECT id,status FROM daily_memories").fetchall()
        revisions = conn.execute("SELECT id,state FROM daily_memory_revisions").fetchall()
        batch = conn.execute("SELECT * FROM daily_distillations").fetchone()
        lock = conn.execute(
            "SELECT distill_status FROM daily_conversations WHERE id=?", (conv["id"],)
        ).fetchone()
    finally:
        conn.close()
    assert [dict(row) for row in memories] == [], "发布失败必须整笔回滚，不留半成品记忆"
    assert [dict(row) for row in revisions] == []
    assert batch["status"] == "staged" and batch["result_body"], "产物进暂存，恢复不必重调模型"
    assert lock["distill_status"] is None

    monkeypatch.setattr(daily_memories, "_atomic_write", original_write)
    calls: list[dict] = []
    result = dd.run_distillation(settings, conv["id"], request_model=_make_model(calls=calls))
    assert result["status"] == "succeeded"
    assert [call for call in calls if "记忆蒸馏器" in call["system"]] == []
    conn = connect(settings.db_path)
    try:
        memories = conn.execute("SELECT id,memory_kind FROM daily_memories").fetchall()
    finally:
        conn.close()
    assert [dict(row) for row in memories] == [
        {"id": result["memory_id"], "memory_kind": "batch"}
    ]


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
    monkeypatch.setattr(daily_svc, "_request_model", _make_model(calls=calls))
    # 批 2 起，工具说明由 ToolSet 产出（guides）；超限判定仍在出站前。
    empty_toolset = daily_svc.daily_toolset.build_toolset(
        settings, persona["id"], packages=[])
    monkeypatch.setattr(
        daily_svc, "_load_external_context",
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

    monkeypatch.setattr(daily_svc, "_request_model", model)
    monkeypatch.setattr(daily_svc, "_run_memory_tool", lambda *args, **kwargs: "字" * 300000)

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
    daily_svc._assert_payload_within_budget(profile, messages, None, phase="unit")

    with pytest.raises(dd.DistillationRequired):
        daily_svc._assert_payload_within_budget(
            profile, messages, daily_svc._MEMORY_TOOLS, phase="unit-tools",
        )

    with_tool_result = messages + [
        {"role": "tool", "tool_call_id": "call-1", "content": "y" * 20000},
    ]
    with pytest.raises(dd.DistillationRequired):
        daily_svc._assert_payload_within_budget(profile, with_tool_result, None, phase="unit-result")


# ── T1 正文的人称与称呼 ─────────────────────────────────────
def test_distill_prompt_is_first_person_with_configured_address():
    """T1 正文由当前 AI 人格以第一人称写，「我」就是它自己。

    称呼只认**明确配置**的名字；默认值「所有者」是角色说明不是称呼，按未配置
    处理（写进正文会变成「所有者提到…」这种报告腔，比「你」更差）。
    """
    from types import SimpleNamespace

    assert dd.user_address(SimpleNamespace(owner_display_name="小岚")) == "小岚"
    assert dd.user_address(SimpleNamespace(owner_display_name="所有者")) == "你"
    assert dd.user_address(SimpleNamespace(owner_display_name="   ")) == "你"

    seen: dict[str, str] = {}

    def fake(_profile, messages):
        seen["system"] = messages[0]["content"]
        seen["user"] = messages[1]["content"]
        return {"content": json.dumps({"title": "t", "content": "b"}, ensure_ascii=False)}

    dd._distill_with_model(
        fake, {},
        [{"kind": "user", "content": "原话A", "chars": 3},
         {"kind": "assistant", "content": "原话B", "chars": 3}],
        "小岚",
    )
    system = seen["system"]
    assert "第一人称" in system
    assert "标为 assistant 的话是**你说的**" in system
    assert "小岚" in system
    # 点名的旁观句式必须写进禁用列表，否则模型照旧写「用户表示」。
    assert "用户表示" in system
    assert "提到了某个方案不等于它已经执行" in system
    assert "不要把它当成对话内容写进记忆" in system

    # 底层 role 标识保留，正文一个字都不改；称呼不进对话来源。
    assert json.loads(seen["user"])["messages"] == [
        {"role": "user", "content": "原话A"},
        {"role": "assistant", "content": "原话B"},
    ]
    assert "小岚" not in seen["user"]


def test_distill_prompt_falls_back_to_second_person_when_no_name():
    prompt = dd._distill_system_prompt(dd.user_address(__import__("types").SimpleNamespace(
        owner_display_name="所有者"
    )))
    assert "对方称「你」" in prompt
    assert "所有者" not in prompt
