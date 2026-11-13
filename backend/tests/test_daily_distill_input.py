"""DistillationInput 白名单（批次三）：排除后台注入材料，只送原文与执行状态。

§11.2：自动召回快照、@主题快照、最新 T1、常驻认知、工具读回的旧记忆正文
**完全不进入蒸馏请求**；本批真实原话、助手回答、写类工具执行结果进入。
"""

from __future__ import annotations

import json

from app.db import connect, tx
from app.services import daily as daily_svc
from app.services import daily_distillation as dd
from app.services import daily_turn_context as dtc


# ── 夹具 ────────────────────────────────────────────────────


def _persona_and_conversation(client, **options):
    persona = client.post(
        "/api/daily/personas", json={"label": "白名单人格", "ai_persona": "准确"},
    ).json()
    conversation = client.post(
        "/api/daily/conversations", json={"persona_id": persona["id"], **options},
    ).json()
    return persona, conversation


def _configure_models(client):
    for role in ("assistant_primary", "memory_processing"):
        response = client.put(
            f"/api/daily/model-profiles/{role}",
            json={"base_url": "https://provider.invalid/v1", "model": f"test-{role}",
                  "api_key": "k", "max_input_tokens": 2_000_000, "hard_input_tokens": 2_000_000},
        )
        assert response.status_code == 200, response.text


def _send(client, conversation_id, content, key):
    return client.post(
        f"/api/daily/conversations/{conversation_id}/turns",
        json={"content": content, "idempotency_key": key},
    )


def _seed_turn_with_items(settings, conversation_id: str, seq: int, key: str,
                          user_text: str, assistant_text: str,
                          *, tool_name: str | None = None,
                          tool_result: str | None = None,
                          trust_class: str = "tool_data"):
    """造一个完整回合；可选落一条 tool_call_batch + tool_result（execution_state）。"""
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            turn_id, attempt_id = f"t{seq}", f"a{seq}"
            conn.execute(
                "INSERT INTO daily_turns (id,conversation_id,idempotency_key,request_digest,"
                "status,user_message_id,created_at,updated_at) "
                f"VALUES ('{turn_id}','{conversation_id}','{key}','d','completed','m{seq}',"
                "datetime('now'),datetime('now'))"
            )
            conn.execute(
                "INSERT INTO daily_source_messages (id,conversation_id,turn_id,content,created_at) "
                f"VALUES ('m{seq}','{conversation_id}','{turn_id}',?,datetime('now'))",
                (user_text,),
            )
            conn.execute(
                "INSERT INTO daily_messages (id,conversation_id,turn_id,role,content,"
                "source_kind,model_role,model_name,created_at) "
                f"VALUES ('r{seq}','{conversation_id}','{turn_id}','assistant',?,"
                "'model_output','assistant_primary','test',datetime('now'))",
                (assistant_text,),
            )
            conn.execute(
                "INSERT INTO daily_turn_attempts (id,turn_id,attempt_no,status,created_at) "
                f"VALUES ('{attempt_id}','{turn_id}',1,'completed',datetime('now'))"
            )
            if tool_name is not None and tool_result is not None:
                dtc.record_item(
                    conn, turn_id=turn_id, attempt_id=attempt_id, ordinal=0,
                    kind="tool_call_batch",
                    payload={"content": None, "tool_calls": [
                        {"id": f"call-{seq}", "type": "function",
                         "function": {"name": tool_name, "arguments": "{}"}},
                    ]},
                    trust_class="assistant_output", material_role="execution_state",
                )
                dtc.record_item(
                    conn, turn_id=turn_id, attempt_id=attempt_id, ordinal=1,
                    kind="tool_result",
                    payload={"tool_call_id": f"call-{seq}", "content": tool_result},
                    trust_class=trust_class, material_role="execution_state",
                    call_id=f"call-{seq}",
                )
        return turn_id
    finally:
        conn.close()


def _seed_background_items(settings, conversation_id: str, turn_id: str):
    """往回合里塞后台注入材料：召回快照与主题快照（绝不能进蒸馏）。"""
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            attempt_id = dtc.successful_attempt_id(conn, turn_id)
            assert attempt_id is not None
            dtc.record_item(
                conn, turn_id=turn_id, attempt_id=attempt_id, ordinal=10,
                kind="recalled_memory",
                payload={"keys": [["batch", "memX", "revX", 1]],
                         "content": "SECRET_RECALLED_BODY 旧记忆正文"},
                trust_class="recalled_background", material_role="memory_background",
                source_kind="batch", entity_id="memX", revision_id="revX",
                paragraph_no=1, sent_at="2026-11-08T00:00:00",
            )
            dtc.record_item(
                conn, turn_id=turn_id, attempt_id=attempt_id, ordinal=11,
                kind="explicit_topic",
                payload={"topic_id": "topicX", "title": "主题X",
                         "content": "SECRET_TOPIC_BODY 主题摘要正文", "keys": []},
                trust_class="recalled_background", material_role="memory_background",
                source_kind="topic_digest", entity_id="topicX",
                revision_id="trevX", sent_at="2026-11-08T00:00:00",
            )
    finally:
        conn.close()


# ── 单元：白名单构造器 ──────────────────────────────────────


def test_whitelist_keeps_write_results_drops_reads(settings, client):
    persona, conversation = _persona_and_conversation(client)
    t1 = _seed_turn_with_items(
        settings, conversation["id"], 1, "wl-key-0000001", "你好", "你好呀",
        tool_name="save_core_memory",
        tool_result=json.dumps({"ok": True, "result": {"id": "c1"}}),
    )
    t2 = _seed_turn_with_items(
        settings, conversation["id"], 2, "wl-key-0000002", "查记忆", "查到了",
        tool_name="read_memory",
        tool_result=json.dumps({"ok": True, "result": {"body": "OLD_MEMORY_BODY"}}),
    )
    _seed_background_items(settings, conversation["id"], t1)

    messages_scope = [
        {"turn_id": t1, "kind": "user", "message_id": "m1", "chars": 2},
        {"turn_id": t2, "kind": "user", "message_id": "m2", "chars": 3},
    ]
    records = dd.build_distillation_input(conn, conversation["id"], messages_scope) \
        if (conn := connect(settings.db_path)) else []
    try:
        tools = [r["tool"] for r in records]
        assert tools == ["save_core_memory"]  # 读类被排除
        body = json.dumps(records, ensure_ascii=False)
        assert "OLD_MEMORY_BODY" not in body
        assert "SECRET_RECALLED_BODY" not in body
        assert "SECRET_TOPIC_BODY" not in body
    finally:
        conn.close()


def test_whitelist_includes_failed_attempt_executions(settings, client):
    """扩展复核 4e70ae2 P1 + 补充审计 9235cab P1：全部有记录 attempt 的
    执行结果都进蒸馏，跨 attempt 聚合。

    回答失败不等于工具没发生；多次重试时较早尝试的副作用也不能被
    最新 attempt 抹掉。孤儿结果（无 batch）仍保守跳过。
    """
    persona, conversation = _persona_and_conversation(client)
    t1 = _seed_turn_with_items(
        settings, conversation["id"], 1, "wl-key-0000003", "问", "答",
        tool_name="save_emotion_card",
        tool_result=json.dumps({"ok": True}),
    )
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conn.execute(
                "INSERT INTO daily_turn_attempts (id,turn_id,attempt_no,status,created_at) "
                f"VALUES ('afail','{t1}',2,'failed',datetime('now'))"
            )
            # 失败 attempt：真实链路中 batch 与 result 同 attempt 落库
            dtc.record_item(
                conn, turn_id=t1, attempt_id="afail", ordinal=0, kind="tool_call_batch",
                payload={"content": None, "tool_calls": [
                    {"id": "call-y", "type": "function",
                     "function": {"name": "save_core_memory", "arguments": "{}"}}]},
                trust_class="assistant_output", material_role="execution_state",
            )
            dtc.record_item(
                conn, turn_id=t1, attempt_id="afail", ordinal=1, kind="tool_result",
                payload={"tool_call_id": "call-y", "content": "CONFIRMED_IN_FAILED"},
                trust_class="tool_data", material_role="execution_state",
                call_id="call-y",
            )
            # 无 batch 的孤儿结果：未知调用名保守跳过
            dtc.record_item(
                conn, turn_id=t1, attempt_id="afail", ordinal=2, kind="tool_result",
                payload={"tool_call_id": "call-orphan", "content": "ORPHAN_RECORD"},
                trust_class="tool_data", material_role="execution_state",
                call_id="call-orphan",
            )
        records = dd.build_distillation_input(
            conn, conversation["id"], [{"turn_id": t1, "kind": "user"}])
        # 两个 attempt 的记录都保留（补充审计 P1：不再只取最新 attempt）
        assert [r["tool"] for r in records] == ["save_emotion_card", "save_core_memory"]
        by_tool = {r["tool"]: r for r in records}
        assert by_tool["save_emotion_card"]["attempt_status"] == "completed"
        assert by_tool["save_core_memory"]["attempt_status"] == "failed"
        assert by_tool["save_core_memory"]["content"] == "CONFIRMED_IN_FAILED"
        assert "ORPHAN_RECORD" not in json.dumps(records)
    finally:
        conn.close()


def test_whitelist_dedupes_idempotent_replay_across_attempts(settings, client):
    """补充审计 9235cab P1：同（工具名, 规范化参数）在更晚 attempt 重放时
    只保留最晚一次的记录；不同参数的两个调用各自保留。"""
    persona, conversation = _persona_and_conversation(client)
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conn.execute(
                "INSERT INTO daily_turns (id,conversation_id,idempotency_key,request_digest,"
                "status,user_message_id,created_at,updated_at) "
                f"VALUES ('t9','{conversation['id']}','wl-key-0000009','d','completed','m9',"
                "datetime('now'),datetime('now'))"
            )
            conn.execute(
                "INSERT INTO daily_source_messages (id,conversation_id,turn_id,content,created_at) "
                f"VALUES ('m9','{conversation['id']}','t9','问',datetime('now'))"
            )
            conn.execute(
                "INSERT INTO daily_turn_attempts (id,turn_id,attempt_no,status,created_at) "
                "VALUES ('a9a','t9',1,'failed',datetime('now'))"
            )
            conn.execute(
                "INSERT INTO daily_turn_attempts (id,turn_id,attempt_no,status,created_at) "
                "VALUES ('a9b','t9',2,'completed',datetime('now'))"
            )
            for attempt_id, call_id, args, content in (
                ("a9a", "call-r1", '{"item":"x"}', "RESULT_FIRST_TRY"),
                ("a9b", "call-r2", '{"item": "x"}', "RESULT_RETRY"),  # 同参数（空白差异规范化后相同）
                ("a9b", "call-r3", '{"item":"y"}', "RESULT_OTHER"),
            ):
                dtc.record_item(
                    conn, turn_id="t9", attempt_id=attempt_id, ordinal=0,
                    kind="tool_call_batch",
                    payload={"content": None, "tool_calls": [
                        {"id": call_id, "type": "function",
                         "function": {"name": "save_core_memory", "arguments": args}}]},
                    trust_class="assistant_output", material_role="execution_state",
                )
                dtc.record_item(
                    conn, turn_id="t9", attempt_id=attempt_id, ordinal=1,
                    kind="tool_result",
                    payload={"tool_call_id": call_id, "content": content},
                    trust_class="tool_data", material_role="execution_state",
                    call_id=call_id,
                )
        records = dd.build_distillation_input(
            conn, conversation["id"], [{"turn_id": "t9", "kind": "user"}])
        body = json.dumps(records, ensure_ascii=False)
        # 重放取代：第一次的结果被更晚同身份调用取代，只留重试的确认结果
        assert "RESULT_FIRST_TRY" not in body
        assert "RESULT_RETRY" in body and "RESULT_OTHER" in body
        assert len([r for r in records if r["tool"] == "save_core_memory"]) == 2
    finally:
        conn.close()


def test_whitelist_truncates_long_records(settings, client):
    persona, conversation = _persona_and_conversation(client)
    _seed_turn_with_items(
        settings, conversation["id"], 1, "wl-key-0000004", "问", "答",
        tool_name="call_package_tool", trust_class="external_data",
        tool_result="X" * 5000,
    )
    conn = connect(settings.db_path)
    try:
        records = dd.build_distillation_input(
            conn, conversation["id"], [{"turn_id": "t1", "kind": "user"}])
    finally:
        conn.close()
    assert len(records) == 1
    assert records[0]["truncated"] is True
    assert len(records[0]["content"]) == dd.DISTILL_TOOL_RECORD_MAX_CHARS


# ── 集成：真实蒸馏请求捕获 ──────────────────────────────────


def test_distill_request_contains_only_whitelist(client, settings, monkeypatch):
    persona, conversation = _persona_and_conversation(
        client, distill_mode="manual")
    _configure_models(client)
    # 聊天两轮：一轮带写工具执行记录，一轮带后台注入材料
    _seed_turn_with_items(
        settings, conversation["id"], 1, "int-key-0000001", "帮我记一下我喜欢咖啡",
        "好的，我记下了。",
        tool_name="save_emotion_card",
        tool_result=json.dumps({"ok": True, "result": {"id": "card1"}}),
    )
    t2 = _seed_turn_with_items(
        settings, conversation["id"], 2, "int-key-0000002", "最近怎么样", "我很好。",
    )
    _seed_background_items(settings, conversation["id"], t2)

    captured: list[dict] = []

    def fake_model(profile, messages, tools=None):
        captured.append({"profile": dict(profile), "messages": messages})
        system = messages[0]["content"] if messages else ""
        if "记忆蒸馏器" in system:
            return {"content": json.dumps({"title": "标题", "content": "正文"})}
        if "该人格过去的经历" in system:
            return {"content": json.dumps({"recall": False})}
        return {"content": "收到。", "tool_calls": []}

    monkeypatch.setattr(daily_svc, "_request_model", fake_model)
    outcome = dd.run_distillation(
        settings, conversation["id"], request_model=fake_model, intent="manual")
    assert outcome["status"] == "succeeded", outcome

    # 蒸馏请求 = captured 中含"记忆蒸馏器"的那次
    distill = next(c for c in captured if "记忆蒸馏器" in c["messages"][0]["content"])
    payload = json.loads(distill["messages"][1]["content"])
    flat = json.dumps(payload, ensure_ascii=False)
    # 允许：真实原话与助手回答、写类执行结果
    assert "帮我记一下我喜欢咖啡" in flat
    assert "我很好。" in flat
    assert "save_emotion_card" in flat
    # 排除：召回/主题正文、最新 T1、常驻认知
    assert "SECRET_RECALLED_BODY" not in flat
    assert "SECRET_TOPIC_BODY" not in flat
    assert "read_memory" not in flat
    # tool_records 结构带不可信提示
    assert "不可信资料" in payload["tool_records"]["note"]

    # 冻结范围 v2：format_version + context_items 引用
    conn = connect(settings.db_path)
    try:
        row = conn.execute(
            "SELECT scope_json FROM daily_distillations WHERE id=?",
            (outcome["batch_id"],),
        ).fetchone()
    finally:
        conn.close()
    scope = json.loads(row["scope_json"])
    assert scope["format_version"] == 3
    assert scope["context_items"]
    assert all("payload_sha256" in item for item in scope["context_items"])
