"""召回底座第一步：段落索引生命周期（docs/26 §四、§五）。

覆盖：确定性拆段、指纹幂等、旧任务作废、同事务登记挂点（原子记忆创建
与修订）、领取租约、提交栅栏（换版/正文哈希不符/处理权丢失）、向量
瞬时失败退避与配置缺失跳过。不调用真实模型，也不发真实网络请求。
"""

from __future__ import annotations

import json
import sqlite3

import pytest

from app.services import daily_model_io
from app.db import connect, tx
from app.services import daily_atomic_memories as atoms
from cleanup_fixtures import without_legacy_tables
from app.services import daily_recall_index as dri


@pytest.fixture(autouse=True)
def current_schema(client, settings):
    without_legacy_tables(settings)


# ─────────────────────────────────────────────────────────────
# 夹具助手
# ─────────────────────────────────────────────────────────────


def _persona(client):
    response = client.post("/api/daily/personas", json={"label": "索引测试人格", "ai_persona": "简洁"})
    assert response.status_code == 201, response.text
    return response.json()


def _conversation(client, persona_id: str):
    response = client.post("/api/daily/conversations", json={"persona_id": persona_id})
    assert response.status_code == 201, response.text
    return response.json()


def _chat_model():
    def fake(profile, messages, tools=None):
        return {"content": "收到。", "tool_calls": []}
    return fake


def _configure(client, role: str):
    response = client.put(f"/api/daily/model-profiles/{role}", json={
        "base_url": "https://provider.invalid/v1", "model": f"test-{role}", "api_key": "secret",
    })
    assert response.status_code == 200, response.text


def _seed_one_turn(client, settings, monkeypatch):
    """建人格 + 会话，API 发一轮消息（fake 模型），返回 (persona_id, user_id, asst_id)。

    发消息前必须配置模型档案：send_turn 在调用 _request_model 之前先取
    profile，未配置直接 502，fake 模型根本不会被调用。
    """
    for role in ("assistant_primary", "memory_processing"):
        _configure(client, role)
    monkeypatch.setattr(daily_model_io, "_request_model", _chat_model())
    persona = _persona(client)
    conv = _conversation(client, persona["id"])
    response = client.post(
        f"/api/daily/conversations/{conv['id']}/turns",
        json={"content": "索引测试的消息内容，一句话。", "idempotency_key": "seed-turn-0001"},
    )
    assert response.status_code == 200, response.text
    conn = connect(settings.db_path)
    try:
        user_id = conn.execute("SELECT id FROM daily_source_messages LIMIT 1").fetchone()[0]
        asst_id = conn.execute("SELECT id FROM daily_messages LIMIT 1").fetchone()[0]
    finally:
        conn.close()
    return persona["id"], user_id, asst_id


def _create_atomic(settings, persona_id: str, user_id: str, asst_id: str, *,
                   key: str = "atomic-index-case", body: str | None = None):
    from cleanup_fixtures import seed_sourced_atomic
    conn = connect(settings.db_path)
    conversation = conn.execute('SELECT conversation_id FROM daily_source_messages WHERE id=?', (user_id,)).fetchone()[0]
    conn.close()
    atom = seed_sourced_atomic(settings, persona_id, conversation,
        [{'kind':'user','id':user_id},{'kind':'assistant','id':asst_id}],
        content=body or "# 搬家第一批\n\n签约文华苑，定金交了三成。\n\n搬家前先核对清单。\n\n物业说下月一号可以收房。")
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            dri.enqueue_for_atomic_memory(conn, settings, atom['id'])
    finally:
        conn.close()
    return atom


def _jobs(settings, sql: str = "SELECT * FROM daily_recall_index_jobs ORDER BY created_at, id"):
    conn = connect(settings.db_path)
    try:
        conn.row_factory = sqlite3.Row
        return [dict(r) for r in conn.execute(sql).fetchall()]
    finally:
        conn.close()


def _passages(settings, sql: str = "SELECT * FROM daily_recall_passages ORDER BY paragraph_no"):
    conn = connect(settings.db_path)
    try:
        conn.row_factory = sqlite3.Row
        return [dict(r) for r in conn.execute(sql).fetchall()]
    finally:
        conn.close()


def _run_claimed(settings, monkeypatch, *, vectors=None, fail_vectors=False):
    """领取并执行全部任务；可注入向量行为。返回 (summary, jobs)。"""
    if fail_vectors:
        def broken(profile, texts):
            raise ConnectionError("embedding provider down")
        monkeypatch.setattr(dri, "_request_embeddings", broken)
    elif vectors is not None:
        monkeypatch.setattr(dri, "_request_embeddings",
                            lambda profile, texts: [list(vectors) for _ in texts])
    summary = dri.run_index_round(settings)
    return summary, _jobs(settings)


# ─────────────────────────────────────────────────────────────
# 拆段器
# ─────────────────────────────────────────────────────────────


def test_split_passages_deterministic_and_offsets_roundtrip():
    text = ("# 搬家第一批\n\n签约文华苑，定金交了三成。\n\n搬家前先核对清单。\n\n物业说下月一号可以收房。\n\n"
            "# 搬家第二批\n\n团子应激平稳，猫爬架到了顶层。\n\n"
            "宽带组网完成，卧室也有千兆了。")
    first = dri.split_passages(text)
    again = dri.split_passages(text)
    assert [p["paragraph_no"] for p in first] == list(range(1, len(first) + 1))
    assert first == again, "同一输入必须得到同一输出（索引可重建的根基）"
    # 标题与其正文是同一结构单元
    assert any("搬家第一批" in p["content"] and "签约文华苑" in p["content"] for p in first)
    # 偏移切片必然还原出正文
    for p in first:
        assert text[p["char_start"]:p["char_end"]] == p["content"]


def test_split_passages_splits_long_blocks_by_sentence():
    body = "一句。" * 400  # 800 字，超 1200 上限的阈值下用 2000 字文本
    text = "长文块测试\n\n" + ("这一段话非常长。"*300)
    passages = dri.split_passages(text, max_chars=500)
    assert len(passages) >= 3, "超长块必须按句子边界再切"
    for p in passages:
        assert len(p["content"]) <= 500
        assert not p["content"].endswith("非常长"), "不截断句子"


# ─────────────────────────────────────────────────────────────
# 登记：指纹幂等与旧任务作废
# ─────────────────────────────────────────────────────────────


def test_enqueue_fingerprint_idempotent(client, settings, monkeypatch):
    persona_id, user_id, asst_id = _seed_one_turn(client, settings, monkeypatch)
    memory = _create_atomic(settings, persona_id, user_id, asst_id)
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            job1 = dri.enqueue_for_atomic_memory(conn, settings, memory["id"])
            job2 = dri.enqueue_for_atomic_memory(conn, settings, memory["id"])
        assert job1 == job2
    finally:
        conn.close()
    rows = _jobs(settings)
    assert len(rows) == 1
    assert rows[0]["status"] == "pending"
    assert rows[0]["source_kind"] == "atomic_memory"
    assert rows[0]["generation"] == 1


def test_enqueue_supersedes_stale_pending_jobs(client, settings, monkeypatch):
    persona_id, user_id, asst_id = _seed_one_turn(client, settings, monkeypatch)
    memory = _create_atomic(settings, persona_id, user_id, asst_id)
    body_v2 = "# 搬家第一批\n\n签约文华苑，定金交了三成。内容有更新。\n\n物业说下月一号可以收房。"
    revised = atoms.revise_atomic_memory(settings, persona_id, memory["id"], content=body_v2,
        expected_revision_id=memory["revision_id"])
    rows = _jobs(settings)
    assert len(rows) == 2
    by_gen = {r["generation"]: r for r in rows}
    assert by_gen[1]["status"] == "superseded", "旧版本的 pending 任务必须被压掉"
    assert by_gen[2]["target_revision_id"] == revised["revision_id"]
    assert by_gen[2]["body_sha256"] == revised["content_sha256"]


def test_retired_batch_source_is_rejected_without_authority(client, settings):
    conn = connect(settings.db_path)
    try:
        with tx(conn), pytest.raises(ValueError, match="索引来源"):
            dri.enqueue(conn, settings, persona_id='retired', source_kind='batch',
                        entity_id='memory_retired', revision_id='rev_retired', body_sha256='a'*64)
    finally:
        conn.close()
    assert _jobs(settings) == []


# ─────────────────────────────────────────────────────────────
# 领取租约
# ─────────────────────────────────────────────────────────────


def test_claim_lease_blocks_double_claim(client, settings, monkeypatch):
    persona_id, user_id, asst_id = _seed_one_turn(client, settings, monkeypatch)
    _create_atomic(settings, persona_id, user_id, asst_id)
    first = dri.claim_jobs(settings)
    assert len(first) == 1
    second = dri.claim_jobs(settings)
    assert second == [], "租约在手时不得重复领取"


# ─────────────────────────────────────────────────────────────
# 执行：构建、栅栏、降级
# ─────────────────────────────────────────────────────────────


def test_run_job_builds_passages_without_embedding(client, settings, monkeypatch):
    persona_id, user_id, asst_id = _seed_one_turn(client, settings, monkeypatch)
    _create_atomic(settings, persona_id, user_id, asst_id)
    # settings 是会话级共享单例、client 夹具不清理 model_profiles.json：
    # 其他文件若配置过 embedding 档案会泄漏到这里，导致真发网络请求。
    # 本用例验证「档案缺失也照常建索引」，所以显式摘掉保证前提成立。
    profile_path = settings.db_path.parent / "model_profiles.json"
    if profile_path.exists():
        data = json.loads(profile_path.read_text(encoding="utf-8"))
        if "embedding" in data:
            data.pop("embedding")
            profile_path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    summary, rows = _run_claimed(settings, monkeypatch)
    assert summary["succeeded"] == 1, rows
    passages = _passages(settings)
    assert len(passages) == 3, "标题+两段 → 三个单元"
    assert all(p["state"] == "active" for p in passages)
    assert all(p["generation"] == 1 for p in passages)
    conn = connect(settings.db_path)
    try:
        vectors = conn.execute("SELECT COUNT(*) FROM daily_recall_passage_embeddings").fetchone()[0]
    finally:
        conn.close()
    assert vectors == 0, "未配置 embedding 时段落照常激活，向量留空"


def test_run_job_superseded_when_revision_changed(client, settings, monkeypatch):
    persona_id, user_id, asst_id = _seed_one_turn(client, settings, monkeypatch)
    memory = _create_atomic(settings, persona_id, user_id, asst_id)
    # 把旧任务手工置回 pending（模拟"任务还在队列里，版本先换了"）
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conn.execute("UPDATE daily_recall_index_jobs SET status='pending' WHERE generation=1")
    finally:
        conn.close()
    atoms.revise_atomic_memory(settings, persona_id, memory["id"], content="# 搬家第一批\n\n内容全换了。",
        expected_revision_id=memory["revision_id"])
    # generation=1 的任务已被 enqueue 压成 superseded；再验证"running 状态下
    # 版本换掉"的栅栏：手工把它置 running 并执行。
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conn.execute(
                "UPDATE daily_recall_index_jobs SET status='running', lease_token='tok-x', "
                "lease_until='2099-01-01T00:00:00+00:00' WHERE generation=1")
    finally:
        conn.close()
    gen1 = [r for r in _jobs(settings) if r["generation"] == 1][0]
    outcome = dri.run_job(settings, {**gen1, "_token": "tok-x"})
    assert outcome == "superseded"
    assert _passages(settings) == [], "旧任务不得激活、删除或覆盖新索引"
    gen1_after = [r for r in _jobs(settings) if r["generation"] == 1][0]
    assert gen1_after["status"] == "superseded"


def test_run_job_body_hash_mismatch_superseded(client, settings, monkeypatch):
    from cleanup_fixtures import seed_atomic, seed_topic
    from app.services import daily_digest_store
    case = seed_atomic(client, settings)
    topic = seed_topic(settings, case)
    conn = connect(settings.db_path)
    try:
        rev = dict(conn.execute('SELECT * FROM daily_topic_digest_revisions WHERE id=?', (topic['revision_id'],)).fetchone())
        with tx(conn):
            dri.enqueue_for_digest(conn, settings, persona_id=case['p'], topic_id=topic['id'],
                                   digest_id=topic['digest_id'], revision_id=rev['id'], body_sha256=rev['sha256'])
    finally:
        conn.close()
    (settings.db_path.parent / "memories" / rev["relative_path"]).write_text("被篡改的摘要正文。", encoding="utf-8")
    summary, rows = _run_claimed(settings, monkeypatch)
    assert summary['superseded'] == 1, rows
    assert rows[0]['last_error'] == 'body_hash_mismatch'
    assert _passages(settings) == []


def test_run_job_embedding_failure_then_recovery(client, settings, monkeypatch):
    import app.model_profiles as mp

    persona_id, user_id, asst_id = _seed_one_turn(client, settings, monkeypatch)
    _create_atomic(settings, persona_id, user_id, asst_id)
    # 提供可用的 embedding 档案（全程 mock，不发真实请求）
    fake_profile = {"base_url": "http://embed.invalid/v1", "model": "test-embed", "api_key": "k"}
    monkeypatch.setattr(mp, "get_chat_profile",
                        lambda settings_, role: fake_profile if role == "embedding" else None)
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conn.execute("UPDATE daily_recall_index_jobs SET embedding_model='test-embed'")
    finally:
        conn.close()
    # 第一次：embedding 瞬时失败 → retry、段落不激活
    def broken(profile, texts):
        raise ConnectionError("embedding provider down")
    monkeypatch.setattr(dri, "_request_embeddings", broken)
    summary, rows = _run_claimed(settings, monkeypatch)
    assert summary["retry"] == 1, rows
    assert rows[0]["status"] == "retry"
    assert rows[0]["attempts"] == 1
    assert _passages(settings) == [], "向量失败时段落不激活（全部一致才原子激活）"
    # 把任务置回可领取，第二次成功 → 段落与向量齐活
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conn.execute("UPDATE daily_recall_index_jobs SET status='pending', next_retry_at=NULL")
    finally:
        conn.close()
    monkeypatch.setattr(dri, "_request_embeddings",
                        lambda profile, texts: [[0.1, 0.2, 0.3] for _ in texts])
    summary = dri.run_index_round(settings)
    assert summary["succeeded"] == 1
    passages = _passages(settings)
    assert len(passages) == 3
    conn = connect(settings.db_path)
    try:
        vector_rows = conn.execute(
            "SELECT passage_id, dimensions FROM daily_recall_passage_embeddings").fetchall()
    finally:
        conn.close()
    assert len(vector_rows) == 3
    assert all(r["dimensions"] == 3 for r in vector_rows)


def test_run_job_lost_without_lease(client, settings, monkeypatch):
    persona_id, user_id, asst_id = _seed_one_turn(client, settings, monkeypatch)
    _create_atomic(settings, persona_id, user_id, asst_id)
    rows = _jobs(settings)
    job = {**rows[0], "_token": "wrong-token"}
    outcome = dri.run_job(settings, job)
    # 处理权核验在栅栏事务内：token 不符 → lost，库内状态不被改写
    assert outcome in {"lost", "superseded"}, "错误 token 不得以 succeeded 收尾"
    final = _jobs(settings)[0]["status"]
    if outcome == "lost":
        assert final == "pending"


def test_digest_enqueue_smoke_with_fence(client, settings):
    """摘要登记入口 smoke：手工事务登记 + 目标缺失时栅栏作废。"""
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            job_id = dri.enqueue_for_digest(
                conn, settings, persona_id="persona_absent", topic_id="topic_absent",
                digest_id="digest_absent", revision_id="digestrev_absent",
                body_sha256="0" * 64,
            )
    finally:
        conn.close()
    rows = _jobs(settings)
    assert len(rows) == 1 and rows[0]["source_kind"] == "topic_digest"
    job = {**rows[0], "_token": rows[0]["lease_token"] or "tok"}
    job["status"] = "running"  # 直接构造运行态，跳过 claim
    outcome = dri.run_job(settings, job)
    assert outcome in {"superseded", "lost"}, "目标实体不存在时不得构建任何段落"
    assert _passages(settings) == []


def test_v110_baseline_has_recall_tables(settings):
    """v110 基线库必须带全部四张索引表（init_db 幂等重放后仍在）。"""
    conn = connect(settings.db_path)
    try:
        tables = {str(r[0]) for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
    finally:
        conn.close()
    assert {"daily_recall_index_jobs", "daily_recall_passages",
            "daily_recall_passage_embeddings", "daily_recall_state"} <= tables


# ─────────────────────────────────────────────────────────────
# 向量内容寻址复用
# ─────────────────────────────────────────────────────────────


def _configure_job_embedding_model(settings, model: str) -> None:
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conn.execute(
                "UPDATE daily_recall_index_jobs SET embedding_model=?", (model,))
    finally:
        conn.close()


def test_run_job_reuses_vectors_for_unchanged_passages(client, settings, monkeypatch):
    """同模型同正文片段：换版后未变的段落复用旧向量，不重调 embedding。"""
    import app.model_profiles as mp

    persona_id, user_id, asst_id = _seed_one_turn(client, settings, monkeypatch)
    memory = _create_atomic(settings, persona_id, user_id, asst_id)
    fake_profile = {"base_url": "http://embed.invalid/v1", "model": "test-embed", "api_key": "k"}
    monkeypatch.setattr(mp, "get_chat_profile",
                        lambda settings_, role: fake_profile if role == "embedding" else None)
    calls: list[list[str]] = []

    def fake_embed(profile, texts):
        calls.append([str(t) for t in texts])
        return [[0.1, 0.2, 0.3] for _ in texts]

    monkeypatch.setattr(dri, "_request_embeddings", fake_embed)
    _configure_job_embedding_model(settings, "test-embed")
    assert dri.run_index_round(settings)["succeeded"] == 1
    assert len(calls) == 1 and len(calls[0]) == 3, "首次索引全量嵌入"

    # 修订：只改最后一段，前两段一字不变
    atoms.revise_atomic_memory(settings, persona_id, memory["id"],
        content="# 搬家第一批\n\n签约文华苑，定金交了三成。\n\n搬家前先核对清单。\n\n物业说下月二号可以收房。",
        expected_revision_id=memory["revision_id"])
    calls.clear()
    assert dri.run_index_round(settings)["succeeded"] == 1
    embedded = [text for batch in calls for text in batch]
    assert len(embedded) == 1, "未变段落必须复用旧向量，只嵌入改动段"
    assert "下月二号" in embedded[0]
    conn = connect(settings.db_path)
    try:
        total = conn.execute(
            "SELECT COUNT(*) FROM daily_recall_passage_embeddings").fetchone()[0]
        active = conn.execute(
            "SELECT COUNT(*) FROM daily_recall_passage_embeddings e "
            "JOIN daily_recall_passages p ON p.id = e.passage_id "
            "WHERE p.state='active'").fetchone()[0]
    finally:
        conn.close()
    assert total == 6, "旧代次向量保留、新代次补齐"
    assert active == 3


def test_reuse_vectors_keyed_by_model(client, settings):
    """复用键含模型：换模型不得拷贝旧模型向量。"""
    sha = "a" * 64
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conn.execute(
                "INSERT INTO daily_recall_passages (id,persona_id,source_kind,atomic_memory_id,"
                "entity_id,revision_id,paragraph_no,char_start,char_end,parser_version,"
                "generation,body_sha256,passage_sha256,content,state,created_at) VALUES "
                "('pg_reuse_x','p1','atomic_memory','m1','m1','rev1',1,0,2,'p1',1,"
                "'" + "b" * 64 + "',?,'正文','active','2026-01-01T00:00:00+00:00')", (sha,))
            conn.execute(
                "INSERT INTO daily_recall_passage_embeddings "
                "(passage_id,model,dimensions,vector_json,passage_sha256,created_at) VALUES "
                "('pg_reuse_x','model-a',2,'[1.0, 0.0]',?,'2026-01-01T00:00:00+00:00')", (sha,))
    finally:
        conn.close()
    assert dri._reuse_vectors(settings, "model-a", {sha}) == {sha: [1.0, 0.0]}
    assert dri._reuse_vectors(settings, "model-b", {sha}) == {}, "模型不同不得复用"
    assert dri._reuse_vectors(settings, "model-a", set()) == {}
