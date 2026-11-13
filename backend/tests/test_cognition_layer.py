"""认知层批次一：chat 渠道认知条目、心语卡挂靠主题摘要、v111 迁移。"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from app.db import connect, init_db
from app.errors import InvalidRequest, NotFound
from app.services import daily, daily_memories, daily_self_awareness


def _persona_and_turn(client, settings, monkeypatch):
    persona = client.post(
        "/api/daily/personas", json={"label": "认知测试人格", "ai_persona": "准确"}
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
        json={"content": "今天的对话", "idempotency_key": "cognition-turn-001"},
    ).json()
    user_id = turn["turn"]["user_message_id"]
    return persona, conversation, user_id


def _insert_active_topic(settings, persona_id: str, topic_id: str) -> None:
    conn = connect(settings.db_path)
    try:
        conn.execute(
            "INSERT INTO daily_topics (id,persona_id,name,normalized_name,status,origin,"
            "current_round_no,round_started_at,round_expires_at,created_at,updated_at) "
            "VALUES (?,?,'搬家','搬家','active','model',1,'2026-01-01T00:00:00Z',"
            "'2026-01-08T00:00:00Z','2026-01-01T00:00:00Z','2026-01-01T00:00:00Z')",
            (topic_id, persona_id),
        )
        conn.commit()
    finally:
        conn.close()


# ── chat 渠道认知条目 ──


def test_chat_cognition_requires_conversation_source(client, settings, monkeypatch):
    persona, _conversation, _user_id = _persona_and_turn(client, settings, monkeypatch)
    with pytest.raises(InvalidRequest, match="对话原文"):
        daily_self_awareness.create_chat_self_awareness(
            settings, persona["id"], "关于自己的认识", "正文", "", "chatcog-test-0001",
        )
    with pytest.raises(InvalidRequest, match="不属于当前人格"):
        daily_self_awareness.create_chat_self_awareness(
            settings, persona["id"], "关于自己的认识", "正文", "msg_not_exist", "chatcog-test-0002",
        )


def test_chat_cognition_create_and_revise(client, settings, monkeypatch):
    persona, conversation, user_id = _persona_and_turn(client, settings, monkeypatch)
    item = daily_self_awareness.create_chat_self_awareness(
        settings, persona["id"], "我说话较真", "聊天里的自我认识",
        user_id, "chatcog-create-0001",
    )
    assert item["revision_no"] == 1
    conn = connect(settings.db_path)
    try:
        row = conn.execute(
            "SELECT origin FROM daily_self_awareness WHERE id=?", (item["id"],)
        ).fetchone()
        source = conn.execute(
            "SELECT source_user_message_id FROM daily_self_awareness_chat_sources "
            "WHERE self_awareness_id=?", (item["id"],),
        ).fetchone()
    finally:
        conn.close()
    assert row["origin"] == "chat"
    assert source["source_user_message_id"] == user_id

    # 修订：每版都要带对话原文
    revised = daily_self_awareness.revise_chat_self_awareness(
        settings, item["id"], persona["id"], "我说话较真",
        "修订后的自我认识", user_id, "chatcog-revise-0001", item["revision_id"],
    )
    assert revised["revision_no"] == 2


def test_chat_revise_rejected_on_curated_entity(client, settings, monkeypatch):
    """渠道是实体的稳定属性：curated 条目不能用对话原文出处修订。"""
    persona, _conversation, user_id = _persona_and_turn(client, settings, monkeypatch)
    memory_a = daily_memories.create_memory(
        settings, persona["id"], "来源一", "正文一",
        [{"kind": "user", "id": user_id}], "curated-src-a-0001",
    )
    memory_b = daily_memories.create_memory(
        settings, persona["id"], "来源二", "正文二",
        [{"kind": "user", "id": user_id}], "curated-src-b-0001",
    )
    # curated T3 的来源必须是 T2（挂了心语卡的 T1）
    daily_memories.create_emotion_card(
        settings, persona["id"], "卡一", "感受一",
        [{"kind": "user", "id": user_id}], "curated-card-a-0001",
        memory_ids=[memory_a["id"]],
    )
    daily_memories.create_emotion_card(
        settings, persona["id"], "卡二", "感受二",
        [{"kind": "user", "id": user_id}], "curated-card-b-0001",
        memory_ids=[memory_b["id"]],
    )
    curated = daily_self_awareness.create_self_awareness(
        settings, persona["id"], "整理出的认识", "正文",
        [memory_a["id"], memory_b["id"]], "curated-create-0001",
    )
    with pytest.raises(InvalidRequest, match="不是 chat 渠道"):
        daily_self_awareness.revise_chat_self_awareness(
            settings, curated["id"], persona["id"], "错道", "正文", user_id,
            "chatcog-cross-0001", curated["revision_id"],
        )


def test_curated_cognition_has_no_minimum_source_count(client, settings, monkeypatch):
    """月度整理（curated）不设来源条数下限：一条 T2 来源即可提交。"""
    persona, _conversation, user_id = _persona_and_turn(client, settings, monkeypatch)
    memory = daily_memories.create_memory(
        settings, persona["id"], "唯一来源", "正文",
        [{"kind": "user", "id": user_id}], "curated-single-memory-0001",
    )
    daily_memories.create_emotion_card(
        settings, persona["id"], "唯一卡", "感受",
        [{"kind": "user", "id": user_id}], "curated-single-card-0001",
        memory_ids=[memory["id"]],
    )
    entry = daily_self_awareness.create_self_awareness(
        settings, persona["id"], "单来源整理", "正文",
        [memory["id"]], "curated-single-0001",
    )
    assert entry["revision_no"] == 1
    assert entry["source_t2_count"] == 1
    conn = connect(settings.db_path)
    try:
        assert conn.execute(
            "SELECT origin FROM daily_self_awareness WHERE id=?", (entry["id"],)
        ).fetchone()["origin"] == "curated"
    finally:
        conn.close()


def test_save_cognition_tool_uses_turn_source_and_idempotent(client, settings, monkeypatch):
    persona, conversation, _user_id = _persona_and_turn(client, settings, monkeypatch)
    turn_id = client.post(
        f"/api/daily/conversations/{conversation['id']}/turns",
        json={"content": "第二轮", "idempotency_key": "cognition-turn-002"},
    ).json()["turn"]["id"]
    result = daily._execute_memory_tool(
        settings, persona["id"], turn_id, 0, "save_cognition",
        {"operation": "create", "title": "工具创建的认识", "body": "正文"},
        set(), {"used": 0},
    )
    assert result["ok"] is True
    again = daily._execute_memory_tool(
        settings, persona["id"], turn_id, 0, "save_cognition",
        {"operation": "create", "title": "工具创建的认识", "body": "正文"},
        set(), {"used": 0},
    )
    assert again["self_awareness_id"] == result["self_awareness_id"]
    # 同一轮第二个创建不撞幂等键
    second = daily._execute_memory_tool(
        settings, persona["id"], turn_id, 1, "save_cognition",
        {"operation": "create", "title": "另一条认识", "body": "另一段"},
        set(), {"used": 0},
    )
    assert second["self_awareness_id"] != result["self_awareness_id"]


# ── 心语卡挂靠主题摘要 ──


def test_emotion_card_attaches_to_topic(client, settings, monkeypatch):
    persona, _conversation, user_id = _persona_and_turn(client, settings, monkeypatch)
    topic_id = "topic_cogtest_0001"
    _insert_active_topic(settings, persona["id"], topic_id)
    card = daily_memories.create_emotion_card(
        settings, persona["id"], "对主题的评论", "这段摘要让我想到……",
        [{"kind": "user", "id": user_id}], "topic-card-create-0001",
        topic_id=topic_id, card_type="reflection",
    )
    cards = daily_memories.list_topic_emotion_cards(
        settings, topic_id, persona["id"], limit=5,
    )
    assert cards["total_count"] == 1
    assert cards["cards"][0]["id"] == card["id"]
    assert cards["cards"][0]["card_type"] == "reflection"
    body = daily_memories.read_topic_emotion_card_revision(
        settings, topic_id, persona["id"], card["id"],
    )
    assert "这段摘要" in body["markdown"]


def test_emotion_card_topic_rejections(client, settings, monkeypatch):
    persona, _conversation, user_id = _persona_and_turn(client, settings, monkeypatch)
    _insert_active_topic(settings, persona["id"], "topic_cogtest_0002")
    # 候选主题不能挂
    conn = connect(settings.db_path)
    try:
        conn.execute(
            "INSERT INTO daily_topics (id,persona_id,name,normalized_name,status,origin,"
            "current_round_no,round_started_at,round_expires_at,created_at,updated_at) "
            "VALUES ('topic_cogtest_0003',?,'候选','候选','candidate','model',1,"
            "'2026-01-01T00:00:00Z','2026-01-08T00:00:00Z','2026-01-01T00:00:00Z','2026-01-01T00:00:00Z')",
            (persona["id"],),
        )
        conn.commit()
    finally:
        conn.close()
    with pytest.raises(InvalidRequest, match="正式主题"):
        daily_memories.create_emotion_card(
            settings, persona["id"], "候选主题卡", "不应创建",
            [{"kind": "user", "id": user_id}], "topic-card-candidate-0001",
            topic_id="topic_cogtest_0003",
        )
    # 他人人格的主题不能挂
    other = client.post(
        "/api/daily/personas", json={"label": "别人的人格", "ai_persona": "x"}
    ).json()
    _insert_active_topic(settings, other["id"], "topic_cogtest_0004")
    with pytest.raises(InvalidRequest, match="当前人格"):
        daily_memories.create_emotion_card(
            settings, persona["id"], "越权卡", "不应创建",
            [{"kind": "user", "id": user_id}], "topic-card-cross-0001",
            topic_id="topic_cogtest_0004",
        )
    # 主题不存在
    with pytest.raises(InvalidRequest, match="不存在"):
        daily_memories.create_emotion_card(
            settings, persona["id"], "空主题卡", "不应创建",
            [{"kind": "user", "id": user_id}], "topic-card-missing-0001",
            topic_id="topic_missing",
        )


# ── v111 迁移脚本 ──


def test_upgrade_v111_from_v110_preserves_data(tmp_path):
    """v110 库 → v111：新列/新表齐、数据保全、重复执行幂等。"""
    import sqlite3

    v110_schema = subprocess.run(
        ["git", "show", "657e4ef:backend/app/schema.sql"],
        capture_output=True, text=True, check=True,
        cwd="/opt/aevora",
    ).stdout
    db_path = tmp_path / "v110.db"
    conn = sqlite3.connect(str(db_path))
    conn.executescript(v110_schema)
    conn.execute("INSERT INTO meta (key,value,updated_at) VALUES ('schema_version','110','2026-01-01T00:00:00Z')")
    conn.execute(
        "INSERT INTO daily_personas (id,label,created_at,updated_at) "
        "VALUES ('p1','旧人格','2026-01-01T00:00:00Z','2026-01-01T00:00:00Z')"
    )
    conn.execute(
        "INSERT INTO daily_emotion_cards (id,persona_id,title,status,created_at,updated_at) "
        "VALUES ('card1','p1','旧卡','active','2026-01-01T00:00:00Z','2026-01-01T00:00:00Z')"
    )
    conn.execute(
        "INSERT INTO daily_self_awareness (id,persona_id,title,status,created_at,updated_at) "
        "VALUES ('t3_1','p1','旧认知','active','2026-01-01T00:00:00Z','2026-01-01T00:00:00Z')"
    )
    conn.commit()
    conn.close()

    script = Path("/opt/aevora/scripts/upgrade_v111.py")
    python = sys.executable
    for _round in range(2):
        result = subprocess.run(
            [python, str(script), str(db_path)], capture_output=True, text=True,
        )
        assert result.returncode == 0, result.stderr
    conn = sqlite3.connect(str(db_path))
    try:
        version = conn.execute(
            "SELECT value FROM meta WHERE key='schema_version'").fetchone()[0]
        card_row = conn.execute(
            "SELECT card_type FROM daily_emotion_cards WHERE id='card1'").fetchone()
        sa_row = conn.execute(
            "SELECT origin,review_miss_count,resolved_kind FROM daily_self_awareness "
            "WHERE id='t3_1'").fetchone()
        tables = {row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
    finally:
        conn.close()
    assert version == "111"
    assert card_row[0] == "expression"
    assert sa_row == ("curated", 0, None)
    assert {"daily_topic_emotion_cards", "daily_self_awareness_chat_sources",
            "daily_cognition_links"} <= tables
