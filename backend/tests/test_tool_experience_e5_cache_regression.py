"""Batch E5 end-to-end cache-stability regression (Section XI.E).

Captures actual outbound payloads across a real daily_tool_loop turn + next turn:
- Req1: initial chat turn -> calls load_tool_package
- Req2: after load_tool_package -> calls call_package_tool with invalid arg (fails + attaches related_experiences)
- Req3: after failure -> calls call_internal_tool(list_tool_experiences) to inspect experiences
- Req4: after reading experiences -> calls call_package_tool with corrected arg (succeeds)
- Req5: after success -> calls call_internal_tool(save_tool_experience) to record new personal experience
- Req6: after saving experience -> final assistant reply
- Turn2-Req1 (Req7): next chat turn -> directly calls call_package_tool with known args (no load_tool_package)
- Turn2-Req2 (Req8): final assistant reply
Also verifies legacy pre-existing daily_conversation_tool_loads row keeps on_demand mode intact.
"""
from __future__ import annotations

import copy

from app.services import (
    daily_model_io,
    daily_recall_engine,
    daily_tool_experience_store as exp_store,
    daily_tool_loading,
    tool_packages,
)
from test_daily_toolset_batch2 import TOOL_READ, TOOL_WRITE, _body, _call, _seed


def test_full_8_step_cache_prefix_stability_across_tool_experience_lifecycle(client, settings, monkeypatch):
    persona, pkg = _seed(
        client, settings, monkeypatch,
        tools=[TOOL_READ, TOOL_WRITE],
        allowed=["read_board", "write_post"],
        fixed=False,
    )
    pid, pkg_id = persona["id"], pkg["id"]
    tool_packages.set_persona_package(
        settings, pid, pkg_id,
        enabled=True, fixed_injection=False, on_demand=True,
        allowed_tools=["read_board", "write_post"],
    )
    # Seed an existing personal experience before the turn
    exp_store.save_experience(
        settings, pkg_id, "已有个人经验：write_post 的 title 必须是字符串，不能传数字。",
        scope="personal", persona_id=pid, tool_key="write_post", author_kind="ai",
    )

    assert client.put("/api/daily/model-profiles/assistant_primary", json={
        "base_url": "https://provider.invalid/v1", "model": "synthetic", "api_key": "synthetic",
    }).status_code == 200

    conv = client.post("/api/daily/conversations", json={"persona_id": pid}).json()["id"]
    conv_legacy = client.post("/api/daily/conversations", json={"persona_id": pid}).json()["id"]
    # Legacy conversation already has a historical load record
    daily_tool_loading.remember(settings, pid, conv_legacy, {pkg_id: ("write_post",)})

    captured: list[dict] = []
    remote_calls: list[tuple] = []

    async def fake_recall(*args, **kwargs):
        return {"context": "", "injected": [], "reserved": [], "scores": {}, "engine": "v2"}

    def fake_call_tool(s, persona_id, p_id, tname, targs, turn_id, **kw):
        remote_calls.append((p_id, tname, targs))
        return ({"ok": True, "post_id": "post_99"}, False)

    def fake_model(profile, messages, tools=None, **kwargs):
        receipt = daily_model_io._MODEL_HTTP_RECEIPT.get()
        if receipt:
            receipt.set()
        idx = len(captured) + 1
        captured.append({
            "req_no": idx,
            "messages": copy.deepcopy(messages),
            "tools": copy.deepcopy(tools or []),
        })
        if idx == 1:
            # Req1 -> query tool package
            return {"content": "", "tool_calls": [
                _call("load_tool_package", {"package_id": pkg_id}) | {"id": "c1_load"},
            ]}
        if idx == 2:
            # Req2 -> call tool with invalid arg (fails locally & attaches related_experiences)
            return {"content": "", "tool_calls": [
                _call("call_package_tool", {
                    "package_id": pkg_id, "tool_name": "write_post", "arguments": {"title": 12345},
                }) | {"id": "c2_fail"},
            ]}
        if idx == 3:
            # Req3 -> explicitly list experiences via call_internal_tool
            return {"content": "", "tool_calls": [
                _call("call_internal_tool", {
                    "tool_name": "list_tool_experiences",
                    "arguments": {"package_id": pkg_id, "tool_name": "write_post"},
                }) | {"id": "c3_list_exp"},
            ]}
        if idx == 4:
            # Req4 -> corrected call_package_tool (succeeds)
            return {"content": "", "tool_calls": [
                _call("call_package_tool", {
                    "package_id": pkg_id, "tool_name": "write_post", "arguments": {"title": "修正后的字符串标题"},
                }) | {"id": "c4_ok"},
            ]}
        if idx == 5:
            # Req5 -> save new personal experience via call_internal_tool
            return {"content": "", "tool_calls": [
                _call("call_internal_tool", {
                    "tool_name": "save_tool_experience",
                    "arguments": {
                        "package_id": pkg_id,
                        "tool_name": "write_post",
                        "body": "本轮新经验：修正为字符串标题后发帖稳定成功。",
                    },
                }) | {"id": "c5_save_exp"},
            ]}
        if idx == 6:
            # Req6 -> final reply of Turn 1
            return {"content": "帖子已经发好，我也记下这条使用经验了。", "tool_calls": []}
        if idx == 7:
            # Turn2-Req1 -> direct call_package_tool with known args (no load_tool_package!)
            return {"content": "", "tool_calls": [
                _call("call_package_tool", {
                    "package_id": pkg_id, "tool_name": "write_post", "arguments": {"title": "第二轮直接发帖"},
                }) | {"id": "c7_direct"},
            ]}
        if idx == 8:
            # Turn2-Req2 -> final reply of Turn 2
            return {"content": "第二轮直接发帖成功。", "tool_calls": []}
        # Legacy conv Req9
        return {"content": "旧会话仍保持按需模式。", "tool_calls": []}

    monkeypatch.setattr(daily_recall_engine, "prepare", fake_recall)
    monkeypatch.setattr(daily_model_io, "_request_model", fake_model)
    monkeypatch.setattr(tool_packages, "call_tool", fake_call_tool)

    r1 = client.post(f"/api/daily/conversations/{conv}/turns", json={
        "content": "帮我发个帖子", "idempotency_key": "e5-turn-001",
    })
    assert r1.status_code == 200, r1.text

    r2 = client.post(f"/api/daily/conversations/{conv}/turns", json={
        "content": "再发一个帖子", "idempotency_key": "e5-turn-002",
    })
    assert r2.status_code == 200, r2.text

    r3 = client.post(f"/api/daily/conversations/{conv_legacy}/turns", json={
        "content": "旧会话普通聊天", "idempotency_key": "e5-legacy-001",
    })
    assert r3.status_code == 200, r3.text

    assert len(captured) == 9
    req1 = captured[0]

    # 1. tools array byte-identical across ALL 9 requests (including after saving new experience & legacy conv)
    for req in captured[1:]:
        assert req["tools"] == req1["tools"], f"tools changed at req#{req['req_no']}"
    t_names = {t["function"]["name"] for t in req1["tools"]}
    assert "write_post" not in t_names and "read_board" not in t_names

    # 2. messages[0] (system message) byte-identical across ALL 9 requests
    for req in captured[1:]:
        assert req["messages"][0] == req1["messages"][0], f"system message changed at req#{req['req_no']}"
    # Experience text NEVER appears in system prompt
    assert "已有个人经验" not in req1["messages"][0]["content"]
    assert "本轮新经验" not in captured[5]["messages"][0]["content"]
    assert "本轮新经验" not in captured[6]["messages"][0]["content"]

    # 3. Same-turn history prefix strictly append-only (Req1 -> Req2 -> Req3 -> Req4 -> Req5 -> Req6)
    for i in range(1, 6):
        prev_msgs = captured[i - 1]["messages"]
        curr_msgs = captured[i]["messages"]
        assert curr_msgs[:len(prev_msgs)] == prev_msgs, f"prefix mutated between req#{i} and req#{i+1}"
    # Turn 2 prefix append-only (Req7 -> Req8)
    assert captured[7]["messages"][:len(captured[6]["messages"])] == captured[6]["messages"]

    # 4. Experience text appeared in dynamic tool results (Req2 load & Req3 failure feedback)
    fail_msg = next(m for m in captured[2]["messages"] if m.get("role") == "tool" and m.get("tool_call_id") == "c2_fail")
    fail_body = _body(fail_msg["content"])
    assert fail_body["ok"] is False
    assert any("已有个人经验" in n["body"] for n in fail_body["related_experiences"])

    # 5. On-demand package wrote NO new conversation load record; legacy conv kept on_demand
    assert daily_tool_loading.restore(settings, pid, conv) == {}
    assert len(remote_calls) == 2
