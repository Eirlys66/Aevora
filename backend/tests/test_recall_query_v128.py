"""查询向量语境拼装：只对"指代句/短问句"补上文，且词面路不受影响。

关键约束（用户口径）：
- 最近 1～2 轮、必要的语境；指代句必须带助手那一侧；
- 不拼整段历史、不拼工具记录、不拼召回注入的记忆正文；
- 两层（背景浮现 / 精准召回）继续共享同一次查询向量请求。
"""

from __future__ import annotations

import pytest

from app.clock import utcnow_iso
from app.db import connect, tx
from app.ids import new_id
from app.services import daily_recall_query as drq


def _conversation(settings, persona_id: str) -> str:
    conversation_id = new_id("conv")
    now = utcnow_iso()
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conn.execute(
                "INSERT INTO daily_conversations (id,persona_id,title,created_at,updated_at) "
                "VALUES (?,?,'语境测试',?,?)", (conversation_id, persona_id, now, now))
    finally:
        conn.close()
    return conversation_id


def _turn(settings, conversation_id: str, user: str, assistant: str, *, seq: int) -> str:
    """一个已完成回合：用户原话 + 助手正式输出。"""
    turn_id, user_id, assistant_id = new_id("turn"), new_id("src"), new_id("msg")
    now = utcnow_iso()
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conn.execute(
                "INSERT INTO daily_turns (id,conversation_id,idempotency_key,request_digest,"
                "status,seq,user_message_id,created_at,updated_at) "
                "VALUES (?,?,?,?,'completed',?,?,?,?)",
                (turn_id, conversation_id, new_id("k"), new_id("d"), seq, user_id, now, now))
            conn.execute(
                "INSERT INTO daily_source_messages (id,conversation_id,turn_id,content,created_at) "
                "VALUES (?,?,?,?,?)", (user_id, conversation_id, turn_id, user, now))
            if assistant:
                conn.execute(
                    "INSERT INTO daily_messages (id,conversation_id,turn_id,role,content,"
                    "source_kind,model_role,created_at) "
                    "VALUES (?,?,?,'assistant',?,'model_output','assistant_primary',?)",
                    (assistant_id, conversation_id, turn_id, assistant, now))
                conn.execute(
                    "UPDATE daily_turns SET assistant_message_id=? WHERE id=?",
                    (assistant_id, turn_id))
    finally:
        conn.close()
    return turn_id


@pytest.fixture
def persona_id(client):
    return client.post("/api/daily/personas", json={
        "label": "语境测试", "ai_persona": "客观"}).json()["id"]


def test_plain_message_uses_current_only(settings, persona_id):
    conv = _conversation(settings, persona_id)
    _turn(settings, conv, "今天去做体检，抽了三管血。", "抽完记得吃点东西。", seq=1)
    current = f"体检报告里转氨酶偏高是什么意思，医生让我三个月后复查一下"  # 长度 > 阈值
    assert len(current) >= drq.SHORT_MESSAGE_CHARS
    result = drq.build_query_text(settings, conv, "turn-current", current)
    assert result == {"text": current, "mode": "current", "turns": 0, "chars": len(current)}


def test_anaphora_keeps_assistant_side(settings, persona_id):
    """指代句：用户指的是"你说的那几条"，光拼用户消息拼不出来。"""
    conv = _conversation(settings, persona_id)
    _turn(settings, conv, "晚上想吃点什么？", "可以煮面、煎蛋，或者蒸南瓜。", seq=1)
    result = drq.build_query_text(settings, conv, "turn-current", "你刚才说的第二种？")
    assert result["mode"] == "anaphora" and result["turns"] == 1
    assert "用户：晚上想吃点什么？" in result["text"]
    assert "助手：可以煮面、煎蛋" in result["text"]
    assert result["text"].endswith("你刚才说的第二种？")


def test_short_question_pulls_one_turn(settings, persona_id):
    conv = _conversation(settings, persona_id)
    _turn(settings, conv, "周末去了城南的书店。", "那家二楼有旧书区。", seq=1)
    result = drq.build_query_text(settings, conv, "turn-current", "店名叫什么")
    assert result["mode"] == "short" and result["turns"] == 1
    assert "城南的书店" in result["text"]


def test_at_most_two_turns_and_oldest_dropped(settings, persona_id):
    conv = _conversation(settings, persona_id)
    _turn(settings, conv, "第一轮：在改召回。", "先看检索。", seq=1)
    _turn(settings, conv, "第二轮：路由太重。", "那就先问一句。", seq=2)
    _turn(settings, conv, "第三轮：精排不稳。", "换专用重排。", seq=3)
    result = drq.build_query_text(settings, conv, "turn-current", "你刚才说的第三种方案是什么")
    assert result["turns"] == drq.CONTEXT_TURNS == 2
    assert "精排不稳" in result["text"] and "路由太重" in result["text"]
    assert "第一轮" not in result["text"]


def test_assistant_excerpt_is_capped(settings, persona_id):
    conv = _conversation(settings, persona_id)
    _turn(settings, conv, "讲讲你的看法。", "看" * 2000, seq=1)
    result = drq.build_query_text(settings, conv, "turn-current", "你刚才那段再说一遍")
    assert result["text"].count("看") <= drq.ASSISTANT_EXCERPT_CHARS + 1
    assert "…" in result["text"]


def test_huge_current_message_skips_context(settings, persona_id):
    conv = _conversation(settings, persona_id)
    _turn(settings, conv, "前一轮的话", "前一轮的回复", seq=1)
    current = "很" * (drq.MAX_QUERY_CHARS + 10)
    result = drq.build_query_text(settings, conv, "turn-current", current)
    assert result["mode"] == "current" and result["turns"] == 0
    assert result["text"] == current


def test_read_failure_falls_back_to_current(settings, persona_id, monkeypatch):
    def boom(*_a, **_k):
        raise RuntimeError("db down")

    monkeypatch.setattr(drq, "connect", boom)
    result = drq.build_query_text(settings, "conv-x", "turn-x", "你刚才说的那个")
    assert result["mode"] == "current" and result["text"] == "你刚才说的那个"


def test_current_turn_excluded_and_failed_turns_ignored(settings, persona_id):
    conv = _conversation(settings, persona_id)
    current_turn = _turn(settings, conv, "本轮的问题本身。", "本轮的回复。", seq=2)
    _turn(settings, conv, "上一轮的话。", "上一轮的回答。", seq=1)
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conn.execute("UPDATE daily_turns SET status='failed' WHERE seq=1 AND conversation_id=?",
                         (conv,))
    finally:
        conn.close()
    result = drq.build_query_text(settings, conv, current_turn, "你刚才说的那个呢")
    assert result["mode"] == "current", "失败的回合与当前回合都不该进语境"


def test_engine_feeds_context_text_to_the_shared_embedding(settings, persona_id, monkeypatch):
    """接线验证：v3 发给 embedding 的是语境文本，但检索仍用当前消息原文。

    两层共享同一次请求这条不在这里重复验（`embedding.shared` 已有覆盖）；
    这里盯的是"拼好的文本真的交到了向量路"，以及"词面路没被污染"。
    """
    import asyncio
    import dataclasses

    from app.services import daily_recall_engine as engine
    from app.services import daily_recall_retrieval as dret

    conv = _conversation(settings, persona_id)
    _turn(settings, conv, "晚上想吃点什么？", "可以煮面、煎蛋，或者蒸南瓜。", seq=1)
    seen: dict[str, object] = {}

    def fake_resolve(_settings, text):
        seen["query"] = text
        return {"vector": [1.0, 0.0], "model": "test-embed", "reason": "vector"}

    def fake_retrieve(_settings, *, query, **_kwargs):
        seen["lexical"] = query
        return {"sources": [], "dropped": [], "keyword": [], "vector": [], "cue": [],
                "entity": [], "vector_mode": "vector", "mode": "keyword_only",
                "cosine_scale": "raw"}

    monkeypatch.setattr(dret, "resolve_query_vector", fake_resolve)
    monkeypatch.setattr(dret, "retrieve", fake_retrieve)
    monkeypatch.setattr(engine.daily_recall_shared, "_record_event", lambda *_a, **_k: None)
    v3 = dataclasses.replace(settings, )
    asyncio.run(engine.prepare(v3, persona_id, conv, "turn-current",
                               "你刚才说的第二种？", lambda *_a, **_k: {}))
    assert "助手：可以煮面、煎蛋" in str(seen["query"])
    assert seen["lexical"] == "你刚才说的第二种？", "词面四路必须仍用当前消息原文"
