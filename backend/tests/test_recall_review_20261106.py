"""召回复核（2026-11-06）：接线、跨来源去重、单路兜底门槛、备用模型阈值。

四条来自外部复核（``/tmp/aevora-recall-review-20261106/test_review.py``）：

1. 聊天入口仍走旧召回（新链没接线）；
2. 跨来源同文被裸 hash 去重删掉；
3. 精排不可用时用 RRF 名次分兜底，极低相似度的向量候选也能进；
4. 退到备用精排模型后仍用主模型阈值。

前三条在这里各有一条用例，第二条另有精排后去重的对照；第 1 条用一次真实
聊天回合验证（假模型，不发网络请求）。
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

from app.db import connect
from app.services import daily as daily_svc
from app.services import daily_memories
from app.services import daily_recall_context as drc
from app.services import daily_recall_engine as dre
from app.services import daily_recall_rank as drk


# ─────────────────────────────────────────────────────────────
# 夹具助手
# ─────────────────────────────────────────────────────────────


def _hit(entity, content, title="旅行计划", *, score=0.9, kind="batch"):
    return {"source": {"source_kind": kind, "entity_id": entity,
                       "revision_id": f"rev-{entity}", "title": title},
            "paragraph_no": 2, "content": content, "score": score}


def _configure(client, role: str):
    response = client.put(f"/api/daily/model-profiles/{role}", json={
        "base_url": "https://provider.invalid/v1", "model": f"test-{role}", "api_key": "secret",
    })
    assert response.status_code == 200, response.text


def _persona(client, label="召回复核人格"):
    response = client.post("/api/daily/personas", json={"label": label, "ai_persona": "简洁"})
    assert response.status_code == 201, response.text
    return response.json()


def _conversation(client, persona_id: str):
    response = client.post("/api/daily/conversations", json={"persona_id": persona_id})
    assert response.status_code == 201, response.text
    return response.json()


def _turn(client, conversation_id: str, content: str, key: str):
    return client.post(
        f"/api/daily/conversations/{conversation_id}/turns",
        json={"content": content, "idempotency_key": key},
    )


# ─────────────────────────────────────────────────────────────
# 1. 跨来源同文不能当副本删掉
# ─────────────────────────────────────────────────────────────


def test_same_sentence_in_two_sources_both_reach_rerank():
    """《杭州出差》和《成都旅行》都有"最后我还是取消了"——这是两件事。"""
    retrieval = {
        "keyword": [_hit("m1", "最后我还是取消了。", "杭州出差"),
                    _hit("m2", "最后我还是取消了。", "成都旅行")],
        "vector": [], "mode": "keyword_only",
    }
    fused = drk.rrf_merge(retrieval["keyword"], retrieval["vector"])
    pool, dropped = drk._rerank_pool(fused, retrieval)
    assert len(pool) == 2, [c["source"]["title"] for c in pool]
    assert dropped == []


def test_rerank_pool_keeps_same_text_inside_one_source():
    """同一张批次 T1 里两段同文也保留：一张里可以装好几件事。"""
    retrieval = {
        "keyword": [_hit("m1", "最后我还是取消了。"),
                    _hit("m1", "最后我还是取消了。"),
                    _hit("m2", "同一段正文。")],
        "vector": [], "mode": "keyword_only",
    }
    for index, hit in enumerate(retrieval["keyword"]):
        hit["paragraph_no"] = index + 1
    fused = drk.rrf_merge(retrieval["keyword"], retrieval["vector"])
    pool, dropped = drk._rerank_pool(fused, retrieval)
    assert [(c["source"]["entity_id"], c["paragraph_no"]) for c in pool] == [
        ("m1", 1), ("m1", 2), ("m2", 3)]
    assert dropped == []


# ─────────────────────────────────────────────────────────────
# 2. 单路兜底必须过原通道分数门槛
# ─────────────────────────────────────────────────────────────


def test_negligible_vector_match_is_not_injected_as_fallback():
    """只剩向量路且精排不可用：0.00001 的相似度不能因为"排第一"就注入。"""
    retrieval = {"keyword": [], "vector": [_hit("m1", "午饭吃面", score=0.00001)],
                 "mode": "keyword+vector"}
    fused = drk.rrf_merge(retrieval["keyword"], retrieval["vector"])
    assert drk.conservative_fallback(SimpleNamespace(), fused, retrieval) == []


def test_single_path_fallback_follows_native_channel_score():
    retrieval = {"keyword": [], "vector": [_hit("m1", "午饭吃面", score=0.42)],
                 "mode": "keyword+vector"}
    fused = drk.rrf_merge(retrieval["keyword"], retrieval["vector"])
    # 门槛 0.8：0.42 不够，不注入
    assert drk.conservative_fallback(
        SimpleNamespace(recall_fallback_min_vector_score=0.8), fused, retrieval) == []
    # 门槛 0.4：够格，注入且带兜底标记
    passed = drk.conservative_fallback(
        SimpleNamespace(recall_fallback_min_vector_score=0.4), fused, retrieval)
    assert len(passed) == 1 and passed[0]["selection"] == "single_path_fallback"
    # 关键词路用自己的分数，不借用向量门槛
    keyword = {"keyword": [_hit("m1", "文华苑 定金")], "vector": [], "mode": "keyword_only"}
    keyword["keyword"][0]["score"] = 0.9
    fused = drk.rrf_merge(keyword["keyword"], keyword["vector"])
    assert drk.conservative_fallback(
        SimpleNamespace(recall_fallback_min_vector_score=0.5), fused, keyword) == []
    assert drk.conservative_fallback(
        SimpleNamespace(recall_fallback_min_keyword_score=0.5), fused, keyword)


# ─────────────────────────────────────────────────────────────
# 3. 备用模型的分数用备用模型的阈值
# ─────────────────────────────────────────────────────────────


def test_fallback_rerank_uses_its_own_threshold(monkeypatch):
    """主模型阈值 0.9 调用失败；备用模型阈值 0.5、给 0.7 → 该留下。"""
    profiles = {"reranker": {"model": "primary", "threshold": 0.9},
                "memory_processing": {"model": "fallback", "threshold": 0.5}}
    monkeypatch.setattr(drk, "get_chat_profile",
                        lambda _settings, role: profiles[role])

    def request(profile, messages, tools=None):
        if profile["model"] == "primary":
            raise RuntimeError("primary unavailable")
        return {"content": json.dumps({"scores": [{"ref": 1, "score": 0.7}]}),
                "tool_calls": []}

    retrieval = {"keyword": [_hit("m1", "去杭州")], "vector": [], "mode": "keyword_only"}
    result = asyncio.run(drk.rank(
        request, SimpleNamespace(), message="杭州", retrieval=retrieval))
    assert result["rerank_mode"] == "memory_processing_fallback"
    assert result["rerank_threshold"] == 0.5, result["rerank_threshold"]
    assert len(result["selected"]) == 1, "0.7 过不了主模型的 0.9，但要过备用模型的 0.5"
    assert result["candidates"][0]["score"] == 0.7


def test_primary_threshold_still_applies_when_no_fallback(client, settings):
    """反向：没有回退、阈值就是主模型的 0.9，0.7 应被筛掉。"""
    _configure(client, "reranker")
    retrieval = {"keyword": [_hit("m1", "去杭州")], "vector": [], "mode": "keyword_only"}

    def request(profile, messages, tools=None):
        return {"content": json.dumps({"scores": [{"ref": 1, "score": 0.7}]}),
                "tool_calls": []}

    result = asyncio.run(drk.rank(
        request, settings, message="杭州", retrieval=retrieval, threshold=0.9))
    assert result["rerank_threshold"] == 0.9
    assert result["selected"] == []


# ─────────────────────────────────────────────────────────────
# 4. 聊天入口真的在跑新链
# ─────────────────────────────────────────────────────────────


T1_BODY = "# 搬家第一批\n\n签约文华苑，定金交了三成。\n\n物业说下月一号可以收房。"


def test_chat_turn_runs_recall_v2_end_to_end(client, settings, monkeypatch):
    """一次真实聊天回合：新链检索 → 精排 → 复核 → 预留 → 注入 → 收尾。"""
    _configure(client, "assistant_primary")
    _configure(client, "memory_processing")
    _configure(client, "reranker")
    captured: list[list[dict]] = []

    def fake_model(_profile, messages, tools=None):
        system = messages[0]["content"] if messages and messages[0]["role"] == "system" else ""
        if "判断用户本轮消息是否需要参考" in system:
            return {"content": json.dumps({"recall": True}), "tool_calls": []}
        if "相关性重排器" in system:
            candidates = json.loads(messages[1]["content"])["candidates"]
            return {"content": json.dumps({"scores": [
                {"ref": row["ref"], "score": 0.9} for row in candidates]}), "tool_calls": []}
        captured.append(messages)
        return {"content": "收到。", "tool_calls": []}

    monkeypatch.setattr(daily_svc, "_request_model", fake_model)
    persona = _persona(client)
    conversation = _conversation(client, persona["id"])

    seed = _turn(client, conversation["id"], "先记一句来源消息", "recall-v2-seed")
    assert seed.status_code == 200, seed.text
    user_message, assistant_message = seed.json()["messages"]
    memory = daily_memories.create_memory(
        settings, persona["id"], "搬家执行与待办", T1_BODY,
        [{"kind": "user", "id": user_message["id"]},
         {"kind": "assistant", "id": assistant_message["id"]}],
        "recall-v2-memory", memory_kind="batch",
    )

    asked = _turn(client, conversation["id"], "文华苑的定金交了多少？", "recall-v2-ask")
    assert asked.status_code == 200, asked.text
    system_text = "\n".join(
        row["content"] for row in captured[-1] if row["role"] == "system")
    assert "签约文华苑，定金交了三成。" in system_text, "召回的段落必须真的进了上下文"
    assert "以下是依据本轮消息召回的非常驻记忆段落" in system_text

    events = client.get(
        f"/api/daily/conversations/{conversation['id']}/events").json()["events"]
    completed = [e for e in events if e["type"] == "daily.memory_recall.completed"]
    assert completed, [e["type"] for e in events]
    assert completed[-1]["payload"]["engine"] == "v2"
    assert completed[-1]["payload"]["injected_units"] == 1
    assert completed[-1]["payload"]["rerank_mode"] == "reranker"

    conn = connect(settings.db_path)
    try:
        state = conn.execute(
            "SELECT last_recalled_at,recall_count,reserved_turn_id FROM daily_recall_state "
            "WHERE persona_id=? AND source_kind='batch' AND entity_id=?",
            (persona["id"], memory["id"]),
        ).fetchone()
        legacy = conn.execute(
            "SELECT COUNT(*) AS n FROM daily_memory_recall_state").fetchone()["n"]
        cooldown_columns = {
            row["name"] for row in conn.execute(
                "PRAGMA table_info(daily_recall_state)").fetchall()}
    finally:
        conn.close()
    assert state is not None, "收尾必须在 daily_recall_state 记观测"
    assert state["recall_count"] == 1 and state["last_recalled_at"]
    assert state["reserved_turn_id"] is None, "回复成功后预留要清掉"
    assert legacy == 0, "v2 不写旧预留/冷却表"
    assert "cooldown_until" not in cooldown_columns, "v2 状态表没有冷却字段"


def test_engine_switch_keeps_v1_reachable(settings, monkeypatch):
    """回退开关还在：切到 v1 就走旧链，不会串到 v2 的装配。"""
    calls: list[str] = []

    async def fake_prepare(*_args, **_kwargs):
        calls.append("v1")
        return {"context": "", "reserved": [], "scores": {}}

    monkeypatch.setattr(dre, "engine_name", lambda _settings: "v1")
    monkeypatch.setattr(dre.daily_recall, "prepare", fake_prepare)
    prepared = asyncio.run(dre.prepare(
        settings, "persona", "conversation", "turn", "消息", lambda *a, **k: {}))
    assert calls == ["v1"]
    assert prepared["engine"] == "v1"


# ─────────────────────────────────────────────────────────────
# 5. 召回容量跟着模型预算走
# ─────────────────────────────────────────────────────────────


def test_recall_budget_shrinks_with_remaining_capacity(client, settings):
    _configure(client, "assistant_primary")
    persona = {"ai_persona": "简洁", "user_persona": "", "prompt_enabled": False,
               "system_prompt": ""}
    short = [{"role": "user", "content": "短"}]
    assert 0 < daily_svc._recall_max_chars(settings, persona, short, "") <= drc.MAX_CONTEXT_CHARS
    huge = [{"role": "user", "content": "字" * 400_000}]
    assert daily_svc._recall_max_chars(settings, persona, huge, "") == 0
