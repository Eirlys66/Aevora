"""Phase 3 P3-A/P3-B：派生索引底座与写入、回填。

覆盖：FTS5 行随索引任务同事务写入、查询只返回 active 段落、Cue 向量按修订
整份替换、软删除清派生数据、升级后空索引可回填且幂等。全部使用临时库与
假向量，不调真实模型。
"""

from __future__ import annotations

import sqlite3

from app.clock import utcnow_iso
from app.db import connect, tx
from app.services import daily_atomic_memories as atomic_svc
from app.services import daily_domains
from app.services import daily_recall_fts as fts
from app.services import daily_recall_index as dri


def _configure_embedding(client):
    response = client.put("/api/daily/model-profiles/embedding", json={
        "base_url": "https://provider.invalid/v1", "model": "test-embedding", "api_key": "secret",
    })
    assert response.status_code == 200, response.text


def _fake_vectors(monkeypatch):
    monkeypatch.setattr(
        dri, "_request_embeddings",
        lambda profile, texts: [[0.1, 0.2, 0.3] for _ in texts],
    )


def _setup_atomic(client, settings):
    """建人格 + 会话 + 一条 work 原子记忆（带 cue）与一条 private。"""
    persona = client.post("/api/daily/personas", json={"label": "FTS 测试", "ai_persona": "客观"}).json()
    pid = persona["id"]
    conv = client.post("/api/daily/conversations", json={"persona_id": pid, "title": "测试"}).json()
    cid = conv["id"]
    domains = daily_domains.list_domains(settings, pid)
    work_id = next(d["id"] for d in domains if d["system_key"] == "work")
    private_id = next(d["id"] for d in domains if d["system_key"] == "private")

    now = utcnow_iso()
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conn.execute(
                "INSERT INTO daily_distillations "
                "(id,conversation_id,persona_id,status,retain_count,first_turn_seq,last_turn_seq,"
                "message_count,char_count,digest,scope_json,output_kind,created_at,updated_at) "
                "VALUES ('batch_p3',?,?,'succeeded',0,1,1,2,40,'dig_p3','{}','atomic',?,?)",
                (cid, pid, now, now),
            )
            created = atomic_svc.insert_batch_atomic_memories_tx(
                conn, settings,
                batch_id="batch_p3", persona_id=pid, conversation_id=cid,
                items=[
                    {
                        "content": "我陪你在首尔服务器上完成了 Aevora 召回索引联调。",
                        "domain_id": work_id,
                        "event_date": "2026-11-22",
                        "event_date_precision": "day",
                        "epistemic_status": "confirmed",
                        "cues": ["首尔服务器联调", "召回索引"],
                        "entities": ["Aevora", "首尔"],
                        "importance": 0.9,
                        "sources": [],
                    },
                    {
                        "content": "这是我私下留给自己的小秘密，不该出现在普通索引里。",
                        "domain_id": private_id,
                        "event_date": "2026-11-22",
                        "event_date_precision": "day",
                        "epistemic_status": "reported",
                        "cues": [],
                        "entities": [],
                        "importance": 0.5,
                        "sources": [],
                    },
                ],
                enqueue_index=True,
            )
    finally:
        conn.close()
    return pid, cid, created[0]["id"], created[1]["id"]


def _run_one_job(settings):
    jobs = dri.claim_jobs(settings, limit=10)
    assert len(jobs) == 1
    assert dri.run_job(settings, jobs[0]) == "succeeded"
    return jobs[0]


def test_index_job_writes_fts_and_search_returns_candidates(client, settings):
    pid, _cid, work_atom_id, _priv = _setup_atomic(client, settings)
    _run_one_job(settings)

    conn = connect(settings.db_path)
    try:
        assert fts.count(conn) > 0
        hits = fts.search(conn, persona_id=pid, query="首尔联调")
        assert hits, "关键词索引应当命中已索引的原子记忆"
        assert hits[0]["entity_id"] == work_atom_id
        assert hits[0]["source_kind"] == "atomic_memory"
        assert 0.0 < hits[0]["score"] <= 1.0
        assert fts.search(conn, persona_id=pid, query="小秘密") == []
    finally:
        conn.close()


def test_search_skips_superseded_passages(client, settings):
    pid, _cid, work_atom_id, _priv = _setup_atomic(client, settings)
    _run_one_job(settings)

    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conn.execute(
                "UPDATE daily_recall_passages SET state='superseded' WHERE entity_id=?",
                (work_atom_id,),
            )
        assert fts.search(conn, persona_id=pid, query="首尔") == [], \
            "段落已 superseded，FTS 行未清也不能当候选"
    finally:
        conn.close()


def test_cue_vectors_written_per_revision_and_replaced(client, settings, monkeypatch):
    _configure_embedding(client)
    _fake_vectors(monkeypatch)
    pid, _cid, work_atom_id, _priv = _setup_atomic(client, settings)
    _run_one_job(settings)

    conn = connect(settings.db_path)
    try:
        rows = conn.execute(
            "SELECT revision_id, cue_no, model, recipe_version FROM daily_recall_cue_embeddings "
            "WHERE atomic_memory_id=? ORDER BY cue_no",
            (work_atom_id,),
        ).fetchall()
        assert [r["cue_no"] for r in rows] == [1, 2], "两条线索各一条向量"
        assert {r["model"] for r in rows} == {"test-embedding"}
        assert {r["recipe_version"] for r in rows} == {dri.EMBED_RECIPE_VERSION}
        old_revision = rows[0]["revision_id"]
        # 段落向量也带上配方版本。
        assert [r[0] for r in conn.execute(
            "SELECT DISTINCT recipe_version FROM daily_recall_passage_embeddings"
        ).fetchall()] == [dri.EMBED_RECIPE_VERSION]
    finally:
        conn.close()

    current = atomic_svc.read_atomic_memory(settings, work_atom_id, persona_id=pid)
    revised = atomic_svc.revise_atomic_memory(
        settings, pid, work_atom_id,
        content="我陪你在首尔服务器上完成了 Aevora 召回索引与 FTS 联调。",
        expected_revision_id=current["revision_id"],
        expected_sha256=current["content_sha256"],
        enqueue_index=True,
    )
    assert revised["revision_id"] != old_revision
    _run_one_job(settings)

    conn = connect(settings.db_path)
    try:
        rows = conn.execute(
            "SELECT DISTINCT revision_id FROM daily_recall_cue_embeddings "
            "WHERE atomic_memory_id=?",
            (work_atom_id,),
        ).fetchall()
        assert [r["revision_id"] for r in rows] == [revised["revision_id"]], \
            "旧修订的线索向量必须整份替换，不留可误召的残行"
        # FTS 也只剩当前修订的行。
        revisions = conn.execute(
            "SELECT DISTINCT revision_id FROM daily_recall_fts WHERE entity_id=?",
            (work_atom_id,),
        ).fetchall()
        assert [r["revision_id"] for r in revisions] == [revised["revision_id"]]
        assert fts.search(conn, persona_id=pid, query="首尔 召回索引")
    finally:
        conn.close()


def test_backfill_fts_is_idempotent_after_empty_upgrade(client, settings):
    _pid, _cid, work_atom_id, _priv = _setup_atomic(client, settings)
    _run_one_job(settings)

    conn = connect(settings.db_path)
    try:
        expected = fts.count(conn)
        assert expected > 0
        # 模拟 v127→v128 升级：FTS 表是空的，段落仍在。
        conn.execute("DELETE FROM daily_recall_fts")
        assert fts.count(conn) == 0
    finally:
        conn.close()

    first = fts.backfill_fts(settings)
    assert first["passages"] == expected
    assert fts.backfill_fts(settings)["passages"] == 0, "第二次回填不应重复写"

    conn = connect(settings.db_path)
    try:
        assert fts.search(conn, persona_id=_pid, query="首尔")
        # 回填不越权：private 仍未进索引。
        assert conn.execute(
            "SELECT COUNT(*) FROM daily_recall_fts WHERE entity_id=?",
            (work_atom_id,),
        ).fetchone()[0] == expected
    finally:
        conn.close()


def test_delete_atomic_memory_clears_fts_and_cues(client, settings, monkeypatch):
    _configure_embedding(client)
    _fake_vectors(monkeypatch)
    pid, _cid, work_atom_id, _priv = _setup_atomic(client, settings)
    _run_one_job(settings)

    conn = connect(settings.db_path)
    try:
        assert fts.count(conn) > 0
        assert conn.execute(
            "SELECT COUNT(*) FROM daily_recall_cue_embeddings WHERE atomic_memory_id=?",
            (work_atom_id,),
        ).fetchone()[0] == 2
    finally:
        conn.close()

    atomic_svc.delete_atomic_memory(settings, pid, work_atom_id)

    conn = connect(settings.db_path)
    try:
        assert fts.count(conn) == 0
        assert conn.execute(
            "SELECT COUNT(*) FROM daily_recall_cue_embeddings WHERE atomic_memory_id=?",
            (work_atom_id,),
        ).fetchone()[0] == 0
    finally:
        conn.close()


def test_tokenize_is_symmetric_for_index_and_query():
    text = "我陪你在首尔服务器上完成了 Aevora 召回索引联调"
    tokens = fts.tokenize(text)
    assert "首尔" in tokens
    assert "aevora" in tokens
    # 索引与查询必须走同一分词：查询串里出现的词都能在索引串里找到。
    indexed = set(fts.tokenized(text).split(" "))
    assert set(fts.tokenize("首尔 召回索引")) <= indexed


def test_match_expression_caps_terms_and_handles_blank():
    expression = fts.match_expression("测" * 200)
    assert expression is not None
    assert expression.count(" OR ") + 1 <= fts.MAX_QUERY_TERMS
    assert fts.match_expression("   ") is None
    with sqlite3.connect(":memory:") as conn:
        conn.execute("CREATE VIRTUAL TABLE t USING fts5(x)")
        conn.execute("INSERT INTO t VALUES ('你好')")
        assert conn.execute("SELECT count(*) FROM t WHERE t MATCH ?", (fts.match_expression("你好"),)).fetchone()[0] == 1
