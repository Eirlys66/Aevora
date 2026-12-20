"""Saved recall belongs to the successful reply; GET does not rerun any model."""

from app.services import daily_chat_context
from app.services import daily_recall_engine
import pytest

from app.services import daily_model_io
from app.db import connect, tx
from app.errors import UpstreamFailure
from app.services import daily_message_recall


@pytest.fixture
def chat(client, monkeypatch):
    persona = client.post("/api/daily/personas", json={"label": "召回展示测试", "ai_persona": "常驻设定不应出现在召回片段里"}).json()
    conversation = client.post("/api/daily/conversations", json={"persona_id": persona["id"]}).json()
    response = client.put("/api/daily/model-profiles/assistant_primary", json={"base_url": "https://provider.invalid/v1", "model": "test-only", "api_key": "synthetic-key"})
    assert response.status_code == 200
    control = {"content": "当次召回的原文。\n保留换行。", "title": "关于窗边的记忆", "engine": "v3", "fail": False}
    calls = []

    async def cognition(*args, **kwargs):
        return {"reviewed": False}

    async def prepare(*args, **kwargs):
        content = control["content"]
        return {"engine": control["engine"], "context": content, "reserved": [], "scores": {}, "injected": [{
            "source": {"source_kind": "topic_digest", "entity_id": "saved-source", "revision_id": "saved-version", "title": control["title"]},
            "paragraph_no": 3, "content": content,
            "dependency": {"paragraph_no": 2, "content": "随片段注入的必要前文。"},
        }] if content else []}

    def model(profile, messages, tools=None):
        calls.append(messages)
        if control["fail"]:
            raise UpstreamFailure("合成模型失败")
        return {"content": "这是正式回复。", "tool_calls": []}

    monkeypatch.setattr(daily_chat_context, "_cognition_residency_review", cognition)
    monkeypatch.setattr(daily_recall_engine, "prepare", prepare)
    monkeypatch.setattr(daily_model_io, "_request_model", model)

    def send(key="recall-view-0001"):
        return client.post(f"/api/daily/conversations/{conversation['id']}/turns", json={"content": "聊聊窗边", "idempotency_key": key})

    def read():
        messages = client.get(f"/api/daily/conversations/{conversation['id']}/messages").json()["messages"]
        reply = next(item for item in reversed(messages) if item["role"] == "assistant")
        return reply, client.get(f"/api/daily/conversations/{conversation['id']}/messages/{reply['id']}/recall")

    return conversation, control, calls, send, read


def test_saved_content_is_exact_and_read_is_readonly(chat):
    conversation, control, calls, send, read = chat
    assert send().status_code == 200
    count = len(calls)
    _, response = read()
    assert response.status_code == 200
    data = response.json()
    assert data["state"] == "available"
    assert len(data["items"]) == 1
    assert data["items"][0]["content"] == control["content"]
    assert data["items"][0]["preceding_content"] == "随片段注入的必要前文。"
    control["content"] = "现在的新版本，不是当时的内容"
    assert read()[1].json()["items"][0]["content"] == "当次召回的原文。\n保留换行。"
    assert len(calls) == count
    assert "常驻设定" not in response.text
    assert "synthetic-key" not in response.text


def test_zero_recall_is_confirmed_not_inferred_from_absence(chat):
    _, control, _, send, read = chat
    control["content"] = ""
    assert send().status_code == 200
    assert read()[1].json()["state"] == "empty"
    assert read()[1].json()["items"] == []


def test_failed_attempt_not_mixed_with_successful_retry(chat):
    _, control, _, send, read = chat
    control.update(content="第一次失败尝试的召回", fail=True)
    assert send().status_code >= 400
    control.update(content="第二次成功尝试的召回", fail=False)
    assert send().status_code == 200
    response = read()[1]
    assert response.json()["state"] == "available"
    assert response.json()["items"][0]["content"] == "第二次成功尝试的召回"
    assert "第一次失败" not in response.text


def test_message_and_conversation_scope(client, chat):
    conversation, _, _, send, read = chat
    assert send().status_code == 200
    reply, _ = read()
    assert client.get(f"/api/daily/conversations/wrong-conversation/messages/{reply['id']}/recall").status_code == 404
    user = client.get(f"/api/daily/conversations/{conversation['id']}/messages").json()["messages"][0]
    assert client.get(f"/api/daily/conversations/{conversation['id']}/messages/{user['id']}/recall").status_code == 404


@pytest.mark.parametrize("case,state", [("legacy_records", "partial"), ("legacy_empty", "unavailable"), ("unconfirmed", "unavailable"), ("corrupt", "unavailable")])
def test_incomplete_records_never_claim_zero_recall(chat, settings, case, state):
    _, _, _, send, read = chat
    result = send()
    assert result.status_code == 200
    turn_id = result.json()["turn"]["id"]
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            if case.startswith("legacy"):
                conn.execute("DELETE FROM daily_events WHERE turn_id=? AND type IN (?,?)", (turn_id, daily_message_recall.SNAPSHOT_EVENT, daily_message_recall.SENT_EVENT))
            if case == "legacy_empty":
                conn.execute("DELETE FROM daily_turn_context_items WHERE turn_id=? AND kind='recalled_memory'", (turn_id,))
            elif case == "unconfirmed":
                conn.execute("DELETE FROM daily_events WHERE turn_id=? AND type=?", (turn_id, daily_message_recall.SENT_EVENT))
            elif case == "corrupt":
                conn.execute("UPDATE daily_turn_context_items SET payload_json='{}' WHERE turn_id=? AND kind='recalled_memory'", (turn_id,))
    finally:
        conn.close()
    data = read()[1].json()
    assert data["state"] == state
    assert data["state"] != "empty"
    if case == "corrupt":
        assert data["reason"] == "integrity"
        assert not data["items"]


def test_unsupported_engine_does_not_misreport_empty(chat):
    _, control, _, send, read = chat
    control.update(content="", engine="v1")
    assert send().status_code == 200
    assert read()[1].json()["state"] == "unavailable"
