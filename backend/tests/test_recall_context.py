"""召回底座第四步：版本复核、依赖段附带、统一预算与同轮预留
（docs/26 §七/§八/§九/§十一.4）。

覆盖：注入前换版/实体失效丢弃、正文现场重取、纠正段附带前一段、
预算全区间计费与不截断、over_budget 补下一名、阈值与兜底标记、
同轮预留阻塞/到期/无冷却（finalize 后下一轮立即可再召回）、端到端。
不调用真实模型，也不发真实网络请求。
"""

from __future__ import annotations

import asyncio
import json

import pytest
from cleanup_fixtures import without_legacy_tables

@pytest.fixture(autouse=True)
def current_schema(client, settings):
    without_legacy_tables(settings)


from app.services import daily_model_io
from app.db import connect, tx
from recall_fixtures import make_digest, revise_digest
from app.services import daily_recall_context as drc
from app.services import daily_recall_index as dri
from app.services import daily_recall_rank as drk
from app.services import daily_recall_retrieval as dret


# ─────────────────────────────────────────────────────────────
# 夹具助手（与前两步测试同口径）
# ─────────────────────────────────────────────────────────────


def _persona(client):
    response = client.post("/api/daily/personas", json={"label": "上下文测试人格", "ai_persona": "简洁"})
    assert response.status_code == 201, response.text
    return response.json()


def _conversation(client, persona_id: str):
    response = client.post("/api/daily/conversations", json={"persona_id": persona_id})
    assert response.status_code == 201, response.text
    return response.json()


def _configure(client, role: str, model: str | None = None):
    payload = {
        "base_url": "https://provider.invalid/v1",
        "model": model or f"test-{role}",
        "api_key": "secret",
    }
    response = client.put(f"/api/daily/model-profiles/{role}", json=payload)
    assert response.status_code == 200, response.text


def _seed_one_turn(client, settings, monkeypatch, *, key="seed-turn-0001"):
    def fake(profile, messages, tools=None):
        return {"content": "收到。", "tool_calls": []}

    monkeypatch.setattr(daily_model_io, "_request_model", fake)
    for role in ("assistant_primary", "memory_processing"):
        _configure(client, role)
    persona = _persona(client)
    conv = _conversation(client, persona["id"])
    response = client.post(
        f"/api/daily/conversations/{conv['id']}/turns",
        json={"content": "上下文测试的消息内容，一句话。", "idempotency_key": key},
    )
    assert response.status_code == 200, response.text
    conn = connect(settings.db_path)
    try:
        user_id = conn.execute("SELECT id FROM daily_source_messages LIMIT 1").fetchone()[0]
        asst_id = conn.execute("SELECT id FROM daily_messages LIMIT 1").fetchone()[0]
        turn_id = conn.execute("SELECT id FROM daily_turns LIMIT 1").fetchone()[0]
    finally:
        conn.close()
    return persona["id"], conv["id"], turn_id, user_id, asst_id


T1_BODY = "# 搬家第一批\n\n签约文华苑，定金交了三成。\n\n物业说下月一号可以收房。"


def _create_recall_digest(settings, persona_id, user_id, asst_id, *,
                     key="t1-key-00000001", body=T1_BODY):
    return make_digest(settings, persona_id, "搬家执行与待办", body)


def _candidate_for(memory, *, para=2, content="签约文华苑，定金交了三成。", score=0.9):
    """手工构造 rank 输出形状的候选（batch 来源）。"""
    src = {"source_kind": "topic_digest", "entity_id": memory["id"],
           "revision_id": memory["revision_id"], "title": "搬家执行与待办"}
    return {
        "key": ("topic_digest", memory["id"], memory["revision_id"], para),
        "source": src, "paragraph_no": para, "content": content,
        "score": score, "rrf_score": 0.02, "paths": {"keyword"},
        "redundant_refs": set(),
    }


def _set_reserved_until_past(settings, persona_id, source_kind, entity_id):
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conn.execute(
                "UPDATE daily_recall_state SET reserved_until='2000-01-01T00:00:00+00:00' "
                "WHERE persona_id=? AND source_kind=? AND entity_id=?",
                (persona_id, source_kind, entity_id),
            )
    finally:
        conn.close()


# ─────────────────────────────────────────────────────────────
# 版本复核
# ─────────────────────────────────────────────────────────────


def test_verify_refreshes_content_from_current_body(client, settings, monkeypatch):
    persona_id, conv_id, turn_id, user_id, asst_id = _seed_one_turn(client, settings, monkeypatch)
    memory = _create_recall_digest(settings, persona_id, user_id, asst_id)
    cand = _candidate_for(memory)
    fresh, dropped = drc.verify_units(settings, persona_id, [cand])
    assert dropped == []
    assert "签约文华苑" in fresh[0]["content"], "正文必须来自当前权威正文现场重取"
    assert fresh[0]["source"]["revision_id"] == memory["revision_id"]


def test_verify_drops_revision_changed(client, settings, monkeypatch):
    """检索后换版：旧候选丢弃（revision_changed），绝不注入旧正文。"""
    persona_id, conv_id, turn_id, user_id, asst_id = _seed_one_turn(client, settings, monkeypatch)
    memory = _create_recall_digest(settings, persona_id, user_id, asst_id)
    cand = _candidate_for(memory)
    revise_digest(settings, memory["id"], persona_id, "搬家执行与待办", "# 搬家第一批\n\n签约文华苑，定金交了三成。有修订。\n\n物业说下月一号可以收房。", memory["revision_id"])
    fresh, dropped = drc.verify_units(settings, persona_id, [cand])
    assert fresh == []
    assert dropped[0]["reason"] == "revision_changed"


def test_verify_drops_entity_gone(client, settings, monkeypatch):
    persona_id, conv_id, turn_id, user_id, asst_id = _seed_one_turn(client, settings, monkeypatch)
    memory = _create_recall_digest(settings, persona_id, user_id, asst_id)
    cand = _candidate_for(memory)
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conn.execute("UPDATE daily_topic_digests SET status='needs_recheck' WHERE id=?",
                         (memory["id"],))
    finally:
        conn.close()
    fresh, dropped = drc.verify_units(settings, persona_id, [cand])
    assert fresh == [] and dropped[0]["reason"] == "entity_gone"


# ─────────────────────────────────────────────────────────────
# 依赖段附带
# ─────────────────────────────────────────────────────────────


def test_verify_attaches_previous_to_correction(client, settings, monkeypatch):
    persona_id, conv_id, turn_id, user_id, asst_id = _seed_one_turn(client, settings, monkeypatch)
    body = "# 主题\n\n第一段事实。\n\n更正：之前的说法有变。"
    memory = _create_recall_digest(settings, persona_id, user_id, asst_id,
                              key="t1-key-correction", body=body)
    correction = _candidate_for(memory, para=3, content="更正：之前的说法有变。")
    plain = _candidate_for(memory, para=2, content="# 主题\n\n第一段事实。")
    fresh, dropped = drc.verify_units(settings, persona_id, [correction, plain])
    assert dropped == []
    by_no = {u["paragraph_no"]: u for u in fresh}
    assert by_no[3]["dependency"] is not None, "纠正段必须附带前一段"
    assert "第一段事实" in by_no[3]["dependency"]["content"]
    assert by_no[2]["dependency"] is None, "非纠正段不附带"


def test_verify_correction_marker_beyond_window_ignored(client, settings, monkeypatch):
    """标记词不在开头窗口内不算纠正段（§七 只认真正的纠正）。"""
    persona_id, conv_id, turn_id, user_id, asst_id = _seed_one_turn(client, settings, monkeypatch)
    body = "# 主题\n\n这一段只是普通的叙述文字，后来才提到那件事。"
    memory = _create_recall_digest(settings, persona_id, user_id, asst_id,
                              key="t1-key-window", body=body)
    cand = _candidate_for(memory, para=2, content="这一段只是普通的叙述文字，后来才提到那件事。")
    fresh, dropped = drc.verify_units(settings, persona_id, [cand])
    assert dropped == [] and fresh[0]["dependency"] is None


# ─────────────────────────────────────────────────────────────
# 统一预算
# ─────────────────────────────────────────────────────────────


def _fat_unit(entity, para, content_len, *, score=0.9):
    src = {"source_kind": "topic_digest", "entity_id": entity,
           "revision_id": "rev1", "title": "标题", "topic_id":entity, "digest_id":entity}
    return {
        "key": ("topic_digest", entity, "rev1", para), "source": src,
        "paragraph_no": para, "content": (f"{entity}:" + "字" * max(0, content_len - len(str(entity)) - 1))[:content_len],
        "score": score, "rrf_score": 0.02, "paths": {"keyword"},
        "redundant_refs": set(),
    }


def test_build_context_full_units_never_truncated():
    units = [_fat_unit("m1", 1, 900), _fat_unit("m2", 1, 900)]
    blocks, injected, dropped = drc.build_context(units, max_chars=7000)
    assert len(injected) == 2 and dropped == []
    context = drc._CONTEXT_PREAMBLE + json.dumps(blocks, ensure_ascii=False, separators=(",", ":"))
    assert len(context) <= 7000, "注入区整体必须落在预算内"
    assert all(len(b["content"]) == 900 for b in blocks), "任何块不得截断"
    assert "digest_id" in blocks[0] and blocks[0]["paragraph_no"] == 1


def test_build_context_over_budget_substitutes_next():
    """第一个装不下 → over_budget 丢弃 → 下一名顶上（§九 补下一名）。"""
    units = [_fat_unit("m1", 1, 9000), _fat_unit("m2", 1, 200)]
    blocks, injected, dropped = drc.build_context(units, max_chars=7000)
    assert [u["source"]["entity_id"] for u in injected] == ["m2"]
    assert dropped[0]["reason"] == "over_budget" and dropped[0]["key"][1] == "m1"
    assert len(blocks[0]["content"]) == 200


def test_build_context_threshold_and_selection_flag():
    units = [
        _fat_unit("m1", 1, 100, score=0.5),          # 低于阈值 → 跳过
        _fat_unit("m2", 1, 100, score=0.9),
        {**_fat_unit("m3", 1, 100), "selection": "conservative_rrf"},  # 兜底标记 → 放行
    ]
    blocks, injected, dropped = drc.build_context(units, max_chars=7000)
    assert [u["source"]["entity_id"] for u in injected] == ["m2", "m3"]
    assert dropped[0]["reason"] == "below_threshold"


def test_build_context_max_units():
    units = [_fat_unit(f"m{i}", 1, 100) for i in range(1, 6)]
    blocks, injected, dropped = drc.build_context(units, max_chars=7000)
    assert len(injected) == 4, "注入单元上限 4"


def test_build_injection_end_to_end_shape(client, settings, monkeypatch):
    persona_id, conv_id, turn_id, user_id, asst_id = _seed_one_turn(client, settings, monkeypatch)
    memory = _create_recall_digest(settings, persona_id, user_id, asst_id)
    result = drc.build_injection(settings, persona_id, [_candidate_for(memory)])
    assert result["context"].startswith("· 这次想起来的相关经历与结论")
    assert len(result["context"]) <= drc.MAX_CONTEXT_CHARS
    assert len(result["injected"]) == 1 and result["dropped"] == []
    assert "文华苑" in result["context"]


# ─────────────────────────────────────────────────────────────
# 同轮预留与观测（无冷却）
# ─────────────────────────────────────────────────────────────


def test_reserve_blocks_other_turn_but_allows_same(client, settings, monkeypatch):
    persona_id, conv_id, turn_id, user_id, asst_id = _seed_one_turn(client, settings, monkeypatch)
    memory = _create_recall_digest(settings, persona_id, user_id, asst_id)
    unit = _candidate_for(memory)
    reserved, blocked = drc.reserve_units(settings, persona_id, "turn-A", [unit])
    assert len(reserved) == 1 and blocked == []
    # 同一轮重复预留（两个段同源）不阻塞
    reserved, blocked = drc.reserve_units(settings, persona_id, "turn-A", [unit])
    assert len(reserved) == 1 and blocked == []
    # 他轮未到期 → 阻塞
    reserved, blocked = drc.reserve_units(settings, persona_id, "turn-B", [unit])
    assert reserved == [] and blocked[0]["reason"] == "reserved_by_other_turn"
    # 租约过期后可被新一轮领取
    _set_reserved_until_past(settings, persona_id, "topic_digest", memory["id"])
    reserved, blocked = drc.reserve_units(settings, persona_id, "turn-B", [unit])
    assert len(reserved) == 1 and blocked == []


def test_finalize_records_observation_and_never_cooldowns(client, settings, monkeypatch):
    """§十一.4 验收核心：finalize 只记观测不设冷却，下一轮立即可再召回。"""
    persona_id, conv_id, turn_id, user_id, asst_id = _seed_one_turn(client, settings, monkeypatch)
    memory = _create_recall_digest(settings, persona_id, user_id, asst_id)
    unit = _candidate_for(memory)
    drc.reserve_units(settings, persona_id, turn_id, [unit])
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            drc.finalize_reservations(conn, persona_id, conv_id, turn_id, [unit])
    finally:
        conn.close()
    conn = connect(settings.db_path)
    try:
        row = conn.execute(
            "SELECT * FROM daily_recall_state WHERE persona_id=? AND source_kind='topic_digest' "
            "AND entity_id=?", (persona_id, memory["id"])).fetchone()
        event = conn.execute(
            "SELECT type,payload FROM daily_events WHERE type='daily.memory_recall.injected' "
            "ORDER BY created_at DESC LIMIT 1").fetchone()
    finally:
        conn.close()
    assert row["recall_count"] == 1 and row["last_recalled_at"] is not None
    assert row["reserved_turn_id"] is None and row["reserved_until"] is None
    assert "cooldown" not in row.keys(), "新链状态表没有任何冷却字段"
    payload = json.loads(event["payload"])
    assert payload["engine"] == "recall_v2"
    assert payload["units"][0]["paragraph_no"] == 2
    # 下一轮立即可再召回（无冷却拦截）
    reserved, blocked = drc.reserve_units(settings, persona_id, "turn-2-later", [unit])
    assert len(reserved) == 1 and blocked == []


def test_release_clears_reservations(client, settings, monkeypatch):
    persona_id, conv_id, turn_id, user_id, asst_id = _seed_one_turn(client, settings, monkeypatch)
    memory = _create_recall_digest(settings, persona_id, user_id, asst_id)
    unit = _candidate_for(memory)
    drc.reserve_units(settings, persona_id, "turn-A", [unit])
    drc.release_reservations(settings, persona_id, "turn-A")
    reserved, blocked = drc.reserve_units(settings, persona_id, "turn-B", [unit])
    assert len(reserved) == 1 and blocked == []


# ─────────────────────────────────────────────────────────────
# 全链路（retrieve → rank → 注入 → 预留 → 收尾）
# ─────────────────────────────────────────────────────────────


def _rerank_model():
    def fake(profile, messages, tools=None):
        payload = {"scores": [{"ref": 1, "score": 0.9}, {"ref": 2, "score": 0.8},
                              {"ref": 3, "score": 0.7}]}
        return {"content": json.dumps(payload), "tool_calls": []}
    return fake


def _build_index_vectors(monkeypatch):
    def fake(profile, texts):
        return [[1.0, 0.0] if "文华苑" in t else [0.0, 1.0] for t in texts]
    monkeypatch.setattr(dri, "_request_embeddings", fake)


def test_full_chain_two_turns_no_cooldown(client, settings, monkeypatch):
    """端到端两轮：同一来源连续两轮都能注入——全局冷却不再阻止跨轮召回。"""
    persona_id, conv_id, turn_id, user_id, asst_id = _seed_one_turn(client, settings, monkeypatch)
    _configure(client, "reranker")
    memory = _create_recall_digest(settings, persona_id, user_id, asst_id)
    _build_index_vectors(monkeypatch)
    assert dri.run_index_round(settings)["succeeded"] >= 1
    monkeypatch.setattr(dret, "_request_embeddings",
                        lambda profile, texts: [[1.0, 0.0] for _ in texts])

    def run_turn(label: str):
        retrieval = dret.retrieve(settings, persona_id=persona_id, query="文华苑 定金")
        result = asyncio.run(drk.rank(
            _rerank_model(), settings, message="文华苑 定金", retrieval=retrieval))
        injection = drc.build_injection(settings, persona_id, result["kept"])
        assert injection["context"], "第一轮必须有注入"
        assert len(injection["context"]) <= drc.MAX_CONTEXT_CHARS
        reserved, blocked = drc.reserve_units(
            settings, persona_id, turn_id, injection["injected"])
        assert label in {"turn-1", "turn-2"}
        assert len(reserved) >= 1 and blocked == []
        conn = connect(settings.db_path)
        try:
            with tx(conn):
                drc.finalize_reservations(
                    conn, persona_id, conv_id, turn_id, reserved)
        finally:
            conn.close()
        return injection

    first = run_turn("turn-1")
    second = run_turn("turn-2")
    assert first["injected"][0]["key"] == second["injected"][0]["key"], \
        "同一记忆连续两轮都注入（无冷却）"


# ─────────────────────────────────────────────────────────────
# 时间字段与“摘要 vs 原子记忆”裁决口径（2026-11-23）
# ─────────────────────────────────────────────────────────────


def test_block_carries_source_time_for_conflict_arbitration():
    """原子记忆带 spoken_at、摘要带 revised_at；快照里没有就不凭空造空键。"""
    atomic = drc._block({
        "source": {
            "source_kind": "atomic_memory", "entity_id": "atom_1", "revision_id": "arev_1",
            "title": "[工作] 2026-11-20", "domain_name": "工作",
            "event_date": "2026-11-20", "spoken_at": "2026-11-20T09:30:00+08:00",
        },
        "paragraph_no": 1, "score": 0.91, "content": "我昨天把迁移做完了。",
    })
    assert atomic["spoken_at"] == "2026-11-20T09:30:00+08:00"

    digest = drc._block({
        "source": {
            "source_kind": "topic_digest", "entity_id": "dgst_1", "topic_id": "topic_1",
            "revision_id": "drev_1", "title": "迁移进度",
            "revised_at": "2026-11-18T12:00:00+08:00",
        },
        "paragraph_no": 2, "score": 0.80, "content": "迁移仍在准备中。",
    })
    assert digest["revised_at"] == "2026-11-18T12:00:00+08:00"

    bare = drc._block({
        "source": {
            "source_kind": "atomic_memory", "entity_id": "atom_2", "revision_id": "arev_2",
            "title": "[]", "spoken_at": None,
        },
        "paragraph_no": 1, "score": 0.50, "content": "无时间来源的旧快照。",
    })
    assert "spoken_at" not in bare, "快照没有时间就不写空键"


def test_context_preamble_states_arbitration_rule():
    """前导要说清：原子记忆是原始事实、摘要只是阶段归纳，冲突时按时间取新。"""
    text = drc._CONTEXT_PREAMBLE
    assert "原子记忆" in text and "主题摘要" in text
    assert "spoken_at" in text and "revised_at" in text
    assert "以时间更新的原子记忆为准" in text


def test_topic_digest_multi_paragraph_over_budget_first_still_dedups_covered_atomic(settings, monkeypatch):
    from app.services import daily_recall_context as rc

    monkeypatch.setattr(rc, "verify_units", lambda _s, _p, cands: (list(cands), []))
    monkeypatch.setattr(
        rc,
        "covered_atomic_revisions_by_digest",
        lambda _s, _p, _revs: {"rev_d1": {("atom_1", "rev_a1")}},
    )
    k_d0 = ("topic_digest", "topic_1", "rev_d1", 0)
    k_a1 = ("atomic_memory", "atom_1", "rev_a1", 0)
    k_d1 = ("topic_digest", "topic_1", "rev_d1", 1)
    candidates = [
        {
            "key": k_d0,
            "paragraph_no": 0,
            "score": 0.95,
            "score_valid": True,
            "content": "主题摘要第一段超长内容" + ("很长" * 500),
            "source": {"source_kind": "topic_digest", "entity_id": "topic_1", "topic_id": "topic_1", "revision_id": "rev_d1", "title": "主题1"},
        },
        {
            "key": k_a1,
            "paragraph_no": 0,
            "score": 0.90,
            "score_valid": True,
            "content": "被涵盖的原子记忆短内容",
            "source": {"source_kind": "atomic_memory", "entity_id": "atom_1", "revision_id": "rev_a1", "title": "原子1"},
        },
        {
            "key": k_d1,
            "paragraph_no": 1,
            "score": 0.85,
            "score_valid": True,
            "content": "主题摘要第二段短内容",
            "source": {"source_kind": "topic_digest", "entity_id": "topic_1", "topic_id": "topic_1", "revision_id": "rev_d1", "title": "主题1"},
        },
    ]
    res = rc.build_injection(settings, "p1", candidates, max_chars=900, max_units=4, threshold=0.5)
    injected_keys = [u["key"] for u in res["injected"]]
    assert injected_keys == [k_d1]
    assert any(d["key"] == k_a1 and d["reason"] == "covered_by_topic_digest" for d in res["dropped"])
