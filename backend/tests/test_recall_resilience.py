"""召回底座第五步：降级与索引故障（docs/26 §九/§十一.5）。

覆盖：崩溃悬挂 running 任务的租约回收（未过期不回收 / 过期原子重领 /
旧 token 收尾 lost 不双写）、连续发布时旧任务无法覆盖新索引（贯穿时序：
压任务 + 栅栏拒 + 检索只认最新代次）、向量与精排同时失败的端到端
（关键词单路兜底仍注入、聊天不中断）、重建期间查询可用。
不调用真实模型，也不发真实网络请求。
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from dataclasses import replace

from app.db import connect, tx
from app.services import daily as daily_svc
from app.services import daily_memories
from app.services import daily_recall_context as drc
from app.services import daily_recall_index as dri
from app.services import daily_recall_rank as drk
from app.services import daily_recall_retrieval as dret


# ─────────────────────────────────────────────────────────────
# 夹具助手（与前四步测试同口径）
# ─────────────────────────────────────────────────────────────


def _persona(client):
    response = client.post("/api/daily/personas", json={"label": "韧性测试人格", "ai_persona": "简洁"})
    assert response.status_code == 201, response.text
    return response.json()


def _conversation(client, persona_id: str):
    response = client.post("/api/daily/conversations", json={"persona_id": persona_id})
    assert response.status_code == 201, response.text
    return response.json()


def _configure(client, role: str):
    response = client.put(f"/api/daily/model-profiles/{role}", json={
        "base_url": "https://provider.invalid/v1", "model": f"test-{role}", "api_key": "secret",
    })
    assert response.status_code == 200, response.text


def _seed_one_turn(client, settings, monkeypatch, *, key="seed-turn-0001"):
    def fake(profile, messages, tools=None):
        return {"content": "收到。", "tool_calls": []}

    monkeypatch.setattr(daily_svc, "_request_model", fake)
    for role in ("assistant_primary", "memory_processing"):
        _configure(client, role)
    persona = _persona(client)
    conv = _conversation(client, persona["id"])
    response = client.post(
        f"/api/daily/conversations/{conv['id']}/turns",
        json={"content": "韧性测试的消息内容，一句话。", "idempotency_key": key},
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


def _create_batch_t1(settings, persona_id, user_id, asst_id, *,
                     key="t1-key-00000001", body=T1_BODY):
    return daily_memories.create_memory(
        settings, persona_id, "搬家执行与待办", body,
        [{"kind": "user", "id": user_id}, {"kind": "assistant", "id": asst_id}],
        key, memory_kind="batch",
    )


def _revise(settings, persona_id, user_id, memory, body, key):
    return daily_memories.revise_memory(
        settings, memory["id"], persona_id, "搬家执行与待办", body,
        [{"kind": "user", "id": user_id}], key, memory["revision_id"],
    )


def _jobs(settings):
    conn = connect(settings.db_path)
    try:
        conn.row_factory = sqlite3.Row
        return [dict(r) for r in conn.execute(
            "SELECT * FROM daily_recall_index_jobs ORDER BY generation").fetchall()]
    finally:
        conn.close()


def _expire_lease(settings, job_id: str):
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conn.execute(
                "UPDATE daily_recall_index_jobs SET lease_until='2000-01-01T00:00:00+00:00' "
                "WHERE id=?", (job_id,))
    finally:
        conn.close()


def _build_index_vectors(monkeypatch):
    def fake(profile, texts):
        return [[1.0, 0.0] if "文华苑" in t else [0.0, 1.0] for t in texts]
    monkeypatch.setattr(dri, "_request_embeddings", fake)


# ─────────────────────────────────────────────────────────────
# 崩溃租约恢复
# ─────────────────────────────────────────────────────────────


def test_crashed_lease_not_reclaimed_before_expiry(client, settings, monkeypatch):
    """租约未过期：悬挂的 running 任务不得被重复领取。"""
    persona_id, _, _, user_id, asst_id = _seed_one_turn(client, settings, monkeypatch)
    _create_batch_t1(settings, persona_id, user_id, asst_id)
    first = dri.claim_jobs(settings)
    assert len(first) == 1
    assert dri.claim_jobs(settings) == [], "租约在手时不得重复领取"


def test_crashed_running_job_reclaimed_after_lease_expiry(client, settings, monkeypatch):
    """进程崩溃租约悬挂 → 到期后原子重领（新 token、attempts 累计）→ 执行成功。"""
    persona_id, _, _, user_id, asst_id = _seed_one_turn(client, settings, monkeypatch)
    _configure(client, "embedding")
    _create_batch_t1(settings, persona_id, user_id, asst_id)
    crashed = dri.claim_jobs(settings)[0]
    _expire_lease(settings, str(crashed["id"]))

    reclaimed = dri.claim_jobs(settings)
    assert len(reclaimed) == 1, "租约过期的悬挂 running 任务必须可被回收"
    job = reclaimed[0]
    assert job["id"] == crashed["id"]
    assert job["_token"] != crashed["_token"], "回收必须换新 token"
    assert job["attempts"] == 2, "崩溃的那次尝试必须计入 attempts"

    _build_index_vectors(monkeypatch)
    assert dri.run_job(settings, job) == "succeeded"
    rows = _jobs(settings)
    assert rows[0]["status"] == "succeeded"
    conn = connect(settings.db_path)
    try:
        passages = conn.execute(
            "SELECT COUNT(*) FROM daily_recall_passages WHERE state='active'").fetchone()[0]
        vectors = conn.execute(
            "SELECT COUNT(*) FROM daily_recall_passage_embeddings").fetchone()[0]
    finally:
        conn.close()
    assert passages == 3 and vectors == 3, "恢复后索引完整激活"


def test_old_token_cannot_finish_after_reclaim(client, settings, monkeypatch):
    """回收换 token 后，旧进程的收尾按 lost 处理，绝不覆盖新执行者。"""
    persona_id, _, _, user_id, asst_id = _seed_one_turn(client, settings, monkeypatch)
    _create_batch_t1(settings, persona_id, user_id, asst_id)
    crashed = dri.claim_jobs(settings)[0]
    _expire_lease(settings, str(crashed["id"]))
    reclaimed = dri.claim_jobs(settings)[0]

    outcome = dri._finish(settings, str(crashed["id"]), str(crashed["_token"]),
                          "failed", "旧进程迟到的收尾")
    assert outcome == "lost", "旧 token 的收尾必须被拒"
    rows = _jobs(settings)
    assert rows[0]["status"] == "running"
    assert rows[0]["lease_token"] == reclaimed["_token"], "新执行者的租约不得被旧收尾破坏"

    _build_index_vectors(monkeypatch)
    assert dri.run_job(settings, reclaimed) == "succeeded"


# ─────────────────────────────────────────────────────────────
# 连续发布：旧任务无法覆盖新索引
# ─────────────────────────────────────────────────────────────


def test_consecutive_publishes_cannot_overwrite_new_index(client, settings, monkeypatch):
    """v2 任务执行中连续发布 v3：旧任务被栅栏拒，索引与检索只认 v3。"""
    persona_id, _, _, user_id, asst_id = _seed_one_turn(client, settings, monkeypatch)
    _configure(client, "embedding")
    memory = _create_batch_t1(settings, persona_id, user_id, asst_id)
    revised = _revise(settings, persona_id, user_id, memory,
                      "# 搬家第一批\n\n签约文华苑，定金改到四成。\n\n物业说下月一号可以收房。",
                      "revise-key-0000002")
    # 模拟 v2 任务正在执行中
    running = dri.claim_jobs(settings)
    assert len(running) == 1 and running[0]["target_revision_id"] == revised["revision_id"]

    # 执行期间连续发布 v3：gen3 入队，v2 的 running 任务不受影响也不被重复领取
    revised3 = _revise(settings, persona_id, user_id, revised,
                       "# 搬家第一批\n\n签约文华苑，定金改到五成且换了物业。\n\n物业说下月一号可以收房。",
                       "revise-key-0000003")
    _build_index_vectors(monkeypatch)
    summary = dri.run_index_round(settings)
    assert summary["claimed"] == 1 and summary["succeeded"] == 1, \
        "领取必须跳过 running 的旧任务，只执行新版任务"

    # 旧任务此刻才收尾：栅栏核版本 → superseded，一个 v2 单元都不许落库
    assert dri.run_job(settings, running[0]) == "superseded"
    jobs = _jobs(settings)
    by_gen = {j["generation"]: j for j in jobs}
    assert by_gen[2]["status"] == "superseded"
    assert by_gen[3]["status"] == "succeeded"
    conn = connect(settings.db_path)
    try:
        conn.row_factory = sqlite3.Row
        stale = conn.execute(
            "SELECT COUNT(*) FROM daily_recall_passages WHERE revision_id=?",
            (revised["revision_id"],)).fetchone()[0]
        current = conn.execute(
            "SELECT COUNT(*) FROM daily_recall_passages WHERE revision_id=? AND state='active'",
            (revised3["revision_id"],)).fetchone()[0]
    finally:
        conn.close()
    assert stale == 0 and current == 3, "索引里只允许存在最新代次的段落"

    # 检索侧只可能匹配 v3 的向量
    monkeypatch.setattr(dret, "_request_embeddings",
                        lambda profile, texts: [[1.0, 0.0] for _ in texts])
    result = dret.retrieve(settings, persona_id=persona_id, query="定金 换了物业")
    assert result["vector_mode"] == "vector"
    assert result["vector"], "v3 向量必须可命中"
    assert all(h["source"]["revision_id"] == revised3["revision_id"] for h in result["vector"]), \
        "检索结果里不得混入旧代次"


# ─────────────────────────────────────────────────────────────
# 向量与精排同时失败：端到端降级
# ─────────────────────────────────────────────────────────────


def test_vector_and_rerank_both_fail_end_to_end(client, settings, monkeypatch):
    """双失败矩阵：检索退关键词、精排退保守兜底，注入与预留照常完成。"""
    persona_id, conv_id, turn_id, user_id, asst_id = _seed_one_turn(client, settings, monkeypatch)
    _configure(client, "embedding")
    _configure(client, "reranker")
    memory = _create_batch_t1(settings, persona_id, user_id, asst_id)
    _build_index_vectors(monkeypatch)
    assert dri.run_index_round(settings)["succeeded"] == 1

    # 失败一：查询向量请求失败（provider 不可达）
    def broken_embeddings(profile, texts):
        raise ConnectionError("embedding provider down")
    monkeypatch.setattr(dret, "_request_embeddings", broken_embeddings)
    retrieval = dret.retrieve(settings, persona_id=persona_id, query="文华苑 定金")
    assert retrieval["vector_mode"] == "embedding_failed"
    assert retrieval["keyword"], "关键词路必须仍在场"

    # 失败二：精排模型同时不可用
    def broken_rerank(profile, messages, tools=None):
        raise RuntimeError("rerank model down")
    # 单路兜底要过原通道门槛，门槛未校准默认不注入（docs/26 §九），这里显式给一个。
    gated = replace(settings, recall_fallback_min_keyword_score=0.5)
    result = asyncio.run(drk.rank(
        broken_rerank, gated, message="文华苑 定金", retrieval=retrieval))
    assert result["mode"].endswith("degraded")
    assert result["selected"], "单路兜底必须给出候选，不能因双失败交白卷"
    assert result["selected"][0]["selection"] == "single_path_fallback"

    # 注入、预留、收尾照常走完——聊天不因召回故障中断
    injection = drc.build_injection(settings, persona_id, result["selected"])
    assert injection["context"], "兜底候选必须真的注入"
    reserved, blocked = drc.reserve_units(settings, persona_id, turn_id, injection["injected"])
    assert len(reserved) == 1 and blocked == []
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            drc.finalize_reservations(conn, persona_id, conv_id, turn_id, reserved)
    finally:
        conn.close()


# ─────────────────────────────────────────────────────────────
# 重建期间查询可用
# ─────────────────────────────────────────────────────────────


def test_rebuild_keeps_queries_working(client, settings, monkeypatch):
    """清空派生索引（模拟重建中）：关键词路照常返回，向量路报 no_vectors。"""
    persona_id, _, _, user_id, asst_id = _seed_one_turn(client, settings, monkeypatch)
    _configure(client, "embedding")
    _create_batch_t1(settings, persona_id, user_id, asst_id)
    _build_index_vectors(monkeypatch)
    assert dri.run_index_round(settings)["succeeded"] == 1

    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conn.execute("DELETE FROM daily_recall_passage_embeddings")
            conn.execute("DELETE FROM daily_recall_passages")
    finally:
        conn.close()

    monkeypatch.setattr(dret, "_request_embeddings",
                        lambda profile, texts: [[1.0, 0.0] for _ in texts])
    result = dret.retrieve(settings, persona_id=persona_id, query="文华苑 定金")
    assert result["keyword"], "重建期间关键词路照常可用"
    assert result["vector"] == [] and result["vector_mode"] == "no_vectors"
    assert result["mode"] == "keyword_only"
    assert "文华苑" in result["keyword"][0]["content"]
