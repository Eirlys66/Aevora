"""Batch E3 tests: builtin tool_experience group, query ordering, failure feedback, and cache stability."""
from __future__ import annotations

import json

from app.services import (
    daily_builtin_tools,
    daily_external_tools,
    daily_personas,
    daily_tool_definitions,
    daily_tool_dispatch,
    daily_tool_experience_store as exp_store,
    daily_toolset,
    tool_packages,
)
from test_daily_toolset_batch2 import TOOL_READ, TOOL_WRITE, _body, _call, _seed


def test_builtin_tool_experience_group_deferred_and_executable(isolated_settings, monkeypatch):
    # 1. Resident native tools do NOT include the 4 tool_experience tools
    resident = daily_tool_definitions.resident_builtin_tools(isolated_settings)
    resident_names = {t["function"]["name"] for t in resident}
    for name in ("save_tool_experience", "list_tool_experiences", "revise_tool_experience", "retire_tool_experience"):
        assert name not in resident_names

    # 2. load_internal_tools(group="tool_experience") exposes all 4 tools
    avail = daily_tool_definitions.builtin_catalog(isolated_settings)
    desc = daily_builtin_tools.describe(avail, "tool_experience")
    assert {t["function"]["name"] for t in desc["tools"]} == {
        "save_tool_experience", "list_tool_experiences", "revise_tool_experience", "retire_tool_experience",
    }

    # 3. Execute save -> list -> revise -> retire via daily_tool_dispatch
    persona = daily_personas.create_persona(isolated_settings, {"label": "阿青"})
    pid = persona["id"]
    raw_tools = [
        {"name": "read_post", "description": "读帖", "inputSchema": {"type": "object", "properties": {"id": {"type": "string"}}, "required": ["id"]}},
    ]
    tools, _ = tool_packages._normalize_catalog(raw_tools)
    monkeypatch.setattr(tool_packages, "_load_catalog", lambda endpoint, token="": (tools, []))
    pkg = tool_packages.add_package(isolated_settings, {
        "label": "小花园", "summary": "论坛", "instructions": "固定指南", "endpoint": "https://mcp.example/g", "token": "",
    })
    tool_packages.set_persona_package(
        isolated_settings, pid, pkg["id"], enabled=True, fixed_injection=False, on_demand=False, allowed_tools=["read_post"],
    )

    ts_before = daily_toolset.build_toolset(isolated_settings, pid)

    saved = daily_tool_dispatch._execute_memory_tool(
        isolated_settings, pid, "turn_1", 1, "save_tool_experience",
        {"package_id": pkg["id"], "tool_name": "read_post", "body": "传纯数字帖子ID更稳定"},
        set(), {"used": 0},
    )
    assert saved["scope"] == "personal" and saved["status"] == "published"

    listed = daily_tool_dispatch._execute_memory_tool(
        isolated_settings, pid, "turn_1", 2, "list_tool_experiences",
        {"package_id": pkg["id"], "tool_name": "read_post"},
        set(), {"used": 0},
    )
    assert any(i["id"] == saved["id"] for i in listed["items"])

    revised = daily_tool_dispatch._execute_memory_tool(
        isolated_settings, pid, "turn_1", 3, "revise_tool_experience",
        {"experience_id": saved["id"], "expected_revision": 1, "body": "传纯数字帖子ID，不能传URL"},
        set(), {"used": 0},
    )
    assert revised["revision"] == 2

    # D1: Even for a RESIDENT package, adding/revising/retiring experiences NEVER changes ToolSet.guides or tools!
    ts_after_save = daily_toolset.build_toolset(isolated_settings, pid)
    assert ts_after_save.tools == ts_before.tools
    assert ts_after_save.guides == ts_before.guides
    assert "传纯数字帖子ID" not in ts_after_save.guides

    retired = daily_tool_dispatch._execute_memory_tool(
        isolated_settings, pid, "turn_1", 4, "retire_tool_experience",
        {"experience_id": saved["id"], "expected_revision": 2, "reason": "不再适用"},
        set(), {"used": 0},
    )
    assert retired["status"] == "retired"
    ts_after_retire = daily_toolset.build_toolset(isolated_settings, pid)
    assert ts_after_retire.guides == ts_before.guides


def test_experience_priority_order_and_failure_feedback(client, settings, monkeypatch):
    persona, pkg = _seed(
        client, settings, monkeypatch,
        tools=[TOOL_READ, TOOL_WRITE], allowed=["read_board", "write_post"], fixed=False,
    )
    pid, pkg_id = persona["id"], pkg["id"]
    tool_packages.set_persona_package(
        settings, pid, pkg_id, enabled=True, fixed_injection=False, on_demand=True,
        allowed_tools=["read_board", "write_post"],
    )

    # Create 4 experiences covering all 4 priority tiers
    exp_store.save_experience(settings, pkg_id, "4-包级共享经验", scope="shared", author_kind="user", publish_now=True)
    exp_store.save_experience(settings, pkg_id, "3-包级个人经验", scope="personal", persona_id=pid, author_kind="ai")
    exp_store.save_experience(settings, pkg_id, "2-工具级共享经验", scope="shared", tool_key="write_post", author_kind="user", publish_now=True)
    exp_store.save_experience(settings, pkg_id, "1-工具级个人经验", scope="personal", persona_id=pid, tool_key="write_post", author_kind="ai")

    # D2: Top 3 in strict priority order: personal-tool > shared-tool > personal-pkg
    schema_w = daily_toolset.describe_schema(settings, pid, "write_post", pkg_id)
    assert [n["body"] for n in schema_w["experience_notes"]] == [
        "1-工具级个人经验", "2-工具级共享经验", "3-包级个人经验",
    ]
    assert [n["scope"] for n in schema_w["experience_notes"]] == ["personal", "shared", "personal"]

    # D3: Parameter validation failure attaches related_experiences
    ts = daily_toolset.build_toolset(settings, pid)
    bad = _body(daily_external_tools._run_external_tool(
        settings, pid, "unused", "unused",
        _call("call_package_tool", {"package_id": pkg_id, "tool_name": "write_post", "arguments": {"title": 999}}),
        toolset=ts, loaded={},
    ))
    assert bad["ok"] is False
    assert [n["body"] for n in bad["related_experiences"]] == [
        "1-工具级个人经验", "2-工具级共享经验", "3-包级个人经验",
    ]

    # D3: Business failure attaches related_experiences; unknown write outcome does NOT; success does NOT
    monkeypatch.setattr(tool_packages, "call_tool", lambda *a, **kw: ({"ok": False, "error": "标题格式不合法"}, False))
    biz_fail = _body(daily_external_tools._run_external_tool(
        settings, pid, "unused", "unused",
        _call("call_package_tool", {"package_id": pkg_id, "tool_name": "write_post", "arguments": {"title": "测试"}}),
        toolset=ts, loaded={},
    ))
    assert biz_fail["ok"] is False and len(biz_fail["related_experiences"]) == 3

    monkeypatch.setattr(tool_packages, "call_tool", lambda *a, **kw: ({"ok": False, "status": "unknown", "error": "远端超时结果未知"}, False))
    unk_fail = _body(daily_external_tools._run_external_tool(
        settings, pid, "unused", "unused",
        _call("call_package_tool", {"package_id": pkg_id, "tool_name": "write_post", "arguments": {"title": "测试"}}),
        toolset=ts, loaded={},
    ))
    assert unk_fail["ok"] is False and "related_experiences" not in unk_fail

    monkeypatch.setattr(tool_packages, "call_tool", lambda *a, **kw: ({"ok": True, "post_id": "101"}, False))
    ok_res = _body(daily_external_tools._run_external_tool(
        settings, pid, "unused", "unused",
        _call("call_package_tool", {"package_id": pkg_id, "tool_name": "write_post", "arguments": {"title": "测试"}}),
        toolset=ts, loaded={},
    ))
    assert ok_res == {"ok": True, "post_id": "101"}
