"""心语卡单记忆归属、时间线与读取预算。"""

from __future__ import annotations

import json

import pytest

from app.db import connect, init_db
from app.errors import Conflict, InvalidRequest
from app.services import daily, daily_memories
from app.services import daily_recall


def _memory(client, settings, monkeypatch):
    persona = client.post(
        "/api/daily/personas", json={"label": "心语测试人格", "ai_persona": "准确"}
    ).json()
    conversation = client.post(
        "/api/daily/conversations", json={"persona_id": persona["id"]}
    ).json()
    client.put(
        "/api/daily/model-profiles/assistant_primary",
        json={"base_url": "https://provider.invalid/v1", "model": "test-chat"},
    )
    monkeypatch.setattr(
        daily, "_request_model", lambda *_args, **_kwargs: {"content": "回复", "tool_calls": []},
    )
    turn = client.post(
        f"/api/daily/conversations/{conversation['id']}/turns",
        json={"content": "原始来源", "idempotency_key": "emotion-card-turn-001"},
    ).json()
    user_id = turn["turn"]["user_message_id"]
    memory = daily_memories.create_memory(
        settings, persona["id"], "阶段记忆", "这是一段记忆正文",
        [{"kind": "user", "id": user_id}], "emotion-card-memory-001",
    )
    return persona, user_id, memory


def test_memory_owns_multiple_cards_and_card_versions_are_time_ordered(
    client, settings, monkeypatch
):
    persona, user_id, memory = _memory(client, settings, monkeypatch)
    first = daily_memories.create_emotion_card(
        settings, persona["id"], "第一阶段", "最初的感受",
        [{"kind": "user", "id": user_id}], "emotion-card-create-001",
        memory_ids=[memory["id"]],
    )
    second = daily_memories.create_emotion_card(
        settings, persona["id"], "第二阶段", "后来的感受",
        [{"kind": "user", "id": user_id}], "emotion-card-create-002",
        memory_ids=[memory["id"]],
    )
    first_v2 = daily_memories.revise_emotion_card(
        settings, first["id"], persona["id"], "第一阶段补充", "补充后的感受",
        [{"kind": "user", "id": user_id}], "emotion-card-revise-001", first["revision_id"],
    )

    memory_view = daily_memories.read_memory(settings, memory["id"])
    assert memory_view["emotion_card_count"] == 2
    assert memory_view["latest_emotion_card"]["id"] == first["id"]
    assert memory_view["latest_emotion_card"]["revision_no"] == 2

    cards = daily_memories.list_memory_emotion_cards(
        settings, memory["id"], persona["id"], limit=5,
    )
    assert cards["total_count"] == 2
    assert cards["cards"][0]["id"] == first["id"]
    assert cards["cards"][0]["revision_no"] == 2
    assert cards["cards"][0]["revision_created_at"]
    assert cards["cards"][1]["id"] == second["id"]

    revisions = daily_memories.list_emotion_card_revisions(
        settings, memory["id"], persona["id"], first["id"], limit=5,
    )
    assert revisions["total_count"] == 2
    assert [row["revision_no"] for row in revisions["revisions"]] == [2, 1]
    old = daily_memories.read_memory_emotion_card_revision(
        settings, memory["id"], persona["id"], first["id"], first["revision_id"],
    )
    assert "最初的感受" in old["markdown"]
    assert first_v2["revision_no"] == 2


def test_emotion_card_must_have_exactly_one_memory_owner(client, settings, monkeypatch):
    """挂靠目标唯一：一条 T1 或一个主题摘要；不再允许独立存在。"""
    persona, user_id, memory = _memory(client, settings, monkeypatch)
    other = daily_memories.create_memory(
        settings, persona["id"], "另一条记忆", "另一段正文",
        [{"kind": "user", "id": user_id}], "emotion-card-memory-002",
    )
    with pytest.raises(InvalidRequest, match="只能挂靠一条"):
        daily_memories.create_emotion_card(
            settings, persona["id"], "跨记忆卡", "不应创建",
            [{"kind": "user", "id": user_id}], "emotion-card-invalid-owner",
            memory_ids=[memory["id"], other["id"]],
        )

    daily_memories.create_emotion_card(
        settings, persona["id"], "唯一归属", "正确关联",
        [{"kind": "user", "id": user_id}], "emotion-card-single-owner",
        memory_ids=[memory["id"]],
    )
    # 未挂靠卡不再支持
    with pytest.raises(InvalidRequest, match="必须挂靠"):
        daily_memories.create_emotion_card(
            settings, persona["id"], "无主卡", "不应创建",
            [{"kind": "user", "id": user_id}], "emotion-card-no-owner",
        )
    # T1 与主题摘要互斥
    with pytest.raises(InvalidRequest, match="一个挂靠对象"):
        daily_memories.create_emotion_card(
            settings, persona["id"], "双挂靠卡", "不应创建",
            [{"kind": "user", "id": user_id}], "emotion-card-dual-owner",
            memory_ids=[memory["id"]], topic_id="topic_x",
        )
    # card_type 校验
    with pytest.raises(InvalidRequest, match="expression 或 reflection"):
        daily_memories.create_emotion_card(
            settings, persona["id"], "坏类型卡", "不应创建",
            [{"kind": "user", "id": user_id}], "emotion-card-bad-type",
            memory_ids=[memory["id"]], card_type="diary",
        )
    card = daily_memories.create_emotion_card(
        settings, persona["id"], "反思卡", "回顾后的认识",
        [{"kind": "user", "id": user_id}], "emotion-card-reflection",
        memory_ids=[memory["id"]], card_type="reflection",
    )
    assert card["revision_id"]
    cards = daily_memories.list_memory_emotion_cards(
        settings, memory["id"], persona["id"], limit=5,
    )
    assert {row["card_type"] for row in cards["cards"]} == {"expression", "reflection"}


def test_emotion_card_tool_reads_have_per_call_and_per_turn_caps(client, settings, monkeypatch):
    persona, user_id, memory = _memory(client, settings, monkeypatch)
    card = daily_memories.create_emotion_card(
        settings, persona["id"], "较长心语", "心语内容" * 2000,
        [{"kind": "user", "id": user_id}], "emotion-card-budget-test",
        memory_ids=[memory["id"]],
    )
    budget = {"used": 0}
    ordinary_read = daily._execute_memory_tool(
        settings, persona["id"], "turn-test", 0, "read_memory",
        {"memory_id": memory["id"]}, set(), budget,
    )
    assert ordinary_read["emotion_card_count"] == 1
    assert len(ordinary_read["latest_emotion_card"]["markdown"]) == 4000
    for seq in range(1, 4):
        card_read = daily._execute_memory_tool(
            settings, persona["id"], "turn-test", seq, "read_memory_emotion_card",
            {"memory_id": memory["id"], "card_id": card["id"], "limit_chars": 2500}, set(), budget,
        )
        assert len(card_read["body"]) == 2500
    card_read = daily._execute_memory_tool(
        settings, persona["id"], "turn-test", 4, "read_memory_emotion_card",
        {"memory_id": memory["id"], "card_id": card["id"], "limit_chars": 2500}, set(), budget,
    )
    assert len(card_read["body"]) == 500
    assert card_read["turn_card_chars_remaining"] == 0
    with pytest.raises(InvalidRequest, match="12000 字符上限"):
        daily._execute_memory_tool(
            settings, persona["id"], "turn-test", 5, "read_memory_emotion_card",
            {"memory_id": memory["id"], "card_id": card["id"]}, set(), budget,
        )
    with pytest.raises(InvalidRequest, match="最多读取 5 张"):
        daily_memories.list_memory_emotion_cards(
            settings, memory["id"], persona["id"], limit=6,
        )


def test_recall_context_excludes_emotion_cards():
    """认知隔离：召回上下文只带 T1 记忆本体，心语卡不再随召回注入。"""
    context = daily_recall._context([({
        "id": "memory_example", "revision_id": "memrev_example", "title": "阶段记忆",
        "markdown": "记忆正文",
    }, 0.9)])
    payload = json.loads(context[context.index("\n[") + 1:])
    assert payload[0]["memory_id"] == "memory_example"
    assert "latest_emotion_card" not in payload[0]
    assert "emotion_card_count" not in payload[0]
    assert "只带入这张卡" not in context


