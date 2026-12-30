"""回合上下文记录层：落库、读取、哈希校验、call_id 配对与工具循环集成。"""

from __future__ import annotations

import json

import pytest

from app.services import daily_model_io
from app.db import connect, tx
from app.services import daily_turn_context


# ── 单元：record / load / 配对 ──────────────────────────────────


def _setup_attempt(settings, tmp_data: bool = True):
    """建 persona/conversation/turn/attempt 骨架，返回 (conn, turn_id, attempt_id)。"""
    conn = connect(settings.db_path)
    with tx(conn):
        conn.execute(
            "INSERT INTO daily_personas (id,label,created_at,updated_at) "
            "VALUES ('p1','测试人格',datetime('now'),datetime('now'))"
        )
        conn.execute(
            "INSERT INTO daily_conversations (id,persona_id,title,created_at,updated_at) "
            "VALUES ('c1','p1','会话',datetime('now'),datetime('now'))"
        )
        conn.execute(
            "INSERT INTO daily_turns (id,conversation_id,idempotency_key,request_digest,"
            "status,user_message_id,created_at,updated_at) "
            "VALUES ('t1','c1','key-00000001','d','completed','m1',datetime('now'),datetime('now'))"
        )
        conn.execute(
            "INSERT INTO daily_source_messages (id,conversation_id,turn_id,content,created_at) "
            "VALUES ('m1','c1','t1','消息',datetime('now'))"
        )
        conn.execute(
            "INSERT INTO daily_turn_attempts (id,turn_id,attempt_no,status,created_at) "
            "VALUES ('a1','t1',1,'completed',datetime('now'))"
        )
    return conn


def test_record_and_load_roundtrip_with_hash(client, settings):
    conn = _setup_attempt(settings)
    try:
        daily_turn_context.record_item(
            conn, turn_id="t1", attempt_id="a1", ordinal=0, kind="recalled_memory",
            payload={"keys": [["batch", "m1", "r1", 1]], "content": "段落"},
            trust_class="recalled_background", material_role="memory_background",
            source_kind="batch", entity_id="m1", revision_id="r1", paragraph_no=1,
            sent_at="2026-11-08T00:00:00",
        )
        items = daily_turn_context.load_items(conn, "t1")
        assert len(items) == 1
        assert items[0]["payload"]["content"] == "段落"
        assert items[0]["sent_at"] == "2026-11-08T00:00:00"

        # 篡改 payload_json → 哈希不符 → 读取时丢弃
        conn.execute(
            "UPDATE daily_turn_context_items SET payload_json='{\"tampered\":1}' "
            "WHERE turn_id='t1'")
        assert daily_turn_context.load_items(conn, "t1") == []
    finally:
        conn.close()


def test_load_items_skips_failed_attempts(client, settings):
    conn = _setup_attempt(settings)
    try:
        with tx(conn):
            conn.execute(
                "INSERT INTO daily_turn_attempts (id,turn_id,attempt_no,status,created_at) "
                "VALUES ('a2','t1',2,'failed',datetime('now'))"
            )
            daily_turn_context.record_item(
                conn, turn_id="t1", attempt_id="a2", ordinal=0, kind="recalled_memory",
                payload={"content": "失败尝试的背景"}, trust_class="recalled_background",
                material_role="memory_background",
            )
            daily_turn_context.record_item(
                conn, turn_id="t1", attempt_id="a1", ordinal=0, kind="recalled_memory",
                payload={"content": "成功尝试的背景"}, trust_class="recalled_background",
                material_role="memory_background",
            )
        # 默认只取成功 attempt
        items = daily_turn_context.load_items(conn, "t1")
        assert [i["payload"]["content"] for i in items] == ["成功尝试的背景"]
        # 显式指定 attempt 才能读到失败尝试
        items = daily_turn_context.load_items(conn, "t1", attempt_id="a2")
        assert len(items) == 1
    finally:
        conn.close()


def test_assert_calls_paired():
    ok = [
        {"role": "user", "content": "问"},
        {"role": "assistant", "content": None,
         "tool_calls": [{"id": "c1", "type": "function",
                         "function": {"name": "t", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "c1", "content": "果"},
        {"role": "assistant", "content": "答"},
    ]
    daily_turn_context.assert_calls_paired(ok)

    # 孤立结果
    with pytest.raises(daily_turn_context.ToolTranscriptError):
        daily_turn_context.assert_calls_paired([
            {"role": "tool", "tool_call_id": "cx", "content": "果"},
        ])
    # 未闭合调用
    with pytest.raises(daily_turn_context.ToolTranscriptError):
        daily_turn_context.assert_calls_paired([
            {"role": "assistant", "content": None,
             "tool_calls": [{"id": "c2", "type": "function",
                             "function": {"name": "t", "arguments": "{}"}}]},
            {"role": "assistant", "content": "答"},
        ])


# ── 集成：工具循环落库 ──────────────────────────────────────────


def _persona_and_conversation(client):
    persona = client.post(
        "/api/daily/personas", json={"label": "工具人格", "ai_persona": "准确"},
    ).json()
    conversation = client.post(
        "/api/daily/conversations", json={"persona_id": persona["id"]},
    ).json()
    return persona, conversation


def test_tool_transcript_persisted_and_paired(client, settings, monkeypatch):
    persona, conversation = _persona_and_conversation(client)
    client.put(
        "/api/daily/model-profiles/assistant_primary",
        json={"base_url": "https://provider.invalid/v1", "model": "test-model",
              "api_key": "k"},
    )
    calls = [
        {"id": "call-1", "type": "function",
         "function": {"name": "browse_memory_directory", "arguments": "{}"}},
    ]
    seen_messages = []

    def fake_model(profile, messages, tools=None):
        seen_messages.append([dict(m) for m in messages])
        if calls:
            return {"content": "", "tool_calls": [calls.pop(0)]}
        return {"content": "工具后的回答", "tool_calls": []}

    monkeypatch.setattr(daily_model_io, "_request_model", fake_model)

    turn = client.post(
        f"/api/daily/conversations/{conversation['id']}/turns",
        json={"content": "查一下记忆目录", "idempotency_key": "toolturn-0000001"},
    )
    assert turn.status_code == 200, turn.text

    conn = connect(settings.db_path)
    try:
        rows = conn.execute(
            "SELECT kind, payload_json, call_id, trust_class FROM daily_turn_context_items "
            "WHERE turn_id=? ORDER BY ordinal",
            (turn.json()["turn"]["id"],),
        ).fetchall()
    finally:
        conn.close()
    kinds = [r["kind"] for r in rows]
    assert "tool_call_batch" in kinds and "tool_result" in kinds
    batch = next(r for r in rows if r["kind"] == "tool_call_batch")
    result = next(r for r in rows if r["kind"] == "tool_result")
    payload = json.loads(batch["payload_json"])
    assert payload["tool_calls"][0]["id"] == "call-1"
    assert result["call_id"] == "call-1"
    assert json.loads(result["payload_json"])["tool_call_id"] == "call-1"
    # 第二轮出站请求包含合法配对（assistant tool_calls + tool result）
    second = seen_messages[1]
    assert any(m.get("tool_calls") for m in second)
    assert any(m.get("role") == "tool" for m in second)


@pytest.mark.parametrize("kind", ["natural", "silent", "user"])
def test_tool_history_on_followup(client, monkeypatch, kind):
    from app.services.daily_autonomy_wake import NO_ACTION_MARKER

    spoken = kind != "silent"
    persona, conv = _persona_and_conversation(client)
    base = f"/api/daily/conversations/{conv['id']}"
    client.put("/api/daily/autonomy/settings", params={"persona_id": persona["id"]},
               json={"quiet_hours_enabled": False})
    client.put("/api/daily/model-profiles/assistant_primary",
               json={"base_url": "https://provider.invalid/v1", "model": "test-model", "api_key": "k"})
    requests = []

    def model(profile, messages, tools=None, **kwargs):
        requests.append([dict(m) for m in messages])
        if len(requests) == 1:
            return {"content": "", "tool_calls": [{"id": "wake-call", "type": "function",
                    "function": {"name": "browse_memory_directory", "arguments": "{}"}}]}
        if len(requests) == 2:
            return {"content": "刚看了目录" if spoken else NO_ACTION_MARKER, "tool_calls": []}
        return {"content": "收到", "tool_calls": []}

    monkeypatch.setattr(daily_model_io, "_request_model", model)
    if kind == "user":
        first = client.post(base + "/turns", json={"content": "查看目录", "idempotency_key": "history-user-01"})
    else:
        first = client.post(base + "/wake", json={"source": "natural", "idempotency_key": "history-wake-01"})
    assert first.status_code == 200, first.text
    result = next(m for m in requests[1] if m["role"] == "tool")
    for i in range(2):
        reply = client.post(base + "/turns", json={"content": "刚才看到了什么？",
                                                   "idempotency_key": f"history-reply-{i}"})
        assert reply.status_code == 200, reply.text
        history = requests[-1]
        assert not any("系统自然唤醒" in str(m["content"]) for m in history if m["role"] == "user")
        indices = [j for j, m in enumerate(history) if m.get("tool_call_id") == "wake-call"]
        assert len(indices) == int(spoken)
        if spoken:
            j = indices[0]
            assert history[j-1]["tool_calls"][0]["id"] == "wake-call"
            assert history[j]["content"] == result["content"]
            # 普通回合为助手原文单独插入时间标记，唤醒留言的时间在工具批次之前。
            following = history[j + 1]
            if kind == "user" and following["role"] == "system":
                assert following["content"].startswith("<message_time")
                following = history[j + 2]
            assert following["role"] == "assistant" and following["content"] == "刚看了目录"
    assert len(requests) == 4
