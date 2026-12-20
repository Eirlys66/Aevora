"""夜间主题巩固 · 第 2 步执行（P2-D）：合并、四态收口、三分处置。"""

from __future__ import annotations

import json
from dataclasses import replace

import pytest

from app.db import connect, init_db
from app.services import daily_nightly_execution as execution


@pytest.fixture()
def enabled_settings(settings):
    return replace(settings, nightly_consolidation_enabled=True)


def _persona(conn, pid="p1"):
    conn.execute(
        "INSERT INTO daily_personas(id,label,ai_persona,created_at,updated_at) "
        "VALUES(?,?,?,?,?)", (pid, "测试人格", "{}", "now", "now"),
    )


def _domain(conn, pid="p1", skey="work", name="工作", did="d1"):
    conn.execute(
        "INSERT INTO daily_domains(id,persona_id,system_key,name,normalized_name,"
        "scope,aliases_json,origin,status,is_fallback,created_at,updated_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
        (did, pid, skey, name, name, "", "[]", "model", "active", 0, "now", "now"),
    )


def _atomic(conn, pid="p1", did="d1", mid="m1", rev="r1", content="记忆内容"):
    conn.execute(
        "INSERT INTO daily_atomic_memories(id,batch_id,item_ordinal,persona_id,"
        "conversation_id,status,current_revision_id,domain_id,spoken_at,unresolved,"
        "triage_status,created_at,updated_at) "
        "VALUES(?,NULL,NULL,?,NULL,'active',?,?,?,0,'pending',?,?)",
        (mid, pid, rev, did, "2026-11-01T00:00:00Z", "now", "now"),
    )
    conn.execute(
        "INSERT INTO daily_atomic_memory_revisions(id,atomic_memory_id,persona_id,"
        "revision_no,state,content,content_sha256,event_date,event_date_precision,"
        "epistemic_status,cues_json,entities_json,importance,edit_origin,created_at) "
        "VALUES(?,?,?,1,'current',?,?,NULL,'unknown','reported','[]','[]',0.5,'distill','now')",
        (rev, mid, pid, content, "0" * 64),
    )


def _run(conn, pid="p1", rid="run1"):
    conn.execute(
        "INSERT INTO daily_nightly_runs(id,persona_id,run_date,status,reviewed_domains_json,"
        "created_at,updated_at) VALUES(?,?,?,'executing','[]','now','now')",
        (rid, pid, "2026-11-21"),
    )


def _plan_item(conn, rid="run1", pid="p1", did="d1", iid="item1", tid="t1",
               refs=None, status="planned", action="create_topic"):
    refs_json = json.dumps(refs or [{"atomic_memory_id": "m1", "revision_id": "r1",
                                      "content_sha256": None}])
    conn.execute(
        "INSERT INTO daily_nightly_plan_items(id,run_id,persona_id,domain_id,action,"
        "target_topic_id,proposed_title,atomic_refs_json,status,created_at,updated_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
        (iid, rid, pid, did, action, tid, "主题", refs_json, status, "now", "now"),
    )


# ── 同晚同主题合并 ────────────────────────────────────────────────


def test_merge_same_topic_items(enabled_settings, tmp_path):
    db = tmp_path / "t.db"
    s = replace(enabled_settings, db_path=db)
    init_db(db)
    conn = connect(db)
    try:
        _persona(conn)
        _domain(conn)
        _run(conn)
        _plan_item(conn, iid="item1", tid="t1",
                   refs=[{"atomic_memory_id": "m1", "revision_id": "r1", "content_sha256": None}])
        _plan_item(conn, iid="item2", tid="t1",
                   refs=[{"atomic_memory_id": "m2", "revision_id": "r2", "content_sha256": None}])
        _plan_item(conn, iid="item3", tid="t2",
                   refs=[{"atomic_memory_id": "m3", "revision_id": "r3", "content_sha256": None}])
        out = execution.merge_same_topic_items(s, "run1")
        assert out["merged"] == 1
        rows = conn.execute(
            "SELECT id, status, merged_into_item_id FROM daily_nightly_plan_items "
            "WHERE id IN ('item1','item2','item3')"
        ).fetchall()
        by_id = {r["id"]: r for r in rows}
        # item1 是 keeper（planned），item2 被合并指向 item1。
        assert by_id["item1"]["status"] == "planned"
        assert by_id["item2"]["status"] == "merged"
        assert by_id["item2"]["merged_into_item_id"] == "item1"
        assert by_id["item3"]["status"] == "planned"
    finally:
        conn.close()


# ── 四态收口 ──────────────────────────────────────────────────────


def test_finalize_verdicts_covered_with_basis():
    refs = [{"atomic_memory_id": "m1", "revision_id": "r1", "content": "x"}]
    base = "摘要正文里有这句关键事实。"
    out = execution.finalize_verdicts(
        [{"atomic_memory_id": "m1", "revision_id": "r1", "verdict": "covered",
          "basis": "关键事实", "conflict_kind": None, "reason": ""}],
        base_body=base, atomic_refs=refs,
    )
    assert out[0]["verdict"] == "covered"


def test_finalize_verdicts_covered_downgrades_when_basis_absent():
    refs = [{"atomic_memory_id": "m1", "revision_id": "r1", "content": "x"}]
    base = "摘要正文。"
    out = execution.finalize_verdicts(
        [{"atomic_memory_id": "m1", "revision_id": "r1", "verdict": "covered",
          "basis": "不在正文里的句子", "conflict_kind": None, "reason": ""}],
        base_body=base, atomic_refs=refs,
    )
    assert out[0]["verdict"] == "unclear"


def test_finalize_verdicts_conflict_needs_kind():
    refs = [{"atomic_memory_id": "m1", "revision_id": "r1", "content": "x"}]
    out = execution.finalize_verdicts(
        [{"atomic_memory_id": "m1", "revision_id": "r1", "verdict": "conflict",
          "basis": "", "conflict_kind": None, "reason": ""}],
        base_body="摘要。", atomic_refs=refs,
    )
    assert out[0]["verdict"] == "unclear"

    out2 = execution.finalize_verdicts(
        [{"atomic_memory_id": "m1", "revision_id": "r1", "verdict": "conflict",
          "basis": "", "conflict_kind": "correction", "reason": ""}],
        base_body="摘要。", atomic_refs=refs,
    )
    assert out2[0]["verdict"] == "conflict"
    assert out2[0]["conflict_kind"] == "correction"


# ── 三分处置（covered / absorbed / considered 落库）───────────────


def test_write_dispositions_three_outcomes(enabled_settings, tmp_path):
    db = tmp_path / "t.db"
    s = replace(enabled_settings, db_path=db)
    init_db(db)
    conn = connect(db)
    try:
        _persona(conn)
        _domain(conn)
        _atomic(conn, mid="m1", rev="r1")
        _run(conn)
        # 建主题 + 摘要版本，供 absorbed 的 digest_revision_id 外键引用。
        conn.execute(
            "INSERT INTO daily_topics(id,persona_id,domain_id,name,normalized_name,status,origin,aliases_json,scope_desc,topic_embedding,created_at,updated_at) VALUES ('t1','p1','d1','主题','主题','active','model','[]',NULL,NULL,'now','now')"
        )
        conn.execute(
            "INSERT INTO daily_topic_digests(id,persona_id,topic_id,current_revision_id,status,"
            "created_at,updated_at) VALUES('dg1','p1','t1',NULL,'ok','now','now')"
        )
        conn.execute(
            "INSERT INTO daily_topic_digest_revisions(id,digest_id,persona_id,topic_id,"
            "revision_no,title,relative_path,sha256,body_chars,state,model_role,prompt_version,"
            "created_at) VALUES('rev1','dg1','p1','t1',1,'主题','p/rev1.md',?,0,'current',"
            "'topic_digest','v1','now')",
            ("0" * 64,),
        )
        now = "2026-11-22T05:00:00Z"
        execution._write_disposition(conn, "p1", "m1", "r1", "t1", "run1", "item1",
                                     "covered", None, "依据句", now)
        execution._write_disposition(conn, "p1", "m1", "r1", "t1", "run1", "item1",
                                     "absorbed", "rev1", "", now)
        execution._write_disposition(conn, "p1", "m1", "r1", "t1", "run1", "item1",
                                     "considered", None, "", now)
        conn.commit()
        rows = conn.execute(
            "SELECT outcome, digest_revision_id, coverage_basis FROM "
            "daily_atomic_topic_dispositions WHERE atomic_memory_id='m1' ORDER BY created_at"
        ).fetchall()
        outcomes = [(r["outcome"], r["digest_revision_id"], r["coverage_basis"]) for r in rows]
        assert ("covered", None, "依据句") in outcomes
        assert ("absorbed", "rev1", None) in outcomes
        assert ("considered", None, None) in outcomes
    finally:
        conn.close()
