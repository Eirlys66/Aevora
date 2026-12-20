import hashlib

from app.clock import utcnow_iso
from app.db import connect, tx
from app.services import (
    daily_atomic_memories as atomic_svc,
    daily_context,
    daily_domains,
    daily_recall_context,
    daily_recall_index,
    daily_recall_retrieval,
)


def _setup_persona_and_atomic(client, settings):
    persona = client.post("/api/daily/personas", json={"label": "召回测试", "ai_persona": "客观"}).json()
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
                "VALUES ('batch_rc',?,?,'succeeded',0,1,1,2,40,'dig_rc','{}','atomic',?,?)",
                (cid, pid, now, now),
            )
            created = atomic_svc.insert_batch_atomic_memories_tx(
                conn,
                settings,
                batch_id="batch_rc",
                persona_id=pid,
                conversation_id=cid,
                items=[
                    {
                        "content": "我陪你在首尔服务器上完成了 Aevora 原子记忆底座联调。",
                        "domain_id": work_id,
                        "event_date": "2026-11-21",
                        "event_date_precision": "day",
                        "epistemic_status": "confirmed",
                        "cues": ["首尔服务器联调"],
                        "entities": ["Aevora", "首尔"],
                        "importance": 0.9,
                        "sources": [],
                    },
                    {
                        "content": "这是我私下留给自己的小秘密，绝不能进普通检索索引。",
                        "domain_id": private_id,
                        "event_date": "2026-11-21",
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


def test_atomic_memory_recall_index_snapshot_keyword_and_private_isolation(client, settings):
    pid, cid, work_atom_id, priv_atom_id = _setup_persona_and_atomic(client, settings)

    # 1. 索引任务仅登记了非 private 的原子记忆
    jobs = daily_recall_index.claim_jobs(settings, limit=10)
    assert len(jobs) == 1
    assert jobs[0]["source_kind"] == "atomic_memory"
    assert jobs[0]["entity_id"] == work_atom_id

    outcome = daily_recall_index.run_job(settings, jobs[0])
    assert outcome == "succeeded"

    conn = connect(settings.db_path)
    try:
        passage = conn.execute(
            "SELECT source_kind, atomic_memory_id, topic_id, digest_id, state "
            "FROM daily_recall_passages WHERE entity_id=?",
            (work_atom_id,),
        ).fetchone()
        assert passage is not None
        assert passage["source_kind"] == "atomic_memory"
        assert passage["atomic_memory_id"] == work_atom_id
        assert passage["topic_id"] is None
        assert passage["digest_id"] is None
        assert passage["state"] == "active"

        # 2. 权威快照加载：包含 work 原子记忆，绝不包含 private
        snap = daily_recall_retrieval.load_snapshot(conn, settings, persona_id=pid)
        ids = {s["entity_id"] for s in snap["sources"]}
        assert work_atom_id in ids
        assert priv_atom_id not in ids

        # 3. 关键词检索与上下文装配
        hits = daily_recall_retrieval.keyword_hits("首尔 Aevora 原子记忆", snap["sources"])
        assert len(hits) == 1
        assert hits[0]["source"]["source_kind"] == "atomic_memory"
        assert hits[0]["source"]["atomic_memory_id"] == work_atom_id

        # 4. visible_keys 与历史校验
        vkeys = daily_context.build_visible_keys(
            conn, settings, cid,
            current_turn_id="turn_cur",
            injected_atomic_memory_ids=[work_atom_id],
            undistilled_message_ids=set(),
        )
        assert len(vkeys) == 1
        verified_keys = daily_context.verify_history_keys(conn, settings, pid, vkeys)
        assert verified_keys == vkeys
    finally:
        conn.close()

    # 5. 注入前版本复核与装配块格式
    cand = {**hits[0], "score": 0.92}
    inj = daily_recall_context.build_injection(settings, pid, [cand], threshold=0.65)
    assert len(inj["blocks"]) == 1
    blk = inj["blocks"][0]
    assert blk["source_kind"] == "atomic_memory"
    assert blk["atomic_memory_id"] == work_atom_id
    assert blk["event_date"] == "2026-11-21"
    # 说话时间随快照透传进块：模型据此判断摘要与原子记忆谁更新。
    assert blk["spoken_at"], "原子记忆块必须带说话时间"

    # 6. 修订后旧候选被 revision_changed 拦截，并自动登记新索引任务
    cur = atomic_svc.read_atomic_memory(settings, work_atom_id, persona_id=pid)
    revised = atomic_svc.revise_atomic_memory(
        settings, pid, work_atom_id,
        content="我陪你在首尔服务器上完成了 Aevora 原子记忆 Phase 1 全部联调。",
        expected_revision_id=cur["revision_id"],
        expected_sha256=cur["content_sha256"],
        enqueue_index=True,
    )
    assert revised["revision_id"] != cur["revision_id"]

    inj_stale = daily_recall_context.build_injection(settings, pid, [cand], threshold=0.65)
    assert inj_stale["blocks"] == []
    assert any(d["reason"] == "revision_changed" for d in inj_stale["dropped"])

    new_jobs = daily_recall_index.claim_jobs(settings, limit=10)
    assert len(new_jobs) == 1
    assert new_jobs[0]["target_revision_id"] == revised["revision_id"]
    assert daily_recall_index.run_job(settings, new_jobs[0]) == "succeeded"

    # 7. 软删除后从权威快照移除、历史 passage 置 superseded
    atomic_svc.delete_atomic_memory(settings, pid, work_atom_id)
    conn = connect(settings.db_path)
    try:
        snap_after = daily_recall_retrieval.load_snapshot(conn, settings, persona_id=pid)
        assert all(s["entity_id"] != work_atom_id for s in snap_after["sources"])
        active_passages = conn.execute(
            "SELECT COUNT(*) FROM daily_recall_passages WHERE entity_id=? AND state='active'",
            (work_atom_id,),
        ).fetchone()[0]
        assert active_passages == 0
    finally:
        conn.close()
