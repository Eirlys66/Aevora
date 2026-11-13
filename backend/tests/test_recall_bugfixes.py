"""召回底座 BUG 修复回归（2026-11-04 审查确认的十项）。

覆盖：同源多段/迟到收尾的主键冲突、正文不可读无限重试、单路兜底门槛、
向量路意外异常隔离、精排失败回退 memory_processing、降级路径确定性去重、
摘要段落的 topic_id、超长块偏移漂移、embedding 模型切换重入队与对账、
read_memory 历史版标题。不调用真实模型，不发真实网络请求。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import random
import sqlite3
from pathlib import Path
from types import SimpleNamespace

from app.db import connect, tx
from app.services import daily_memories
from app.services import daily_recall_context as drc
from app.services import daily_recall_index as dri
from app.services import daily_recall_rank as drk
from app.services import daily_recall_retrieval as dret


# ─────────────────────────────────────────────────────────────
# 夹具助手（与既有召回测试同口径）
# ─────────────────────────────────────────────────────────────


def _persona(client):
    response = client.post("/api/daily/personas", json={"label": "修复回归人格", "ai_persona": "简洁"})
    assert response.status_code == 201, response.text
    return response.json()


def _conversation(client, persona_id: str):
    response = client.post("/api/daily/conversations", json={"persona_id": persona_id})
    assert response.status_code == 201, response.text
    return response.json()


def _configure(client, role: str, *, model: str | None = None):
    response = client.put(f"/api/daily/model-profiles/{role}", json={
        "base_url": "https://provider.invalid/v1",
        "model": model or f"test-{role}", "api_key": "secret",
    })
    assert response.status_code == 200, response.text


def _seed_one_turn(client, settings, monkeypatch, *, key="bugfix-seed-0001"):
    def fake(profile, messages, tools=None):
        return {"content": "收到。", "tool_calls": []}

    monkeypatch.setattr(daily_svc_module(), "_request_model", fake)
    for role in ("assistant_primary", "memory_processing"):
        _configure(client, role)
    persona = _persona(client)
    conv = _conversation(client, persona["id"])
    response = client.post(
        f"/api/daily/conversations/{conv['id']}/turns",
        json={"content": "修复回归的消息内容，一句话。", "idempotency_key": key},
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


def daily_svc_module():
    from app.services import daily
    return daily


T1_BODY = "# 搬家第一批\n\n签约文华苑，定金交了三成。\n\n物业说下月一号可以收房。"


def _create_batch_t1(settings, persona_id, user_id, asst_id, *,
                     key="bugfix-t1-00000001", body=T1_BODY):
    return daily_memories.create_memory(
        settings, persona_id, "搬家执行与待办", body,
        [{"kind": "user", "id": user_id}, {"kind": "assistant", "id": asst_id}],
        key, memory_kind="batch",
    )


def _jobs(settings):
    conn = connect(settings.db_path)
    try:
        conn.row_factory = sqlite3.Row
        return [dict(r) for r in conn.execute(
            "SELECT * FROM daily_recall_index_jobs ORDER BY generation").fetchall()]
    finally:
        conn.close()


def _state_rows(settings, persona_id: str):
    conn = connect(settings.db_path)
    try:
        conn.row_factory = sqlite3.Row
        return [dict(r) for r in conn.execute(
            "SELECT * FROM daily_recall_state WHERE persona_id=?", (persona_id,)).fetchall()]
    finally:
        conn.close()


def _unit(memory, *, para=2, content="签约文华苑，定金交了三成。"):
    src = {"source_kind": "batch", "entity_id": memory["id"],
           "revision_id": memory["revision_id"], "title": "搬家执行与待办"}
    return {"key": ("batch", memory["id"], memory["revision_id"], para),
            "source": src, "paragraph_no": para, "content": content,
            "score": 0.9, "selection": None}


def _config_profile(model: str):
    return {"base_url": "http://embed.invalid/v1", "model": model, "api_key": "k"}


# ─────────────────────────────────────────────────────────────
# 1. finalize 同源多段 / 迟到收尾不再主键冲突
# ─────────────────────────────────────────────────────────────

def test_finalize_same_entity_two_paragraphs(client, settings, monkeypatch):
    persona_id, conv_id, turn_id, user_id, asst_id = _seed_one_turn(
        client, settings, monkeypatch, key="bugfix-seed-fin1")
    memory = _create_batch_t1(settings, persona_id, user_id, asst_id)
    units = [_unit(memory, para=2), _unit(memory, para=3, content="物业说下月一号可以收房。")]
    reserved, blocked = drc.reserve_units(settings, persona_id, turn_id, units)
    assert len(reserved) == 2 and not blocked
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            drc.finalize_reservations(conn, persona_id, conv_id, turn_id, reserved)
    finally:
        conn.close()
    rows = _state_rows(settings, persona_id)
    assert len(rows) == 1
    assert rows[0]["recall_count"] == 2, "同实体两段各计一次观测"
    assert rows[0]["reserved_turn_id"] is None


def test_finalize_late_after_rereserve_keeps_new_lease(client, settings, monkeypatch):
    persona_id, conv_id, turn_id, user_id, asst_id = _seed_one_turn(
        client, settings, monkeypatch, key="bugfix-seed-fin2")
    memory = _create_batch_t1(settings, persona_id, user_id, asst_id)
    unit = _unit(memory, para=2)
    drc.reserve_units(settings, persona_id, turn_id, [unit])
    # 旧轮预留过期后，另一轮才接管（未过期会被 blocked，不构成接管）
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conn.execute(
                "UPDATE daily_recall_state SET reserved_until='2000-01-01T00:00:00+00:00' "
                "WHERE persona_id=?", (persona_id,))
    finally:
        conn.close()
    drc.reserve_units(settings, persona_id, "turn-later", [unit])
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            drc.finalize_reservations(conn, persona_id, conv_id, turn_id, [unit])
    finally:
        conn.close()
    rows = _state_rows(settings, persona_id)
    assert len(rows) == 1
    assert rows[0]["reserved_turn_id"] == "turn-later", "迟到收尾不得清掉新轮的预留"
    assert rows[0]["recall_count"] == 1


# ─────────────────────────────────────────────────────────────
# 2. 正文不可读：退避 + 上限
# ─────────────────────────────────────────────────────────────

def test_body_unreadable_backs_off_then_fails(client, settings, monkeypatch):
    persona_id, conv_id, turn_id, user_id, asst_id = _seed_one_turn(
        client, settings, monkeypatch, key="bugfix-seed-body1")
    _create_batch_t1(settings, persona_id, user_id, asst_id)
    # 删掉落盘正文 → 快照仍在但正文读不出
    conn = connect(settings.db_path)
    try:
        relpath = conn.execute(
            "SELECT r.relative_path FROM daily_memory_revisions r "
            "JOIN daily_memories m ON m.current_revision_id=r.id").fetchone()[0]
    finally:
        conn.close()
    body_path = Path(settings.db_path.parent) / "memories" / relpath
    body_path.unlink()
    monkeypatch.setattr(dri, "_request_embeddings",
                        lambda profile, texts: [[0.1, 0.2] for _ in texts])

    claimed = dri.claim_jobs(settings)
    assert len(claimed) == 1
    job = claimed[0]
    outcome = dri.run_job(settings, job)
    assert outcome == "retry"
    row = _jobs(settings)[0]
    assert row["next_retry_at"] is not None, "正文不可读必须带退避时间，不能被无间隔反复领取"

    # attempts 逐次推进（每轮重新 claim 拿新租约），达到 MAX_ATTEMPTS 后转 failed
    outcome = "retry"
    for _ in range(dri.MAX_ATTEMPTS - 1):
        conn = connect(settings.db_path)
        try:
            with tx(conn):
                conn.execute("UPDATE daily_recall_index_jobs SET status='retry', next_retry_at=NULL")
        finally:
            conn.close()
        claimed = dri.claim_jobs(settings)
        assert len(claimed) == 1
        outcome = dri.run_job(settings, claimed[0])
    assert outcome == "failed"
    assert _jobs(settings)[0]["status"] == "failed"


# ─────────────────────────────────────────────────────────────
# 3. 超长块偏移还原（fuzz + 边界构造）
# ─────────────────────────────────────────────────────────────

def test_split_passages_offsets_fuzz():
    random.seed(20261104)
    for _ in range(120):
        parts = []
        for _ in range(random.randint(30, 120)):
            sent = "".join(random.choice("零一二三四五六七八九十丁乙方word_")
                           for _ in range(random.randint(1, 25)))
            parts.append(sent + random.choice("。！？"))
            if random.random() < 0.35:
                parts.append("\n")
        body = "# 模糊测试\n\n" + "".join(parts)
        for p in dri.split_passages(body):
            assert body[p["char_start"]:p["char_end"]] == p["content"], (
                f"偏移漂移 para={p['paragraph_no']} body[:60]={body[:60]!r}")


def test_split_passages_newline_at_boundary():
    # 换行恰好落在切点边缘：piece 尾部 \n 被剥离、下个 piece 前导 \n 被剥离，
    # 两种情况的偏移都必须切回原文。
    body = "# 边界\n\n" + "甲" * 650 + "。\n" + "乙" * 650 + "。"
    passages = dri.split_passages(body)
    assert len(passages) >= 2
    for p in passages:
        assert body[p["char_start"]:p["char_end"]] == p["content"]


# ─────────────────────────────────────────────────────────────
# 4. 摘要段落 topic_id 取真实主题
# ─────────────────────────────────────────────────────────────

def test_digest_passage_topic_id_is_real_topic(client, settings, monkeypatch, tmp_path):
    import app.model_profiles as mp

    persona_id, conv_id, turn_id, user_id, asst_id = _seed_one_turn(
        client, settings, monkeypatch, key="bugfix-seed-dig1")
    monkeypatch.setattr(mp, "get_chat_profile",
                        lambda s, role: _config_profile("test-embed") if role == "embedding" else None)
    monkeypatch.setattr(dri, "_request_embeddings",
                        lambda profile, texts: [[0.1, 0.2] for _ in texts])

    now = "2026-11-04T00:00:00+00:00"
    topic_id, digest_id, revision_id = "topic_bugfix1", "digest_bugfix1", "digestrev_bugfix1"
    relpath = f"personas/{persona_id}/topic-digests/{topic_id}/revisions/{revision_id}.md"
    body = "# 主题摘要\n\n关于搬家主题的摘要正文，内容足够构成一个段落。"
    root = Path(settings.db_path.parent) / "memories"
    target = root / relpath
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(body, encoding="utf-8")
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conn.execute(
                "INSERT INTO daily_topics (id,persona_id,name,normalized_name,status,origin,"
                "current_round_no,round_started_at,round_expires_at,created_at,updated_at) "
                "VALUES (?,?,?,?, 'active','model',1,?,?,?,?)",
                (topic_id, persona_id, "搬家主题", "搬家主题", now, now, now, now))
            conn.execute(
                "INSERT INTO daily_topic_digests (id,persona_id,topic_id,current_revision_id,"
                "status,created_at,updated_at) VALUES (?,?,?,?, 'ok',?,?)",
                (digest_id, persona_id, topic_id, revision_id, now, now))
            conn.execute(
                "INSERT INTO daily_topic_digest_revisions (id,digest_id,persona_id,topic_id,"
                "revision_no,title,relative_path,sha256,body_chars,state,created_at) "
                "VALUES (?,?,?,?,1,'主题摘要',?,?,?,'current',?)",
                (revision_id, digest_id, persona_id, topic_id, relpath,
                 hashlib.sha256(body.encode("utf-8")).hexdigest(), len(body), now))
            dri.enqueue_for_digest(conn, settings, persona_id=persona_id,
                                   topic_id=topic_id, digest_id=digest_id,
                                   revision_id=revision_id,
                                   body_sha256=hashlib.sha256(body.encode("utf-8")).hexdigest())
    finally:
        conn.close()
    assert dri.run_index_round(settings)["succeeded"] == 1
    conn = connect(settings.db_path)
    try:
        conn.row_factory = sqlite3.Row
        row = conn.execute(
            "SELECT topic_id, digest_id FROM daily_recall_passages "
            "WHERE source_kind='topic_digest'").fetchone()
    finally:
        conn.close()
    assert row is not None
    assert row["digest_id"] == digest_id
    assert row["topic_id"] == topic_id, "topic_id 必须是主题行 id，不能写成 digest id"


# ─────────────────────────────────────────────────────────────
# 5. embedding 模型切换：任务作废 + 按当前模型重入队；对账入口
# ─────────────────────────────────────────────────────────────

def test_model_switch_supersedes_and_requeues(client, settings, monkeypatch):
    import app.model_profiles as mp

    persona_id, conv_id, turn_id, user_id, asst_id = _seed_one_turn(
        client, settings, monkeypatch, key="bugfix-seed-swap1")
    monkeypatch.setattr(mp, "get_chat_profile",
                        lambda s, role: _config_profile("embed-old") if role == "embedding" else None)
    _create_batch_t1(settings, persona_id, user_id, asst_id)
    jobs = _jobs(settings)
    assert len(jobs) == 1 and jobs[0]["embedding_model"] == "embed-old"
    # 配置已换成新模型
    monkeypatch.setattr(mp, "get_chat_profile",
                        lambda s, role: _config_profile("embed-new") if role == "embedding" else None)
    monkeypatch.setattr(dri, "_request_embeddings",
                        lambda profile, texts: [[0.1, 0.2] for _ in texts])
    claimed = dri.claim_jobs(settings)
    assert len(claimed) == 1
    outcome = dri.run_job(settings, claimed[0])
    assert outcome == "superseded"
    rows = _jobs(settings)
    by_model = {r["embedding_model"]: r for r in rows}
    assert by_model["embed-old"]["status"] == "superseded"
    assert by_model["embed-new"]["status"] == "pending", "换模型必须按当前模型重入队"


def test_requeue_stale_models_rebuilds_missing_vectors(client, settings, monkeypatch):
    import app.model_profiles as mp

    persona_id, conv_id, turn_id, user_id, asst_id = _seed_one_turn(
        client, settings, monkeypatch, key="bugfix-seed-stale1")
    monkeypatch.setattr(mp, "get_chat_profile",
                        lambda s, role: _config_profile("test-embed") if role == "embedding" else None)
    monkeypatch.setattr(dri, "_request_embeddings",
                        lambda profile, texts: [[0.1, 0.2] for _ in texts])
    _create_batch_t1(settings, persona_id, user_id, asst_id)
    assert dri.run_index_round(settings)["succeeded"] == 1
    # 清空向量，模拟「换模型后旧向量整体失效」
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conn.execute("DELETE FROM daily_recall_passage_embeddings")
    finally:
        conn.close()
    result = dri.requeue_stale_models(settings)
    assert result["requeued"] == 1
    rows = _jobs(settings)
    assert any(r["status"] == "pending" and r["embedding_model"] == "test-embed" for r in rows)


# ─────────────────────────────────────────────────────────────
# 6. 单路兜底门槛 + 降级路径确定性去重
# ─────────────────────────────────────────────────────────────

def _fused(kind, entity, para, *, rrf, content="正文", rev="rev1", keyword_score=0.0):
    return {"key": (kind, entity, rev, para),
            "source": {"source_kind": kind, "entity_id": entity,
                       "revision_id": rev, "title": "标题"},
            "paragraph_no": para, "content": content,
            "rrf_score": rrf, "keyword_score": keyword_score, "paths": {"keyword"}}


def test_conservative_fallback_gates():
    """单路兜底门槛用**原通道分数**，不是 RRF 名次分。

    RRF 分只说明"在这一路里排第一"：单路第一永远拿满分，拿它当门槛等于
    把最不相关的那条也放进来（外部复核 2026-11-06 第 3 项）。
    """
    fused = [_fused("batch", "m1", 1, rrf=0.0164, keyword_score=0.3),
             _fused("batch", "m1", 2, rrf=0.0160, keyword_score=0.1)]
    retrieval = {"mode": "keyword_only", "keyword": [1], "vector": []}
    # 词面分不够：哪怕 RRF 排第一也拒
    assert drk.conservative_fallback(
        SimpleNamespace(recall_fallback_min_keyword_score=0.5), fused, retrieval) == []
    # 词面分够格才兜底
    passed = drk.conservative_fallback(
        SimpleNamespace(recall_fallback_min_keyword_score=0.2), fused, retrieval)
    assert len(passed) == 1 and passed[0]["selection"] == "single_path_fallback"
    # 未校准（None）：本轮不注入，宁缺不噪
    assert drk.conservative_fallback(SimpleNamespace(), fused, retrieval) == []


def test_degraded_rank_keeps_same_text_at_different_paragraphs(client, settings):
    _configure(client, "memory_processing")

    def broken(profile, messages, tools=None):
        raise ConnectionError("精排挂了")

    def _hit(kind, entity, para, *, content, rev="rev1"):
        return {"source": {"source_kind": kind, "entity_id": entity,
                           "revision_id": rev, "title": "标题"},
                "paragraph_no": para, "content": content}

    retrieval = {
        "mode": "keyword_only",
        "keyword": [
            _hit("batch", "m1", 2, content="签约文华苑，定金交了三成。"),
            _hit("batch", "m1", 3, content="签约文华苑，  定金交了三成。"),
            _hit("batch", "m1", 4, content="完全不同的一段正文。"),
        ],
        "vector": [],
    }
    result = asyncio.run(drk.rank(broken, settings, message="定金",
                                  retrieval=retrieval, threshold=0.65))
    assert result["mode"].endswith("degraded")
    # 同文不同段不是副本：同一张 T1 里可以有多件事，降级路径也不许按正文删。
    assert [(c["source"]["entity_id"], c["paragraph_no"]) for c in result["kept"]] == [
        ("m1", 2), ("m1", 3), ("m1", 4)]


# ─────────────────────────────────────────────────────────────
# 7. 精排调用失败回退 memory_processing；向量路意外异常隔离
# ─────────────────────────────────────────────────────────────

def test_rerank_call_failure_falls_back_to_memory_processing(client, settings):
    _configure(client, "reranker")
    _configure(client, "memory_processing")

    def fake(profile, messages, tools=None):
        if profile.get("model") == "test-reranker":
            raise ConnectionError("reranker 端点不存在")
        return {"content": json.dumps({"scores": [{"ref": 1, "score": 0.8}]}), "tool_calls": []}

    pool = [{"key": ("batch", "m1", "rev1", 2),
             "source": {"source_kind": "batch", "entity_id": "m1",
                        "revision_id": "rev1", "title": "标题"},
             "paragraph_no": 2, "content": "正文", "rrf_score": 0.016,
             "paths": {"keyword"}, "redundant_refs": set()}]
    scored, mode, _threshold = asyncio.run(drk.rerank(fake, settings, "消息", pool))
    assert mode == "memory_processing_fallback", "reranker 调用失败必须尝试 memory_processing"
    assert scored[0]["score"] == 0.8


def test_retrieve_survives_vector_layer_crash(client, settings, monkeypatch):
    persona_id, conv_id, turn_id, user_id, asst_id = _seed_one_turn(
        client, settings, monkeypatch, key="bugfix-seed-vec1")
    _create_batch_t1(settings, persona_id, user_id, asst_id)

    def boom(*args, **kwargs):
        raise sqlite3.OperationalError("disk I/O error")
    monkeypatch.setattr(dret, "vector_hits", boom)
    result = dret.retrieve(settings, persona_id=persona_id, query="文华苑 定金")
    assert result["vector"] == [] and result["vector_mode"] == "embedding_failed"
    assert result["keyword"], "向量路崩溃不得拖垮关键词路"


# ─────────────────────────────────────────────────────────────
# 8. read_memory 历史版标题
# ─────────────────────────────────────────────────────────────

def test_read_memory_historical_revision_title(client, settings, monkeypatch):
    from app.services import daily as daily_module

    persona_id, conv_id, turn_id, user_id, asst_id = _seed_one_turn(
        client, settings, monkeypatch, key="bugfix-seed-title1")
    memory = _create_batch_t1(settings, persona_id, user_id, asst_id)
    revised = daily_memories.revise_memory(
        settings, memory["id"], persona_id, "新标题与新说法",
        "# 搬家第一批\n\n签约文华苑，定金改到五成。\n\n物业说下月一号可以收房。",
        [{"kind": "user", "id": user_id}], "bugfix-revise-0001", memory["revision_id"],
    )
    old = daily_module._execute_memory_tool(
        settings, persona_id, turn_id, 1, "read_memory",
        {"memory_id": memory["id"], "revision_id": memory["revision_id"]},
        set(), {"used": 0})
    assert old["title"] == "搬家执行与待办", "历史版正文要配当时的标题"
    current = daily_module._execute_memory_tool(
        settings, persona_id, turn_id, 2, "read_memory",
        {"memory_id": memory["id"]},
        set(), {"used": 0})
    assert current["title"] == "新标题与新说法"
    assert current["revision_id"] == revised["revision_id"]
