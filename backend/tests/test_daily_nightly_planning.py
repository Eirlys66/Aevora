"""夜间主题巩固 · 第 1 步规划（P2-C）：工具逻辑与名称占用/互斥校验。"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from app.db import connect, init_db
from app.services import daily_nightly_planning as planning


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


def _atomic(conn, pid="p1", did="d1", mid="m1", triage="pending", rev="r1",
            content="记忆内容", spoken="2026-11-01T00:00:00Z"):
    conn.execute(
        "INSERT INTO daily_atomic_memories(id,batch_id,item_ordinal,persona_id,"
        "conversation_id,status,current_revision_id,domain_id,spoken_at,unresolved,"
        "triage_status,created_at,updated_at) "
        "VALUES(?,NULL,NULL,?,NULL,'active',?,?,?,0,?,?,?)",
        (mid, pid, rev, did, spoken, triage, "now", "now"),
    )
    conn.execute(
        "INSERT INTO daily_atomic_memory_revisions(id,atomic_memory_id,persona_id,"
        "revision_no,state,content,content_sha256,event_date,event_date_precision,"
        "epistemic_status,cues_json,entities_json,importance,edit_origin,created_at) "
        "VALUES(?,?,?,1,'current',?,?,NULL,'unknown','reported','[]','[]',0.5,'distill','now')",
        (rev, mid, pid, content, "0" * 64),
    )


def _topic(conn, pid="p1", did="d1", tid="t1", name="既有主题"):
    conn.execute(
        "INSERT INTO daily_topics(id,persona_id,domain_id,name,normalized_name,status,origin,aliases_json,scope_desc,topic_embedding,created_at,updated_at) VALUES (?,?,?,?,?,'active','model','[]',NULL,NULL,'now','now')",
        (tid,pid,did,name,name,),
    )


def _run(conn, pid="p1", rid="run1", run_date="2026-11-21"):
    conn.execute(
        "INSERT INTO daily_nightly_runs(id,persona_id,run_date,status,reviewed_domains_json,"
        "created_at,updated_at) VALUES(?,?,?,'planning','[]','now','now')",
        (rid, pid, run_date),
    )


# ── 原始余弦 ──────────────────────────────────────────────────────


def test_raw_cosine_scale():
    assert planning._raw_cosine([1, 0], [1, 0]) == pytest.approx(1.0)
    assert planning._raw_cosine([1, 0], [-1, 0]) == pytest.approx(-1.0)
    assert planning._raw_cosine([1, 0], [0, 1]) == pytest.approx(0.0)


# ── inspect_domain：分页与排除 ────────────────────────────────────


def test_inspect_domain_returns_pending_and_excludes_planned(enabled_settings, tmp_path):
    db = tmp_path / "t.db"
    s = replace(enabled_settings, db_path=db)
    init_db(db)
    conn = connect(db)
    try:
        _persona(conn)
        _domain(conn)
        _atomic(conn, mid="m1", rev="r1")
        # standalone 只在近 14 天窗口内算材料（`cutoff = utcnow() - 14d`），日期必须
        # 相对当前取：写死 2026-11-20 时，跑到 12-04 就正好越界，用例会随真实日期漂移。
        _atomic(conn, mid="m2", rev="r2", triage="standalone",
                spoken=(datetime.now(UTC) - timedelta(days=13)).strftime("%Y-%m-%dT%H:%M:%SZ"))
        _topic(conn)
        out = planning.inspect_domain(s, "p1", "run1", "work")
        assert out["domain_id"] == "d1"
        mids = {m["atomic_memory_id"] for m in out["materials"]}
        assert "m1" in mids  # pending
        assert "m2" in mids  # 近 14 天 standalone
        assert len(out["existing_topics"]) == 1
        # 排除已计划（m1, r1）
        out2 = planning.inspect_domain(s, "p1", "run1", "work",
                                       exclude_planned={("m1", "r1")})
        mids2 = {m["atomic_memory_id"] for m in out2["materials"]}
        assert "m1" not in mids2
    finally:
        conn.close()


# ── save_domain_plan：互斥 + 名称转归 + keep_standalone ───────────


def test_save_domain_plan_rejects_duplicate_atomic(enabled_settings, tmp_path):
    db = tmp_path / "t.db"
    s = replace(enabled_settings, db_path=db)
    init_db(db)
    conn = connect(db)
    try:
        _persona(conn)
        _domain(conn)
        _atomic(conn, mid="m1", rev="r1")
        _run(conn)
        with pytest.raises(Exception, match="多个目标"):
            planning.save_domain_plan(
                s, "p1", "run1", "work",
                assign_to_existing=[{"topic_id": "t1", "atomic_ids": ["m1"]},
                                    {"topic_id": "t2", "atomic_ids": ["m1"]}],
            )
    finally:
        conn.close()


def test_save_domain_plan_converts_new_topic_to_existing_on_name_hit(enabled_settings, tmp_path):
    db = tmp_path / "t.db"
    s = replace(enabled_settings, db_path=db)
    init_db(db)
    conn = connect(db)
    try:
        _persona(conn)
        _domain(conn)
        _atomic(conn, mid="m1", rev="r1")
        _topic(conn, tid="t1", name="工作项目")
        _run(conn)
        planning.inspect_domain(s, "p1", "run1", "work")
        out = planning.save_domain_plan(
            s, "p1", "run1", "work",
            new_topics=[{"title": "工作项目", "atomic_ids": ["m1"]}],
        )
        # 名称命中同域已有主题 → 转 assign。
        rows = conn.execute(
            "SELECT action, target_topic_id FROM daily_nightly_plan_items WHERE run_id='run1'"
        ).fetchall()
        assert any(r["action"] == "assign_existing" and r["target_topic_id"] == "t1" for r in rows)
        # 该域 pending 已被纳入计划（计划单落库不直接改 triage，仍 pending，核算按计划算）。
        assert "saved_plan_items" in out
    finally:
        conn.close()


def test_save_domain_plan_keep_standalone_updates_triage(enabled_settings, tmp_path):
    db = tmp_path / "t.db"
    s = replace(enabled_settings, db_path=db)
    init_db(db)
    conn = connect(db)
    try:
        _persona(conn)
        _domain(conn)
        _topic(conn)
        _atomic(conn, mid="m1", rev="r1")
        _run(conn)
        planning.inspect_domain(s, "p1", "run1", "work")
        out = planning.save_domain_plan(s, "p1", "run1", "work", keep_standalone=["m1"])
        row = conn.execute(
            "SELECT triage_status, nightly_reviewed_revision_id FROM daily_atomic_memories WHERE id='m1'"
        ).fetchone()
        assert row["triage_status"] == "standalone"
        assert row["nightly_reviewed_revision_id"] == "r1"
    finally:
        conn.close()


# ── finish_nightly_planning ───────────────────────────────────────


def test_finish_nightly_planning_advances_status(enabled_settings, tmp_path):
    db = tmp_path / "t.db"
    s = replace(enabled_settings, db_path=db)
    init_db(db)
    conn = connect(db)
    try:
        _persona(conn)
        _domain(conn)
        _run(conn)
        out = planning.finish_nightly_planning(s, "p1", "run1", "done")
        assert out["status"] == "executing"
        row = conn.execute(
            "SELECT status, note FROM daily_nightly_runs WHERE id='run1'"
        ).fetchone()
        assert row["status"] == "executing"
        assert row["note"] == "done"
    finally:
        conn.close()


def test_save_domain_plan_blocks_new_topic_when_domain_below_6_atomics(enabled_settings, tmp_path):
    from app.errors import InvalidRequest
    db = tmp_path / "t.db"
    enabled_settings = replace(enabled_settings, db_path=db)
    init_db(db)
    conn = connect(db)
    try:
        with conn:
            conn.execute(
                "INSERT INTO daily_personas(id,label,ai_persona,user_persona,status,created_at,updated_at) "
                "VALUES ('p1','测试','','','active','now','now')"
            )
            conn.execute(
                "INSERT INTO daily_domains(id,persona_id,name,normalized_name,status,origin,created_at,updated_at) "
                "VALUES ('d_a','p1','域A','域a','active','human','now','now')"
            )
            conn.execute(
                "INSERT INTO daily_domains(id,persona_id,name,normalized_name,status,origin,created_at,updated_at) "
                "VALUES ('d_b','p1','域B','域b','active','human','now','now')"
            )
            for idx in range(6):
                conn.execute(
                    "INSERT INTO daily_atomic_memories(id,persona_id,status,domain_id,spoken_at,unresolved,triage_status,created_at,updated_at) "
                    "VALUES (?,'p1','active','d_a','now',0,'pending','now','now')",
                    (f"ma{idx}",),
                )
            conn.execute(
                "INSERT INTO daily_atomic_memories(id,persona_id,status,domain_id,spoken_at,unresolved,triage_status,created_at,updated_at) "
                "VALUES ('mb0','p1','active','d_b','now',0,'pending','now','now')"
            )
            conn.execute(
                "INSERT INTO daily_nightly_runs(id,persona_id,run_date,status,lease_token,reviewed_domains_json,created_at,updated_at) "
                "VALUES ('run1','p1','2026-11-25','planning','tok','[]','now','now')"
            )
    finally:
        conn.close()

    planning.inspect_domain(enabled_settings, "p1", "run1", "d_b")
    with pytest.raises(InvalidRequest, match="至少累计 6 条原子记忆"):
        planning.save_domain_plan(
            enabled_settings, "p1", "run1", "d_b",
            new_topics=[{"title": "新主题", "scope_desc": "描述", "atomic_ids": ["mb0"], "confirm_new": True}],
        )


def test_save_domain_plan_blocks_keep_standalone_below_6_atomics(enabled_settings, tmp_path):
    from app.errors import InvalidRequest
    db = tmp_path / "t.db"
    s = replace(enabled_settings, db_path=db)
    init_db(db)
    conn = connect(db)
    try:
        _persona(conn)
        _domain(conn)
        _atomic(conn, mid="m1", rev="r1")
        _run(conn)
        planning.inspect_domain(s, "p1", "run1", "work")
        with pytest.raises(InvalidRequest, match="至少累计 6 条原子记忆"):
            planning.save_domain_plan(s, "p1", "run1", "work", keep_standalone=["m1"])
        status = conn.execute("SELECT triage_status FROM daily_atomic_memories WHERE id='m1'").fetchone()[0]
        assert status == "pending"
    finally:
        conn.close()


def test_save_domain_plan_rechecks_6_atomics_in_commit_tx_after_embedding(enabled_settings, tmp_path, monkeypatch):
    from app.errors import InvalidRequest
    db = tmp_path / "t.db"
    s = replace(enabled_settings, db_path=db)
    init_db(db)
    conn = connect(db)
    try:
        _persona(conn)
        _domain(conn)
        for idx in range(6):
            _atomic(conn, mid=f"m{idx}", rev=f"r{idx}")
        _run(conn)
        planning.inspect_domain(s, "p1", "run1", "work")

        def archive_during_embed(*args, **kwargs):
            c2 = connect(db)
            try:
                with c2:
                    c2.execute("UPDATE daily_atomic_memories SET status='archived' WHERE id='m5'")
            finally:
                c2.close()
            return [[0.1, 0.2, 0.3]]

        monkeypatch.setattr(planning, "_embed_text", archive_during_embed)
        with pytest.raises(InvalidRequest, match="至少累计 6 条原子记忆"):
            planning.save_domain_plan(
                s, "p1", "run1", "work",
                new_topics=[{"title": "新主题", "scope_desc": "描述", "atomic_ids": ["m0", "m1"]}],
            )
        cnt = conn.execute("SELECT COUNT(*) FROM daily_nightly_plan_items WHERE run_id='run1'").fetchone()[0]
        assert cnt == 0
    finally:
        conn.close()


def test_plan_step1_filters_ineligible_domain_and_does_not_abort_on_invalid_request(enabled_settings, tmp_path, monkeypatch):
    db = tmp_path / "t.db"
    s = replace(enabled_settings, db_path=db)
    init_db(db)
    conn = connect(db)
    try:
        _persona(conn)
        with conn:
            conn.execute(
                "INSERT INTO daily_domains(id,persona_id,name,normalized_name,status,origin,created_at,updated_at) "
                "VALUES ('d_ok','p1','达标域','达标域','active','human','now','now')"
            )
            conn.execute(
                "INSERT INTO daily_domains(id,persona_id,name,normalized_name,status,origin,created_at,updated_at) "
                "VALUES ('d_low','p1','未达标域','未达标域','active','human','now','now')"
            )
            for idx in range(6):
                _atomic(conn, did="d_ok", mid=f"ok{idx}", rev=f"rok{idx}")
            _atomic(conn, did="d_low", mid="low0", rev="rlow0")
        _run(conn)
    finally:
        conn.close()

    calls = []
    def fake_req(profile, messages):
        calls.append(messages)
        step = len(calls)
        if step == 1:
            overview = json.loads(messages[1]["content"])
            assert [d["id"] for d in overview["domains"]] == ["d_ok"]
            assert [d["id"] for d in overview["deferred_domains"]] == ["d_low"]
            return '{"tool":"inspect_domain","arguments":{"domain":"d_low"}}'
        if step == 2:
            return '{"tool":"save_domain_plan","arguments":{"domain":"d_low","new_topics":[{"title":"非法","scope_desc":"","atomic_ids":["low0"],"confirm_new":true}]}}'
        if step == 3:
            last_tool_res = json.loads(messages[-1]["content"])
            assert "error" in last_tool_res
            return '{"tool":"finish_nightly_planning","arguments":{"note":"ok"}}'
        return '{"tool":"finish_nightly_planning","arguments":{"note":"ok"}}'

    monkeypatch.setattr(planning, "get_chat_profile", lambda st, r: {"model": "m", "base_url": "http://x"})
    monkeypatch.setattr(planning, "_request", fake_req)
    out = planning.plan_step1(s, "p1", "run1", "tok")
    assert out["note"] == "ok" and len(calls) == 3


def test_save_domain_plan_rejects_existing_topic_id_for_new_topic(enabled_settings, tmp_path):
    from app.errors import InvalidRequest
    db = tmp_path / "t.db"
    s = replace(enabled_settings, db_path=db)
    init_db(db)
    conn = connect(db)
    try:
        _persona(conn)
        with conn:
            conn.execute(
                "INSERT INTO daily_domains(id,persona_id,system_key,name,normalized_name,status,origin,created_at,updated_at) "
                "VALUES ('d_work','p1','work','工作','工作','active','human','now','now')"
            )
            conn.execute(
                "INSERT INTO daily_topics(id,persona_id,domain_id,name,normalized_name,status,origin,aliases_json,created_at,updated_at) "
                "VALUES ('topic_existing','p1','d_work','旧主题','旧主题','active','model','[]','now','now')"
            )
            for idx in range(6):
                _atomic(conn, did="d_work", mid=f"m{idx}", rev=f"r{idx}")
        _run(conn)
    finally:
        conn.close()

    planning.inspect_domain(s, "p1", "run1", "work")
    for confirm in (False, True):
        with pytest.raises(InvalidRequest, match="不能复用已有主题 ID"):
            planning.save_domain_plan(
                s, "p1", "run1", "work",
                new_topics=[{
                    "title": "新主题",
                    "scope_desc": "描述",
                    "atomic_ids": ["m0", "m1"],
                    "target_topic_id": "topic_existing",
                    "confirm_new": confirm,
                }],
            )

    conn = connect(db)
    try:
        cnt = conn.execute("SELECT COUNT(*) FROM daily_nightly_plan_items WHERE run_id='run1'").fetchone()[0]
        assert cnt == 0
    finally:
        conn.close()
