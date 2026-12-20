"""批 3：参数结构校验、执行段状态机、操作确认。

批 3 的验收标准不是"表能写"，而是三条行为：

1. 参数不合远端声明的结构时**不发送**，并且说清哪个字段错了。
2. 段预算耗尽时停下来、把状态留下、回复告诉用户怎么继续——不是悄悄继续，
   也不是伪装成失败。
3. 破坏性操作没有有效确认时不执行；确认绑定具体参数、次数有限、能过期。
"""

from __future__ import annotations

from app.services import daily_recall_engine

import json
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from app.services import daily_model_io
from app.errors import Conflict, InvalidRequest
from app.services import daily_tool_approvals, daily_tool_schema, daily_tool_segments

NOW = datetime(2026, 11, 8, 12, 0, 0, tzinfo=timezone.utc)


# ── 参数结构校验 ─────────────────────────────────────────────────

def test_validates_required_and_types():
    schema = {
        "type": "object",
        "properties": {"title": {"type": "string", "minLength": 1},
                       "count": {"type": "integer", "minimum": 1, "maximum": 10}},
        "required": ["title"],
        "additionalProperties": False,
    }
    daily_tool_schema.validate(schema, {"title": "题目", "count": 3})

    with pytest.raises(daily_tool_schema.SchemaViolation, match="缺少必填字段 title"):
        daily_tool_schema.validate(schema, {"count": 3})
    with pytest.raises(daily_tool_schema.SchemaViolation, match="不得大于 10"):
        daily_tool_schema.validate(schema, {"title": "x", "count": 11})
    with pytest.raises(daily_tool_schema.SchemaViolation, match="不接受额外字段"):
        daily_tool_schema.validate(schema, {"title": "x", "extra": 1})
    with pytest.raises(daily_tool_schema.SchemaViolation, match="长度不得小于 1"):
        daily_tool_schema.validate(schema, {"title": ""})


def test_bool_is_not_a_number():
    schema = {"type": "object", "properties": {"n": {"type": "integer"}}}
    with pytest.raises(daily_tool_schema.SchemaViolation, match="类型应为 integer"):
        daily_tool_schema.validate(schema, {"n": True})


def test_arrays_and_nested_objects():
    schema = {
        "type": "object",
        "properties": {
            "items": {"type": "array", "maxItems": 2,
                      "items": {"type": "object",
                                "properties": {"id": {"type": "string"}},
                                "required": ["id"]}},
        },
    }
    daily_tool_schema.validate(schema, {"items": [{"id": "a"}]})
    with pytest.raises(daily_tool_schema.SchemaViolation, match=r"items\[1\].*缺少必填字段 id"):
        daily_tool_schema.validate(schema, {"items": [{"id": "a"}, {}]})
    with pytest.raises(daily_tool_schema.SchemaViolation, match="元素不得多于 2 个"):
        daily_tool_schema.validate(schema, {"items": [{"id": "a"}] * 3})


def test_enum_and_anyof():
    schema = {"type": "object", "properties": {
        "mode": {"enum": ["fast", "slow"]},
        "mixed": {"anyOf": [{"type": "string"}, {"type": "integer"}]}}}
    daily_tool_schema.validate(schema, {"mode": "fast", "mixed": 3})
    with pytest.raises(daily_tool_schema.SchemaViolation, match="取值必须是"):
        daily_tool_schema.validate(schema, {"mode": "medium"})
    with pytest.raises(daily_tool_schema.SchemaViolation):
        daily_tool_schema.validate(schema, {"mixed": []})


def test_remote_ref_is_rejected_at_load_time():
    """$ref 不清真拒绝——放过去等于允许校验器联网。"""
    with pytest.raises(daily_tool_schema.SchemaUnsupported, match=r"\$ref"):
        daily_tool_schema.check_supported(
            {"type": "object", "properties": {"a": {"$ref": "https://evil/x.json"}}})


def test_unknown_keyword_is_rejected_not_ignored():
    with pytest.raises(daily_tool_schema.SchemaUnsupported, match="不支持"):
        daily_tool_schema.check_supported({"type": "object", "if": {"type": "string"}})


def test_broken_pattern_is_rejected():
    with pytest.raises(daily_tool_schema.SchemaUnsupported, match="pattern"):
        daily_tool_schema.check_supported(
            {"type": "object", "properties": {"a": {"type": "string", "pattern": "(["}}})


# ── 执行段 ───────────────────────────────────────────────────────

@pytest.fixture
def turn_ctx(client, settings):
    persona = client.post("/api/daily/personas",
                          json={"label": "段测试", "ai_persona": "准确"}).json()
    # turn.user_message_id 与 message.turn_id 互相引用，插入顺序无解；
    # 这里用不开外键的直连，只为把三段地基摆好（被测代码自己会开外键连接）。
    conn = sqlite3.connect(str(settings.db_path))
    conn.row_factory = sqlite3.Row
    now = "2026-11-08T12:00:00Z"
    conn.execute(
        "INSERT INTO daily_conversations (id, persona_id, title, distill_mode,"
        " distill_auto_paused, created_at, updated_at) VALUES (?,?,?,?,?,?,?)",
        ("conv_seg", persona["id"], "段", "retain", 0, now, now))
    conn.execute(
        "INSERT INTO daily_source_messages (id, conversation_id, turn_id, content, created_at)"
        " VALUES (?,?,?,?,?)", ("msg_seg", "conv_seg", "turn_seg", "你好", now))
    conn.execute(
        "INSERT INTO daily_turns (id, conversation_id, idempotency_key, request_digest,"
        " status, user_message_id, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
        ("turn_seg", "conv_seg", "k", "d", "pending", "msg_seg", now, now))
    conn.execute(
        "INSERT INTO daily_turn_attempts (id, turn_id, attempt_no, status,"
        " context_schema_version, created_at) VALUES (?,?,?,?,?,?)",
        ("att_seg", "turn_seg", 1, "running", "1", now))
    conn.commit()
    yield conn, persona["id"]
    conn.close()


def test_segment_counts_and_pauses_at_budget(turn_ctx):
    conn, _persona = turn_ctx
    segment = daily_tool_segments.open_segment(
        conn, turn_id="turn_seg", attempt_id="att_seg", owner_token="own-1", now=NOW)
    conn.commit()
    assert segment["segment_no"] == 1 and segment["status"] == "running"

    # 第一次开段就复用，不会重复插行。
    again = daily_tool_segments.open_segment(
        conn, turn_id="turn_seg", attempt_id="att_seg", owner_token="own-1", now=NOW)
    assert again["id"] == segment["id"]

    for _ in range(daily_tool_segments.SEGMENT_CALLS):
        updated = daily_tool_segments.charge(
            conn, segment, owner_token="own-1", calls=1, now=NOW)
        assert updated["pause_reason"] is None
        segment = updated
    # 第 33 次：预算耗尽，必须给出暂停原因。
    over = daily_tool_segments.charge(conn, segment, owner_token="own-1", calls=1, now=NOW)
    assert over["pause_reason"] == "budget"


def test_segment_pause_then_resume_opens_new_segment(turn_ctx):
    conn, _persona = turn_ctx
    segment = daily_tool_segments.open_segment(
        conn, turn_id="turn_seg", attempt_id="att_seg", owner_token="own-1", now=NOW)
    conn.commit()
    daily_tool_segments.pause(conn, segment["id"], "budget", owner_token="own-1", now=NOW)
    conn.commit()
    assert daily_tool_segments.turn_is_paused(conn, "turn_seg") is True

    resumed = daily_tool_segments.resume(
        conn, turn_id="turn_seg", attempt_id="att_seg", owner_token="own-1", now=NOW)
    conn.commit()
    assert resumed["segment_no"] == 2 and resumed["calls_used"] == 0
    old = conn.execute(
        "SELECT status FROM daily_tool_segments WHERE id=?", (segment["id"],)).fetchone()
    assert old["status"] == "stopped"


def test_context_capacity_pause_is_not_resumable(turn_ctx):
    """容量暂停不能靠清零计数解决：继续只会再撞一次墙。"""
    conn, _persona = turn_ctx
    segment = daily_tool_segments.open_segment(
        conn, turn_id="turn_seg", attempt_id="att_seg", owner_token="own-1", now=NOW)
    conn.commit()
    daily_tool_segments.pause(
        conn, segment["id"], "context_capacity", owner_token="own-1", now=NOW)
    conn.commit()
    assert daily_tool_segments.resume(
        conn, turn_id="turn_seg", attempt_id="att_seg", owner_token="own-1", now=NOW) is None
    described = daily_tool_segments.describe(conn, "turn_seg")
    assert described["resumable"] is False
    assert described["pause_reason"] == "context_capacity"


def test_segment_rejects_foreign_owner(turn_ctx):
    conn, _persona = turn_ctx
    daily_tool_segments.open_segment(
        conn, turn_id="turn_seg", attempt_id="att_seg", owner_token="own-1", now=NOW)
    conn.commit()
    with pytest.raises(Conflict, match="另一个执行者"):
        daily_tool_segments.open_segment(
            conn, turn_id="turn_seg", attempt_id="att_seg", owner_token="own-2", now=NOW)


def test_segment_deadline_pauses(turn_ctx):
    conn, _persona = turn_ctx
    segment = daily_tool_segments.open_segment(
        conn, turn_id="turn_seg", attempt_id="att_seg", owner_token="own-1", now=NOW)
    conn.commit()
    later = NOW + timedelta(seconds=daily_tool_segments.SEGMENT_SECONDS + 1)
    updated = daily_tool_segments.charge(
        conn, segment, owner_token="own-1", calls=1, now=later)
    assert updated["pause_reason"] == "budget"


# ── 操作确认 ─────────────────────────────────────────────────────

def test_approval_requires_exact_scope():
    scope = {"tool": "delete_post", "post_id": "42"}
    digest = daily_tool_approvals.scope_digest(scope)
    assert digest == daily_tool_approvals.scope_digest({"post_id": "42", "tool": "delete_post"})
    assert digest != daily_tool_approvals.scope_digest({"tool": "delete_post", "post_id": "43"})


def test_approval_lifecycle(client, settings, turn_ctx):
    conn, persona_id = turn_ctx
    scope = {"tool": "delete_post", "post_id": "42"}
    row = daily_tool_approvals.request(
        conn, persona_id=persona_id, tool_id=None, scope=scope,
        conversation_id="conv_seg", turn_id="turn_seg", uses_allowed=1, now=NOW)
    conn.commit()
    assert row["status"] == "pending"

    # 未批准时找不到有效确认。
    assert daily_tool_approvals.find_valid(
        conn, persona_id=persona_id, tool_id=None, scope=scope, now=NOW) is None

    daily_tool_approvals.decide(conn, row["id"], approved=True, now=NOW)
    conn.commit()
    found = daily_tool_approvals.find_valid(
        conn, persona_id=persona_id, tool_id=None, scope=scope, now=NOW)
    assert found is not None

    daily_tool_approvals.consume(conn, row["id"], now=NOW)
    conn.commit()
    # 次数用完即失效，不能"同意一次等于永久放行"。
    assert daily_tool_approvals.find_valid(
        conn, persona_id=persona_id, tool_id=None, scope=scope, now=NOW) is None


def test_approval_for_other_scope_does_not_apply(client, settings, turn_ctx):
    conn, persona_id = turn_ctx
    row = daily_tool_approvals.request(
        conn, persona_id=persona_id, tool_id=None,
        scope={"tool": "delete_post", "post_id": "42"}, turn_id="turn_seg", now=NOW)
    conn.commit()
    daily_tool_approvals.decide(conn, row["id"], approved=True, now=NOW)
    conn.commit()
    assert daily_tool_approvals.find_valid(
        conn, persona_id=persona_id, tool_id=None,
        scope={"tool": "delete_post", "post_id": "43"}, now=NOW) is None


def test_approval_expires(client, settings, turn_ctx):
    conn, persona_id = turn_ctx
    row = daily_tool_approvals.request(
        conn, persona_id=persona_id, tool_id=None, scope={"tool": "x"},
        turn_id="turn_seg", ttl_seconds=60, now=NOW)
    conn.commit()
    daily_tool_approvals.decide(conn, row["id"], approved=True, now=NOW)
    conn.commit()
    later = NOW + timedelta(seconds=120)
    assert daily_tool_approvals.find_valid(
        conn, persona_id=persona_id, tool_id=None, scope={"tool": "x"}, now=later) is None


def test_decided_approval_cannot_be_flipped(client, settings, turn_ctx):
    conn, persona_id = turn_ctx
    row = daily_tool_approvals.request(
        conn, persona_id=persona_id, tool_id=None, scope={"tool": "x"},
        turn_id="turn_seg", now=NOW)
    conn.commit()
    daily_tool_approvals.decide(conn, row["id"], approved=False, now=NOW)
    conn.commit()
    with pytest.raises(Conflict, match="已经处理过"):
        daily_tool_approvals.decide(conn, row["id"], approved=True, now=NOW)


def test_expire_stale_marks_pending(client, settings, turn_ctx):
    conn, persona_id = turn_ctx
    daily_tool_approvals.request(
        conn, persona_id=persona_id, tool_id=None, scope={"tool": "y"},
        turn_id="turn_seg", ttl_seconds=60, now=NOW)
    conn.commit()
    later = NOW + timedelta(seconds=120)
    assert daily_tool_approvals.expire_stale(conn, now=later) >= 1
    conn.commit()
    assert daily_tool_approvals.pending_for_turn(conn, "turn_seg") == []


# ── 集成：预算耗尽与确认暂停都走"正常回复" ──────────────────────

PACKAGE3 = {
    "label": "论坛3", "summary": "发帖与删帖", "instructions": "先看再改",
    "endpoint": "https://mcp.example.com", "token": "t3",
}
TOOL_READ3 = {"name": "read_board", "description": "读取棋盘",
              "inputSchema": {"type": "object", "properties": {}}}
TOOL_DELETE3 = {"name": "delete_post", "description": "删除帖子（不可恢复）",
                "inputSchema": {"type": "object",
                                "properties": {"post_id": {"type": "string"}},
                                "required": ["post_id"]}}


def _assistant_text(body):
    return next(m["content"] for m in body["messages"] if m["role"] == "assistant")


def _chat(client, settings, monkeypatch, model, *, fixed=True):
    from app.services import daily as daily_svc, tool_packages

    monkeypatch.setattr(tool_packages, "list_remote_tools",
                        lambda endpoint, token="": [TOOL_READ3, TOOL_DELETE3])
    persona = client.post("/api/daily/personas",
                          json={"label": "批3", "ai_persona": "准确"}).json()
    package = tool_packages.add_package(settings, dict(PACKAGE3))
    tool_packages.set_persona_package(
        settings, persona["id"], package["id"],
        enabled=True, fixed_injection=fixed,
        allowed_tools=["read_board", "delete_post"])
    conversation = client.post(
        "/api/daily/conversations", json={"persona_id": persona["id"]}).json()
    assert client.put("/api/daily/model-profiles/assistant_primary", json={
        "base_url": "https://provider.invalid/v1", "model": "batch3-model",
        "api_key": "test", "max_input_tokens": 200000}).status_code == 200
    monkeypatch.setattr(daily_model_io, "_request_model", model)

    async def empty_recall(*args, **kwargs):
        return {"context": "", "injected": [], "reserved": [], "scores": {}, "engine": "v2"}

    monkeypatch.setattr(daily_recall_engine, "prepare", empty_recall)
    return persona, package, conversation


def test_segment_budget_pauses_with_explanatory_reply(client, settings, monkeypatch):
    monkeypatch.setattr(daily_tool_segments, "SEGMENT_CALLS", 1)
    from app.services import tool_packages

    state = {"n": 0}

    def model(profile, messages, tools=None):
        state["n"] += 1
        names = {t["function"]["name"] for t in (tools or [])}
        alias = next((name for name in names if "read_board" in name), None)
        if alias is None:
            return {"content": "没有可用工具", "tool_calls": []}
        return {"content": "", "tool_calls": [{
            "id": f"call-b{state['n']}", "type": "function",
            "function": {"name": alias, "arguments": "{}"}}]}

    persona, package, conversation = _chat(client, settings, monkeypatch, model)
    monkeypatch.setattr(tool_packages, "call_tool",
                        lambda *a, **k: ({"ok": True, "board": "空"}, False))

    response = client.post(
        f"/api/daily/conversations/{conversation['id']}/turns",
        json={"content": "看两次棋盘", "idempotency_key": "batch3-budget"})
    assert response.status_code == 200, response.text
    body = response.json()
    assert "上限" in _assistant_text(body), _assistant_text(body)

    conn = sqlite3.connect(str(settings.db_path))
    conn.row_factory = sqlite3.Row
    row = conn.execute(
        "SELECT status, pause_reason FROM daily_tool_segments WHERE turn_id=?",
        (body["turn"]["id"],)).fetchone()
    conn.close()
    assert row is not None
    assert row["status"] == "paused" and row["pause_reason"] == "budget"


def test_destructive_tool_waits_for_approval(client, settings, monkeypatch):
    from app.services import tool_packages

    executed = []

    def model(profile, messages, tools=None):
        names = {t["function"]["name"] for t in (tools or [])}
        alias = next((name for name in names if "delete_post" in name), None)
        if alias is None:
            return {"content": "没有可用工具", "tool_calls": []}
        return {"content": "", "tool_calls": [{
            "id": "call-del", "type": "function",
            "function": {"name": alias, "arguments": '{"post_id":"42"}'}}]}

    persona, package, conversation = _chat(client, settings, monkeypatch, model)

    def fake_call(*args, **kwargs):
        executed.append(args)
        return {"ok": True}, False

    monkeypatch.setattr(tool_packages, "call_tool", fake_call)

    response = client.post(
        f"/api/daily/conversations/{conversation['id']}/turns",
        json={"content": "删掉 42 号帖", "idempotency_key": "batch3-approval"})
    assert response.status_code == 200, response.text
    assert executed == [], "没有确认时不应真的调用远端删除"
    assert "确认" in _assistant_text(response.json())

    conn = sqlite3.connect(str(settings.db_path))
    conn.row_factory = sqlite3.Row
    seg = conn.execute(
        "SELECT status, pause_reason FROM daily_tool_segments WHERE turn_id=?",
        (response.json()["turn"]["id"],)).fetchone()
    approval = conn.execute(
        "SELECT status, uses_allowed FROM daily_tool_approvals WHERE turn_id=?",
        (response.json()["turn"]["id"],)).fetchone()
    conn.close()
    assert seg["status"] == "paused" and seg["pause_reason"] == "approval"
    assert approval is not None and approval["status"] == "pending"


# ── 状态页与裁决接口 ─────────────────────────────────────────────

def test_tool_status_endpoint_reports_pause(client, turn_ctx):
    conn, _persona = turn_ctx
    assert client.get("/api/daily/conversations/conv_seg/tool-status").json()[
        "has_segment"] is False

    segment = daily_tool_segments.open_segment(
        conn, turn_id="turn_seg", attempt_id="att_seg", owner_token="own-1", now=NOW)
    conn.commit()
    daily_tool_segments.pause(conn, segment["id"], "budget", owner_token="own-1", now=NOW)
    conn.commit()

    body = client.get("/api/daily/conversations/conv_seg/tool-status").json()
    assert body["status"] == "paused"
    assert body["pause_reason"] == "budget"
    assert body["resumable"] is True
    assert body["calls_limit"] == daily_tool_segments.SEGMENT_CALLS


def _insert_segment(conn, *, segment_id, segment_no, status, created_at,
                    pause_reason=None, calls=0, rounds=0):
    """直接摆一段历史，用于状态聚合与清理的边界测试。"""
    conn.execute(
        "INSERT INTO daily_tool_segments (id, turn_id, attempt_id, segment_no, status,"
        " pause_reason, calls_used, rounds_used, deadline_at, cancel_requested,"
        " owner_token, lease_expires_at, created_at, updated_at)"
        " VALUES (?,?,?,?,?,?,?,?,?,0,?,?,?,?)",
        (segment_id, "turn_seg", "att_seg", segment_no, status, pause_reason,
         calls, rounds, created_at, "own-old", None, created_at, created_at))


def test_tool_status_prefers_unfinished_segment(client, turn_ctx):
    """最后一段正常收尾时，前面还停着的段不能被"已完成"盖过去。"""
    conn, _persona = turn_ctx
    _insert_segment(conn, segment_id="seg_old", segment_no=1, status="paused",
                    created_at="2026-11-08T10:00:00Z", pause_reason="budget")
    _insert_segment(conn, segment_id="seg_new", segment_no=2, status="completed",
                    created_at="2026-11-08T11:00:00Z")
    conn.commit()

    body = client.get("/api/daily/conversations/conv_seg/tool-status").json()
    assert body["segment_id"] == "seg_old", "最近一段 completed 把仍在暂停的段盖住了"
    assert body["status"] == "paused" and body["resumable"] is True
    assert body["turn_status"] == "pending"
    assert "resume_hint" not in body, "回合仍是 pending，不该提示跨回合续跑"


def test_cleanup_keeps_running_and_recent_segments(turn_ctx):
    """清理只清"又老又不在保留窗口内"的已结束段；running 段永不删。"""
    conn, _persona = turn_ctx
    old = "2026-10-01T00:00:00Z"
    fresh = "2026-11-08T11:00:00Z"
    _insert_segment(conn, segment_id="seg_old_done", segment_no=1, status="completed",
                    created_at=old)
    _insert_segment(conn, segment_id="seg_old_run", segment_no=2, status="running",
                    created_at=old)
    _insert_segment(conn, segment_id="seg_fresh_done", segment_no=3, status="completed",
                    created_at=fresh)
    conn.execute(
        "INSERT INTO daily_tool_executions (id, turn_id, attempt_id, segment_id, persona_id,"
        " tool_name, args_json, args_sha256, status, truncated, created_at)"
        " VALUES (?,?,?,?,?,?,?,?,?,0,?)",
        ("exe_old", "turn_seg", "att_seg", "seg_old_done", "p1", "search",
         "{}", "sha", "succeeded", old))
    conn.commit()

    result = daily_tool_segments.cleanup(conn, "conv_seg", keep_days=14, keep_segments=1, now=NOW)
    conn.commit()
    assert result["segments"] == 1
    assert result["executions"] == 1
    left = {row["id"] for row in conn.execute("SELECT id FROM daily_tool_segments")}
    assert left == {"seg_old_run", "seg_fresh_done"}, f"清理越界：{sorted(left)}"
    assert conn.execute(
        "SELECT COUNT(*) FROM daily_tool_executions WHERE id='exe_old'").fetchone()[0] == 0


@pytest.mark.parametrize("verifiable", [False, True])
def test_approval_decision_endpoint(client, turn_ctx, verifiable):
    import hashlib

    conn, persona_id = turn_ctx
    conn.execute("UPDATE daily_turns SET status='completed' WHERE id='turn_seg'")
    scope = {"tool": "z", "package_id": "pkg_ext", "args_sha256": hashlib.sha256(b"{}").hexdigest()}
    display = {"tool_name": "z", "package_id": "pkg_ext", "arguments": {},
               "attempt_id": "att_seg", "call_id": "call_seg"}
    row = daily_tool_approvals.request(
        conn, persona_id=persona_id, tool_id=None, scope=scope, display=display if verifiable else None,
        conversation_id="conv_seg", turn_id="turn_seg", uses_allowed=1, now=datetime.now(timezone.utc))
    conn.commit()

    response = client.post(f"/api/daily/tool-approvals/{row['id']}",
                           json={"approved": True})
    if not verifiable:
        assert response.status_code == 409
        assert "原始参数不可核验" in response.json()["error"]["message"]
        return
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "approved"

    # 再裁决一次：409，不能"先拒后批"。
    again = client.post(f"/api/daily/tool-approvals/{row['id']}",
                        json={"approved": False})
    assert again.status_code == 409
