"""日常区自动召回：路由、注入、冷却与迁移。"""

from __future__ import annotations

from app.db import SCHEMA_VERSION, connect, init_db
from app.services import daily_memories


def _create_persona_and_conversation(client):
    persona = client.post(
        "/api/daily/personas", json={"label": "回忆测试人格", "ai_persona": "温和、准确"}
    ).json()
    conversation = client.post(
        "/api/daily/conversations", json={"persona_id": persona["id"]}
    ).json()
    return persona, conversation


def _configure(client, role):
    response = client.put(
        f"/api/daily/model-profiles/{role}",
        json={"base_url": "https://provider.invalid/v1", "model": f"test-{role}", "api_key": "secret"},
    )
    assert response.status_code == 200, response.text


def _turn(client, conversation_id, content, key):
    return client.post(
        f"/api/daily/conversations/{conversation_id}/turns",
        json={"content": content, "idempotency_key": key},
    )


def test_automatic_recall_injects_memory_and_applies_persistent_cooldown(
    client, settings, monkeypatch
):
    from app.services import daily
    from app.services import daily_recall_engine

    # 本用例验证的是旧链（v1）的持久冷却语义；v2 按 docs/26 §四 明确不写冷却，
    # 所以这里把引擎固定回 v1，别让默认引擎的变化把这条用例的含义偷换掉。
    monkeypatch.setattr(daily_recall_engine, "engine_name", lambda _settings: "v1")

    persona, conversation = _create_persona_and_conversation(client)
    _configure(client, "assistant_primary")
    _configure(client, "memory_processing")
    captured = []

    def fake_model(_profile, messages, tools=None):
        system = messages[0]["content"] if messages and messages[0]["role"] == "system" else ""
        if "判断用户本轮消息" in system:
            return {"content": '{"recall":true}', "tool_calls": []}
        if "相关性重排器" in system:
            return {"content": '{"scores":[{"ref":1,"score":0.91}]}', "tool_calls": []}
        captured.append((messages, tools))
        return {"content": "已结合相关记忆回答。", "tool_calls": []}

    monkeypatch.setattr(daily, "_request_model", fake_model)
    first = _turn(client, conversation["id"], "先保存一段来源", "recall-seed")
    assert first.status_code == 200, first.text
    user_message, assistant_message = first.json()["messages"]
    memory = daily_memories.create_memory(
        settings, persona["id"], "海边计划", "我们讨论过在秋天去海边散步。",
        [{"kind": "user", "id": user_message["id"]},
         {"kind": "assistant", "id": assistant_message["id"]}],
        "recall-memory-seed",
    )

    recalled = _turn(client, conversation["id"], "还记得我们讨论的海边计划吗？", "recall-query")
    assert recalled.status_code == 200, recalled.text
    injected_messages, _ = captured[-1]
    injected_system = "\n".join(
        row["content"] for row in injected_messages if row["role"] == "system"
    )
    assert memory["id"] in injected_system
    assert "我们讨论过在秋天去海边散步" in injected_system

    conn = connect(settings.db_path)
    try:
        state = conn.execute(
            "SELECT last_recalled_at,cooldown_until,reserved_turn_id "
            "FROM daily_memory_recall_state WHERE persona_id=? AND memory_id=?",
            (persona["id"], memory["id"]),
        ).fetchone()
    finally:
        conn.close()
    assert state is not None
    assert state["last_recalled_at"] and state["cooldown_until"]
    assert state["reserved_turn_id"] is None

    second_conversation = client.post(
        "/api/daily/conversations", json={"persona_id": persona["id"]}
    ).json()
    again = _turn(client, second_conversation["id"], "再说说海边计划", "recall-cooldown")
    assert again.status_code == 200, again.text
    second_system = "\n".join(
        row["content"] for row in captured[-1][0] if row["role"] == "system"
    )
    assert memory["id"] not in second_system
    events = client.get(
        f"/api/daily/conversations/{second_conversation['id']}/events"
    ).json()["events"]
    completed = [event for event in events if event["type"] == "daily.memory_recall.completed"]
    assert completed[-1]["payload"]["cooldown_or_reservation_skipped_ids"] == [memory["id"]]
    assert completed[-1]["payload"]["selected_memory_ids"] == []


def test_old_version_database_is_rejected_without_mutation(tmp_path):
    db_path = tmp_path / "aevora.db"
    init_db(db_path)
    conn = connect(db_path)
    try:
        conn.execute("UPDATE meta SET value='22' WHERE key='schema_version'")
    finally:
        conn.close()

    import pytest

    with pytest.raises(RuntimeError, match="旧版 Aevora 数据库"):
        init_db(db_path)

    conn = connect(db_path)
    try:
        version = conn.execute(
            "SELECT value FROM meta WHERE key='schema_version'"
        ).fetchone()["value"]
        tables = {
            row["name"] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
    finally:
        conn.close()
    assert version == "22", "被拒之后不许顺手把版本号改回去"
    assert {"daily_memory_recall_state", "daily_memory_embeddings"} <= tables


def _recall_item(memory_id: str, markdown: str):
    return {
        "id": memory_id, "revision_id": memory_id + "-rev", "title": memory_id,
        "markdown": markdown,
    }


def _blocks(context: str) -> list[dict]:
    import json
    return json.loads(context.split("\n", 1)[1])


def test_context_uses_leftover_budget_for_later_candidates():
    """剩余预算按"剩余候选数"分配：排后的候选能用上前面没用完的份额。"""
    from app.services.daily_recall import MAX_RECALL_CONTEXT_CHARS, _context

    import json

    long_text = "字" * MAX_RECALL_CONTEXT_CHARS
    selected = [
        (_recall_item("m1", long_text), 0.9),
        (_recall_item("m2", long_text), 0.8),
    ]
    context = _context(selected)
    blocks = _blocks(context)
    len_first = len(json.dumps(blocks[0], ensure_ascii=False, separators=(",", ":")))
    remaining = MAX_RECALL_CONTEXT_CHARS - len_first
    # 修复前：第二条 allowance = remaining // 总候选数 → 正文只剩 remaining//2-300；
    # 修复后：第二条是最后一个候选，剩余预算全部归它。
    assert len(blocks[1]["memory"]) > remaining // 2 - 300, (
        "第二条候选必须能用上第一条没用完的剩余预算，"
        f"实际 {len(blocks[1]['memory'])} 字，阈值 {remaining // 2 - 300}"
    )


def test_short_later_candidate_is_not_truncated_while_budget_remains():
    """总预算还有剩余时，不得截断靠后候选的完整正文。"""
    from app.services.daily_recall import _context

    selected = [
        (_recall_item("m1", "字" * 3200), 0.9),
        (_recall_item("m2", "字" * 2000), 0.8),
    ]
    context = _context(selected)
    blocks = _blocks(context)
    assert blocks[0]["memory_truncated"] is False
    assert blocks[1]["memory_truncated"] is False, (
        "剩余预算足够容纳第二条完整正文（2000 字）时不得截断"
    )
    assert len(blocks[1]["memory"]) == 2000
