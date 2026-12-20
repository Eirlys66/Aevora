"""Deferred builtin descriptions preserve native tools and all execution guards."""

from app.services import daily_recall_engine

from app.services import daily_tool_dispatch
from app.services import daily_model_io
from app.services import daily_tool_definitions
import copy
import json

import pytest

from app.db import connect
from app.services import daily_builtin_tools as builtin, daily_executor
from app.services import daily_web_tools, tool_packages
from test_daily_time_usage import _setup
from test_daily_toolset_batch2 import _call


def _send(client, conv, key="builtin-request-0001"):
    response = client.post(f"/api/daily/conversations/{conv}/turns", json={
        "content": "合成工具测试", "idempotency_key": key})
    assert response.status_code == 200, response.text
    return response.json()


def _model(monkeypatch, actions):
    seen = []
    monkeypatch.setattr(daily_model_io, "_TOOL_SUPPORT_CACHE", {})

    def request(profile, messages, tools=None):
        receipt = daily_model_io._MODEL_HTTP_RECEIPT.get()
        if receipt is not None:
            receipt.set()
        seen.append((copy.deepcopy(messages), copy.deepcopy(tools)))
        calls = actions[len(seen) - 1] if len(seen) <= len(actions) else []
        return {"content": "" if calls else "测试完成", "tool_calls": calls}

    monkeypatch.setattr(daily_model_io, "_request_model", request)
    return seen


def _result(seen, call_id):
    return json.loads(next(m["content"] for m in seen[-1][0]
                          if m.get("tool_call_id") == call_id))


def test_daily_request_keeps_common_memory_tools_and_reduces_definitions(client, settings, monkeypatch):
    conv = _setup(client, monkeypatch)
    seen = _model(monkeypatch, [])
    _send(client, conv)
    actual = seen[0][1]
    names = {t["function"]["name"] for t in actual}
    assert builtin.RESIDENT_NAMES <= names
    assert {builtin.LOAD_TOOL, builtin.CALL_TOOL} <= names
    assert "read_memory_sources" not in names and "merge_core_memories" not in names
    assert "read_worldbook_section" not in names and "run_shell" not in names
    assert len(json.dumps(actual, ensure_ascii=False)) < len(json.dumps(
        daily_tool_definitions.MEMORY_TOOLS + daily_tool_definitions.EXTERNAL_TOOLS, ensure_ascii=False))
    categorized = builtin.RESIDENT_NAMES | frozenset(
        name for _, tools in builtin.GROUPS.values() for name in tools)
    assert {t["function"]["name"] for t in daily_tool_definitions.MEMORY_TOOLS} <= categorized


def test_discover_and_call_keep_native_prefix_and_receipts_across_turns(client, settings, monkeypatch):
    conv = _setup(client, monkeypatch)
    load = _call(builtin.LOAD_TOOL, {"group": "worldbook"}) | {"id": "load-worldbook"}
    call = _call(builtin.CALL_TOOL, {"tool_name": "list_worldbook_sections", "arguments": {}}) | {"id": "read-directory"}
    seen = _model(monkeypatch, [[load], [call]])
    body = _send(client, conv)
    assert len(seen) == 3
    assert seen[0][1] == seen[1][1] == seen[2][1]
    assert seen[0][0][0] == seen[1][0][0] == seen[2][0][0]
    discovery = _result(seen, "load-worldbook")
    assert discovery["ok"] is True
    assert {t["function"]["name"] for t in discovery["result"]["tools"]} == {
        "list_worldbook_sections", "read_worldbook_section"}
    assert all("parameters" in t["function"] for t in discovery["result"]["tools"])
    assert _result(seen, "read-directory")["ok"] is True
    conn = connect(settings.db_path)
    rows = conn.execute("SELECT sent_at FROM daily_turn_context_items WHERE turn_id=?",
                        (body["turn"]["id"],)).fetchall()
    conn.close()
    assert len(rows) == 4 and all(r["sent_at"] for r in rows)
    _send(client, conv, "builtin-request-0002")
    assert seen[-1][1] == seen[0][1]
    assert any(m.get("tool_call_id") == "load-worldbook" for m in seen[-1][0])


def test_known_internal_arguments_do_not_require_loading(client, settings, monkeypatch):
    conv = _setup(client, monkeypatch)
    call = _call(builtin.CALL_TOOL, {"tool_name": "list_worldbook_sections", "arguments": {}})
    seen = _model(monkeypatch, [[call]])
    _send(client, conv)
    assert len(seen) == 2 and _result(seen, call["id"])["ok"] is True


@pytest.mark.parametrize("name,arguments", [
    ("load_internal_tools", {"group": "worldbook"}),
    ("call_package_tool", {"package_id": "not-internal", "tool_name": "delete_post", "arguments": {}}),
    ("not_registered", {}),
    ("run_shell", {"command": "echo blocked"}),
    ("search_web", {"query": "blocked"}),
    ("list_memories", {"limit": "wrong type"}),
])
def test_internal_wrapper_rejects_unknown_disabled_or_invalid_without_side_effects(
        client, settings, monkeypatch, name, arguments):
    monkeypatch.setenv("AEVORA_EXEC_ENABLED", "0")
    conv = _setup(client, monkeypatch)
    monkeypatch.setattr(daily_tool_definitions, "dynamic_tools", lambda settings: [])
    call = _call(builtin.CALL_TOOL, {"tool_name": name, "arguments": arguments})
    seen = _model(monkeypatch, [[call]])
    def forbidden(*args, **kwargs):
        raise AssertionError("invalid builtin calls must never reach executors")
    monkeypatch.setattr(daily_executor, "call", forbidden)
    monkeypatch.setattr(tool_packages, "call_tool", forbidden)
    monkeypatch.setattr(daily_tool_dispatch, "_run_memory_tool", forbidden)
    _send(client, conv)
    assert len(seen) == 2 and _result(seen, call["id"])["ok"] is False


@pytest.mark.parametrize("wrapped", [False, True])
def test_web_tool_uses_real_builtin_dispatch(client, settings, monkeypatch, wrapped):
    conv = _setup(client, monkeypatch)
    web = {"type": "function", "function": {"name": "search_web", "description": "合成搜索",
        "parameters": {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"], "additionalProperties": False}}}
    monkeypatch.setattr(daily_tool_definitions, "dynamic_tools", lambda settings: [web])
    executed = []
    monkeypatch.setattr(daily_web_tools, "execute", lambda *args:
                        executed.append(args[1:]) or {"results": [{"title": "合成结果"}]})
    call = _call(builtin.CALL_TOOL, {"tool_name": "search_web", "arguments": {"query": "合成"}}) if wrapped else _call("search_web", {"query": "合成"})
    seen = _model(monkeypatch, [[call]])
    _send(client, conv)
    assert executed == [("search_web", {"query": "合成"})]
    assert _result(seen, call["id"])["ok"] is True
    assert "search_web" not in {t["function"]["name"] for t in seen[0][1]}
    conn = connect(settings.db_path)
    result_row = conn.execute("SELECT trust_class FROM daily_turn_context_items WHERE kind='tool_result'").fetchone()
    conn.close()
    assert result_row["trust_class"] == "external_data"


def test_wrapped_shell_keeps_existing_confirmation(client, settings, monkeypatch):
    monkeypatch.setenv("AEVORA_RUN_SHELL_REQUIRE_APPROVAL", "1")
    monkeypatch.setenv("AEVORA_EXEC_ENABLED", "1")
    conv = _setup(client, monkeypatch)
    seen = _model(monkeypatch, [[_call(builtin.CALL_TOOL, {
        "tool_name": "run_shell", "arguments": {"command": "echo synthetic"}})]])
    def forbidden(*args, **kwargs):
        raise AssertionError("shell must wait for its existing owner confirmation")
    monkeypatch.setattr(daily_executor, "call", forbidden)
    _send(client, conv)
    conn = connect(settings.db_path)
    rows = conn.execute("SELECT status FROM daily_tool_approvals").fetchall()
    conn.close()
    assert len(rows) == 1 and rows[0]["status"] == "pending"
    assert len(seen) == 1


def test_wrapped_files_keep_conversation_identity(client, settings, monkeypatch):
    monkeypatch.setenv("AEVORA_EXEC_ENABLED", "1")
    conv = _setup(client, monkeypatch)
    executed = []
    monkeypatch.setattr(daily_executor, "call", lambda *args:
                        executed.append(args) or {"ok": True, "content": "合成文件"})
    call = _call(builtin.CALL_TOOL, {"tool_name": "read_file", "arguments": {"path": "note.txt"}})
    seen = _model(monkeypatch, [[call]])
    _send(client, conv)
    assert len(executed) == 1 and executed[0][2] == conv
    assert executed[0][3:] == ("read_file", {"path": "note.txt"})
    assert _result(seen, call["id"])["ok"] is True


def test_wrapped_memory_read_preserves_persona_boundary(client, settings, monkeypatch):
    from test_digest_proactive_tools import _seed_one_turn, _create_atomic
    persona, _, _, user, assistant = _seed_one_turn(client, settings, monkeypatch)
    memory = _create_atomic(settings, persona, user, assistant)
    other = _setup(client, monkeypatch)
    call = _call(builtin.CALL_TOOL, {"tool_name": "read_memory", "arguments": {"memory_id": memory["id"]}})
    seen = _model(monkeypatch, [[call]])
    _send(client, other)
    result = _result(seen, call["id"])
    assert result["ok"] is False
    assert "疫苗" not in json.dumps(result, ensure_ascii=False)


def test_wrapped_sources_only_grant_card_writes_after_model_has_seen_them(client, settings, monkeypatch):
    from test_digest_proactive_tools import _seed_one_turn, _create_atomic
    persona, conv, _, user, assistant = _seed_one_turn(client, settings, monkeypatch)
    memory = _create_atomic(settings, persona, user, assistant)
    conn = connect(settings.db_path)
    revision = conn.execute("SELECT current_revision_id FROM daily_atomic_memories WHERE id=?", (memory["id"],)).fetchone()[0]
    conn.close()
    async def no_recall(*args, **kwargs):
        return {"context": "", "injected": [], "reserved": [], "scores": {}, "engine": "v2"}
    monkeypatch.setattr(daily_recall_engine, "prepare", no_recall)
    read = _call(builtin.CALL_TOOL, {"tool_name": "read_memory_sources", "arguments": {
        "memory_id": memory["id"], "revision_id": revision, "source_refs": [1]}}) | {"id": "read-source"}
    arguments = {"operation": "create", "title": "合成评论", "body": "依据已读原文保存的合成评论。",
                 "memory_sources": [{"memory_id": memory["id"], "revision_id": revision, "source_refs": [1]}]}
    premature = _call(builtin.CALL_TOOL, {"tool_name": "save_emotion_card", "arguments": arguments}) | {"id": "premature-card"}
    after_read = _call(builtin.CALL_TOOL, {"tool_name": "save_emotion_card", "arguments": arguments}) | {"id": "after-read-card"}
    seen = _model(monkeypatch, [[read, premature], [after_read]])
    _send(client, conv)
    assert _result(seen, "read-source")["ok"] is True
    assert _result(seen, "premature-card")["ok"] is False
    assert _result(seen, "after-read-card")["ok"] is True
    assert seen[0][1] == seen[1][1] == seen[2][1]


def test_run_shell_executes_without_approval_by_default_including_wake(client, settings, monkeypatch):
    """Default behavior: run_shell executes in sandbox without approval in both normal chat and autonomous wake."""
    import asyncio
    from app.services import daily_autonomy_wake

    monkeypatch.delenv("AEVORA_RUN_SHELL_REQUIRE_APPROVAL", raising=False)
    monkeypatch.setenv("AEVORA_EXEC_ENABLED", "1")
    conv = _setup(client, monkeypatch)
    executed: list[str] = []
    monkeypatch.setattr(
        daily_executor,
        "call",
        lambda _s, _p, _c, name, args: executed.append(f"{name}:{args.get('command', '')}") or {"ok": True, "exit_code": 0, "stdout": "ok"},
    )

    # 1) Normal chat executes run_shell directly without approval
    _model(monkeypatch, [[_call(builtin.CALL_TOOL, {"tool_name": "run_shell", "arguments": {"command": "echo hi-chat"}})]])
    _send(client, conv)
    assert "run_shell:echo hi-chat" in executed
    conn = connect(settings.db_path)
    approvals = conn.execute("SELECT * FROM daily_tool_approvals").fetchall()
    conn.close()
    assert approvals == []

    # 2) Autonomous wake also executes run_shell directly without blocking
    _model(monkeypatch, [[_call("run_shell", {"command": "echo hi-wake"})]])
    wake_res = asyncio.run(
        daily_autonomy_wake.trigger_wake(
            settings, conv, source="natural", reason="定时发邮件", enforce_limits=False,
        )
    )
    assert wake_res.get("messages")
    assert "run_shell:echo hi-wake" in executed
