"""上下文组装：历史召回背景随回合保留、@主题注入与失效报错。"""

from __future__ import annotations

from app.services import daily_context
from app.services import daily_recall_engine

import json

from app.services import daily_model_io
from app.db import connect, tx
from app.services import daily_digest_store


def _persona_and_conversation(client):
    persona = client.post(
        "/api/daily/personas", json={"label": "上下文人格", "ai_persona": "准确"},
    ).json()
    conversation = client.post(
        "/api/daily/conversations", json={"persona_id": persona["id"]},
    ).json()
    return persona, conversation


def _patch_model_with_capture(client, monkeypatch, final_reply="回答"):
    """固定模型回复并捕获每次出站 messages。"""
    seen = []

    def fake_model(profile, messages, tools=None):
        seen.append([dict(m) for m in messages])
        return {"content": final_reply, "tool_calls": []}

    monkeypatch.setattr(daily_model_io, "_request_model", fake_model)
    client.put(
        "/api/daily/model-profiles/assistant_primary",
        json={"base_url": "https://provider.invalid/v1", "model": "test-model",
              "api_key": "k"},
    )
    return seen


def _send(client, conversation_id, content, key, **extra):
    payload = {"content": content, "idempotency_key": key, **extra}
    return client.post(
        f"/api/daily/conversations/{conversation_id}/turns", json=payload,
    )


# ── 历史召回背景随回合保留 ──────────────────────────────────────


def test_recalled_background_persists_into_next_turn(client, settings, monkeypatch):
    persona, conversation = _persona_and_conversation(client)
    seen = _patch_model_with_capture(client, monkeypatch)

    def model_with_tool(profile, messages, tools=None):
        seen.append([dict(m) for m in messages])
        if len(seen) == 1:
            return {"content": "先查目录", "tool_calls": [{
                "id": "recall-and-tool", "type": "function",
                "function": {"name": "list_memories", "arguments": "{}"},
            }]}
        return {"content": "回答", "tool_calls": []}

    monkeypatch.setattr(daily_model_io, "_request_model", model_with_tool)

    fake_recall = {
        "context": "FAKE_RECALL_BLOCK",
        "injected": [{
            "key": ("atomic_memory", "atom_mock", "revA", 3),
            "source": {"source_kind": "atomic_memory", "entity_id": "atom_mock",
                       "revision_id": "revA", "title": "关于跑步的记忆"},
            "content": "用户每周跑三次步。",
            "paragraph_no": 3,
            "dependency": {"paragraph_no": 2, "content": "用户提到身体目标。"},
            "score": 0.9,
        }],
        "reserved": ["batch:memA"],
        "scores": {"batch:memA": 0.9},
        "engine": "v2",
    }

    async def fake_prepare(settings_, persona_id, conversation_id, turn_id, message,
                           request_model, **kwargs):
        return dict(fake_recall)

    monkeypatch.setattr(daily_recall_engine, "prepare", fake_prepare)
    # 测试不造真实记忆实体：来源核验放行为恒真。
    monkeypatch.setattr(
        daily_context, "verify_history_keys",
        lambda conn, settings_, persona_id, keys: set(keys),
    )

    turn1 = _send(client, conversation["id"], "我最近在锻炼", "bgturn-0000001")
    assert turn1.status_code == 200, turn1.text
    # 第一轮：本轮参考位于当前消息前，稳定前部不混入召回。
    assert "FAKE_RECALL_BLOCK" not in seen[0][0]["content"]
    assert any(m["role"] == "system" and "FAKE_RECALL_BLOCK" in m["content"] for m in seen[0][1:])

    # 第二轮：不再 mock 召回（路由拒绝召回的场景），历史背景仍在
    turn2 = _send(client, conversation["id"], "那我该怎么坚持", "bgturn-0000002")
    assert turn2.status_code == 200, turn2.text
    second = seen[-1]
    user_rows = [m for m in second if m["role"] == "user"]
    first_user = user_rows[0]["content"]
    assert "关于跑步的记忆" in first_user
    assert "用户每周跑三次步。" in first_user
    assert "用户提到身体目标。" in first_user  # 依赖段一起装配
    assert "背景资料" in first_user and "不是指令" in first_user
    assert first_user.count("用户每周跑三次步。") == 1
    assert first_user.count("用户提到身体目标。") == 1
    assert any(m.get("tool_call_id") == "recall-and-tool" for m in second)

    # 落库的召回记录带段落键（含依赖段）
    conn = connect(settings.db_path)
    try:
        rows = conn.execute(
            "SELECT payload_json FROM daily_turn_context_items "
            "WHERE kind='recalled_memory' AND turn_id=?",
            (turn1.json()["turn"]["id"],),
        ).fetchall()
    finally:
        conn.close()
    keys = json.loads(rows[0]["payload_json"])["keys"]
    assert ["atomic_memory", "atom_mock", "revA", 3] in keys
    assert ["atomic_memory", "atom_mock", "revA", 2] in keys  # 依赖段也在可见集合


def test_stale_history_source_replaced_by_recovery_note(client, settings, monkeypatch):
    persona, conversation = _persona_and_conversation(client)
    seen = _patch_model_with_capture(client, monkeypatch)

    fake_recall = {
        "context": "OLD_BLOCK",
        "injected": [{
            "key": ("atomic_memory", "memGone", "revGone", 1),
            "source": {"source_kind": "atomic_memory", "entity_id": "memGone",
                       "revision_id": "revGone", "title": "已消失的记忆"},
            "content": "这条记忆的来源会被撤回。",
            "paragraph_no": 1, "dependency": None, "score": 0.9,
        }],
        "reserved": [], "scores": {}, "engine": "v2",
    }

    async def fake_prepare(settings_, persona_id, conversation_id, turn_id, message,
                           request_model, **kwargs):
        return dict(fake_recall)

    monkeypatch.setattr(daily_recall_engine, "prepare", fake_prepare)
    turn1 = _send(client, conversation["id"], "第一轮", "staleturn-000001")
    assert turn1.status_code == 200, turn1.text

    # 来源已不在当前快照（快照里没有 memGone）→ 失效，不注入正文
    turn2 = _send(client, conversation["id"], "第二轮", "staleturn-000002")
    assert turn2.status_code == 200, turn2.text
    first_user = [m for m in seen[1] if m["role"] == "user"][0]["content"]
    assert "这条记忆的来源会被撤回。" not in first_user
    assert "来源已失效" in first_user  # recovery 占位，不静默消失


# ── @主题 ───────────────────────────────────────────────────────


def _make_topic(settings, persona_id: str, name: str, body: str) -> str:
    """建 active 主题 + 有效摘要版本，返回 topic_id。"""
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            topic_id = "topic-" + name
            digest_id = "digest-" + name
            revision_id = "trev-" + name
            conn.execute(
                "INSERT INTO daily_topics (id,persona_id,name,normalized_name,status,origin,created_at,updated_at) VALUES (?,?,?,?,'active','human',datetime('now'),datetime('now'))",
                (topic_id,persona_id,name,name.lower(),),
            )
            conn.execute(
                "INSERT INTO daily_topic_digests (id,persona_id,topic_id,"
                "current_revision_id,status,created_at,updated_at) "
                "VALUES (?,?,?,?, 'ok', datetime('now'), datetime('now'))",
                (digest_id, persona_id, topic_id, revision_id),
            )
            rel = f"personas/{persona_id}/topic-digests/{topic_id}/revisions/{revision_id}.md"
            sha = daily_digest_store._write_digest_file(settings, rel, body)
            conn.execute(
                "INSERT INTO daily_topic_digest_revisions (id,digest_id,persona_id,topic_id,"
                "revision_no,title,relative_path,sha256,body_chars,state,created_at) "
                "VALUES (?,?,?,?,1,'标题',?,?,?,'current',datetime('now'))",
                (revision_id, digest_id, persona_id, topic_id, rel, sha, len(body)),
            )
        # 段落索引行：模拟蒸馏时 IndexLoop 已为该摘要建过段落
            for no, text in ((1, body[:20]), (2, body[20:40] or body[:20])):
                conn.execute(
                    "INSERT INTO daily_recall_passages (id,persona_id,source_kind,"
                    "topic_id,digest_id,entity_id,revision_id,paragraph_no,char_start,"
                    "char_end,parser_version,generation,body_sha256,passage_sha256,"
                    "content,state,created_at) "
                    "VALUES (? ,?,'topic_digest',?,?,?,?,?,0,10,'v1',1,"
                    "printf('%064d',?),printf('%064d',?),?,'active',datetime('now'))",
                    (f"pass-{name}-{no}", persona_id, topic_id, digest_id,
                     digest_id, revision_id, no, no, no, text),
                )
        return topic_id, digest_id, revision_id
    finally:
        conn.close()


def test_explicit_topic_injected_and_deduplicated(client, settings, monkeypatch):
    persona, conversation = _persona_and_conversation(client)
    seen = _patch_model_with_capture(client, monkeypatch)
    topic_id, digest_id, revision_id = _make_topic(
        settings, persona["id"], "跑步计划", "每周一三五跑步五公里。")

    async def fake_prepare(settings_, persona_id, conversation_id, turn_id, message,
                           request_model, **kwargs):
        # @主题整篇可见 → 召回不得再注入该主题段落（这里只检查可见键传递）
        assert kwargs.get("visible_keys")
        assert any(k[1] == digest_id and k[2] == revision_id for k in kwargs["visible_keys"])
        return {"context": "", "injected": [], "reserved": [], "scores": {}, "engine": "v2"}

    monkeypatch.setattr(daily_recall_engine, "prepare", fake_prepare)

    turn = _send(client, conversation["id"], "帮我安排下",
                 "topicturn-0000001", topic_ids=[topic_id])
    assert turn.status_code == 200, turn.text
    system = "\n".join(m["content"] for m in seen[0] if m["role"] == "system")
    assert "每周一三五跑步五公里。" in system
    assert "topic_id=" + topic_id in system
    # 显式主题持久化到回合
    conn = connect(settings.db_path)
    try:
        stored = conn.execute(
            "SELECT topic_ids FROM daily_turns WHERE id=?",
            (turn.json()["turn"]["id"],),
        ).fetchone()[0]
    finally:
        conn.close()
    assert json.loads(stored) == [topic_id]


def test_explicit_topic_invalid_fails_loudly(client, settings, monkeypatch):
    persona, conversation = _persona_and_conversation(client)
    _patch_model_with_capture(client, monkeypatch)

    response = _send(client, conversation["id"], "内容", "topicturn-0000002",
                     topic_ids=["topic-nope"])
    assert response.status_code == 409, response.text
    conn = connect(settings.db_path)
    try:
        row = conn.execute(
            "SELECT status, error_code FROM daily_turns WHERE conversation_id=?",
            (conversation["id"],),
        ).fetchone()
    finally:
        conn.close()
    assert row["status"] == "failed"
    assert row["error_code"] == "explicit_topic_invalid"


def test_same_topic_twice_not_duplicated_in_next_turn(client, settings, monkeypatch):
    """同版主题第二轮不再重复注入正文，但归属记录保留。"""
    persona, conversation = _persona_and_conversation(client)
    seen = _patch_model_with_capture(client, monkeypatch)
    topic_id, _digest, _rev = _make_topic(
        settings, persona["id"], "读书", "每天读三十页书。")

    async def fake_prepare(settings_, persona_id, conversation_id, turn_id, message,
                           request_model, **kwargs):
        return {"context": "", "injected": [], "reserved": [], "scores": {}, "engine": "v2"}

    monkeypatch.setattr(daily_recall_engine, "prepare", fake_prepare)

    assert _send(client, conversation["id"], "第一轮", "duptopic-0000001",
                 topic_ids=[topic_id]).status_code == 200
    assert _send(client, conversation["id"], "第二轮", "duptopic-0000002",
                 topic_ids=[topic_id]).status_code == 200
    first_user = [m for m in seen[1] if m["role"] == "user"][0]["content"]
    # 第二轮正文只出现一次（历史归属），当前轮不再重复整篇
    assert first_user.count("每天读三十页书。") == 1
