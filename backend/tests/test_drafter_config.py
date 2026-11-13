"""工作区起草模型配置的测试。

三条主线：

1. 配置能存能改，**密钥永不出现在响应里**；
2. 优先级明确：界面配置 > 环境变量 > 未配置；
3. 工具能力探测只"问模型会不会返回 tool_calls"，不执行任何工具、不连真实模型。

全部使用本地桩服务与临时目录，不访问外网、不使用真实凭据。
"""

from __future__ import annotations

import dataclasses
import http.server
import json
import os
import sqlite3
import stat
import threading
from typing import Any

import pytest

from app import drafter_profile
from app.api.deps import settings_dep


GOOD_CONFIG = {
    "base_url": "https://drafter.example/v1",
    "model": "demo-model",
    "api_key": "sk-test-not-real",
    "timeout_seconds": 30,
}


@pytest.fixture()
def profile_file(settings):
    """每个用例一份干净配置文件，且**结束后一定删掉**。

    不删的后果很隐蔽：``build_provider`` 会读到上一个用例留下的配置，
    "未配置时应当 503"之类的断言就开始假失败。
    """
    path = drafter_profile._path(settings)
    path.unlink(missing_ok=True)
    try:
        yield path
    finally:
        path.unlink(missing_ok=True)


def _override(client, settings) -> None:
    client.app.dependency_overrides[settings_dep] = lambda: settings


def _with_env(settings, **overrides):
    return dataclasses.replace(
        settings,
        drafter_base_url=overrides.get("base_url", ""),
        drafter_model=overrides.get("model", ""),
        drafter_api_key=overrides.get("api_key", ""),
        drafter_timeout_seconds=overrides.get("timeout", 60),
    )


# ─────────────────────── 一、读配置与密钥保护 ───────────────────────
def test_unconfigured_reports_source_none(client, settings, profile_file):
    response = client.get("/api/drafter/config")
    assert response.status_code == 200, response.text
    body = response.json()

    assert body["effective"]["source"] == "none"
    assert body["effective"]["credential_configured"] is False
    assert body["saved"]["base_url"] == ""
    assert body["env"]["credential_configured"] is False


def test_save_then_read_never_returns_the_key(client, settings, profile_file):
    saved = client.put("/api/drafter/config", json=GOOD_CONFIG)
    assert saved.status_code == 200, saved.text

    body = saved.json()
    assert body["saved"]["model"] == "demo-model"
    assert body["saved"]["credential_configured"] is True
    assert body["effective"]["source"] == "file"

    # 响应里既没有明文字段，也没有那把钥匙
    serialized = json.dumps(body, ensure_ascii=False)
    assert "api_key" not in serialized
    assert "sk-test-not-real" not in serialized

    # 文件里确实存了（否则"留空保持不变"无从谈起），但只有本人可读
    stored = json.loads(profile_file.read_text(encoding="utf-8"))
    assert stored["api_key"] == "sk-test-not-real"
    mode = stat.S_IMODE(os.stat(profile_file).st_mode)
    assert mode == 0o600, f"配置文件权限是 {oct(mode)}，应为 0600"


def test_blank_key_keeps_the_previous_one(client, settings, profile_file):
    assert client.put("/api/drafter/config", json=GOOD_CONFIG).status_code == 200

    # 只换模型名，密钥留空
    updated = client.put(
        "/api/drafter/config",
        json={**GOOD_CONFIG, "model": "another-model", "api_key": ""},
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["saved"]["model"] == "another-model"
    assert updated.json()["saved"]["credential_configured"] is True

    stored = json.loads(profile_file.read_text(encoding="utf-8"))
    assert stored["api_key"] == "sk-test-not-real", "留空不该把已有密钥抹掉"


def test_clear_credential_removes_the_key(client, settings, profile_file):
    assert client.put("/api/drafter/config", json=GOOD_CONFIG).status_code == 200

    cleared = client.put(
        "/api/drafter/config",
        json={**GOOD_CONFIG, "api_key": "", "clear_credential": True},
    )
    assert cleared.status_code == 200, cleared.text
    assert cleared.json()["saved"]["credential_configured"] is False
    assert cleared.json()["effective"]["credential_configured"] is False


def test_delete_restores_env_fallback(client, settings, profile_file):
    env_settings = _with_env(
        settings, base_url="https://env.example/v1", model="env-model", api_key="sk-env-not-real"
    )
    _override(client, env_settings)

    assert client.put("/api/drafter/config", json=GOOD_CONFIG).status_code == 200
    assert client.get("/api/drafter/config").json()["effective"]["source"] == "file"

    removed = client.delete("/api/drafter/config")
    assert removed.status_code == 200, removed.text
    assert removed.json()["effective"]["source"] == "env"
    assert not profile_file.exists()


# ─────────────────────── 二、校验 ───────────────────────
@pytest.mark.parametrize(
    "payload",
    [
        {**GOOD_CONFIG, "base_url": "http://drafter.example/v1"},   # 非本机必须 HTTPS
        {**GOOD_CONFIG, "base_url": "ftp://drafter.example/v1"},
        {**GOOD_CONFIG, "base_url": "https://user:pw@drafter.example/v1"},
        {**GOOD_CONFIG, "base_url": "https://drafter.example/v1?x=1"},
        {**GOOD_CONFIG, "base_url": ""},
        {**GOOD_CONFIG, "timeout_seconds": 4},
        {**GOOD_CONFIG, "timeout_seconds": 181},
    ],
)
def test_invalid_values_are_rejected(client, settings, profile_file, payload):
    response = client.put("/api/drafter/config", json=payload)
    assert response.status_code == 422, response.text
    assert not profile_file.exists(), "校验失败不得留下半成品配置"


def test_endpoint_only_config_is_saved_but_not_effective(client, settings, profile_file):
    """只存地址、还没选模型：存下来（拉列表要用），但不算生效。

    这条防的是"界面显示已配置、实际起草仍报未配置"的假象——两条信息
    必须同时可见：``saved.base_url`` 有值，``effective.source`` 仍是 none。
    """
    response = client.put(
        "/api/drafter/config", json={**GOOD_CONFIG, "model": ""}
    )
    assert response.status_code == 200, response.text
    body = response.json()

    assert body["saved"]["base_url"] == "https://drafter.example/v1"
    assert body["saved"]["model"] == ""
    assert body["effective"]["source"] == "none", "地址与模型未齐备时不该算生效"


def test_unknown_fields_are_rejected(client, settings, profile_file):
    response = client.put(
        "/api/drafter/config", json={**GOOD_CONFIG, "temperature": 0.7}
    )
    assert response.status_code == 422, response.text
    assert not profile_file.exists()


def test_local_http_is_allowed(client, settings, profile_file):
    """本机模型（Ollama / vLLM）走 http 是常态，不该被 HTTPS 规则挡住。"""
    response = client.put(
        "/api/drafter/config",
        json={**GOOD_CONFIG, "base_url": "http://127.0.0.1:11434/v1"},
    )
    assert response.status_code == 200, response.text


# ─────────────────────── 三、优先级 ───────────────────────
def test_file_wins_over_env(client, settings, profile_file):
    env_settings = _with_env(
        settings, base_url="https://env.example/v1", model="env-model", api_key="sk-env"
    )
    _override(client, env_settings)

    body = client.get("/api/drafter/config").json()
    assert body["effective"]["source"] == "env"
    assert body["effective"]["model"] == "env-model"

    assert client.put("/api/drafter/config", json=GOOD_CONFIG).status_code == 200
    body = client.get("/api/drafter/config").json()
    assert body["effective"]["source"] == "file"
    assert body["effective"]["model"] == "demo-model"
    assert body["effective"]["base_url"] == "https://drafter.example/v1"


def test_file_without_key_borrows_env_key(settings, profile_file):
    """界面里只填地址和模型、密钥留空，且文件里也没存过 → 借用环境变量那把。"""
    env_settings = _with_env(settings, api_key="sk-env-only")
    drafter_profile.save_config(
        env_settings,
        {"base_url": "https://drafter.example/v1", "model": "demo-model", "api_key": ""},
    )

    current = drafter_profile.effective(env_settings)
    assert current["source"] == "file"
    assert current["key_source"] == "env"
    assert current["api_key"] == "sk-env-only"


def test_env_needs_all_three_to_count_as_configured(settings, profile_file):
    partial = _with_env(settings, base_url="https://env.example/v1", model="env-model")
    assert drafter_profile.effective(partial)["source"] == "none"

    complete = _with_env(
        settings, base_url="https://env.example/v1", model="env-model", api_key="sk-env"
    )
    assert drafter_profile.effective(complete)["source"] == "env"


# ─────────────── 四、工具能力探测（本地桩服务，不连外网）───────────────
class _ProbeHandler(http.server.BaseHTTPRequestHandler):
    received: list[dict[str, Any]] = []
    status = 200
    body_text = ""
    models_body = ""

    def do_POST(self) -> None:  # noqa: N802 - 基类要求这个名字
        length = int(self.headers.get("content-length", "0") or "0")
        raw = self.rfile.read(length)
        type(self).received.append(
            {
                "method": "POST",
                "path": self.path,
                "authorization": self.headers.get("authorization"),
                "body": json.loads(raw.decode("utf-8")),
            }
        )
        payload = type(self).body_text.encode("utf-8")
        self.send_response(type(self).status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self) -> None:  # noqa: N802 - 基类要求这个名字
        type(self).received.append(
            {
                "method": "GET",
                "path": self.path,
                "authorization": self.headers.get("authorization"),
            }
        )
        payload = type(self).models_body.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *args) -> None:  # 静音
        return


TOOL_CALL_BODY = {
    "choices": [
        {
            "message": {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "call_1",
                        "type": "function",
                        "function": {"name": "get_server_time", "arguments": "{}"},
                    }
                ],
            },
            "finish_reason": "tool_calls",
        }
    ]
}

PLAIN_TEXT_BODY = {
    "choices": [
        {"message": {"role": "assistant", "content": "现在是 12:00。"}, "finish_reason": "stop"}
    ]
}


@pytest.fixture()
def stub_server():
    _ProbeHandler.received = []
    _ProbeHandler.status = 200
    _ProbeHandler.body_text = json.dumps(TOOL_CALL_BODY)
    _ProbeHandler.models_body = json.dumps(
        {"data": [{"id": "demo-model"}, {"id": "other-model"}]}
    )
    server = http.server.HTTPServer(("127.0.0.1", 0), _ProbeHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server, _ProbeHandler
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _point_at_stub(client, server) -> None:
    """把配置指到桩服务上——走真实的保存 → 读回 → 构造适配器链路。"""
    port = server.server_address[1]
    response = client.put(
        "/api/drafter/config",
        json={**GOOD_CONFIG, "base_url": f"http://127.0.0.1:{port}/v1"},
    )
    assert response.status_code == 200, response.text


def test_probe_reports_tool_support(client, settings, profile_file, stub_server):
    server, handler = stub_server
    _point_at_stub(client, server)

    response = client.post("/api/drafter/probe")
    assert response.status_code == 200, response.text
    body = response.json()

    assert body["supported"] is True
    assert body["tool_calls"] == ["get_server_time"]
    assert body["finish_reason"] == "tool_calls"
    assert body["model"] == "demo-model"
    assert isinstance(body["latency_ms"], int) and body["latency_ms"] >= 0

    # 真的把工具描述发过去了，而不是只发一句话
    sent = handler.received[0]["body"]
    assert sent["tools"][0]["function"]["name"] == "get_server_time"
    assert sent["tool_choice"] == "auto"
    assert handler.received[0]["path"] == "/v1/chat/completions"
    assert handler.received[0]["authorization"] == "Bearer sk-test-not-real"


def test_probe_reports_no_tool_support(client, settings, profile_file, stub_server):
    server, handler = stub_server
    handler.body_text = json.dumps(PLAIN_TEXT_BODY)
    _point_at_stub(client, server)

    body = client.post("/api/drafter/probe").json()
    assert body["supported"] is False
    assert body["tool_calls"] == []
    assert body["finish_reason"] == "stop"
    # 保留一小段文字预览，便于判断"没支持"还是"答非所问"
    assert body["content_preview"].startswith("现在是")


def test_probe_maps_upstream_error_without_echoing_body(client, settings, profile_file, stub_server):
    server, handler = stub_server
    handler.status = 500
    handler.body_text = "SECRET_UPSTREAM_ECHO"
    _point_at_stub(client, server)

    response = client.post("/api/drafter/probe")
    assert response.status_code == 502, response.text
    payload = response.json()
    assert payload["error"]["detail"]["reason"] == "unavailable"
    assert "SECRET_UPSTREAM_ECHO" not in response.text


def test_probe_when_unconfigured_returns_503(client, settings, profile_file):
    response = client.post("/api/drafter/probe")
    assert response.status_code == 503, response.text
    assert response.json()["error"]["detail"]["configured"] is False


def test_available_models_uses_saved_config(client, settings, profile_file, stub_server):
    """拉列表走的是**已保存**的配置（含密钥），并去重保序。"""
    server, handler = stub_server
    handler.models_body = json.dumps(
        {"data": [{"id": "demo-model"}, {"id": "other-model"}, {"id": "demo-model"}]}
    )
    _point_at_stub(client, server)

    response = client.get("/api/drafter/available-models")
    assert response.status_code == 200, response.text
    assert response.json()["models"] == ["demo-model", "other-model"]

    sent = handler.received[-1]
    assert sent["method"] == "GET"
    assert sent["path"] == "/v1/models", "端点必须由接口地址正确派生"
    assert sent["authorization"] == "Bearer sk-test-not-real"


def test_available_models_works_before_a_model_is_chosen(
    client, settings, profile_file, stub_server
):
    """地址存了、模型还没选时也**必须**能拉列表——这正是界面上的正常顺序。

    回归用例：这里原先复用 ``effective()``，而它要求地址与模型齐备，
    于是"刚存完地址就点拉取模型"只能换回一句「请先保存接口地址」，
    把自己刚刚存进去的东西否掉了。拉列表本来就是为"还不知道选哪个模型"服务的。
    """
    server, handler = stub_server
    port = server.server_address[1]
    saved = client.put(
        "/api/drafter/config",
        json={**GOOD_CONFIG, "base_url": f"http://127.0.0.1:{port}/v1", "model": ""},
    )
    assert saved.status_code == 200, saved.text
    assert saved.json()["effective"]["source"] == "none", "没有模型的配置仍不该生效"

    response = client.get("/api/drafter/available-models")
    assert response.status_code == 200, response.text
    assert response.json()["models"] == ["demo-model", "other-model"]

    sent = handler.received[-1]
    assert sent["path"] == "/v1/models"
    assert sent["authorization"] == "Bearer sk-test-not-real"


def test_available_models_prefers_the_saved_address_over_env(
    client, settings, profile_file, stub_server
):
    """界面填了地址、环境变量另有一套完整配置时，列表跟**界面**走。

    否则用户眼前看到的是自己刚填的地址，拿到的却是别家的模型列表。
    密钥没重填时仍借用环境变量那把（界面允许只换地址不重填密钥）。
    """
    server, handler = stub_server
    port = server.server_address[1]
    _override(
        client,
        _with_env(
            settings, base_url="https://env.example/v1", model="env-model", api_key="sk-env"
        ),
    )

    client.put(
        "/api/drafter/config",
        json={"base_url": f"http://127.0.0.1:{port}/v1", "model": "", "api_key": ""},
    )

    response = client.get("/api/drafter/available-models")
    assert response.status_code == 200, response.text
    sent = handler.received[-1]
    assert sent["path"] == "/v1/models"
    assert sent["authorization"] == "Bearer sk-env"


def test_available_models_without_any_address_is_explicit(client, settings, profile_file):
    """两层都没有地址时才报错，并且说清是"地址"缺了。"""
    response = client.get("/api/drafter/available-models")
    assert response.status_code == 422, response.text
    assert "接口地址" in response.json()["error"]["message"]


def test_probe_needs_no_separate_switch(client, settings, profile_file, stub_server):
    """探测只读配置、不碰作业与执行器：调完库里不该有任何新记录。"""
    server, _ = stub_server
    _point_at_stub(client, server)

    conn = sqlite3.connect(settings.db_path)
    before = {
        table: conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        for table in ("proposals", "authorizations", "jobs", "events")
    }
    conn.close()

    assert client.post("/api/drafter/probe").status_code == 200

    conn = sqlite3.connect(settings.db_path)
    after = {
        table: conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        for table in ("proposals", "authorizations", "jobs", "events")
    }
    conn.close()
    assert after == before
