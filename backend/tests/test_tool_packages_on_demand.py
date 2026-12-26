"""Tests for per-persona on_demand (deferred catalog) mode on external MCP tool packages."""
from __future__ import annotations

import copy
import json

from app.db import connect
from app.services import (
    daily_external_tools,
    daily_model_io,
    daily_personas,
    daily_recall_engine,
    daily_tool_loading,
    daily_toolset,
    tool_packages,
)
from test_daily_toolset_batch2 import TOOL_READ, TOOL_WRITE, _body, _call, _seed

TOOL_DELETE = {
    "name": "delete_post",
    "description": "永久删除指定帖子",
    "inputSchema": {
        "type": "object",
        "properties": {"post_id": {"type": "string"}},
        "required": ["post_id"],
        "additionalProperties": False,
    },
    "annotations": {"destructiveHint": True},
}


def _seed_pkg(settings, monkeypatch, *, raw_tools=None, label="Notion 工作台", summary="读写页面与数据库", instructions="优先按标题检索"):
    persona = daily_personas.create_persona(settings, {"label": "阿青"})
    pid = persona["id"]
    if raw_tools is None:
        raw_tools = [
            {
                "name": "notion_search",
                "title": "搜索 Notion",
                "description": "按标题搜索页面",
                "inputSchema": {"type": "object", "properties": {"q": {"type": "string"}}, "required": ["q"]},
            },
            {
                "name": "notion_read",
                "title": "读取页面",
                "description": "读取页面正文",
                "inputSchema": {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]},
            },
        ]
    tools, _ = tool_packages._normalize_catalog(raw_tools)
    monkeypatch.setattr(tool_packages, "_load_catalog", lambda endpoint, token="": (tools, []))
    pkg = tool_packages.add_package(
        settings,
        {
            "label": label,
            "summary": summary,
            "instructions": instructions,
            "endpoint": "https://mcp.example/notion",
            "token": "",
        },
    )
    return pid, pkg["id"]


def test_on_demand_package_stays_in_deferred_catalog_and_accounts_budget(isolated_settings, monkeypatch):
    pid, pkg_id = _seed_pkg(isolated_settings, monkeypatch)

    # 1. Default (on_demand=False): tools injected directly into outbound ToolSet
    updated = tool_packages.set_persona_package(
        isolated_settings, pid, pkg_id,
        enabled=True, fixed_injection=False, on_demand=False,
        allowed_tools=["notion_search", "notion_read"],
    )
    assert updated["on_demand"] is False
    ts_resident = daily_toolset.build_toolset(isolated_settings, pid)
    assert "notion_search" in ts_resident.bindings
    assert "notion_read" in ts_resident.bindings
    assert "按需外部工具包" not in ts_resident.guides

    # 2. Switch to on_demand=True: schemas stay out of ToolSet, 1-line catalog shown in guides
    updated2 = tool_packages.set_persona_package(
        isolated_settings, pid, pkg_id,
        enabled=True, fixed_injection=False, on_demand=True,
        allowed_tools=["notion_search", "notion_read"],
    )
    assert updated2["on_demand"] is True
    ts_demand = daily_toolset.build_toolset(isolated_settings, pid)
    assert "notion_search" not in ts_demand.bindings
    assert "notion_read" not in ts_demand.bindings
    assert "按需外部工具包" in ts_demand.guides
    assert "Notion 工作台" in ts_demand.guides
    assert f"package_id={pkg_id}" in ts_demand.guides
    assert ts_demand.budget["deferred_package_count"] == 1
    resident_names = {t["function"]["name"] for t in ts_demand.tools}
    assert {"search_tool_packages", "load_tool_package", "get_package_tool_schema", "call_package_tool"} <= resident_names

    # 3. Even if historical loaded_packages contains this package, on_demand NEVER expands into tools or rewrites guides
    ts_with_history = daily_toolset.build_toolset(
        isolated_settings, pid, loaded_packages={pkg_id: ("notion_search", "notion_read")},
    )
    assert "notion_search" not in ts_with_history.bindings
    assert "notion_read" not in ts_with_history.bindings
    assert ts_with_history.tools == ts_demand.tools
    assert ts_with_history.guides == ts_demand.guides
    assert pkg_id not in ts_with_history.selection

    # 4. Budget accounting: tight budget skips deferred catalog with explicit WARNING
    tight = daily_toolset.build_toolset(isolated_settings, pid, budget_chars=len(json.dumps(list(daily_toolset.RESIDENT_TOOLS), ensure_ascii=False)) + 10)
    assert any(item.package_id == pkg_id and item.reason == "toolset_budget" for item in tight.skipped)
    assert "WARNING" in tight.guides
    assert tight.budget["deferred_package_count"] == 0


def test_on_demand_real_loop_outbound_prefix_stability_and_reuse(client, settings, monkeypatch):
    """Real tool loop mock outbound payload check:
    - Pre-existing conversation load record does not expand on_demand package.
    - First request, after load_tool_package, after 1st/2nd call_package_tool, and next turn (direct call without load)
      keep byte-identical tools and system message, and strictly append-only same-turn history prefix.
    - No new daily_conversation_tool_loads rows are written for on_demand packages.
    """
    persona, pkg = _seed(
        client, settings, monkeypatch,
        tools=[TOOL_READ, TOOL_WRITE],
        allowed=["read_board", "write_post"],
        fixed=False,
    )
    tool_packages.set_persona_package(
        settings, persona["id"], pkg["id"],
        enabled=True, fixed_injection=False, on_demand=True,
        allowed_tools=["read_board", "write_post"],
    )
    # Attach an audited experience note to verify describe_load retains it
    real_get_runtime = tool_packages.get_runtime_packages

    def get_runtime_with_notes(s, pid):
        pkgs = real_get_runtime(s, pid)
        for p in pkgs:
            if p["id"] == pkg["id"]:
                p["experience_notes"] = [{"body": "发帖前先用 read_board 确认板块名称"}]
        return pkgs

    monkeypatch.setattr(tool_packages, "get_runtime_packages", get_runtime_with_notes)
    assert client.put("/api/daily/model-profiles/assistant_primary", json={
        "base_url": "https://provider.invalid/v1", "model": "synthetic", "api_key": "synthetic",
    }).status_code == 200

    conv_with_history = client.post("/api/daily/conversations", json={"persona_id": persona["id"]}).json()["id"]
    conv_fresh = client.post("/api/daily/conversations", json={"persona_id": persona["id"]}).json()["id"]
    # Simulate a legacy/historical load record before switching to on_demand
    daily_tool_loading.remember(settings, persona["id"], conv_with_history, {pkg["id"]: ("read_board",)})

    captured: list[dict] = []
    remote_calls: list[tuple] = []

    async def fake_recall(*args, **kwargs):
        return {"context": "", "injected": [], "reserved": [], "scores": {}, "engine": "v2"}

    def fake_call_tool(s, pid, pkg_id, tname, targs, turn_id, **kw):
        remote_calls.append((pkg_id, tname, targs))
        return ({"ok": True, "tool": tname}, False)

    def fake_model(profile, messages, tools=None, **kwargs):
        receipt = daily_model_io._MODEL_HTTP_RECEIPT.get()
        if receipt:
            receipt.set()
        idx = len(captured) + 1
        captured.append({"req_no": idx, "messages": copy.deepcopy(messages), "tools": copy.deepcopy(tools or [])})
        if idx == 1:
            # Turn 1 Req 1: load_tool_package
            return {"content": "", "tool_calls": [
                _call("load_tool_package", {"package_id": pkg["id"]}) | {"id": "call_load_1"},
            ]}
        if idx == 2:
            # Turn 1 Req 2: first call_package_tool
            return {"content": "", "tool_calls": [
                _call("call_package_tool", {"package_id": pkg["id"], "tool_name": "read_board", "arguments": {}}) | {"id": "call_read_1"},
            ]}
        if idx == 3:
            # Turn 1 Req 3: reuse another tool in same package
            return {"content": "", "tool_calls": [
                _call("call_package_tool", {"package_id": pkg["id"], "tool_name": "write_post", "arguments": {"title": "复用测试"}}) | {"id": "call_write_1"},
            ]}
        if idx == 4:
            return {"content": "第一轮完成。", "tool_calls": []}
        if idx == 5:
            # Turn 2 Req 1: direct call_package_tool without load_tool_package
            return {"content": "", "tool_calls": [
                _call("call_package_tool", {"package_id": pkg["id"], "tool_name": "read_board", "arguments": {}}) | {"id": "call_direct_2"},
            ]}
        if idx == 6:
            return {"content": "第二轮直接调用完成。", "tool_calls": []}
        if idx == 7:
            # Fresh conversation direct call_package_tool without any prior load record
            return {"content": "", "tool_calls": [
                _call("call_package_tool", {"package_id": pkg["id"], "tool_name": "read_board", "arguments": {}}) | {"id": "call_fresh_1"},
            ]}
        return {"content": "新会话完成。", "tool_calls": []}

    monkeypatch.setattr(daily_recall_engine, "prepare", fake_recall)
    monkeypatch.setattr(daily_model_io, "_request_model", fake_model)
    monkeypatch.setattr(tool_packages, "call_tool", fake_call_tool)

    r1 = client.post(f"/api/daily/conversations/{conv_with_history}/turns", json={
        "content": "第一轮测试", "idempotency_key": "od-turn-1",
    })
    assert r1.status_code == 200, r1.text

    r2 = client.post(f"/api/daily/conversations/{conv_with_history}/turns", json={
        "content": "第二轮直接调用", "idempotency_key": "od-turn-2",
    })
    assert r2.status_code == 200, r2.text

    r3 = client.post(f"/api/daily/conversations/{conv_fresh}/turns", json={
        "content": "新会话直接调用", "idempotency_key": "od-fresh-1",
    })
    assert r3.status_code == 200, r3.text

    assert len(captured) == 8
    req1, req2, req3, req4, req5, req6, req7, req8 = captured

    # 1. Tools array byte-identical across ALL requests (before load, after load, after calls, next turn, fresh conv)
    for req in captured[1:]:
        assert req["tools"] == req1["tools"], f"tools mutated at req#{req['req_no']}"
    names = {t["function"]["name"] for t in req1["tools"]}
    assert "read_board" not in names and "write_post" not in names

    # 2. System message byte-identical across ALL requests
    for req in captured[1:]:
        assert req["messages"][0] == req1["messages"][0], f"system message mutated at req#{req['req_no']}"
    assert "按需外部工具包" in req1["messages"][0]["content"]

    # 3. Same-turn history prefix strictly append-only
    assert req2["messages"][:len(req1["messages"])] == req1["messages"]
    assert req3["messages"][:len(req2["messages"])] == req2["messages"]
    assert req4["messages"][:len(req3["messages"])] == req3["messages"]
    assert req6["messages"][:len(req5["messages"])] == req5["messages"]
    assert req8["messages"][:len(req7["messages"])] == req7["messages"]

    # 4. load_tool_package returned instructions, experience_notes, and full parameters in tool result
    load_msg = next(m for m in req2["messages"] if m.get("role") == "tool" and m.get("tool_call_id") == "call_load_1")
    load_payload = _body(load_msg["content"])
    assert load_payload["on_demand"] is True
    assert any("发帖前先用 read_board 确认板块名称" in n["body"] for n in load_payload["experience_notes"])
    assert "先看板块再发帖" in load_payload["instructions"]
    assert {t["name"] for t in load_payload["tools"]} == {"read_board", "write_post"}
    assert all("parameters" in t for t in load_payload["tools"])
    assert "active_selection" not in load_payload

    # 5. No new conversation load record written for on_demand package
    assert daily_tool_loading.restore(settings, persona["id"], conv_fresh) == {}
    # Pre-existing legacy record was NOT mutated by write_post call
    assert daily_tool_loading.restore(settings, persona["id"], conv_with_history) == {pkg["id"]: ("read_board",)}
    assert len(remote_calls) == 4


def test_on_demand_large_package_compact_catalog_and_targeted_schema_load(isolated_settings, monkeypatch):
    large_tools = [
        {
            "name": f"tool_{i}",
            "description": f"第 {i} 个大型工具说明",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "target": {"type": "string", "description": "目标标识"},
                    "detail": {"type": "string", "description": "x" * 1600},
                },
                "required": ["target"],
            },
        }
        for i in range(12)
    ]
    pid, pkg_id = _seed_pkg(
        isolated_settings, monkeypatch,
        raw_tools=large_tools, label="大型外部工作台",
        summary="包含 12 个工具的外部服务", instructions="大包请按需查询参数再调用",
    )
    tool_packages.set_persona_package(
        isolated_settings, pid, pkg_id,
        enabled=True, fixed_injection=False, on_demand=True,
        allowed_tools=[f"tool_{i}" for i in range(12)],
    )
    runtime = tool_packages.get_runtime_packages(isolated_settings, pid)
    runtime[0]["experience_notes"] = [{"body": "优先传 target 避免全表扫描"}]

    # 1. Default load without tool_names returns compact catalog + guide + audited experience
    compact = daily_toolset.describe_load(isolated_settings, pid, pkg_id, packages=runtime)
    assert compact["needs_selection"] is True
    assert compact["catalog_mode"] == "compact"
    assert compact["loaded"] == []
    assert len(compact["tools"]) == 12
    assert all("parameters" not in t for t in compact["tools"])
    assert compact["tools"][0]["required_params"] == ["target"]
    assert "大包请按需查询参数" in compact["instructions"]
    assert [n["body"] for n in compact["experience_notes"]] == ["优先传 target 避免全表扫描"]

    # 2. Targeted load with tool_names reuses describe_schema and returns full parameters
    targeted = daily_toolset.describe_load(isolated_settings, pid, pkg_id, ["tool_3"], packages=runtime)
    assert targeted["needs_selection"] is False
    assert targeted["catalog_mode"] == "full"
    assert targeted["loaded"] == ["tool_3"]
    assert len(targeted["tools"]) == 1
    assert targeted["tools"][0]["parameters"]["required"] == ["target"]
    assert targeted["tools"][0]["schema_sha256"]
    assert [n["body"] for n in targeted["experience_notes"]] == ["优先传 target 避免全表扫描"]

    # 3. Requesting too many large schemas guards against silent truncation with explicit warning
    overflow = daily_toolset.describe_load(
        isolated_settings, pid, pkg_id, [f"tool_{i}" for i in range(12)], packages=runtime,
    )
    assert overflow.get("omitted_tools")
    assert any(w.get("code") == "load_result_budget" for w in overflow["warnings"])
    encoded = json.dumps(overflow, ensure_ascii=False, separators=(",", ":"))
    assert len(encoded) < daily_external_tools.MAX_EXTERNAL_RESULT_CHARS

    # 4. get_package_tool_schema (describe_schema) also preserves guide and experience_notes
    single = daily_toolset.describe_schema(isolated_settings, pid, "tool_3", pkg_id, packages=runtime)
    assert single["parameters"]["required"] == ["target"]
    assert "大包请按需查询参数" in single["package_instructions"]
    assert [n["body"] for n in single["experience_notes"]] == ["优先传 target 避免全表扫描"]


def test_on_demand_security_revoked_auth_invalid_args_and_destructive_approval(client, settings, monkeypatch):
    persona, pkg = _seed(
        client, settings, monkeypatch,
        tools=[TOOL_READ, TOOL_WRITE, TOOL_DELETE],
        allowed=["read_board", "write_post", "delete_post"],
        fixed=False,
    )
    # Revoke write_post; keep read_board & delete_post authorized under on_demand=True
    tool_packages.set_persona_package(
        settings, persona["id"], pkg["id"],
        enabled=True, fixed_injection=False, on_demand=True,
        allowed_tools=["read_board", "delete_post"],
    )
    assert client.put("/api/daily/model-profiles/assistant_primary", json={
        "base_url": "https://provider.invalid/v1", "model": "synthetic", "api_key": "synthetic",
    }).status_code == 200

    remote_calls: list[tuple] = []

    def forbidden_or_record(s, pid, pkg_id, tname, targs, turn_id, **kw):
        remote_calls.append((pkg_id, tname, targs))
        return ({"ok": True}, False)

    monkeypatch.setattr(tool_packages, "call_tool", forbidden_or_record)
    async def fake_recall(*args, **kwargs):
        return {"context": "", "injected": [], "reserved": [], "scores": {}, "engine": "v2"}
    monkeypatch.setattr(daily_recall_engine, "prepare", fake_recall)

    # 1. Revoked tool rejected
    ts = daily_toolset.build_toolset(settings, persona["id"])
    loaded: dict = {}
    revoked = _body(daily_external_tools._run_external_tool(
        settings, persona["id"], "unused", "unused",
        _call("call_package_tool", {"package_id": pkg["id"], "tool_name": "write_post", "arguments": {"title": "越权"}}),
        toolset=ts, loaded=loaded,
    ))
    assert revoked["ok"] is False
    assert remote_calls == [] and loaded == {}

    # 2. Invalid arguments on authorized tool rejected without remote call
    bad_args = _body(daily_external_tools._run_external_tool(
        settings, persona["id"], "unused", "unused",
        _call("call_package_tool", {"package_id": pkg["id"], "tool_name": "delete_post", "arguments": {"post_id": 42}}),
        toolset=ts, loaded=loaded,
    ))
    assert bad_args["ok"] is False and "参数" in bad_args["error"]
    assert remote_calls == [] and loaded == {}

    # 3. Valid destructive call via call_package_tool in real turn triggers pending approval & blocks remote call
    conv = client.post("/api/daily/conversations", json={"persona_id": persona["id"]}).json()["id"]

    def model_destructive(profile, messages, tools=None, **kwargs):
        receipt = daily_model_io._MODEL_HTTP_RECEIPT.get()
        if receipt:
            receipt.set()
        return {"content": "", "tool_calls": [
            _call("call_package_tool", {
                "package_id": pkg["id"], "tool_name": "delete_post", "arguments": {"post_id": "42"},
            }) | {"id": "call_del_1"},
        ]}

    monkeypatch.setattr(daily_model_io, "_request_model", model_destructive)
    resp = client.post(f"/api/daily/conversations/{conv}/turns", json={
        "content": "删掉 42 号帖子", "idempotency_key": "od-destructive-1",
    })
    assert resp.status_code == 200, resp.text
    assert remote_calls == []
    conn = connect(settings.db_path)
    approval = conn.execute(
        "SELECT status FROM daily_tool_approvals WHERE turn_id=?",
        (resp.json()["turn"]["id"],),
    ).fetchone()
    conn.close()
    assert approval is not None and approval["status"] == "pending"
    assert daily_tool_loading.restore(settings, persona["id"], conv) == {}
