"""工具箱治理层 v118：JSON → SQLite 的行为回归。

重点不是"表建出来了"，而是四件旧实现做错或没做的事：

1. 授权绑具体版本：目录升版后 Schema 变了的工具**失去**授权，没变的**续授**。
2. `list_packages` 只读库：打开面板不再串行出网。
3. 受限工具显式返回：参数结构过大、超量、重名的工具不被静默丢弃。
4. 凭据与业务数据分离：`secret_ref` 指向 `tool_secrets.json`（0600）。
"""

from __future__ import annotations

import json
import shutil
import sqlite3

import pytest

from app.db import connect
from app.errors import Conflict, InvalidRequest, NotFound
from app.services import tool_packages

PACKAGE = {
    "label": "论坛",
    "summary": "读写论坛帖子",
    "instructions": "先 list 再 get",
    "endpoint": "https://mcp.example.com",
    "token": "sekrit-token",
}

TOOL_READ = {"name": "read_board", "description": "读取棋盘", "inputSchema": {"type": "object", "properties": {}}}
TOOL_WRITE = {
    "name": "write_post",
    "description": "发帖",
    "inputSchema": {"type": "object", "properties": {"title": {"type": "string"}}},
}


@pytest.mark.parametrize("name,description,schema,annotations,expected", [
    ("get_tool_schema", "Return the input schema.", {}, {}, "read"),
    ("list_threads", "List excerpts; use get_thread for the post body.", {}, {}, "read"),
    ("decorate_avatar", "Choose decorations.", {"properties": {"action": {
        "enum": ["list", "catalog", "submit"]}}}, {}, "write"),
    ("list_notifications", "List direct notifications; returned items are marked consumed.", {}, {}, "write"),
    ("submit_action", "Use the schema from get_my_status.", {}, {}, "write"),
    ("nostos_act", "提交一次真实决定。", {}, {}, "write"),
    ("inspect", "Inspect a thing.", {}, {"readOnlyHint": True}, "read"),
    ("inspect", "Inspect a thing.", {}, {"readOnlyHint": False}, "write"),
    ("inspect", "Inspect a thing.", {}, {"destructiveHint": True}, "destructive"),
    ("get_info", "Get information.", {}, {"readOnlyHint": True, "destructiveHint": True}, "read"),
    ("delete_thread", "Delete a thread.", {}, {"readOnlyHint": True}, "destructive"),
    ("getInfo", "Return input.", {}, {}, "read"),
    ("mystery", "A platform description.", {}, {}, "unknown"),
    ("inspect", "Unknown.", {}, {"readOnlyHint": "false"}, "unknown"),
])
def test_action_class_uses_explicit_actions(name, description, schema, annotations, expected):
    assert tool_packages._action_class(name, description, schema, annotations) == expected


def test_legacy_action_hint_recomputed_without_refresh_or_grant_change(client, settings, monkeypatch):
    tools = [
        {"name": "get_tool_schema", "description": "Return input schema.", "inputSchema": {"type": "object"}},
        {"name": "decorate_avatar", "inputSchema": {"type": "object", "properties": {
            "action": {"type": "string", "enum": ["list", "submit"]}}}},
    ]
    _catalog(monkeypatch, tools)
    persona = _persona(client)
    package = tool_packages.add_package(settings, dict(PACKAGE))
    tool_packages.set_persona_package(settings, persona["id"], package["id"],
        enabled=True, fixed_injection=False, allowed_tools=[t["name"] for t in tools])
    conn = connect(settings.db_path)
    conn.execute("UPDATE daily_package_tools SET capability_meta=? WHERE package_id=?",
                 (json.dumps({"title": "Legacy", "action_class": "unknown"}), package["id"]))
    conn.commit()
    before = [tuple(row) for row in conn.execute("SELECT * FROM daily_tool_grants")]
    monkeypatch.setattr(tool_packages, "list_remote_tools", lambda *_: pytest.fail("read must not refresh"))
    runtime = tool_packages.get_runtime_packages(settings, persona["id"])[0]
    assert {t["name"]: t["action_class"] for t in runtime["tools"]} == {
        "get_tool_schema": "read", "decorate_avatar": "write"}
    assert [tuple(row) for row in conn.execute("SELECT * FROM daily_tool_grants")] == before
    conn.close()


def test_annotation_change_refreshes_catalog_and_keeps_schema_grant(client, settings, monkeypatch):
    raw = {"name": "inspect", "description": "Inspect.", "inputSchema": {"type": "object"},
           "annotations": {"readOnlyHint": True}}
    _catalog(monkeypatch, [raw])
    persona = _persona(client)
    package = tool_packages.add_package(settings, dict(PACKAGE))
    tool_packages.set_persona_package(settings, persona["id"], package["id"],
        enabled=True, fixed_injection=False, allowed_tools=["inspect"])
    before = tool_packages.get_runtime_packages(settings, persona["id"])[0]["tools"][0]
    raw["annotations"] = {"readOnlyHint": False}
    tool_packages.refresh_package(settings, package["id"])
    fresh = tool_packages.get_runtime_packages(settings, persona["id"])[0]
    assert fresh["tools"][0]["action_class"] == "write"
    assert fresh["tools"][0]["schema_sha256"] == before["schema_sha256"]
    assert fresh["tools"][0]["tool_id"] != before["tool_id"]


@pytest.fixture(autouse=True)
def _clean_tool_store(settings):
    """凭据文件、结果目录、旧 JSON 都不在 DB 里，测试之间必须自己清。"""
    data_dir = settings.db_path.parent
    for path in [data_dir / "tool_secrets.json", data_dir / "tool_packages.json"]:
        path.unlink(missing_ok=True)
    for stale in data_dir.glob("tool_packages.json.imported-*"):
        stale.unlink()
    shutil.rmtree(data_dir / "tool_results", ignore_errors=True)
    tool_packages._LEGACY_CHECKED = False
    yield
    tool_packages._LEGACY_CHECKED = False


def _persona(client, label="工具测试"):
    return client.post("/api/daily/personas", json={"label": label, "ai_persona": "准确"}).json()


def _catalog(monkeypatch, tools):
    monkeypatch.setattr(tool_packages, "list_remote_tools", lambda endpoint, token="": list(tools))


def _seed_turn(settings, persona_id: str) -> str:
    """直接造一条已完成的历史回合，用来挂执行账的外键（不做真实聊天）。"""
    now = "2026-11-08T00:00:00Z"
    raw = sqlite3.connect(str(settings.db_path))
    try:
        raw.execute(
            "INSERT INTO daily_conversations (id, persona_id, title, distill_mode,"
            " distill_auto_paused, created_at, updated_at) VALUES (?,?,?,?,?,?,?)",
            ("conv_t", persona_id, "工具", "retain", 0, now, now),
        )
        raw.execute(
            "INSERT INTO daily_source_messages (id, conversation_id, turn_id, content, created_at)"
            " VALUES (?,?,?,?,?)", ("msg_t", "conv_t", "turn_t", "你好", now),
        )
        raw.execute(
            "INSERT INTO daily_turns (id, conversation_id, idempotency_key, request_digest, status,"
            " user_message_id, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
            ("turn_t", "conv_t", "k", "d", "completed", "msg_t", now, now),
        )
        raw.commit()
    finally:
        raw.close()
    return "turn_t"


def test_add_package_keeps_credentials_out_of_business_tables(client, settings, monkeypatch):
    _catalog(monkeypatch, [TOOL_READ, TOOL_WRITE])

    package = tool_packages.add_package(settings, dict(PACKAGE))

    assert package["label"] == "论坛"
    assert package["status"] == "ready"
    assert package["credential_configured"] is True
    assert {tool["name"] for tool in package["tools"]} == {"read_board", "write_post"}
    assert package["instructions"] == "先 list 再 get"
    assert package["catalog_revision"] == 1

    conn = connect(settings.db_path)
    try:
        row = conn.execute("SELECT * FROM daily_tool_packages WHERE id=?", (package["id"],)).fetchone()
        assert row["secret_ref"].startswith("sec_")
        assert "sekrit-token" not in json.dumps(dict(row), ensure_ascii=False)
        tools = conn.execute(
            "SELECT * FROM daily_package_tools WHERE package_id=?", (package["id"],)
        ).fetchall()
        assert {tool["remote_name"] for tool in tools} == {"read_board", "write_post"}
        assert all(len(tool["schema_sha256"]) == 64 for tool in tools)
        assert conn.execute(
            "SELECT COUNT(*) AS total FROM daily_tool_guides WHERE package_id=?", (package["id"],)
        ).fetchone()["total"] == 1
    finally:
        conn.close()

    secret_path = settings.db_path.parent / "tool_secrets.json"
    secrets = json.loads(secret_path.read_text(encoding="utf-8"))
    assert "sekrit-token" in secrets["secrets"].values()
    assert secret_path.stat().st_mode & 0o777 == 0o600


def test_duplicate_label_is_conflict_not_silent_overwrite(client, settings, monkeypatch):
    _catalog(monkeypatch, [TOOL_READ])
    tool_packages.add_package(settings, dict(PACKAGE))

    with pytest.raises(Conflict):
        tool_packages.add_package(settings, dict(PACKAGE))


def test_list_packages_does_not_touch_the_network(client, settings, monkeypatch):
    _catalog(monkeypatch, [TOOL_READ])
    persona = _persona(client)
    tool_packages.add_package(settings, dict(PACKAGE))

    def explode(*_args, **_kwargs):
        raise AssertionError("打开面板不应该出网")

    monkeypatch.setattr(tool_packages, "list_remote_tools", explode)
    packages = tool_packages.list_packages(settings, persona["id"])
    assert [item["label"] for item in packages] == ["论坛"]


def test_runtime_only_exposes_granted_tools(client, settings, monkeypatch):
    _catalog(monkeypatch, [TOOL_READ, TOOL_WRITE])
    persona = _persona(client)
    package = tool_packages.add_package(settings, dict(PACKAGE))

    tool_packages.set_persona_package(
        settings, persona["id"], package["id"],
        enabled=True, fixed_injection=False, allowed_tools=["read_board"],
    )

    runtime = tool_packages.get_runtime_packages(settings, persona["id"])
    assert [item["id"] for item in runtime] == [package["id"]]
    assert [tool["name"] for tool in runtime[0]["tools"]] == ["read_board"]

    # 未授权的工具即使包被启用，也不能调用。
    with pytest.raises(InvalidRequest):
        tool_packages.call_tool(
            settings, persona["id"], package["id"], "write_post", {}, "turn_unknown",
        )


def test_grants_are_bound_to_the_approved_schema_version(client, settings, monkeypatch):
    _catalog(monkeypatch, [TOOL_READ, TOOL_WRITE])
    persona = _persona(client)
    package = tool_packages.add_package(settings, dict(PACKAGE))
    tool_packages.set_persona_package(
        settings, persona["id"], package["id"],
        enabled=True, fixed_injection=False, allowed_tools=["read_board", "write_post"],
    )

    # 同名工具换了参数结构：版本升了，授权必须重新确认。
    changed = dict(TOOL_WRITE)
    changed["inputSchema"] = {
        "type": "object",
        "properties": {"title": {"type": "string"}, "body": {"type": "string"}},
    }
    _catalog(monkeypatch, [TOOL_READ, changed])
    refreshed = tool_packages.refresh_package(settings, package["id"])

    assert refreshed["catalog_changed"] is True
    assert refreshed["catalog_revision"] == 2
    assert refreshed["grants_carried"] == 1

    runtime = tool_packages.get_runtime_packages(settings, persona["id"])
    assert [tool["name"] for tool in runtime[0]["tools"]] == ["read_board"]


def test_unchanged_catalog_does_not_bump_revision_or_drop_grants(client, settings, monkeypatch):
    _catalog(monkeypatch, [TOOL_READ, TOOL_WRITE])
    persona = _persona(client)
    package = tool_packages.add_package(settings, dict(PACKAGE))
    tool_packages.set_persona_package(
        settings, persona["id"], package["id"],
        enabled=True, fixed_injection=False, allowed_tools=["read_board", "write_post"],
    )

    refreshed = tool_packages.refresh_package(settings, package["id"])

    assert refreshed["catalog_changed"] is False
    assert refreshed["catalog_revision"] == 1
    runtime = tool_packages.get_runtime_packages(settings, persona["id"])
    assert {tool["name"] for tool in runtime[0]["tools"]} == {"read_board", "write_post"}


def test_restricted_tools_are_reported_instead_of_dropped(client, settings, monkeypatch):
    huge = {
        "name": "huge_schema",
        "description": "参数结构过大",
        "inputSchema": {
            "type": "object",
            "properties": {f"field_{index}": {"type": "string", "description": "x" * 40} for index in range(80)},
        },
    }
    duplicate = {"name": "read_board", "description": "重复", "inputSchema": {"type": "object"}}
    _catalog(monkeypatch, [TOOL_READ, huge, duplicate])
    persona = _persona(client)

    package = tool_packages.add_package(settings, dict(PACKAGE))

    assert [tool["name"] for tool in package["tools"]] == ["read_board"]
    reasons = {item["name"]: item["reason"] for item in package["restricted_tools"]}
    assert "huge_schema" in reasons and "字节" in reasons["huge_schema"]
    assert "read_board" in reasons and "重复" in reasons["read_board"]

    # 受限清单落库，GET 也能看到，不需要重新出网。
    reloaded = tool_packages.list_packages(settings, persona["id"])[0]
    assert {item["name"] for item in reloaded["restricted_tools"]} == {"huge_schema", "read_board"}


def test_tool_count_over_limit_is_reported_by_name(client, settings, monkeypatch):
    many = [
        {"name": f"tool_{index}", "description": "", "inputSchema": {"type": "object"}}
        for index in range(105)
    ]
    _catalog(monkeypatch, many)

    package = tool_packages.add_package(settings, dict(PACKAGE))

    assert len(package["tools"]) == 100
    assert any("上限" in item["reason"] for item in package["restricted_tools"])
    over = [item for item in package["restricted_tools"] if item["name"]]
    assert {item["name"] for item in over} == {f"tool_{index}" for index in range(100, 105)}


def test_call_tool_records_execution_and_blocks_replay(client, settings, monkeypatch):
    _catalog(monkeypatch, [TOOL_READ])
    persona = _persona(client)
    package = tool_packages.add_package(settings, dict(PACKAGE))
    tool_packages.set_persona_package(
        settings, persona["id"], package["id"],
        enabled=True, fixed_injection=False, allowed_tools=["read_board"],
    )
    turn_id = _seed_turn(settings, persona["id"])
    calls = []

    def fake_call(endpoint, token, tool_name, arguments):
        calls.append((endpoint, token, tool_name, arguments))
        return {"content": [{"type": "text", "text": "棋盘是空的"}]}

    monkeypatch.setattr(tool_packages, "call_remote_tool", fake_call)

    result, replayed = tool_packages.call_tool(
        settings, persona["id"], package["id"], "read_board", {"board": "x"}, turn_id,
    )
    assert replayed is False
    assert result["content"][0]["text"] == "棋盘是空的"
    assert calls == [("https://mcp.example.com", "sekrit-token", "read_board", {"board": "x"})]

    conn = connect(settings.db_path)
    try:
        row = conn.execute("SELECT * FROM daily_tool_executions").fetchone()
        assert row["status"] == "succeeded"
        assert row["result_ref"].startswith("tool_results/")
        assert row["truncated"] == 0
    finally:
        conn.close()
    assert (settings.db_path.parent / row["result_ref"]).exists()

    cached, replayed = tool_packages.call_tool(
        settings, persona["id"], package["id"], "read_board", {"board": "x"}, turn_id,
    )
    assert replayed is True and cached == result
    assert len(calls) == 1


def test_replay_never_crosses_packages_with_same_remote_name(client, settings, monkeypatch):
    """审计 F3：同回合同人格、两个包各有同名工具且参数相同，不得返回别包结果。"""
    _catalog(monkeypatch, [TOOL_READ])
    persona = _persona(client, "跨包重放")
    first = tool_packages.add_package(
        settings, {**PACKAGE, "label": "论坛甲", "endpoint": "https://a.example.com"},
    )
    second = tool_packages.add_package(
        settings, {**PACKAGE, "label": "论坛乙", "endpoint": "https://b.example.com"},
    )
    for package in (first, second):
        tool_packages.set_persona_package(
            settings, persona["id"], package["id"],
            enabled=True, fixed_injection=False, allowed_tools=["read_board"],
        )
    turn_id = _seed_turn(settings, persona["id"])
    calls = []

    def fake_call(endpoint, token, tool_name, arguments):
        calls.append(endpoint)
        return {"content": [{"type": "text", "text": f"来自 {endpoint}"}]}

    monkeypatch.setattr(tool_packages, "call_remote_tool", fake_call)

    first_result, first_replayed = tool_packages.call_tool(
        settings, persona["id"], first["id"], "read_board", {"board": "x"}, turn_id,
    )
    second_result, second_replayed = tool_packages.call_tool(
        settings, persona["id"], second["id"], "read_board", {"board": "x"}, turn_id,
    )

    assert first_replayed is False
    assert second_replayed is False, "另一个包的同名工具被误判成同一次调用的重放"
    assert first_result["content"][0]["text"] == "来自 https://a.example.com"
    assert second_result["content"][0]["text"] == "来自 https://b.example.com"
    assert calls == ["https://a.example.com", "https://b.example.com"]

    # 同包同参数仍然必须是重放，改动不能把幂等守卫一起拆掉。
    cached, replayed = tool_packages.call_tool(
        settings, persona["id"], first["id"], "read_board", {"board": "x"}, turn_id,
    )
    assert replayed is True and cached == first_result
    assert len(calls) == 2


def test_remote_failure_marks_unknown_and_blocks_retry(client, settings, monkeypatch):
    _catalog(monkeypatch, [TOOL_READ])
    persona = _persona(client)
    package = tool_packages.add_package(settings, dict(PACKAGE))
    tool_packages.set_persona_package(
        settings, persona["id"], package["id"],
        enabled=True, fixed_injection=False, allowed_tools=["read_board"],
    )
    turn_id = _seed_turn(settings, persona["id"])

    def boom(*_args, **_kwargs):
        raise RuntimeError("timeout")

    monkeypatch.setattr(tool_packages, "call_remote_tool", boom)
    with pytest.raises(RuntimeError):
        tool_packages.call_tool(settings, persona["id"], package["id"], "read_board", {}, turn_id)

    conn = connect(settings.db_path)
    try:
        row = conn.execute("SELECT * FROM daily_tool_executions").fetchone()
        assert row["status"] == "unknown"
        assert row["error_code"] in ("RuntimeError", "timeout")
    finally:
        conn.close()

    with pytest.raises(Conflict):
        tool_packages.call_tool(settings, persona["id"], package["id"], "read_board", {}, turn_id)


def test_removed_package_frees_its_name_and_revokes_grants(client, settings, monkeypatch):
    _catalog(monkeypatch, [TOOL_READ])
    persona = _persona(client)
    package = tool_packages.add_package(settings, dict(PACKAGE))
    tool_packages.set_persona_package(
        settings, persona["id"], package["id"],
        enabled=True, fixed_injection=False, allowed_tools=["read_board"],
    )

    tool_packages.remove_package(settings, package["id"])

    assert tool_packages.list_packages(settings, persona["id"]) == []
    assert tool_packages.get_runtime_packages(settings, persona["id"]) == []
    with pytest.raises(NotFound):
        tool_packages.refresh_package(settings, package["id"])
    # 凭据随包移除
    assert json.loads((settings.db_path.parent / "tool_secrets.json").read_text(encoding="utf-8"))["secrets"] == {}
    # 同名可以复用
    again = tool_packages.add_package(settings, dict(PACKAGE))
    assert again["id"] != package["id"]


def test_update_package_marks_unchecked_and_detects_stale_revision(client, settings, monkeypatch):
    _catalog(monkeypatch, [TOOL_READ])
    package = tool_packages.add_package(settings, dict(PACKAGE))

    updated = tool_packages.update_package(
        settings, package["id"], {"endpoint": "https://other.example.com"},
        expected_config_revision=1,
    )
    assert updated["status"] == "unchecked"
    assert updated["config_revision"] == 2
    assert updated["endpoint_host"] == "other.example.com"
    assert updated["catalog_revision"] == 1  # 目录没被清空，等下次显式刷新

    with pytest.raises(Conflict):
        tool_packages.update_package(
            settings, package["id"], {"label": "改名"}, expected_config_revision=1,
        )


def test_profile_revision_conflict_is_reported(client, settings, monkeypatch):
    _catalog(monkeypatch, [TOOL_READ])
    persona = _persona(client)
    package = tool_packages.add_package(settings, dict(PACKAGE))
    first = tool_packages.set_persona_package(
        settings, persona["id"], package["id"],
        enabled=True, fixed_injection=False, allowed_tools=["read_board"],
    )
    assert first["policy_revision"] == 1

    with pytest.raises(Conflict):
        tool_packages.set_persona_package(
            settings, persona["id"], package["id"],
            enabled=False, fixed_injection=False, allowed_tools=[],
            expected_policy_revision=99,
        )


def test_legacy_json_import_is_idempotent(client, settings, monkeypatch):
    persona = _persona(client)
    legacy = {
        "version": 1,
        "packages": {
            "tp_aaaaaaaaaaaa": {
                "id": "tp_aaaaaaaaaaaa",
                "label": "旧论坛",
                "summary": "旧数据",
                "instructions": "旧说明",
                "endpoint": "https://legacy.example.com",
                "token": "legacy-token",
                "enabled": True,
                "tools": [TOOL_READ, TOOL_WRITE],
                "last_refreshed_at": "2026-11-01T00:00:00Z",
            },
        },
        "personas": {
            persona["id"]: {
                "tp_aaaaaaaaaaaa": {
                    "enabled": True,
                    "fixed_injection": True,
                    "allowed_tools": ["read_board"],
                },
            },
        },
        "executions": {},
    }
    path = settings.db_path.parent / "tool_packages.json"
    path.write_text(json.dumps(legacy, ensure_ascii=False), encoding="utf-8")

    assert tool_packages.import_legacy_json(settings) is True
    assert not path.exists()
    assert list(settings.db_path.parent.glob("tool_packages.json.imported-*"))

    packages = tool_packages.list_packages(settings, persona["id"])
    assert [item["label"] for item in packages] == ["旧论坛"]
    assert packages[0]["persona_enabled"] is True
    assert packages[0]["fixed_injection"] is True
    assert packages[0]["instructions"] == "旧说明"
    runtime = tool_packages.get_runtime_packages(settings, persona["id"])
    assert [tool["name"] for tool in runtime[0]["tools"]] == ["read_board"]

    # 已归档，再跑一次不会重复导入。
    assert tool_packages.import_legacy_json(settings) is False
    assert len(tool_packages.list_packages(settings, persona["id"])) == 1


def test_refresh_failure_records_status_without_touching_catalog(client, settings, monkeypatch):
    _catalog(monkeypatch, [TOOL_READ])
    persona = _persona(client)
    package = tool_packages.add_package(settings, dict(PACKAGE))

    def offline(*_args, **_kwargs):
        from app.errors import UpstreamFailure

        raise UpstreamFailure("无法连接 MCP 服务或请求超时")

    monkeypatch.setattr(tool_packages, "list_remote_tools", offline)
    with pytest.raises(Exception):
        tool_packages.refresh_package(settings, package["id"])

    reloaded = tool_packages.list_packages(settings, persona["id"])[0]
    assert reloaded["status"] == "unreachable"
    assert reloaded["last_error"]
    assert [tool["name"] for tool in reloaded["tools"]] == ["read_board"]
    assert reloaded["catalog_revision"] == 1
