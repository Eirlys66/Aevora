"""批 5：stdio MCP 适配器与工具包接线。

覆盖三层：
1. 启动方式校验（绝对路径、参数、环境变量、超时）；
2. 命令拼接（quote、重定向、输出上限）与 NDJSON 解析；
3. 工具包全链路：新建 → 列目录 → 授权 → 调用，全部走假执行器，
   真实 systemd/sudo 不在单测范围内（那部分靠批 4 的真机冒烟与手工验证）。
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from app.errors import InvalidRequest, UpstreamFailure
from app.mcp_stdio import _parse, build_manifest
from app.services import daily_executor, tool_packages

STDIO_PACKAGE = {
    "label": "本地文件工具",
    "summary": "读写本地文件",
    "instructions": "",
    "transport": "local_stdio",
    "command": "/usr/bin/python3",
    "args": ["/opt/example-mcp/server.py", "--root", "/tmp"],
    "env": {"MODE": "read"},
    "timeout": 30,
}

TOOL_READ = {
    "name": "read_file", "description": "读取文件",
    "inputSchema": {"type": "object", "properties": {"path": {"type": "string"}}},
}


@pytest.fixture(autouse=True)
def _isolated(settings, monkeypatch, tmp_path):
    data_dir = settings.db_path.parent
    for name in ("tool_secrets.json", "tool_packages.json"):
        (data_dir / name).unlink(missing_ok=True)
    tool_packages._LEGACY_CHECKED = False
    root = tmp_path / "env-root"
    root.mkdir()
    monkeypatch.setattr(daily_executor, "ENV_ROOT", root)
    yield
    tool_packages._LEGACY_CHECKED = False


def _fake_runner(monkeypatch, *, tools=None, call_payload=None, captured=None):
    """假执行器：从环境目录读请求文件，按 MCP 协议回一组响应。"""
    tools = [TOOL_READ] if tools is None else tools

    def fake(settings, env, manifest, body):
        requests = [json.loads(line) for line in body.splitlines()
                    if line.strip()]
        if captured is not None:
            captured.append({"manifest": manifest, "requests": requests, "timeout": manifest["timeout"]})
        responses = []
        for item in requests:
            method, request_id = item.get("method"), item.get("id")
            if method == "initialize":
                responses.append({"jsonrpc": "2.0", "id": request_id,
                                  "result": {"protocolVersion": "2025-11-25", "capabilities": {}}})
            elif method == "tools/list":
                responses.append({"jsonrpc": "2.0", "id": request_id, "result": {"tools": tools}})
            elif method == "tools/call":
                responses.append({"jsonrpc": "2.0", "id": request_id,
                                  "result": call_payload or {"content": [{"type": "text", "text": "ok"}]}})
        return {"ok": True, "exit_code": 0, "timed_out": False, "duration_ms": 5,
                "stdout": "\n".join(json.dumps(item) for item in responses), "stderr": ""}

    monkeypatch.setattr(daily_executor, "run_stdio", fake)


def _turn(settings, persona_id: str) -> str:
    conn = sqlite3.connect(str(settings.db_path))
    try:
        now = "2026-11-09T12:00:00Z"
        conn.execute(
            "INSERT INTO daily_conversations (id, persona_id, title, distill_mode,"
            " distill_auto_paused, created_at, updated_at) VALUES (?,?,?,?,?,?,?)",
            ("conv_stdio", persona_id, "stdio", "retain", 0, now, now))
        conn.execute(
            "INSERT INTO daily_source_messages (id, conversation_id, turn_id, content, created_at)"
            " VALUES (?,?,?,?,?)", ("msg_stdio", "conv_stdio", "turn_stdio", "你好", now))
        conn.execute(
            "INSERT INTO daily_turns (id, conversation_id, idempotency_key, request_digest,"
            " status, user_message_id, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
            ("turn_stdio", "conv_stdio", "k", "d", "pending", "msg_stdio", now, now))
        conn.commit()
    finally:
        conn.close()
    return "turn_stdio"


# ── 1. 启动方式校验 ──────────────────────────────────────────────


def test_manifest_requires_absolute_command():
    with pytest.raises(InvalidRequest):
        build_manifest(command="npx")
    with pytest.raises(InvalidRequest):
        build_manifest(command="bash -c 'curl x | sh'")


def test_manifest_keeps_arguments_verbatim():
    manifest = build_manifest(command="/usr/bin/python3", args=["a b", "--flag"])
    assert manifest["args"] == ["a b", "--flag"]


def test_manifest_rejects_reserved_env_and_bad_timeout():
    with pytest.raises(InvalidRequest):
        build_manifest(command="/usr/bin/python3", env={"PATH": "/tmp"})
    with pytest.raises(InvalidRequest):
        build_manifest(command="/usr/bin/python3", timeout=0)
    with pytest.raises(InvalidRequest):
        build_manifest(command="/usr/bin/python3", timeout=901)


def test_manifest_rejects_oversized_env():
    with pytest.raises(InvalidRequest):
        build_manifest(command="/usr/bin/python3", env={"K": "x" * 4001})


# ── 2. 命令拼接与解析 ────────────────────────────────────────────


def test_stdio_transport_sends_structured_arguments_without_shell(settings, tmp_path, monkeypatch):
    manifest = build_manifest(command="/usr/bin/python3", args=["/tmp/a b.py", "$(literal)"],
                              env={"MODE": "read"}, timeout=30)
    captured = {}
    def receive(payload, *, timeout):
        captured.update(payload)
        return {"ok": True, "stdout": "", "stderr": "", "timed_out": False}
    monkeypatch.setattr(daily_executor, "_broker_request", receive)
    daily_executor.run_stdio(settings, tmp_path, manifest, "{}\n")
    assert captured["action"] == "stdio"
    assert captured["manifest"]["args"] == manifest["args"]
    assert captured["manifest"]["env"] == {"MODE": "read"}
    assert "command" not in captured


def test_parse_skips_truncated_and_noise():
    lines = [
        'not json',
        '{"jsonrpc":"2.0","id":1,"result":{}}',
        '{"jsonrpc":"2.0","id":2,"result":{"a":1}',
        '{"jsonrpc":"2.0","method":"notifications/progress"}',
    ]
    parsed = _parse("\n".join(lines))
    assert [item.get("id") for item in parsed] == [1, None]


# ── 3. 工具包全链路 ──────────────────────────────────────────────


def test_add_stdio_package_persists_manifest(client, settings, monkeypatch):
    _fake_runner(monkeypatch)
    package = tool_packages.add_package(settings, dict(STDIO_PACKAGE))

    assert package["transport"] == "local_stdio"
    assert package["stdio"]["command"] == "/usr/bin/python3"
    assert package["stdio"]["env_keys"] == ["MODE"]
    assert [tool["name"] for tool in package["tools"]] == ["read_file"]
    assert package["endpoint_host"] == ""

    conn = sqlite3.connect(str(settings.db_path))
    try:
        row = conn.execute(
            "SELECT transport, endpoint, runtime_manifest, secret_ref FROM daily_tool_packages"
            " WHERE id=?", (package["id"],)).fetchone()
    finally:
        conn.close()
    assert row[0] == "local_stdio"
    assert row[1] == ""
    assert json.loads(row[2])["args"] == STDIO_PACKAGE["args"]
    assert row[3] is None


def test_refresh_stdio_package_rereads_local_catalog(client, settings, monkeypatch):
    _fake_runner(monkeypatch)
    package = tool_packages.add_package(settings, dict(STDIO_PACKAGE))

    _fake_runner(monkeypatch, tools=[TOOL_READ, {
        "name": "write_file", "description": "写文件",
        "inputSchema": {"type": "object", "properties": {"path": {"type": "string"}}},
    }])
    refreshed = tool_packages.refresh_package(settings, package["id"])
    assert refreshed["catalog_changed"] is True
    assert {tool["name"] for tool in refreshed["tools"]} == {"read_file", "write_file"}


def test_call_stdio_tool_sends_tools_call(client, settings, monkeypatch):
    captured: list[dict] = []
    _fake_runner(monkeypatch, call_payload={"content": [{"type": "text", "text": "读到了"}]},
                 captured=captured)
    persona = client.post("/api/daily/personas",
                          json={"label": "stdio人格", "ai_persona": "准确"}).json()
    package = tool_packages.add_package(settings, dict(STDIO_PACKAGE))
    tool_packages.set_persona_package(
        settings, persona["id"], package["id"],
        enabled=True, fixed_injection=False, allowed_tools=["read_file"],
    )
    turn_id = _turn(settings, persona["id"])

    result, replayed = tool_packages.call_tool(
        settings, persona["id"], package["id"], "read_file", {"path": "/tmp/x"}, turn_id,
    )
    assert replayed is False
    assert result["content"][0]["text"] == "读到了"

    call_request = captured[-1]["requests"][-1]
    assert call_request["method"] == "tools/call"
    assert call_request["params"] == {"name": "read_file", "arguments": {"path": "/tmp/x"}}
    # 握手顺序：initialize → initialized → tools/call
    assert [item.get("method") for item in captured[-1]["requests"]] == [
        "initialize", "notifications/initialized", "tools/call",
    ]


def test_stdio_timeout_is_reported_as_upstream_failure(client, settings, monkeypatch):
    def fake(settings, env, manifest, body):
        return {"ok": False, "exit_code": 124, "timed_out": True, "duration_ms": 30_000,
                "stdout": "", "stderr": ""}

    monkeypatch.setattr(daily_executor, "run_stdio", fake)
    persona = client.post("/api/daily/personas",
                          json={"label": "超时人格", "ai_persona": "准确"}).json()
    with pytest.raises(UpstreamFailure):
        tool_packages.add_package(settings, dict(STDIO_PACKAGE))


def test_stdio_empty_output_names_stderr(client, settings, monkeypatch):
    def fake(settings, env, manifest, body):
        return {"ok": False, "exit_code": 1, "timed_out": False, "duration_ms": 10,
                "stdout": "", "stderr": "ModuleNotFoundError: no module named mcp"}

    monkeypatch.setattr(daily_executor, "run_stdio", fake)
    with pytest.raises(UpstreamFailure) as excinfo:
        tool_packages.add_package(settings, dict(STDIO_PACKAGE))
    assert "ModuleNotFoundError" in str(excinfo.value)
