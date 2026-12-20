"""夜间主题巩固调度器（Phase 2 / P2-B）：切日、护栏、恢复、重试上限。"""

from __future__ import annotations

import sqlite3
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from app.db import connect, init_db
from app.services import daily_nightly as nightly


@pytest.fixture()
def enabled_settings(settings):
    return replace(settings, nightly_consolidation_enabled=True)


def _insert_persona(conn, persona_id="p1"):
    conn.execute(
        "INSERT INTO daily_personas(id,label,ai_persona,created_at,updated_at) "
        "VALUES(?,?,?,?,?)",
        (persona_id, "测试人格", "{}", "now", "now"),
    )


def _insert_domain(conn, persona_id="p1", system_key="work", name="工作", did="d1"):
    conn.execute(
        "INSERT INTO daily_domains(id,persona_id,system_key,name,normalized_name,"
        "scope,aliases_json,origin,status,is_fallback,created_at,updated_at) "
        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
        (did, persona_id, system_key, name, name, "", "[]", "model", "active", 0, "now", "now"),
    )


def _insert_pending_atomic(conn, persona_id="p1", did="d1", mid="m1"):
    conn.execute(
        "INSERT INTO daily_atomic_memories(id,batch_id,item_ordinal,persona_id,"
        "conversation_id,status,current_revision_id,domain_id,spoken_at,unresolved,"
        "triage_status,created_at,updated_at) "
        "VALUES(?,NULL,NULL,?,NULL,'active',NULL,?,?,0,'pending',?,?)",
        (mid, persona_id, did, "now", "now", "now"),
    )


# ── 切日 ──────────────────────────────────────────────────────────


def test_nightly_date_before_and_after_0500(monkeypatch, enabled_settings):
    # 固定本地时区为 UTC，便于精确控制"当前时刻"。
    enabled_settings = replace(enabled_settings, owner_timezone="UTC")

    class _FakeNow:
        def __init__(self, dt):
            self.dt = dt

    def _fake_now_local(settings):
        return datetime(2026, 11, 22, 4, 59, tzinfo=timezone.utc)

    monkeypatch.setattr(nightly, "_now_local", _fake_now_local)
    # 04:59 → 仍属前一日
    assert nightly._nightly_date(enabled_settings) == "2026-11-21"

    def _fake_now_local2(settings):
        return datetime(2026, 11, 22, 5, 0, tzinfo=timezone.utc)

    monkeypatch.setattr(nightly, "_now_local", _fake_now_local2)
    # 05:00 → 切到当日
    assert nightly._nightly_date(enabled_settings) == "2026-11-22"


# ── 新规划护栏 ────────────────────────────────────────────────────


def test_decide_new_run_zero_pending_skips(enabled_settings, tmp_path):
    db = tmp_path / "t.db"
    enabled_settings = replace(enabled_settings, db_path=db)
    init_db(db)
    conn = connect(db)
    try:
        _insert_persona(conn)
        decision = nightly._decide_new_run(enabled_settings, conn, "p1")
        assert decision["action"] == "skipped"
        assert decision["reason"] == "zero_pending"
        row = conn.execute(
            "SELECT status, note FROM daily_nightly_runs WHERE persona_id='p1'"
        ).fetchone()
        assert row is not None
        assert row["status"] == "skipped"
    finally:
        conn.close()


def test_decide_new_run_creates_planning_when_pending(enabled_settings, tmp_path):
    db = tmp_path / "t.db"
    enabled_settings = replace(enabled_settings, db_path=db)
    init_db(db)
    conn = connect(db)
    try:
        _insert_persona(conn)
        _insert_domain(conn)
        for idx in range(6):
            _insert_pending_atomic(conn, mid=f"m{idx}")
        decision = nightly._decide_new_run(enabled_settings, conn, "p1")
        assert decision["action"] == "planning"
        row = conn.execute(
            "SELECT status FROM daily_nightly_runs WHERE persona_id='p1'"
        ).fetchone()
        assert row["status"] == "planning"
    finally:
        conn.close()


def test_decide_new_run_reuses_existing(enabled_settings, tmp_path):
    db = tmp_path / "t.db"
    enabled_settings = replace(enabled_settings, db_path=db)
    init_db(db)
    conn = connect(db)
    try:
        _insert_persona(conn)
        _insert_domain(conn)
        for idx in range(6):
            _insert_pending_atomic(conn, mid=f"m{idx}")
        first = nightly._decide_new_run(enabled_settings, conn, "p1")
        second = nightly._decide_new_run(enabled_settings, conn, "p1")
        assert first["action"] == "planning"
        assert second["action"] == "existing"
        assert second["run_id"] == first["run_id"]
    finally:
        conn.close()


def test_decide_new_run_defers_on_recent_messages(enabled_settings, tmp_path):
    db = tmp_path / "t.db"
    enabled_settings = replace(enabled_settings, db_path=db)
    init_db(db)
    conn = connect(db)
    try:
        _insert_persona(conn)
        _insert_domain(conn)
        _insert_pending_atomic(conn)
        # 造一条 1 分钟前的新用户消息（经 turns 关联会话人格）。
        # 关闭外键：source_messages/turns 存在循环外键，测试构造时按生产顺序不便。
        conn.execute("PRAGMA foreign_keys=OFF")
        conn.execute(
            "INSERT INTO daily_conversations(id,persona_id,title,created_at,updated_at) "
            "VALUES('c1','p1','会话','now','now')"
        )
        recent = datetime.now(timezone.utc) - timedelta(minutes=1)
        ts = recent.strftime("%Y-%m-%dT%H:%M:%SZ")
        conn.execute(
            "INSERT INTO daily_turns(id,conversation_id,idempotency_key,request_digest,status,"
            "attempt_count,seq,user_message_id,created_at,updated_at) "
            "VALUES('turn1','c1','k1','d1','completed',1,1,'src1',?,?)",
            (ts, ts),
        )
        conn.execute(
            "INSERT INTO daily_source_messages(id,conversation_id,turn_id,content,"
            "attachments,origin,created_at) VALUES('src1','c1','turn1','hi','[]','chat_input',?)",
            (ts,),
        )
        conn.execute("PRAGMA foreign_keys=ON")
        decision = nightly._decide_new_run(enabled_settings, conn, "p1")
        assert decision["action"] == "deferred"
        assert decision["reason"] == "recent_messages"
    finally:
        conn.close()


# ── 恢复未终结任务与重试上限 ──────────────────────────────────────


def test_recover_unfinished_marks_exhausted(enabled_settings, tmp_path):
    db = tmp_path / "t.db"
    enabled_settings = replace(enabled_settings, db_path=db)
    init_db(db)
    conn = connect(db)
    try:
        _insert_persona(conn)
        _insert_domain(conn)
        # 一条 attempts=3 的历史 planned 计划单 + 一个历史 run。
        yesterday = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%d")
        conn.execute(
            "INSERT INTO daily_nightly_runs(id,persona_id,run_date,status,reviewed_domains_json,"
            "created_at,updated_at) VALUES('run1','p1',?,'planning','[]','now','now')",
            (yesterday,),
        )
        conn.execute(
            "INSERT INTO daily_nightly_plan_items(id,run_id,persona_id,domain_id,action,"
            "target_topic_id,atomic_refs_json,status,attempts,created_at,updated_at) "
            "VALUES('item1','run1','p1','d1','create_topic','t1','[]','planned',3,'now','now')"
        )
        summary = nightly._recover_unfinished(enabled_settings, "p1")
        assert summary["failed_out"] == 1
        row = conn.execute(
            "SELECT status, error_code FROM daily_nightly_plan_items WHERE id='item1'"
        ).fetchone()
        assert row["status"] == "failed"
        assert row["error_code"] == "retries_exhausted"
    finally:
        conn.close()


def test_recover_unfinished_keeps_retryable(enabled_settings, tmp_path):
    db = tmp_path / "t.db"
    enabled_settings = replace(enabled_settings, db_path=db)
    init_db(db)
    conn = connect(db)
    try:
        _insert_persona(conn)
        _insert_domain(conn)
        yesterday = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%d")
        conn.execute(
            "INSERT INTO daily_nightly_runs(id,persona_id,run_date,status,reviewed_domains_json,"
            "created_at,updated_at) VALUES('run1','p1',?,'planning','[]','now','now')",
            (yesterday,),
        )
        conn.execute(
            "INSERT INTO daily_nightly_plan_items(id,run_id,persona_id,domain_id,action,"
            "target_topic_id,atomic_refs_json,status,attempts,created_at,updated_at) "
            "VALUES('item1','run1','p1','d1','create_topic','t1','[]','planned',1,'now','now')"
        )
        summary = nightly._recover_unfinished(enabled_settings, "p1")
        assert summary["recovered_items"] == 1
        assert summary["failed_out"] == 0
        row = conn.execute(
            "SELECT status FROM daily_nightly_plan_items WHERE id='item1'"
        ).fetchone()
        # 恢复会真正续跑执行；未配模型时执行失败，但不应被标成 retries_exhausted。
        assert row["status"] in ("planned", "running", "artifact_ready", "failed")
        assert row["status"] != "failed" or conn.execute(
            "SELECT error_code FROM daily_nightly_plan_items WHERE id='item1'"
        ).fetchone()[0] != "retries_exhausted"
    finally:
        conn.close()


# ── run_nightly_round 开关 ─────────────────────────────────────────


def test_run_round_disabled(isolated_settings):
    assert nightly.run_nightly_round(isolated_settings)["enabled"] is False


def test_run_round_enabled_zero_pending(enabled_settings, tmp_path):
    db = tmp_path / "t.db"
    enabled_settings = replace(enabled_settings, db_path=db)
    init_db(db)
    conn = connect(db)
    try:
        _insert_persona(conn)
        conn.commit()
    finally:
        conn.close()
    summary = nightly.run_nightly_round(enabled_settings)
    assert summary["enabled"] is True
    assert summary["personas"] == 1
    assert summary["rounds"][0]["decision"]["action"] == "skipped"


def test_decide_new_run_requires_6_atomics_when_domain_has_no_topic(enabled_settings, tmp_path):
    db = tmp_path / "t.db"
    enabled_settings = replace(enabled_settings, db_path=db)
    init_db(db)
    conn = connect(db)
    try:
        _insert_persona(conn)
        _insert_domain(conn)
        for idx in range(5):
            _insert_pending_atomic(conn, mid=f"m{idx}")
        # 0 主题且只有 5 条原子记忆 -> skipped (below_initial_threshold)
        d1 = nightly._decide_new_run(enabled_settings, conn, "p1")
        assert d1["action"] == "skipped" and d1["reason"] == "below_initial_threshold"
        note = conn.execute("SELECT note FROM daily_nightly_runs WHERE id=?", (d1["run_id"],)).fetchone()[0]
        assert note == "below_initial_threshold"

        # 若域内已有 1 个活跃主题，即使只有 1 条 pending 也应触发
        with conn:
            conn.execute("DELETE FROM daily_nightly_runs")
            conn.execute(
                "INSERT INTO daily_topics (id,persona_id,domain_id,name,normalized_name,status,created_at,updated_at) VALUES ('tp1','p1','d1','已有主题','已有主题','active','2026-11-20T00:00:00Z','2026-11-20T00:00:00Z')"
            )
        d2 = nightly._decide_new_run(enabled_settings, conn, "p1")
        assert d2["action"] == "planning"
    finally:
        conn.close()


# ── 恢复熔断 ──────────────────────────────────────────────────────


def _insert_planning_run(conn, run_id="r1", persona_id="p1", status="planning",
                         fail_count=0):
    conn.execute(
        "INSERT INTO daily_nightly_runs(id,persona_id,run_date,status,fail_count,"
        "created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
        (run_id, persona_id, "2026-11-28", status, fail_count, "now", "now"),
    )


def test_resume_breaker_marks_failed_after_three_failures(
    monkeypatch, enabled_settings, tmp_path,
):
    """连续 3 次恢复失败 → run 标记 failed，之后不再自动续跑。"""
    db = tmp_path / "t.db"
    enabled_settings = replace(enabled_settings, db_path=db)
    init_db(db)
    conn = connect(db)
    _insert_persona(conn)
    _insert_planning_run(conn)
    conn.commit()
    conn.close()

    def _boom(settings, persona_id, run_id, token):
        raise RuntimeError("夜间规划模型不可达")

    monkeypatch.setattr(nightly, "_plan_step1", _boom)
    for i in range(1, 4):
        summary = nightly._recover_unfinished(enabled_settings, "p1")
        row = connect(db).execute(
            "SELECT status, fail_count FROM daily_nightly_runs WHERE id='r1'"
        ).fetchone()
        if i < 3:
            assert (row["status"], row["fail_count"]) == ("planning", i)
        else:
            assert (row["status"], row["fail_count"]) == ("failed", 3)
            assert summary.get("breaker_failed") == 1
    # 熔断后：终态 run 不再进入恢复列表，不再烧模型调用。
    summary = nightly._recover_unfinished(enabled_settings, "p1")
    assert summary["retried"] == 0


def test_resume_success_resets_fail_count(monkeypatch, enabled_settings, tmp_path):
    """恢复成功 → fail_count 清零，不误伤下轮。"""
    db = tmp_path / "t.db"
    enabled_settings = replace(enabled_settings, db_path=db)
    init_db(db)
    conn = connect(db)
    _insert_persona(conn)
    _insert_planning_run(conn, fail_count=2)
    conn.commit()
    conn.close()

    monkeypatch.setattr(nightly, "_plan_step1", lambda *a, **k: None)
    monkeypatch.setattr(nightly, "_execute_step2", lambda *a, **k: None)
    monkeypatch.setattr(nightly, "_settle_run", lambda *a, **k: None)

    summary = nightly._recover_unfinished(enabled_settings, "p1")
    assert summary["retried"] == 1
    row = connect(db).execute(
        "SELECT fail_count FROM daily_nightly_runs WHERE id='r1'"
    ).fetchone()
    assert row["fail_count"] == 0


def test_round_attempts_once_and_isolates_personas(monkeypatch, enabled_settings, tmp_path):
    enabled_settings = replace(enabled_settings, db_path=tmp_path / "round.db")
    init_db(enabled_settings.db_path)
    conn = connect(enabled_settings.db_path)
    for pid in ('p1', 'p2'):
        _insert_persona(conn, pid)
        _insert_planning_run(conn, run_id='r' + pid, persona_id=pid, fail_count=0 if pid == 'p1' else 2)
    conn.close()
    monkeypatch.setattr(nightly, '_nightly_date', lambda _: '2026-11-28')
    monkeypatch.setattr(nightly, '_now_local', lambda _: datetime(2026, 11, 28, 12, tzinfo=timezone.utc))
    calls = []
    def plan(settings, pid, *args):
        calls.append(pid)
        if pid == 'p1':
            raise RuntimeError('synthetic planning failure')
    monkeypatch.setattr(nightly, '_plan_step1', plan)
    monkeypatch.setattr(nightly, '_execute_step2', lambda *args: {})
    for i in range(1, 4):
        result = nightly.run_nightly_round(enabled_settings)
        assert result['personas'] == 2
        assert calls.count('p1') == i
        conn = connect(enabled_settings.db_path)
        row = conn.execute("SELECT status,fail_count FROM daily_nightly_runs WHERE id='rp1'").fetchone()
        assert tuple(row) == ('failed' if i == 3 else 'planning', i)
        assert tuple(conn.execute("SELECT status,fail_count FROM daily_nightly_runs WHERE id='rp2'").fetchone()) == ('completed', 0)
        conn.close()
    nightly.run_nightly_round(enabled_settings)
    assert calls == ['p1', 'p2', 'p1', 'p1']


def test_new_run_failure_is_counted_and_does_not_stop_next_persona(monkeypatch, enabled_settings, tmp_path):
    enabled_settings = replace(enabled_settings, db_path=tmp_path / 'new-round.db')
    init_db(enabled_settings.db_path)
    conn = connect(enabled_settings.db_path)
    for pid in ('p1', 'p2'):
        _insert_persona(conn, pid)
        _insert_domain(conn, persona_id=pid, did=pid + 'domain')
        for i in range(6):
            _insert_pending_atomic(conn, persona_id=pid, did=pid + 'domain', mid=f'{pid}-{i}')
    conn.close()
    monkeypatch.setattr(nightly, '_now_local', lambda _: datetime(2026, 11, 28, 12, tzinfo=timezone.utc))
    calls = []
    def plan(settings, pid, *args):
        calls.append(pid)
        if pid == 'p1': raise RuntimeError('synthetic failure')
    monkeypatch.setattr(nightly, '_plan_step1', plan)
    monkeypatch.setattr(nightly, '_execute_step2', lambda *args: {})
    for i in (1, 2):
        nightly.run_nightly_round(enabled_settings)
        conn = connect(enabled_settings.db_path)
        assert conn.execute("SELECT fail_count FROM daily_nightly_runs WHERE persona_id='p1'").fetchone()[0] == i
        conn.close()
    assert calls == ['p1', 'p2', 'p1']
