"""BUG-20261218-01 回归：编辑重发/重新生成保留稳定缓存前缀且禁止工具执行，用量统计按当前 attempt 隔离。"""
from __future__ import annotations

import json
from contextlib import closing

from app.clock import utcnow_iso
from app.db import connect
from app.services import daily_conversations, daily_usage
from test_daily_message_actions import action, page, response, send
from test_daily_stream import setup, transport  # noqa: F401


def test_edit_resend_preserves_stable_prefix_and_forbids_tools(client, setup, transport):
    captured: list[dict] = []

    def handler(req):
        body = json.loads(req.content)
        captured.append({
            "messages": body["messages"],
            "tools": body.get("tools"), "tool_choice": body.get("tool_choice"),
        })
        return response(f"第 {len(captured)} 次回复。")

    transport(handler)
    send(client, setup, "第一轮聊聊今天的安排", "prefix-k1")
    send(client, setup, "第二轮问个小问题", "prefix-k2")
    msgs = page(client, setup)
    u2 = [m for m in msgs if m["role"] == "user"][-1]
    send(client, setup, "第二轮修改后的问题", "prefix-k2-edit", **action(u2, "edit_resend"))

    assert len(captured) == 3
    normal_t2 = captured[1]
    edited_t2 = captured[2]

    # 1. 稳定系统前缀（index 0）必须与正常回合完全一致，绝不在 index 0 插入临时提示破坏缓存前缀
    assert edited_t2["messages"][0] == normal_t2["messages"][0], (
        "编辑重发修改了 index 0 稳定系统前缀，会导致供应商 prompt cache 失效"
    )
    # 2. 更早回合历史必须保持不变
    assert any("第一轮聊聊今天的安排" in str(m.get("content", "")) for m in edited_t2["messages"])
    # 3. 文字重生成说明应插在末尾用户消息之前，而非开头
    assert edited_t2["messages"][-1]["role"] == "user"
    assert "第二轮修改后的问题" in str(edited_t2["messages"][-1]["content"])
    assert edited_t2["messages"][-2]["role"] == "system"
    assert "不执行工具" in str(edited_t2["messages"][-2]["content"])
    # 4. 仍严格禁止工具执行
    assert edited_t2["tools"] == normal_t2["tools"] and edited_t2.get("tool_choice") == "none"


def test_daily_usage_latest_isolates_current_attempt(client, settings):
    from tests.memory_fixtures import _conversation, _persona

    pid = _persona(client)["id"]
    cid = _conversation(client, pid)["id"]
    now = utcnow_iso()

    with closing(connect(settings.db_path)) as conn:
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.execute(
            "INSERT INTO daily_turns(id,conversation_id,idempotency_key,request_digest,status,attempt_count,seq,user_message_id,turn_kind,created_at,updated_at) "
            "VALUES('t1',?,'ik1','rd1','completed',2,1,'um1','user',?,?)",
            (cid, now, now),
        )
        conn.execute(
            "INSERT INTO daily_turn_attempts(id,turn_id,attempt_no,status,context_schema_version,created_at) "
            "VALUES('att_1','t1',1,'completed','1',?), ('att_2','t1',2,'completed','1',?)",
            (now, now),
        )
        daily_conversations._event(conn, cid, "t1", "daily.model.usage", {
            "prompt_tokens": 5000, "cached_tokens": 4000, "attempt_id": "att_1", "model": "m1",
        })
        daily_conversations._event(conn, cid, "t1", "daily.model.usage", {
            "prompt_tokens": 3000, "cached_tokens": 2400, "attempt_id": "att_2", "model": "m1",
        })
        conn.commit()

        latest = daily_usage.latest(conn, cid)
        assert latest is not None
        assert latest["prompt_tokens"] == 3000, f"混入了旧 attempt 用量: {latest}"
        assert latest["cached_tokens"] == 2400, f"混入了旧 attempt 缓存: {latest}"
        assert len(latest["requests"]) == 1
        assert latest["attempt_no"] == 2
