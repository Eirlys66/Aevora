"""心语卡单记忆归属、时间线与读取预算。"""

from __future__ import annotations

import json

import pytest

from app.services import daily_tool_dispatch
from app.db import connect, init_db
from app.errors import Conflict, InvalidRequest
from app.services import daily_emotion_cards
from app.services import daily_recall_shared as daily_recall


def _memory(client, settings, monkeypatch):
    from cleanup_fixtures import seed_atomic
    case = seed_atomic(client, settings, '这是一段记忆正文')
    return {'id':case['p']}, case['user'], case['atomic']


def test_memory_owns_multiple_cards_and_card_versions_are_time_ordered(
    client, settings, monkeypatch
):
    persona, user_id, memory = _memory(client, settings, monkeypatch)
    first = daily_emotion_cards.create_emotion_card(
        settings, persona["id"], "第一阶段", "最初的感受",
        [{"kind": "user", "id": user_id}], "emotion-card-create-001",
        atomic_memory_id=memory["id"],
    )
    second = daily_emotion_cards.create_emotion_card(
        settings, persona["id"], "第二阶段", "后来的感受",
        [{"kind": "user", "id": user_id}], "emotion-card-create-002",
        atomic_memory_id=memory["id"],
    )
    first_v2 = daily_emotion_cards.revise_emotion_card(
        settings, first["id"], persona["id"], "第一阶段补充", "补充后的感受",
        [{"kind": "user", "id": user_id}], "emotion-card-revise-001", first["revision_id"],
    )

    cards = daily_emotion_cards.list_memory_emotion_cards(
        settings, memory["id"], persona["id"], limit=5,
    )
    assert cards["total"] == 2
    assert cards["items"][0]["card_id"] == first["id"]
    assert cards["items"][0]["revision_no"] == 2
    assert cards["items"][0]["revision_created_at"]
    assert cards["items"][1]["card_id"] == second["id"]

    revisions = daily_emotion_cards.list_emotion_card_revisions(
        settings, memory["id"], persona["id"], first["id"], limit=5,
    )
    assert revisions["total_count"] == 2
    assert [row["revision_no"] for row in revisions["revisions"]] == [2, 1]
    old = daily_emotion_cards.read_memory_emotion_card_revision(
        settings, memory["id"], persona["id"], first["id"], first["revision_id"],
    )
    assert "最初的感受" in old["markdown"]
    assert first_v2["revision_no"] == 2


def test_emotion_card_must_have_exactly_one_memory_owner(client, settings, monkeypatch):
    """挂靠目标唯一：一条原子或一个主题；不再允许独立存在。"""
    persona, user_id, memory = _memory(client, settings, monkeypatch)
    daily_emotion_cards.create_emotion_card(
        settings, persona["id"], "唯一归属", "正确关联",
        [{"kind": "user", "id": user_id}], "emotion-card-single-owner",
        atomic_memory_id=memory["id"],
    )
    # 未挂靠卡不再支持
    with pytest.raises(InvalidRequest, match="必须挂靠"):
        daily_emotion_cards.create_emotion_card(
            settings, persona["id"], "无主卡", "不应创建",
            [{"kind": "user", "id": user_id}], "emotion-card-no-owner",
        )
    # 原子与主题互斥
    with pytest.raises(InvalidRequest, match="一个挂靠对象"):
        daily_emotion_cards.create_emotion_card(
            settings, persona["id"], "双挂靠卡", "不应创建",
            [{"kind": "user", "id": user_id}], "emotion-card-dual-owner",
            atomic_memory_id=memory["id"], topic_id="topic_x",
        )
    # card_type 校验
    with pytest.raises(InvalidRequest, match="expression 或 reflection"):
        daily_emotion_cards.create_emotion_card(
            settings, persona["id"], "坏类型卡", "不应创建",
            [{"kind": "user", "id": user_id}], "emotion-card-bad-type",
            atomic_memory_id=memory["id"], card_type="diary",
        )
    card = daily_emotion_cards.create_emotion_card(
        settings, persona["id"], "反思卡", "回顾后的认识",
        [{"kind": "user", "id": user_id}], "emotion-card-reflection",
        atomic_memory_id=memory["id"], card_type="reflection",
    )
    assert card["revision_id"]
    cards = daily_emotion_cards.list_memory_emotion_cards(
        settings, memory["id"], persona["id"], limit=5,
    )
    assert {row["card_type"] for row in cards["items"]} == {"expression", "reflection"}


def test_emotion_card_tool_reads_have_per_call_and_per_turn_caps(client, settings, monkeypatch):
    persona, user_id, memory = _memory(client, settings, monkeypatch)
    card = daily_emotion_cards.create_emotion_card(
        settings, persona["id"], "较长心语", "心语内容" * 2000,
        [{"kind": "user", "id": user_id}], "emotion-card-budget-test",
        atomic_memory_id=memory["id"],
    )
    budget = {"used": 0}
    ordinary_read = daily_tool_dispatch._execute_memory_tool(
        settings, persona["id"], "turn-test", 0, "read_memory",
        {"memory_id": memory["id"]}, set(), budget,
    )
    assert ordinary_read["emotion_card_count"] == 1
    assert ordinary_read["latest_emotion_card"] is None
    assert budget["used"] == 0
    for seq in range(1, 5):
        card_read = daily_tool_dispatch._execute_memory_tool(
            settings, persona["id"], "turn-test", seq, "read_memory_emotion_card",
            {"memory_id": memory["id"], "card_id": card["id"], "limit_chars": 2500}, set(), budget,
        )
        assert len(card_read["body"]) == 2500
    card_read = daily_tool_dispatch._execute_memory_tool(
        settings, persona["id"], "turn-test", 5, "read_memory_emotion_card",
        {"memory_id": memory["id"], "card_id": card["id"], "limit_chars": 2500}, set(), budget,
    )
    assert len(card_read["body"]) == 2000
    assert card_read["turn_card_chars_remaining"] == 0
    with pytest.raises(InvalidRequest, match="12000 字符上限"):
        daily_tool_dispatch._execute_memory_tool(
            settings, persona["id"], "turn-test", 6, "read_memory_emotion_card",
            {"memory_id": memory["id"], "card_id": card["id"]}, set(), budget,
        )
    with pytest.raises(InvalidRequest, match="最多读取 5 张"):
        daily_emotion_cards.list_memory_emotion_cards(
            settings, memory["id"], persona["id"], limit=6,
        )


@pytest.fixture(autouse=True)
def no_retired_schema(client, settings):
    from cleanup_fixtures import without_legacy_tables
    without_legacy_tables(settings)
