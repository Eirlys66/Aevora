"""Phase 3 第二轮补充审计回归（2026-11-23）：P1-1、P1-2、P2-3～P2-6。

每条用例对应审计的一条结论，命名带编号便于对照。数据全是临时库与手写
向量，不调真实模型、不碰真实资料。

审计对象：``81bff81``（schema 128）。
"""

from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import json

import pytest

from app.clock import utcnow_iso
from app.db import connect, tx
from app.services import daily_context, daily_distillation, daily_turn_context
from app.services import daily_recall_context as drc
from app.services import daily_recall_diagnostics as diag
from app.services import daily_recall_engine as engine
from app.services import daily_recall_rank as rank
from app.services import daily_recall_rerank_api as rerank_api
from app.services import daily_recall_retrieval as dret
from app.services import daily_recall_surface as surface
from test_recall_audit_20261122 import (
    EMBED_MODEL, _atomic, _link_source, _persona, _source_message,
)

# 历史 T0 块在历史里的锚点：只有背景段带这个标题，用户原话里没有。
T0_ANCHOR = "原文回捞 · 用户原话"
EXPIRED_ANCHOR = "此前的记忆背景来源已失效"


def _write_t0_snapshot(settings, conversation_id, atom, revision, message_id, snippet):
    """按 ``daily.py`` 的落库口径写一条历史 T0 快照（keys 为空是它的特征）。"""
    conn = connect(settings.db_path)
    try:
        turn_id = conn.execute(
            "SELECT id FROM daily_turns WHERE conversation_id=?",
            (conversation_id,)).fetchone()[0]
        attempt_id = conn.execute(
            "SELECT id FROM daily_turn_attempts WHERE turn_id=? AND status='completed'",
            (turn_id,)).fetchone()[0]
        with tx(conn):
            daily_turn_context.record_item(
                conn, turn_id=turn_id, attempt_id=attempt_id, ordinal=1,
                kind="recalled_memory",
                payload={
                    "layer": "t0", "keys": [], "content": snippet,
                    "title": T0_ANCHOR, "message_id": message_id,
                    "role": "user", "created_at": utcnow_iso(),
                },
                trust_class="recalled_background", material_role="memory_background",
                source_kind="atomic_memory", entity_id=atom, revision_id=revision,
                sent_at=utcnow_iso())
    finally:
        conn.close()


def _replay(settings, persona_id: str, conversation_id: str):
    """把整段对话当"下一轮的历史"重建一遍，返回（渲染文本, 失效条目）。"""
    conn = connect(settings.db_path)
    try:
        timeline = daily_distillation._timeline(conn, conversation_id)
        history, _visible, stale = daily_context.build_history(
            conn, settings, persona_id, timeline, current_turn_id="next-turn")
    finally:
        conn.close()
    return json.dumps(history, ensure_ascii=False), stale


def _t0_fixture(client, settings, label: str):
    pid, domains = _persona(client, settings, label)
    spoken = "他当时说先别急着定，等下周三的报价再说。"
    conversation_id, message_id = _source_message(settings, pid, spoken)
    atom, revision = _atomic(settings, pid, domain_id=domains["work"], content="改期的备忘")
    _link_source(settings, pid, atom, revision, message_id, spoken)
    _write_t0_snapshot(settings, conversation_id, atom, revision, message_id,
                       "先别急着定")
    return pid, domains, conversation_id, atom, revision, message_id


# ─────────────────────────────────────────────────────────────
# P1-1 历史原文回捞必须按来源记忆/修订/原文引用复核
# ─────────────────────────────────────────────────────────────


def test_p1_1_untouched_t0_history_still_replays(client, settings):
    """基线：什么都没变时必须照旧重放，否则后面的"不重放"是自证。"""
    pid, _d, conversation_id, _a, _r, _m = _t0_fixture(client, settings, "审计 P1-1 基线")
    rendered, stale = _replay(settings, pid, conversation_id)
    assert T0_ANCHOR in rendered and stale == []


@pytest.mark.parametrize("change,reason", [
    ("private", "private"),
    ("revision", "stale_revision"),
    ("deleted", "not_found"),
    ("message", "changed"),
])
def test_p1_1_changed_source_stops_replay(client, settings, change, reason):
    """Each invalidation condition keeps its own independently reported case."""
    pid, domains, conversation_id, atom, _r, message_id = _t0_fixture(
        client, settings, "审计 P1-1 " + change)
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            if change == "private":
                conn.execute("UPDATE daily_atomic_memories SET domain_id=? WHERE id=?",
                             (domains["private"], atom))
            elif change == "revision":
                conn.execute("UPDATE daily_atomic_memories SET current_revision_id=? WHERE id=?",
                             ("revision_new", atom))
            elif change == "deleted":
                conn.execute("DELETE FROM daily_atomic_memory_sources WHERE atomic_memory_id=?", (atom,))
                conn.execute("DELETE FROM daily_atomic_memory_revisions WHERE atomic_memory_id=?", (atom,))
                conn.execute("DELETE FROM daily_atomic_memories WHERE id=?", (atom,))
            else:
                conn.execute("UPDATE daily_source_messages SET content=? WHERE id=?",
                             ("完全换了一句话。", message_id))
    finally:
        conn.close()

    rendered, stale = _replay(settings, pid, conversation_id)
    assert T0_ANCHOR not in rendered
    if change == "private":
        assert EXPIRED_ANCHOR in rendered, "失效要留占位，不能静默消失"
    assert [item.get("stale_reason") for item in stale] == [reason]


# ─────────────────────────────────────────────────────────────
# P1-2 精排协议必须能通过真实接口保存
# ─────────────────────────────────────────────────────────────


def test_p1_2_protocol_round_trips_and_drives_the_api_client(client, settings, monkeypatch):
    """保存 → 读取 → 调用：走真实 PUT/GET，不走内部函数。"""
    saved = client.put("/api/daily/model-profiles/reranker", json={
        "base_url": "https://api.siliconflow.cn/v1",
        "model": "BAAI/bge-reranker-v2-m3",
        "api_key": "test-key",
        "protocol": "api",
    })
    assert saved.status_code == 200, saved.text
    assert saved.json()["protocol"] == "api"

    listing = client.get("/api/daily/model-profiles").json()
    reranker = next(item for item in listing["profiles"] if item["role"] == "reranker")
    assert reranker["protocol"] == "api"

    # 调用侧认这条档案：默认走专用接口，阈值用专用常量而不是 0.65。
    seen: dict = {}

    def fake_api(profile, query, documents, **_kwargs):
        seen["base_url"] = profile["base_url"]
        return {0: 0.91}

    def chat(*_a, **_k):
        raise AssertionError("已启用专用精排，不得调用聊天模型打分")

    monkeypatch.setattr(rerank_api, "rerank_documents", fake_api)
    pool = [{
        "key": ("atomic_memory", "a1", "r1", 1), "content": "正文", "paragraph_no": 1,
        "rrf_score": 0.5, "paths": {"keyword"},
        "source": {"source_kind": "atomic_memory", "entity_id": "a1",
                   "revision_id": "r1", "title": "标题"},
    }]
    scored, mode, threshold = asyncio.run(
        rank.rerank(chat, settings, "查询", pool))
    assert mode == "rerank_api" and threshold == rank.RERANK_API_THRESHOLD == 0.40
    assert seen["base_url"] == "https://api.siliconflow.cn/v1"
    assert scored[0]["score"] == 0.91 and scored[0]["score_valid"] is True


def test_p1_2_invalid_protocol_is_rejected_by_the_api(client):
    response = client.put("/api/daily/model-profiles/reranker", json={
        "base_url": "https://api.siliconflow.cn/v1",
        "model": "BAAI/bge-reranker-v2-m3",
        "protocol": "乱写",
    })
    # 业务校验失败走统一的 invalid_request（当前是 422），不是 500。
    assert response.json()["error"]["code"] == "invalid_request", response.text
    assert "协议" in response.json()["error"]["message"]


def test_p1_2_protocol_null_keeps_the_previous_value(client):
    """显式 null 表示"这一项不动"，不能把已配好的协议清成非法值。"""
    assert client.put("/api/daily/model-profiles/reranker", json={
        "base_url": "https://api.siliconflow.cn/v1", "model": "m", "protocol": "api",
    }).status_code == 200
    assert client.put("/api/daily/model-profiles/reranker", json={
        "base_url": "https://api.siliconflow.cn/v1", "model": "m", "protocol": None,
    }).json()["protocol"] == "api"


# ─────────────────────────────────────────────────────────────
# P2-3 只剩最新直注记忆时，追问原话仍要回捞
# ─────────────────────────────────────────────────────────────


def _direct_only_env(monkeypatch, *, t0_items=()):
    """只剩直注记忆的一轮：普通召回池为空，只观察 T0 是否被调用。"""
    calls: dict = {"refs": None}

    monkeypatch.setattr(dret, "resolve_query_vector",
                        lambda *_a, **_k: {"vector": [1.0, 0.0], "model": EMBED_MODEL,
                                           "reason": "vector"})
    monkeypatch.setattr(dret, "retrieve", lambda *_a, **_k: {
        "sources": [], "dropped": [], "keyword": [], "vector": [], "cue": [],
        "entity": [], "vector_mode": "vector", "mode": "keyword_only",
        "cosine_scale": "raw"})
    monkeypatch.setattr(engine, "get_chat_profile", lambda *_a, **_k: {"model": "fake"})
    monkeypatch.setattr(engine.daily_recall_shared, "_record_event", lambda *_a, **_k: None)
    monkeypatch.setattr(engine.drs, "build_surface", lambda *_a, **_k: {
        "context": "", "surfaced": [], "keys": set(), "dropped": [], "mode": "empty"})
    monkeypatch.setattr(engine.drt0, "revalidate", lambda _s, _p, t0: t0)

    async def route(*_a, **_k):
        return True

    monkeypatch.setattr(engine.daily_recall_shared, "_route", route)

    def fake_t0(_settings, _pid, refs, **_k):
        calls["refs"] = list(refs)
        items = [dict(item) for item in t0_items]
        # 注意：这里必须带上真实字段，装配层按 id/tokens 取用。
        return {"context": "[原文回捞] 原话在此" if items else "",
                "items": items, "dropped": [], "tokens": 9 if items else 0}

    monkeypatch.setattr(engine.drt0, "fetch_t0_slices", fake_t0)
    return calls


def test_p2_3_direct_only_turn_still_fetches_original_text(settings, monkeypatch):
    calls = _direct_only_env(
        monkeypatch,
        t0_items=[{"atomic_memory_id": "a_direct", "revision_id": "r1",
                   "message_id": "m1", "role": "user", "ordinal": 0,
                   "created_at": utcnow_iso(), "content": "原话", "tokens": 8}])
    v3 = dataclasses.replace(settings, )
    prepared = asyncio.run(engine.prepare(
        v3, "p", "c", "t", "最新这条记忆的原话是什么？",
        lambda *_a, **_k: {}, exclude_atomic_ids={"a_direct"}))

    assert calls["refs"] == [{"atomic_memory_id": "a_direct", "revision_id": ""}], \
        "直注记忆的原文追问不能依赖普通候选池非空"
    assert "原话在此" in prepared["context"], "回捞结果要真的进上下文"
    assert prepared["t0"]["ids"] == ["a_direct"]


def test_p2_3_plain_turn_without_detail_request_skips_t0(settings, monkeypatch):
    """不是追问原话就不回捞：这条路不能被"池子空"顺带打开。"""
    calls = _direct_only_env(monkeypatch)
    v3 = dataclasses.replace(settings, )
    asyncio.run(engine.prepare(
        v3, "p", "c", "t", "今天天气不错", lambda *_a, **_k: {},
        exclude_atomic_ids={"a_direct"}))
    assert calls["refs"] is None


# ─────────────────────────────────────────────────────────────
# P2-4 旧配方向量在 cue 与浮现两条路上也要被挡掉
# ─────────────────────────────────────────────────────────────


def _insert_cue(settings, pid, atom, revision, vector, recipe):
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conn.execute(
                "INSERT INTO daily_recall_cue_embeddings "
                "(persona_id,atomic_memory_id,revision_id,cue_no,cue_text_sha256,"
                "model,dimensions,vector_json,recipe_version,created_at) "
                "VALUES (?,?,?,1,?,?,?,?,?,?)",
                (pid, atom, revision,
                 hashlib.sha256("等雨停".encode("utf-8")).hexdigest(),
                 EMBED_MODEL, len(vector),
                 json.dumps(vector), recipe, utcnow_iso()))
    finally:
        conn.close()


def test_p2_4_cue_and_surface_ignore_stale_recipe(client, settings):
    pid, domains = _persona(client, settings, "审计 P2-4 配方")
    content = "他说等雨停了再走。"
    # 重要度压低：这条只走"弱浮现"，不会从"近 3 天高重要度"那条补充路进来。
    atom, revision = _atomic(settings, pid, domain_id=domains["work"],
                             content=content, cues=("等雨停",), importance=0.1)
    _insert_cue(settings, pid, atom, revision, [1.0, 0.0], "r-old")

    probe = {"vector": [1.0, 0.0], "model": EMBED_MODEL, "reason": "vector"}
    stale_hits = dret.retrieve(settings, persona_id=pid, query="等雨停",
                                probe=probe)
    assert stale_hits["cue"] == [], "旧配方的线索向量不得提名"

    stale_surface = surface.build_surface(
        settings, pid, query_vector=[1.0, 0.0], embedding_model=EMBED_MODEL)
    assert [item["surfaced_by"] for item in stale_surface["surfaced"]] == [], \
        "旧配方的向量不得进入浮现"

    # 换回当前配方：两条路都要恢复，否则上面两条断言是自证。
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conn.execute("UPDATE daily_recall_cue_embeddings SET recipe_version='r1'")
    finally:
        conn.close()

    fresh_hits = dret.retrieve(settings, persona_id=pid, query="等雨停",
                                probe=probe)
    assert fresh_hits["cue"], "配方一致时必须能命中线索路"
    fresh_surface = surface.build_surface(
        settings, pid, query_vector=[1.0, 0.0], embedding_model=EMBED_MODEL)
    assert [item["atomic_memory_id"] for item in fresh_surface["surfaced"]] == [atom]


# ─────────────────────────────────────────────────────────────
# P2-5 逐条去向要能对上具体候选
# ─────────────────────────────────────────────────────────────


def _decision_candidate(atom: str, score: float) -> dict:
    return {
        "key": ("atomic_memory", atom, "r1", 2),
        "score": score,
        "rrf_score": 0.5,
        "paths": {"vector", "keyword"},
        "content": "正文不该进载荷",
        "paragraph_no": 2,
        "source": {"source_kind": "atomic_memory", "entity_id": atom,
                   "revision_id": "r1", "title": f"记忆-{atom}"},
    }


def test_p2_5_decisions_carry_identity_and_title():
    rows = drc._decisions([_decision_candidate("a_keep", 0.9)], [], [], 0.65)
    assert rows[0]["key"] == ["atomic_memory", "a_keep", "r1", 2], "段号要在 key 里"
    assert rows[0]["title"] == "记忆-a_keep"

    trace = diag.contract({"engine": "v3", "stages": [
        {"stage": "injection", "decisions": rows, "injected": [], "dropped": []}]})
    row = trace["stages"][0]["decisions"][0]
    # 契约层把 key 各段统一按字符串收敛（与 candidates 一致），面板自行转数字。
    assert row["key"] == ["atomic_memory", "a_keep", "r1", "2"]
    assert row["title"] == "记忆-a_keep"
    assert "content" not in row, "身份要能对上，正文仍然不进载荷"


def test_p2_5_merged_deduped_rows_keep_identity():
    deduped = [{"candidate": _decision_candidate("a_dup", 0.4), "reason": "redundant"}]
    rows = drc.merge_dropped_decisions([], deduped)
    assert rows[0]["key"][1] == "a_dup" and rows[0]["title"] == "记忆-a_dup"


# ─────────────────────────────────────────────────────────────
# P2-6 漏评候选不得靠零阈值混入
# ─────────────────────────────────────────────────────────────


def test_p2_6_select_requires_a_valid_score():
    kept = [
        {"score": 0.0, "score_valid": False, "rrf_score": 0.2},
        {"score": 0.0, "score_valid": True, "rrf_score": 0.1},
    ]
    assert rank.select(kept, threshold=0.0) == [kept[1]], "漏评不能当成 0 分达标"
    # 没有标记的旧调用按有效处理，避免误伤聊天打分那条路。
    assert rank.select([{"score": 0.9, "rrf_score": 0.1}], threshold=0.65)


def test_p2_6_build_context_marks_unscored_separately():
    unit = {**_decision_candidate("a_unscored", 0.0), "score_valid": False}
    blocks, injected, dropped = drc.build_context([unit], threshold=0.0, max_units=4)
    assert injected == [] and blocks == []
    assert dropped == [{"key": unit["key"], "reason": "unscored"}]


def test_p2_6_scored_candidate_still_passes_zero_threshold():
    unit = {**_decision_candidate("a_ok", 0.0), "score_valid": True}
    _blocks, injected, dropped = drc.build_context([unit], threshold=0.0, max_units=4)
    assert [row["key"][1] for row in injected] == ["a_ok"] and dropped == []
