"""工作区讨论区「模型回复」的测试。

**全部使用替身适配器或本地桩服务，不调用真实模型、不使用真实凭据。**

五条主线：

1. 回复落库为 ``assistant`` 消息，且**这是唯一的副作用**；
2. 模型看到的是任务信息 + 最近讨论，超长仍走同一套裁剪；
3. 回复必须是"对用户最新一句话的回应"——上一条已是助手消息就 409，
   避免双击/重放留下两条近似回复；
4. 失败分类清楚（未配置 503 / 超时 502），**失败不写任何消息**；
5. 助手消息不消耗每日确认。
"""

from __future__ import annotations

import http.server
import json
import sqlite3
import threading
from typing import Any

import pytest

from app.services import discussion


class FakeChat:
    """替身：记下模型真正看到的东西，按预置返回或抛错。"""

    model = "mock-chat"

    def __init__(self, *, reply: str = "好，我先问一句：这次只改文档吗？", error: Exception | None = None):
        self._reply = reply
        self._error = error
        self.calls: list[tuple[str, list[dict[str, str]]]] = []

    def converse(self, system: str, messages: list[dict[str, str]]) -> str:
        self.calls.append((system, messages))
        if self._error is not None:
            raise self._error
        return self._reply


def _use(monkeypatch, provider) -> None:
    monkeypatch.setattr(discussion, "build_provider", lambda _settings: provider)


def _send(client, task, content: str = "我想给 README 补一段启动说明") -> dict:
    response = client.post(f"/api/tasks/{task['id']}/messages", json={"content": content})
    assert response.status_code == 201, response.text
    return response.json()


def _reply(client, task, limit: int | None = None):
    body: dict[str, Any] = {} if limit is None else {"message_limit": limit}
    return client.post(f"/api/tasks/{task['id']}/discussion", json=body)


def _messages(client, task) -> list[dict]:
    response = client.get(f"/api/tasks/{task['id']}/messages")
    assert response.status_code == 200, response.text
    return response.json()["messages"]


def _counts(settings) -> dict[str, int]:
    conn = sqlite3.connect(settings.db_path)
    try:
        return {
            table: conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            for table in ("proposals", "authorizations", "jobs")
        }
    finally:
        conn.close()


# ─────────────────────── 一、回复本身 ───────────────────────
def test_reply_is_stored_as_an_assistant_message(client, settings, task, monkeypatch):
    _use(monkeypatch, FakeChat(reply="先确认一下：只改 README，不动代码？"))
    _send(client, task)

    response = _reply(client, task)
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["message"]["role"] == "assistant"
    assert body["message"]["author"] == "assistant"
    assert body["message"]["content"] == "先确认一下：只改 README，不动代码？"
    assert body["model"] == "mock-chat"
    # 内部消息不消耗每日确认
    assert body["message"]["daily_ack_auth"] is None

    stored = _messages(client, task)
    assert [m["role"] for m in stored] == ["user", "assistant"]


def test_reply_creates_no_proposal_authorization_or_job(client, settings, task, monkeypatch):
    """讨论就是讨论：聊完库里除了消息，什么都不多。"""
    _use(monkeypatch, FakeChat())
    _send(client, task)

    before = _counts(settings)
    assert _reply(client, task).status_code == 201
    assert _counts(settings) == before

    conn = sqlite3.connect(settings.db_path)
    try:
        payloads = [
            row[0]
            for row in conn.execute(
                "SELECT payload FROM events WHERE type = 'message.created' ORDER BY rowid"
            )
        ]
    finally:
        conn.close()
    roles = [json.loads(item)["role"] for item in payloads]
    assert roles == ["user", "assistant"]


def test_reply_sees_task_info_and_recent_messages(client, settings, task, monkeypatch):
    provider = FakeChat()
    _use(monkeypatch, provider)
    _send(client, task, "第一句：只动文档")
    _reply(client, task)
    _send(client, task, "第二句：端口是 8081")

    assert _reply(client, task).status_code == 201
    system, history = provider.calls[-1]

    assert task["title"] in system
    assert "把链路跑通" in system, "任务目标必须进上下文，否则模型只能就着聊天猜"
    assert "你不能执行任何操作" in system
    # 历史按时间正序，最后一条是用户刚发的那句
    assert [item["role"] for item in history] == ["user", "assistant", "user"]
    assert history[-1]["content"] == "第二句：端口是 8081"


def test_reply_context_respects_the_message_limit(client, settings, task, monkeypatch):
    provider = FakeChat()
    _use(monkeypatch, provider)
    for index in range(6):
        _send(client, task, f"第 {index} 句")
        _reply(client, task)

    _send(client, task, "最后一句")
    assert _reply(client, task, limit=3).status_code == 201

    _, history = provider.calls[-1]
    assert len(history) <= 3
    assert history[-1]["content"] == "最后一句"


def test_long_reply_is_clipped_before_storing(client, settings, task, monkeypatch):
    _use(monkeypatch, FakeChat(reply="啊" * (discussion.MAX_REPLY_CHARS + 500)))
    _send(client, task)

    body = _reply(client, task).json()
    content = body["message"]["content"]
    assert content.endswith(discussion.TRUNCATION_SUFFIX)
    assert len(content) == discussion.MAX_REPLY_CHARS + len(discussion.TRUNCATION_SUFFIX)


# ─────────────────────── 二、"回谁"的判定 ───────────────────────
def test_reply_without_any_message_is_conflict(client, settings, task, monkeypatch):
    _use(monkeypatch, FakeChat())

    response = _reply(client, task)
    assert response.status_code == 409, response.text
    assert "先发一条新消息" in response.json()["error"]["message"]


def test_second_reply_in_a_row_is_conflict(client, settings, task, monkeypatch):
    """上一条已经是助手消息就别再回：双击或重放会留下两条近似回复。"""
    provider = FakeChat()
    _use(monkeypatch, provider)
    _send(client, task)
    assert _reply(client, task).status_code == 201

    response = _reply(client, task)
    assert response.status_code == 409, response.text
    assert len(provider.calls) == 1, "被拒的请求不该花掉一次模型调用"


# ─────────────────────── 三、失败路径 ───────────────────────
def test_unconfigured_returns_503_and_stores_nothing(client, settings, task):
    """没配模型时：用户的字还在，只是没人回。**不能再写一条空助手消息充数。**"""
    _send(client, task, "在吗")

    response = _reply(client, task)
    assert response.status_code == 503, response.text
    assert response.json()["error"]["detail"]["configured"] is False
    assert [m["role"] for m in _messages(client, task)] == ["user"]


@pytest.mark.parametrize(
    "error, reason",
    [
        (discussion.DraftProviderTimeout("超时了"), "timeout"),
        (discussion.DraftProviderEmpty("空的"), "empty"),
        (discussion.DraftProviderUnavailable("连不上"), "unavailable"),
    ],
)
def test_provider_failures_map_to_502_without_storing(
    client, settings, task, monkeypatch, error, reason
):
    _use(monkeypatch, FakeChat(error=error))
    _send(client, task)

    response = _reply(client, task)
    assert response.status_code == 502, response.text
    assert response.json()["error"]["detail"]["reason"] == reason
    assert [m["role"] for m in _messages(client, task)] == ["user"]


def test_unknown_field_in_body_is_rejected(client, settings, task, monkeypatch):
    """不许客户端借这个入口指定模型或系统提示。"""
    _use(monkeypatch, FakeChat())
    _send(client, task)

    response = client.post(
        f"/api/tasks/{task['id']}/discussion", json={"model": "gpt-4o"}
    )
    assert response.status_code == 422, response.text


# ─────────────── 四、接真实 HTTP（本地桩，仍不碰外网）───────────────
class _ChatHandler(http.server.BaseHTTPRequestHandler):
    received: list[dict[str, Any]] = []
    status = 200
    body: dict[str, Any] = {}

    def do_POST(self) -> None:  # noqa: N802 - 基类要求这个名字
        length = int(self.headers.get("content-length", "0") or "0")
        raw = self.rfile.read(length)
        type(self).received.append(
            {
                "path": self.path,
                "authorization": self.headers.get("authorization"),
                "body": json.loads(raw.decode("utf-8")),
            }
        )
        payload = json.dumps(type(self).body or {}).encode("utf-8")
        self.send_response(type(self).status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args) -> None:  # 静音
        return


@pytest.fixture()
def chat_stub():
    _ChatHandler.received = []
    _ChatHandler.status = 200
    _ChatHandler.body = {
        "choices": [
            {"message": {"role": "assistant", "content": "收到，我理解是只改文档。"}, "finish_reason": "stop"}
        ]
    }
    server = http.server.HTTPServer(("127.0.0.1", 0), _ChatHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server, _ChatHandler
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_reply_over_http_uses_saved_configuration(client, settings, task, chat_stub):
    """端到端（到本地桩为止）：配置 → 组装 messages → 解析 → 落库。"""
    server, handler = chat_stub
    port = server.server_address[1]
    saved = client.put(
        "/api/drafter/config",
        json={
            "base_url": f"http://127.0.0.1:{port}/v1",
            "model": "demo-model",
            "api_key": "sk-test-not-real",
            "timeout_seconds": 30,
        },
    )
    assert saved.status_code == 200, saved.text
    _send(client, task, "只改 README，别碰代码")

    response = _reply(client, task)
    assert response.status_code == 201, response.text
    assert response.json()["message"]["content"].startswith("收到")

    sent = handler.received[-1]
    assert sent["path"] == "/v1/chat/completions"
    assert sent["authorization"] == "Bearer sk-test-not-real"
    assert sent["body"]["messages"][0]["role"] == "system"
    assert sent["body"]["messages"][-1] == {"role": "user", "content": "只改 README，别碰代码"}
    assert sent["body"]["temperature"] == 0.7
    assert "tools" not in sent["body"], "讨论回合不该给模型任何工具"
