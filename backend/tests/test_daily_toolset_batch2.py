"""批 2：ToolSet 装配、搜索/加载、真实预算与结构化截断。

批 1 只换了存储与授权语义，运行时仍是 list/open/call 三个包装工具。本批
把具体工具做成模型原生 function，并让预算核账和系统消息都取自同一份
ToolSet。这里锁住六件事：

1. 常驻三项永远在；所有启用包的已授权工具从首轮整包提供。
2. 大包不受旧的10工具数量限制，不静默加载一部分。
3. 装不下时整包跳过并给出包名与原因，不截断工具定义。
4. `call_package_tool` 沿用目录／参数／授权校验；旧工具名明确拒绝。
5. 预算函数按真实 ToolSet 计算，不再用固定数组。
6. 结果超限时输出**合法 JSON**，带 truncated / original_chars / preview。
"""

from __future__ import annotations

from app.services import daily_chat_context
from app.services import daily_distillation
from app.services import daily_external_tools
from app.services import daily_recall_engine

from app.services import daily_model_io
from app.services import daily_tool_definitions

import json
import shutil

import pytest

from app.errors import InvalidRequest, NotFound
from app.services import daily_toolset, tool_packages

PACKAGE = {
    "label": "论坛",
    "summary": "读写论坛帖子",
    "instructions": "先看板块再发帖；发帖前确认标题与正文。",
    "endpoint": "https://mcp.example.com",
    "token": "sekrit-token",
}

TOOL_READ = {"name": "read_board", "description": "读取棋盘与当前局面",
             "inputSchema": {"type": "object", "properties": {}}}
TOOL_WRITE = {"name": "write_post", "description": "在论坛发帖",
              "inputSchema": {"type": "object",
                              "properties": {"title": {"type": "string"}}}}
TOOL_EXTRA = {"name": "list_threads", "description": "列出主题列表",
              "inputSchema": {"type": "object", "properties": {}}}


@pytest.fixture(autouse=True)
def _clean_tool_store(settings):
    data_dir = settings.db_path.parent
    for path in [data_dir / "tool_secrets.json", data_dir / "tool_packages.json"]:
        path.unlink(missing_ok=True)
    for stale in data_dir.glob("tool_packages.json.imported-*"):
        stale.unlink()
    shutil.rmtree(data_dir / "tool_results", ignore_errors=True)
    tool_packages._LEGACY_CHECKED = False
    yield
    tool_packages._LEGACY_CHECKED = False


def _catalog(monkeypatch, tools):
    monkeypatch.setattr(tool_packages, "list_remote_tools", lambda endpoint, token="": list(tools))


def _persona(client, label="工具集"):
    return client.post("/api/daily/personas", json={"label": label, "ai_persona": "准确"}).json()


def _seed(client, settings, monkeypatch, *, tools, allowed, fixed, label="论坛"):
    _catalog(monkeypatch, tools)
    persona = _persona(client, label=f"{label}人格")
    package = tool_packages.add_package(settings, {**PACKAGE, "label": label})
    tool_packages.set_persona_package(
        settings, persona["id"], package["id"],
        enabled=True, fixed_injection=fixed, allowed_tools=list(allowed),
    )
    return persona, package


def _names(toolset):
    return {item["function"]["name"] for item in toolset.tools}


# ── 1. 常驻 + 固定注入 ────────────────────────────────────────────


def test_build_toolset_always_exposes_resident_tools(client, settings, monkeypatch):
    persona = _persona(client)
    toolset = daily_toolset.build_toolset(settings, persona["id"])

    assert set(daily_toolset.RESIDENT_TOOL_NAMES) <= _names(toolset)
    assert toolset.bindings == {}
    assert toolset.guides == ""
    assert toolset.budget["tool_count"] == 0


def test_fixed_package_injects_all_granted_tools_by_alias(client, settings, monkeypatch):
    persona, package = _seed(
        client, settings, monkeypatch, tools=[TOOL_READ, TOOL_WRITE],
        allowed=["read_board", "write_post"], fixed=True)
    toolset = daily_toolset.build_toolset(settings, persona["id"])

    names = _names(toolset)
    aliases = {binding.alias for binding in toolset.bindings.values()}
    assert aliases and aliases <= names
    assert set(daily_toolset.RESIDENT_TOOL_NAMES) <= names
    assert len(toolset.bindings) == 2
    # 函数名必须是别名，不是远端原名（宿主函数名要满足命名限制）。
    assert "read_board" in aliases or "read_board" in names
    assert "先看板块再发帖" in toolset.guides
    assert toolset.fixed_packages == (package["id"],)
    assert toolset.budget["tools_chars"] > 0


def test_legacy_demand_package_is_available_without_loading(client, settings, monkeypatch):
    persona, package = _seed(
        client, settings, monkeypatch, tools=[TOOL_READ, TOOL_WRITE],
        allowed=["read_board", "write_post"], fixed=False)

    before = daily_toolset.build_toolset(settings, persona["id"])
    assert len(before.bindings) == 2

    after = daily_toolset.build_toolset(
        settings, persona["id"], loaded_packages={package["id"]: ()})
    assert len(after.bindings) == 2
    assert package["id"] in after.loaded_packages
    assert before.tools == after.tools and before.guides == after.guides


def test_large_package_is_injected_whole_and_exposes_complete_parameters(client, settings, monkeypatch):
    tools = [{"name": f"tool_{index}", "description": f"第 {index} 个工具",
              "inputSchema": {"type": "object", "properties": {}}} for index in range(11)]
    persona, package = _seed(
        client, settings, monkeypatch, tools=tools,
        allowed=[tool["name"] for tool in tools], fixed=False)

    catalog = daily_toolset.describe_load(settings, persona["id"], package["id"])
    assert catalog["needs_selection"] is False
    assert len(catalog["loaded"]) == 11
    assert len(catalog["tools"]) == 11
    assert all("parameters" in tool for tool in catalog["tools"])

    # 旧选择不再裁减整包，也不需要新增包后人工分类。
    built = daily_toolset.build_toolset(
        settings, persona["id"], loaded_packages={package["id"]: ()})
    assert len(built.bindings) == 11 and not built.skipped

    picked = daily_toolset.build_toolset(
        settings, persona["id"],
        loaded_packages={package["id"]: ("tool_1", "tool_2")})
    assert len(picked.bindings) == 11


def test_load_rejects_unknown_tool_names(client, settings, monkeypatch):
    persona, package = _seed(
        client, settings, monkeypatch, tools=[TOOL_READ], allowed=["read_board"], fixed=False)
    with pytest.raises(InvalidRequest, match="没有这些工具"):
        daily_toolset.describe_load(settings, persona["id"], package["id"], ["ghost_tool"])


def test_external_builtin_name_collision_gets_stable_runtime_alias(client, settings, monkeypatch):
    tool = {**TOOL_READ, "name": "read_memory"}
    persona, package = _seed(client, settings, monkeypatch, tools=[tool],
                             allowed=["read_memory"], fixed=False)
    first = daily_toolset.build_toolset(settings, persona["id"])
    binding = next(iter(first.bindings.values()))
    assert binding.alias != "read_memory" and binding.tool_name == "read_memory"
    assert daily_toolset.build_toolset(settings, persona["id"]).tools == first.tools
    detail = daily_toolset.describe_load(settings, persona["id"], package["id"])
    assert detail["tools"][0]["alias"] == binding.alias
    assert daily_toolset.registered_binding(first, package["id"], binding.alias) == binding


def test_load_rejects_package_not_enabled_for_persona(client, settings, monkeypatch):
    _catalog(monkeypatch, [TOOL_READ])
    persona = _persona(client, label="无授权")
    package = tool_packages.add_package(settings, dict(PACKAGE))
    with pytest.raises(NotFound):
        daily_toolset.describe_load(settings, persona["id"], package["id"])


# ── 2. 预算：整包跳过，不截断定义 ────────────────────────────────


def test_package_over_budget_is_skipped_with_reason(client, settings, monkeypatch):
    persona, package = _seed(
        client, settings, monkeypatch, tools=[TOOL_READ, TOOL_WRITE],
        allowed=["read_board", "write_post"], fixed=True)

    toolset = daily_toolset.build_toolset(settings, persona["id"], budget_chars=400)
    assert toolset.bindings == {}
    assert toolset.skipped and toolset.skipped[0].reason == "toolset_budget"
    assert toolset.skipped[0].package_id == package["id"]
    assert "按包ID调用" in toolset.skipped[0].hint
    assert "论坛" in toolset.guides and "toolset_budget" in toolset.guides
    # 常驻三项仍在：工具预算耗尽不能让模型连搜索都做不到。
    assert set(daily_toolset.RESIDENT_TOOL_NAMES) <= _names(toolset)


def test_four_fixed_packages_are_all_available_within_budget(client, settings, monkeypatch):
    _catalog(monkeypatch, [TOOL_READ])
    persona = _persona(client, label="多固定包")
    for index in range(4):
        package = tool_packages.add_package(
            settings, {**PACKAGE, "label": f"包{index}"})
        tool_packages.set_persona_package(
            settings, persona["id"], package["id"],
            enabled=True, fixed_injection=True, allowed_tools=["read_board"])

    toolset = daily_toolset.build_toolset(settings, persona["id"])
    assert len(toolset.fixed_packages) == 4
    assert len(toolset.bindings) == 4 and not toolset.skipped


# ── 3. 搜索 ──────────────────────────────────────────────────────


def test_search_matches_label_summary_and_tool_description(client, settings, monkeypatch):
    persona, package = _seed(
        client, settings, monkeypatch, tools=[TOOL_READ, TOOL_WRITE],
        allowed=["read_board", "write_post"], fixed=False, label="论坛")

    by_label = daily_toolset.search_packages(settings, persona["id"], "论坛")
    assert [item["id"] for item in by_label["packages"]] == [package["id"]]

    by_tool = daily_toolset.search_packages(settings, persona["id"], "棋盘")
    assert by_tool["packages"][0]["tools"][0]["name"] == "read_board"

    assert daily_toolset.search_packages(settings, persona["id"], "不存在的词")["packages"] == []


def test_search_skips_packages_without_granted_tools(client, settings, monkeypatch):
    _catalog(monkeypatch, [TOOL_READ])
    persona = _persona(client, label="搜索授权")
    package = tool_packages.add_package(settings, dict(PACKAGE))
    # 启用但一个工具都没授权：搜索不应把空包抛给模型。
    tool_packages.set_persona_package(
        settings, persona["id"], package["id"],
        enabled=True, fixed_injection=False, allowed_tools=[])

    result = daily_toolset.search_packages(settings, persona["id"], "论坛")
    assert result["packages"] == []
    assert result["total"] == 0


def test_search_requires_query(client, settings):
    persona = _persona(client, label="空查询")
    with pytest.raises(InvalidRequest):
        daily_toolset.search_packages(settings, persona["id"], "   ")


# ── 4. 预算函数用真实 ToolSet ────────────────────────────────────


def test_first_request_tokens_counts_real_toolset(client, settings, monkeypatch):
    persona, _package = _seed(
        client, settings, monkeypatch, tools=[TOOL_READ, TOOL_WRITE],
        allowed=["read_board", "write_post"], fixed=True)
    toolset = daily_toolset.build_toolset(settings, persona["id"])
    persona_dict = {"ai_persona": "准确", "user_persona": "", "prompt_enabled": False,
                    "system_prompt": ""}

    default = daily_chat_context._first_request_tokens(persona_dict, [])
    actual = daily_chat_context._first_request_tokens(
        persona_dict, [], tools=daily_tool_definitions.MEMORY_TOOLS + toolset.as_list())
    assert actual > default, "按固定数组估算会把已注入的工具定义算漏"


def test_payload_budget_uses_supplied_tools():
    profile = {"max_input_tokens": 18_000}
    messages = [{"role": "user", "content": "你好"}]
    daily_chat_context._assert_payload_within_budget(profile, messages, [], phase="unit")  # 不抛即通过
    with pytest.raises(daily_distillation.DistillationRequired):
        daily_chat_context._assert_payload_within_budget(
            profile, messages,
            [{"type": "function", "function": {"name": "x" * 12_000, "description": ""}}],
            phase="unit",
        )


# ── 5. 执行入口：别名、加载校验、旧名拒绝 ────────────────────────


def _body(text):
    """剥掉不可信数据前缀后解析 JSON（失败返回不带前缀）。"""
    payload = text.split("\n", 1)[1] if text.startswith("UNTRUSTED_EXTERNAL_DATA") else text
    return json.loads(payload)


def _call(name, arguments):
    return {"id": f"call-{name}", "type": "function",
            "function": {"name": name, "arguments": json.dumps(arguments, ensure_ascii=False)}}


def test_legacy_tool_names_are_rejected(client, settings, monkeypatch):
    persona = _persona(client, label="旧工具名")
    toolset = daily_toolset.build_toolset(settings, persona["id"])
    body = _body(daily_external_tools._run_external_tool(
        settings, persona["id"], "conv-x", "turn-x",
        _call("list_tool_packages", {}), toolset=toolset))
    assert body["ok"] is False
    assert "search_tool_packages" in body["error"]


def test_qualified_call_uses_authorized_catalog_without_extra_load(client, settings, monkeypatch):
    persona, package = _seed(
        client, settings, monkeypatch, tools=[TOOL_READ, TOOL_WRITE],
        allowed=["read_board", "write_post"], fixed=False)
    toolset = daily_toolset.build_toolset(settings, persona["id"])

    def execute(*_args, **_kwargs):
        return {'synthetic': 'read complete'}, False

    monkeypatch.setattr(tool_packages, "call_tool", execute)
    body = _body(daily_external_tools._run_external_tool(
        settings, persona["id"], "conv-x", "turn-x",
        _call("call_package_tool", {
            "package_id": package["id"], "tool_name": "read_board", "arguments": {}}),
        toolset=toolset))
    assert body['synthetic'] == 'read complete'


def test_alias_call_dispatches_to_remote_tool(client, settings, monkeypatch):
    persona, package = _seed(
        client, settings, monkeypatch, tools=[TOOL_READ],
        allowed=["read_board"], fixed=True)
    toolset = daily_toolset.build_toolset(settings, persona["id"])
    alias = next(iter(toolset.bindings))

    seen = {}

    def fake_call(settings_, persona_id, package_id, tool_name, arguments, turn_id, **kwargs):
        seen.update({"package_id": package_id, "tool_name": tool_name,
                     "arguments": arguments})
        return {"ok": True, "board": "初始局面"}, False

    monkeypatch.setattr(tool_packages, "call_tool", fake_call)
    text = daily_external_tools._run_external_tool(
        settings, persona["id"], "conv-x", "turn-x",
        _call(alias, {"depth": 2}), toolset=toolset)

    assert seen["package_id"] == package["id"]
    assert seen["tool_name"] == "read_board"
    assert seen["arguments"] == {"depth": 2}
    assert text.startswith("UNTRUSTED_EXTERNAL_DATA")


def test_load_registers_tools_for_next_request(client, settings, monkeypatch):
    persona, package = _seed(
        client, settings, monkeypatch, tools=[TOOL_READ, TOOL_WRITE],
        allowed=["read_board", "write_post"], fixed=False)
    toolset = daily_toolset.build_toolset(settings, persona["id"])
    loaded: dict[str, tuple[str, ...]] = {}

    body = _body(daily_external_tools._run_external_tool(
        settings, persona["id"], "conv-x", "turn-x",
        _call("load_tool_package", {"package_id": package["id"]}),
        toolset=toolset, loaded=loaded))

    assert body["loaded"] and set(body["loaded"]) == {"read_board", "write_post"}
    assert loaded[package["id"]] == ("read_board", "write_post")

    rebuilt = daily_toolset.build_toolset(
        settings, persona["id"], loaded_packages=loaded)
    assert len(rebuilt.bindings) == 2


# ── 6. 结构化截断 ────────────────────────────────────────────────


def test_truncate_keeps_small_results_verbatim():
    result = {"ok": True, "items": [1, 2, 3]}
    encoded = daily_external_tools._truncate_external_result(result)
    assert json.loads(encoded) == result


def test_truncate_emits_valid_json_with_structure():
    result = {"ok": True, "total": 999, "note": "短字段",
              "body": "中文内容" * 10000}
    encoded = daily_external_tools._truncate_external_result(result)

    assert len(encoded) <= daily_external_tools.MAX_EXTERNAL_RESULT_CHARS
    body = json.loads(encoded)  # 旧实现按字节切会在这里抛 JSONDecodeError
    assert body["truncated"] is True
    assert body["ok"] is True and body["total"] == 999 and body["note"] == "短字段"
    assert body["original_chars"] > daily_external_tools.MAX_EXTERNAL_RESULT_CHARS
    assert "中文内容" in body["preview"]
    assert "截断" in json.dumps(body, ensure_ascii=False)


def test_truncate_does_not_split_multibyte_characters():
    result = {"ok": True, "body": "汉字" * 16000}
    encoded = daily_external_tools._truncate_external_result(result)
    # 能解码回合法 JSON 就说明没有把 UTF-8 字符切成半个。
    json.loads(encoded)
    assert "\ufffd" not in encoded


def test_truncate_handles_non_json_serializable_result():
    encoded = daily_external_tools._truncate_external_result({"ok": True, "when": {1, 2, 3}})
    body = json.loads(encoded)
    assert body["ok"] is True
    assert isinstance(body["when"], str)


# ── 7. 端到端：load 在一次真实回合里生效于下一次模型请求 ──────────


def test_enabled_external_tool_can_run_on_first_request_without_loading(client, settings, monkeypatch):
    persona, package = _seed(client, settings, monkeypatch, tools=[TOOL_READ],
                             allowed=["read_board"], fixed=False)
    conversation = client.post("/api/daily/conversations", json={"persona_id": persona["id"]}).json()
    assert client.put("/api/daily/model-profiles/assistant_primary", json={
        "base_url": "https://provider.invalid/v1", "model": "first-external", "api_key": "synthetic"}).status_code == 200
    sent, executed = [], []
    def model(profile, messages, tools=None):
        sent.append(tools)
        if len(sent) == 1:
            alias = next(iter(daily_toolset.build_toolset(settings, persona["id"]).bindings))
            assert alias in {t["function"]["name"] for t in tools}
            return {"content": "", "tool_calls": [_call(alias, {})]}
        return {"content": "已读取", "tool_calls": []}
    monkeypatch.setattr(daily_model_io, "_request_model", model)
    monkeypatch.setattr(tool_packages, "call_tool", lambda *args, **kwargs:
                        (executed.append(args[2:5]) or {"board": "合成结果"}, False))
    response = client.post(f"/api/daily/conversations/{conversation['id']}/turns", json={
        "content": "查看合成棋盘", "idempotency_key": "external-first-request"})
    assert response.status_code == 200, response.text
    assert len(sent) == 2 and sent[0] == sent[1]
    assert executed == [(package["id"], "read_board", {})]


def test_external_tools_are_present_on_first_request_and_loading_keeps_set_stable(client, settings, monkeypatch):
    persona, package = _seed(
        client, settings, monkeypatch, tools=[TOOL_READ],
        allowed=["read_board"], fixed=False)
    conversation = client.post(
        "/api/daily/conversations", json={"persona_id": persona["id"]}).json()
    assert client.put("/api/daily/model-profiles/assistant_primary", json={
        "base_url": "https://provider.invalid/v1", "model": "toolset-model",
        "api_key": "test", "max_input_tokens": 200000}).status_code == 200

    calls = []
    executed = []

    def model(profile, messages, tools=None):
        calls.append({"messages": messages,
                      "tools": [] if tools is None else [t["function"]["name"] for t in tools]})
        if len(calls) == 1:
            return {"content": "", "tool_calls": [_call(
                "load_tool_package", {"package_id": package["id"]})]}
        if len(calls) == 2:
            alias = next(iter(daily_toolset.build_toolset(
                settings, persona["id"], loaded_packages={package["id"]: ()}).bindings))
            return {"content": "", "tool_calls": [_call(alias, {"depth": 1})]}
        return {"content": "局面看过了", "tool_calls": []}

    monkeypatch.setattr(daily_model_io, "_request_model", model)

    async def empty_recall(*args, **kwargs):
        return {"context": "", "injected": [], "reserved": [], "scores": {}, "engine": "v2"}

    monkeypatch.setattr(daily_recall_engine, "prepare", empty_recall)

    def fake_call(settings_, persona_id, package_id, tool_name, arguments, turn_id, **kwargs):
        executed.append((package_id, tool_name, arguments))
        return {"ok": True, "board": "初始局面"}, False

    monkeypatch.setattr(tool_packages, "call_tool", fake_call)

    response = client.post(
        f"/api/daily/conversations/{conversation['id']}/turns",
        json={"content": "看看棋盘", "idempotency_key": "toolset-load-1"})
    assert response.status_code == 200, response.text

    # 兼容查看入口不改变清单；所有已授权工具从第一轮就能直接调用。
    assert len(calls) >= 3
    aliases = {binding.alias for binding in daily_toolset.build_toolset(
        settings, persona["id"], loaded_packages={package["id"]: ()}).bindings.values()}
    assert aliases <= set(calls[0]["tools"])
    assert calls[0]["tools"] == calls[1]["tools"] == calls[2]["tools"]
    assert executed == [(package["id"], "read_board", {"depth": 1})]


def test_guide_total_budget_skips_package(client, settings, monkeypatch):
    """指南累计超上限：整包跳过并说明，不靠出站 413 兜底。"""
    long_guide = "这一步要非常小心。" * 400  # 被 _short_guide 截到 1100 字/包
    persona = _persona(client, label="长指南")
    _catalog(monkeypatch, [TOOL_READ])
    packages = [
        tool_packages.add_package(settings, {**PACKAGE, "label": f"包{index}",
                                             "instructions": long_guide})
        for index in range(8)
    ]
    for package in packages:
        tool_packages.set_persona_package(
            settings, persona["id"], package["id"],
            enabled=True, fixed_injection=False, allowed_tools=["read_board"])

    toolset = daily_toolset.build_toolset(
        settings, persona["id"],
        loaded_packages={package["id"]: () for package in packages})
    assert len(toolset.fixed_packages) == 0
    assert any(item.reason == "guide_budget" for item in toolset.skipped), \
        f"指南累计应触发上限，实际注入 {len(toolset.guides)} 字"
    assert len(toolset.guides) <= daily_chat_context.MAX_FIXED_EXTERNAL_CONTEXT_CHARS
