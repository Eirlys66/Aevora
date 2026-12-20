"""Tests for nightly cognition introspection funnel, no-distill guard, and T3 dual-path recall."""
from __future__ import annotations
from dataclasses import replace

import hashlib
import json
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from app.clock import utcnow_iso
from app.config import Settings
from app.db import connect, init_db, tx
from app.services import (
    daily_background_settings,
    daily_cognition_introspect,
    daily_distillation,
    daily_domains,
    daily_recall_context,
    daily_recall_index,
    daily_recall_retrieval,
    daily_self_awareness,
    daily_tool_dispatch,
)


FIXED_NOW = datetime(2026, 12, 19, 6, 0, tzinfo=timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _setup_world(settings, tmp_path, *, now: datetime | None = None):
    settings = replace(settings, db_path=tmp_path / 'introspect.db')
    init_db(settings.db_path)
    conn = connect(settings.db_path)
    anchor = now or FIXED_NOW
    now_iso = _iso(anchor)
    old_ts = _iso(anchor - timedelta(hours=2))
    try:
        with tx(conn):
            conn.execute(
                "INSERT INTO daily_personas (id, label, ai_persona, status, created_at, updated_at) "
                "VALUES ('p1', 'Fixture A', '测试身份甲', 'active', ?, ?)",
                (now_iso, now_iso),
            )
            conn.execute(
                "INSERT INTO daily_conversations (id, persona_id, title, created_at, updated_at) "
                "VALUES ('c1', 'p1', '日常', ?, ?)",
                (now_iso, now_iso),
            )
            mood_id, work_id = "dom_mood", "dom_work"
            conn.execute(
                "INSERT INTO daily_domains (id,persona_id,name,normalized_name,scope,aliases_json,system_key,status,created_at,updated_at) "
                "VALUES ('dom_mood','p1','心境与自我','心境与自我','心境','[]','mood','active',?,?), "
                "('dom_work','p1','工作与项目','工作与项目','工作','[]','work','active',?,?)",
                (now_iso, now_iso, now_iso, now_iso),
            )

            # Seed two adjacent user turns (seq 1 & 2) from 2 hours ago
            for seq, tid, uid, aid, utxt, atxt in [
                (1, "t1", "u1", "a1", "其实我有时候怕太依赖你会给你压力", "你不用收着，我愿意接住你。"),
                (2, "t2", "u2", "a2", "那我们约定好，累了就直说好不好", "好，我们都不硬撑。"),
            ]:
                conn.execute(
                    "INSERT INTO daily_turns (id,conversation_id,idempotency_key,request_digest,status,seq,user_message_id,assistant_message_id,turn_kind,created_at,updated_at) "
                    "VALUES (?,?,?,?,'completed',?,?,NULL,'user',?,?)",
                    (tid, "c1", f"k{seq}", f"d{seq}", seq, uid, old_ts, old_ts),
                )
                conn.execute(
                    "INSERT INTO daily_source_messages (id,conversation_id,turn_id,content,created_at) VALUES (?,?,?,?,?)",
                    (uid, "c1", tid, utxt, old_ts),
                )
                conn.execute(
                    "INSERT INTO daily_messages (id,conversation_id,turn_id,role,content,source_kind,created_at) VALUES (?,?,?,'assistant',?,'model_output',?)",
                    (aid, "c1", tid, atxt, old_ts),
                )
                conn.execute("UPDATE daily_turns SET assistant_message_id=? WHERE id=?", (aid, tid))

            # Seed one mood atomic memory pointing to u1/u2, and one work atomic memory
            for mid, rid, did, body, src_uid in [
                ("am_mood", "ar_mood", mood_id, "两人约定累了就直说不硬撑", "u1"),
                ("am_work", "ar_work", work_id, "修完了接口超时问题", "u2"),
            ]:
                sha = hashlib.sha256(body.encode()).hexdigest()
                conn.execute(
                    "INSERT INTO daily_atomic_memories (id,persona_id,conversation_id,status,current_revision_id,domain_id,spoken_at,created_at,updated_at) "
                    "VALUES (?,?,?,'active',?,?,?,?,?)",
                    (mid, "p1", "c1", rid, did, old_ts, old_ts, old_ts),
                )
                conn.execute(
                    "INSERT INTO daily_atomic_memory_revisions (id,atomic_memory_id,persona_id,revision_no,state,content,content_sha256,created_at) "
                    "VALUES (?,?,?,1,'current',?,?,?)",
                    (rid, mid, "p1", body, sha, old_ts),
                )
                src_sha = hashlib.sha256(b"src").hexdigest()
                conn.execute(
                    "INSERT INTO daily_atomic_memory_sources (atomic_memory_id,revision_id,persona_id,ordinal,source_user_message_id,source_content_sha256,created_at) "
                    "VALUES (?,?,?,0,?,?,?)",
                    (mid, rid, "p1", src_uid, src_sha, old_ts),
                )
    finally:
        conn.close()
    return settings


def test_background_setting_defaults_off_and_toggles(settings, tmp_path):
    settings = _setup_world(settings, tmp_path)
    assert daily_background_settings.get(settings)["cognition_introspect_enabled"] is False
    updated = daily_background_settings.update(settings, {"cognition_introspect_enabled": True})
    assert updated["cognition_introspect_enabled"] is True


def test_introspect_funnel_screens_only_mood_bond_and_skips_when_zero(settings, tmp_path, monkeypatch):
    settings = _setup_world(settings, tmp_path)
    monkeypatch.setattr(
        daily_cognition_introspect, "get_chat_profile",
        lambda s, role="cognition_processing": {"model": "fake", "base_url": "http://x", "api_key": "k"},
    )
    seen_prompts = []

    def fake_gatekeeper(profile, messages):
        seen_prompts.append(messages[1]["content"])
        return {"content": json.dumps({"selected_quote_ids": [], "reason_brief": "无新增量"})}

    res = daily_cognition_introspect.screen_and_introspect_persona(
        settings, "p1", now=FIXED_NOW, request_model=fake_gatekeeper,
    )
    assert res["status"] == "skipped"
    assert res["candidate_atoms"] == 1  # only mood atom, work atom excluded
    assert len(seen_prompts) == 1
    assert "其实我有时候怕太依赖你会给你压力" in seen_prompts[0]

    # Second run sees 0 unscreened atoms (cursor prevents duplicates)
    res2 = daily_cognition_introspect.screen_and_introspect_persona(
        settings, "p1", trigger_source="manual", now=FIXED_NOW, request_model=fake_gatekeeper,
    )
    assert res2["status"] == "skipped"
    assert res2["reason"] == "no_new_atoms"
    assert len(seen_prompts) == 1


def test_introspect_dispatch_real_source_tracing_and_no_distill(settings, tmp_path, monkeypatch):
    settings = _setup_world(settings, tmp_path)
    monkeypatch.setattr(
        daily_cognition_introspect, "get_chat_profile",
        lambda s, role="cognition_processing": {"model": "fake", "base_url": "http://x", "api_key": "k"},
    )
    captured = {}

    def fake_gatekeeper(profile, messages):
        return {"content": json.dumps({"selected_quote_ids": ["Q1"], "reason_brief": "关系边界约定"})}

    def fake_turn(s, cid, prompt_text, idem_key, wake_meta):
        captured["wake_meta"] = wake_meta
        # Simulate persisting the cognition_introspect turn and calling save_cognition inside it
        conn = connect(s.db_path)
        now = _iso(FIXED_NOW)
        try:
            with tx(conn):
                conn.execute(
                    "INSERT INTO daily_turns (id,conversation_id,idempotency_key,request_digest,status,seq,user_message_id,assistant_message_id,turn_kind,wake_meta_json,created_at,updated_at) "
                    "VALUES ('t_intro',?,?, 'dig', 'completed', 3, 'u_intro', NULL, 'cognition_introspect', ?, ?, ?)",
                    (cid, idem_key, json.dumps(wake_meta, ensure_ascii=False), now, now),
                )
                conn.execute(
                    "INSERT INTO daily_source_messages (id,conversation_id,turn_id,content,created_at) VALUES ('u_intro',?,'t_intro',?,?)",
                    (cid, prompt_text, now),
                )
                conn.execute(
                    "INSERT INTO daily_messages (id,conversation_id,turn_id,role,content,source_kind,created_at) VALUES ('a_intro',?,'t_intro','assistant','今晚我想明白了，我们约定不硬撑。','model_output',?)",
                    (cid, now),
                )
                conn.execute("UPDATE daily_turns SET assistant_message_id='a_intro' WHERE id='t_intro'")
        finally:
            conn.close()

        tool_out = json.loads(daily_tool_dispatch._run_memory_tool(
            s, "p1", cid, "t_intro", 1,
            {
                "id": "call_1",
                "function": {
                    "name": "save_cognition",
                    "arguments": json.dumps({
                        "operation": "create",
                        "title": "彼此不硬撑的边界",
                        "body": "我意识到真正安稳的关系是允许彼此说累，而不是默默扛着。",
                        "quote_refs": [1],
                    }, ensure_ascii=False),
                },
            },
            set(), set(), set(), *[{"used": 0} for _ in range(4)],
        ))
        assert tool_out["ok"] is True
        captured["t3_id"] = tool_out["result"]["self_awareness_id"]
        return {"turn": {"id": "t_intro"}}

    res = daily_cognition_introspect.screen_and_introspect_persona(
        settings, "p1", now=FIXED_NOW, request_model=fake_gatekeeper, run_introspect_turn=fake_turn,
    )
    assert res["status"] == "completed"
    assert res["turn_id"] == "t_intro"

    conn = connect(settings.db_path)
    try:
        # 1. T3 source points to real daytime user message u1 (NOT u_intro!)
        chat_src = conn.execute(
            "SELECT source_user_message_id FROM daily_self_awareness_chat_sources WHERE self_awareness_id=?",
            (captured["t3_id"],),
        ).fetchone()
        assert chat_src is not None and chat_src["source_user_message_id"] == "u1"

        # 2. T3 atomic source links to am_mood
        atom_src = conn.execute(
            "SELECT atomic_memory_id FROM daily_self_awareness_atomic_sources WHERE self_awareness_id=?",
            (captured["t3_id"],),
        ).fetchone()
        assert atom_src is not None and atom_src["atomic_memory_id"] == "am_mood"

        # 3. Distillation payload strictly filters out cognition_introspect turns
        tl = daily_distillation._timeline(conn, "c1")
        assert any(item["message_id"] == "a_intro" and item["turn_kind"] == "cognition_introspect" for item in tl)
        payload = daily_distillation._distill_payload(tl, with_time=True)
        sent_ids = {m["message_id"] for m in payload["messages"]}
        assert "a_intro" not in sent_ids
        assert "u_intro" not in sent_ids
        assert "u1" in sent_ids

        # 4. T3 is automatically enqueued for recall indexing & visible in load_snapshot
        job = conn.execute(
            "SELECT source_kind, entity_id FROM daily_recall_index_jobs WHERE source_kind='self_awareness' AND entity_id=?",
            (captured["t3_id"],),
        ).fetchone()
        assert job is not None
        snap = daily_recall_retrieval.load_snapshot(conn, settings, persona_id="p1")
        cog_sources = [s for s in snap["sources"] if s["source_kind"] == "self_awareness"]
        assert len(cog_sources) == 1 and cog_sources[0]["entity_id"] == captured["t3_id"]

        # 5. Recall context renders T3 in dedicated 【相关的自我认知（T3）】 section
        cand = {
            "key": ("self_awareness", captured["t3_id"], cog_sources[0]["revision_id"], 1),
            "source": cog_sources[0],
            "paragraph_no": 1,
            "content": cog_sources[0]["body"],
            "score": 0.9,
        }
        injected = daily_recall_context.build_injection(settings, "p1", [cand], threshold=0.1)
        assert "【相关的自我认知（T3）】" in injected["context"]
        assert "彼此不硬撑的边界" in injected["context"]
    finally:
        conn.close()


def test_more_than_12_groups_only_stamps_screened_batch_and_leaves_13th_for_next(settings, tmp_path, monkeypatch):
    settings = _setup_world(settings, tmp_path)
    conn = connect(settings.db_path)
    old_ts = _iso(FIXED_NOW - timedelta(hours=3))
    try:
        with tx(conn):
            # Add 12 more non-adjacent turns (seq 10, 12, 14, ..., 32) -> total 13 groups with am_mood
            for idx in range(12):
                seq = 10 + idx * 2
                tid, uid, aid = f"tx_{idx}", f"ux_{idx}", f"ax_{idx}"
                mid, rid = f"amx_{idx}", f"arx_{idx}"
                body = f"第{idx+2}段心境原子记忆内容"
                sha = hashlib.sha256(body.encode()).hexdigest()
                conn.execute(
                    "INSERT INTO daily_turns (id,conversation_id,idempotency_key,request_digest,status,seq,user_message_id,assistant_message_id,turn_kind,created_at,updated_at) "
                    "VALUES (?,?,?,?,'completed',?,?,NULL,'user',?,?)",
                    (tid, "c1", f"kx_{idx}", f"dx_{idx}", seq, uid, old_ts, old_ts),
                )
                conn.execute(
                    "INSERT INTO daily_source_messages (id,conversation_id,turn_id,content,created_at) VALUES (?,?,?,?,?)",
                    (uid, "c1", tid, f"这是第{idx+2}段独立的心里话", old_ts),
                )
                conn.execute(
                    "INSERT INTO daily_messages (id,conversation_id,turn_id,role,content,source_kind,created_at) VALUES (?,?,?,'assistant',?,'model_output',?)",
                    (aid, "c1", tid, f"回应第{idx+2}段", old_ts),
                )
                conn.execute("UPDATE daily_turns SET assistant_message_id=? WHERE id=?", (aid, tid))
                conn.execute(
                    "INSERT INTO daily_atomic_memories (id,persona_id,conversation_id,status,current_revision_id,domain_id,spoken_at,created_at,updated_at) "
                    "VALUES (?,?,?,'active',?,'dom_mood',?,?,?)",
                    (mid, "p1", "c1", rid, old_ts, old_ts, old_ts),
                )
                conn.execute(
                    "INSERT INTO daily_atomic_memory_revisions (id,atomic_memory_id,persona_id,revision_no,state,content,content_sha256,created_at) "
                    "VALUES (?,?,?,1,'current',?,?,?)",
                    (rid, mid, "p1", body, sha, old_ts),
                )
                conn.execute(
                    "INSERT INTO daily_atomic_memory_sources (atomic_memory_id,revision_id,persona_id,ordinal,source_user_message_id,source_content_sha256,created_at) "
                    "VALUES (?,?,?,0,?,?,?)",
                    (mid, rid, "p1", uid, hashlib.sha256(b"s").hexdigest(), old_ts),
                )
    finally:
        conn.close()

    monkeypatch.setattr(
        daily_cognition_introspect, "get_chat_profile",
        lambda s, role="cognition_processing": {"model": "fake", "base_url": "http://x", "api_key": "k"},
    )
    fake_gate = lambda profile, messages: {"content": json.dumps({"selected_quote_ids": [], "reason_brief": "跳过"})}

    # First batch screens 12 groups; 13th must remain unscreened
    r1 = daily_cognition_introspect.screen_and_introspect_persona(
        settings, "p1", trigger_source="manual", now=FIXED_NOW, request_model=fake_gate,
    )
    assert r1["candidate_atoms"] == 12
    conn = connect(settings.db_path)
    try:
        remaining = daily_cognition_introspect._collect_unscreened_atoms(conn, "p1")
        assert len(remaining) == 1
    finally:
        conn.close()

    # Second batch picks up the 13th group cleanly
    r2 = daily_cognition_introspect.screen_and_introspect_persona(
        settings, "p1", trigger_source="manual", now=FIXED_NOW, request_model=fake_gate,
    )
    assert r2["candidate_atoms"] == 1


def test_nightly_daily_gate_prevents_daytime_rescreening_and_concurrency_recovery(settings, tmp_path, monkeypatch):
    settings = _setup_world(settings, tmp_path)
    monkeypatch.setattr(
        daily_cognition_introspect, "get_chat_profile",
        lambda s, role="cognition_processing": {"model": "fake", "base_url": "http://x", "api_key": "k"},
    )
    calls = []

    def fake_gate(profile, messages):
        calls.append(1)
        return {"content": json.dumps({"selected_quote_ids": [], "reason_brief": "无增量"})}

    r1 = daily_cognition_introspect.screen_and_introspect_persona(
        settings, "p1", trigger_source="nightly", now=FIXED_NOW, request_model=fake_gate,
    )
    assert r1["status"] == "skipped"
    assert len(calls) == 1

    # Second automatic nightly call on the same day must be gated without inserting extra rows
    r2 = daily_cognition_introspect.screen_and_introspect_persona(
        settings, "p1", trigger_source="nightly", now=FIXED_NOW, request_model=fake_gate,
    )
    assert r2["status"] == "already_ran_today"
    assert len(calls) == 1

    # Concurrency guard & stale recovery
    conn = connect(settings.db_path)
    now_iso = _iso(FIXED_NOW)
    stale_iso = _iso(FIXED_NOW - timedelta(minutes=30))
    try:
        with tx(conn):
            conn.execute(
                "INSERT INTO daily_cognition_introspect_runs "
                "(id,persona_id,run_date,trigger_source,status,candidate_atom_count,created_at,updated_at) "
                "VALUES ('run_live','p1','2026-12-19','manual','screening',1,?,?)",
                (now_iso, now_iso),
            )
    finally:
        conn.close()
    r_busy = daily_cognition_introspect.screen_and_introspect_persona(
        settings, "p1", trigger_source="manual", now=FIXED_NOW, request_model=fake_gate,
    )
    assert r_busy["status"] == "already_running"

    # Make it stale and add a stale waking run -> recover_unfinished_runs handles both
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conn.execute("UPDATE daily_cognition_introspect_runs SET updated_at=? WHERE id='run_live'", (stale_iso,))
            conn.execute(
                "INSERT INTO daily_cognition_introspect_runs "
                "(id,persona_id,run_date,trigger_source,status,candidate_atom_count,conversation_id,created_at,updated_at) "
                "VALUES ('run_wake','p1','2026-12-19','manual','waking',1,'c1',?,?)",
                (stale_iso, stale_iso),
            )
    finally:
        conn.close()
    rec = daily_cognition_introspect.recover_unfinished_runs(settings, persona_id="p1", now=FIXED_NOW)
    assert rec["recovered_screening"] == 1
    assert rec["requeued_deferred"] == 1


def test_invalid_quote_refs_rejected_strictly(settings, tmp_path):
    settings = _setup_world(settings, tmp_path)
    conn = connect(settings.db_path)
    now = _iso(FIXED_NOW)
    wake_meta = {
        "turn_kind": "cognition_introspect",
        "run_id": "run_q",
        "quotes": [{"quote_no": 1, "atomic_memory_ids": ["am_mood"], "source_user_message_ids": ["u1"]}],
    }
    try:
        with tx(conn):
            conn.execute(
                "INSERT INTO daily_turns (id,conversation_id,idempotency_key,request_digest,status,seq,user_message_id,assistant_message_id,turn_kind,wake_meta_json,created_at,updated_at) "
                "VALUES ('t_q','c1','kq','dq','pending',9,'u_q',NULL,'cognition_introspect',?,?,?)",
                (json.dumps(wake_meta, ensure_ascii=False), now, now),
            )
            conn.execute(
                "INSERT INTO daily_source_messages (id,conversation_id,turn_id,content,created_at) VALUES ('u_q','c1','t_q','intro',?)",
                (now,),
            )
    finally:
        conn.close()

    out = json.loads(daily_tool_dispatch._run_memory_tool(
        settings, "p1", "c1", "t_q", 1,
        {
            "id": "call_bad_ref",
            "function": {
                "name": "save_cognition",
                "arguments": json.dumps({
                    "operation": "create",
                    "title": "测试错误引用",
                    "body": "内容",
                    "quote_refs": [9],
                }, ensure_ascii=False),
            },
        },
        set(), set(), set(), *[{"used": 0} for _ in range(4)],
    ))
    assert out["ok"] is False
    assert "quote_refs" in out["error"]


def test_legacy_t3_backfill_builds_real_fts_index_and_recalls(settings, tmp_path):
    settings = _setup_world(settings, tmp_path)
    item = daily_self_awareness.create_chat_self_awareness(
        settings, "p1", "雨夜守望的习惯", "我发现自己总是在雨夜里变得更安静，也更愿意倾听。", "u1", "idem_t3_fts",
    )
    # Simulate legacy pre-v143 T3 by clearing its index job, then running backfill + real index worker
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conn.execute("DELETE FROM daily_recall_index_jobs WHERE entity_id=?", (item["id"],))
    finally:
        conn.close()

    added = daily_recall_index.backfill_missing_self_awareness(settings)
    assert added == 1
    step = daily_recall_index.run_index_round(settings)
    assert step["succeeded"] >= 1

    # Real dual-path retrieval finds the T3 via FTS keyword match
    conn = connect(settings.db_path)
    try:
        snap = daily_recall_retrieval.load_snapshot(conn, settings, persona_id="p1")
    finally:
        conn.close()
    found = daily_recall_retrieval.retrieve(
        settings, persona_id="p1", query="雨夜安静倾听", sources=snap["sources"],
    )
    assert any(
        c["source"]["source_kind"] == "self_awareness" and c["source"]["entity_id"] == item["id"]
        for c in found["keyword"]
    )


def test_t3_index_drop_then_reactivate_reindexes_and_recalls_via_worker(settings, tmp_path):
    settings = _setup_world(settings, tmp_path)
    item = daily_self_awareness.create_chat_self_awareness(
        settings, "p1", "冬夜留灯的习惯", "我习惯在冬夜里留一盏黄铜小灯，等对方回家。", "u1", "idem_t3_reactivate",
    )
    # 1. Initial index build via real worker round -> FTS retrieval hits
    r1 = daily_recall_index.run_index_round(settings)
    assert r1["succeeded"] >= 1
    conn = connect(settings.db_path)
    try:
        snap1 = daily_recall_retrieval.load_snapshot(conn, settings, persona_id="p1")
    finally:
        conn.close()
    found1 = daily_recall_retrieval.retrieve(settings, persona_id="p1", query="冬夜黄铜小灯", sources=snap1["sources"])
    assert any(c["source"]["entity_id"] == item["id"] for c in found1["keyword"])

    # 2. Transition T3 to dormant -> drops active passages & FTS rows, and retrieval no longer hits
    daily_self_awareness.set_self_awareness_status(settings, item["id"], "p1", "inactive")
    conn = connect(settings.db_path)
    try:
        active_passages = conn.execute(
            "SELECT COUNT(*) FROM daily_recall_passages WHERE source_kind='self_awareness' AND entity_id=? AND state='active'",
            (item["id"],),
        ).fetchone()[0]
        fts_rows = conn.execute(
            "SELECT COUNT(*) FROM daily_recall_fts WHERE source_kind='self_awareness' AND entity_id=?",
            (item["id"],),
        ).fetchone()[0]
        assert active_passages == 0
        assert fts_rows == 0
        snap2 = daily_recall_retrieval.load_snapshot(conn, settings, persona_id="p1")
    finally:
        conn.close()
    found2 = daily_recall_retrieval.retrieve(settings, persona_id="p1", query="冬夜黄铜小灯", sources=snap2["sources"])
    assert not any(c["source"]["entity_id"] == item["id"] for c in found2["keyword"])

    # 3. Restore T3 to active -> must re-activate succeeded job with bumped generation
    daily_self_awareness.set_self_awareness_status(settings, item["id"], "p1", "active")
    conn = connect(settings.db_path)
    try:
        job_id = conn.execute(
            "SELECT id FROM daily_recall_index_jobs WHERE source_kind='self_awareness' AND entity_id=?",
            (item["id"],),
        ).fetchone()["id"]
        job_row = conn.execute("SELECT status, generation FROM daily_recall_index_jobs WHERE id=?", (job_id,)).fetchone()
        assert job_row["status"] == "pending"
        assert int(job_row["generation"]) >= 2
    finally:
        conn.close()

    # 4. Worker executes re-activated job -> FTS retrieval hits again
    r2 = daily_recall_index.run_index_round(settings)
    assert r2["succeeded"] >= 1
    conn = connect(settings.db_path)
    try:
        snap3 = daily_recall_retrieval.load_snapshot(conn, settings, persona_id="p1")
    finally:
        conn.close()
    found3 = daily_recall_retrieval.retrieve(settings, persona_id="p1", query="冬夜黄铜小灯", sources=snap3["sources"])
    assert any(c["source"]["entity_id"] == item["id"] for c in found3["keyword"])


def test_nightly_05_00_cutoff_across_midnight_and_five_am(settings, tmp_path, monkeypatch):
    from zoneinfo import ZoneInfo
    tz = ZoneInfo(settings.owner_timezone)
    # 23:30 on Dec 18 -> consolidation date 2026-12-18
    t_2330 = datetime(2026, 12, 18, 23, 30, tzinfo=tz).astimezone(timezone.utc)
    settings = _setup_world(settings, tmp_path, now=t_2330)
    monkeypatch.setattr(
        daily_cognition_introspect, "get_chat_profile",
        lambda s, role="cognition_processing": {"model": "fake", "base_url": "http://x", "api_key": "k"},
    )
    fake_gate = lambda profile, messages: {"content": json.dumps({"selected_quote_ids": [], "reason_brief": "无增量"})}
    r1 = daily_cognition_introspect.screen_and_introspect_persona(
        settings, "p1", trigger_source="nightly", now=t_2330, request_model=fake_gate,
    )
    assert r1["status"] == "skipped"

    # Cross midnight: 02:00 on Dec 19 is STILL consolidation date 2026-12-18 -> gated
    t_0200 = datetime(2026, 12, 19, 2, 0, tzinfo=tz).astimezone(timezone.utc)
    r2 = daily_cognition_introspect.screen_and_introspect_persona(
        settings, "p1", trigger_source="nightly", now=t_0200, request_model=fake_gate,
    )
    assert r2["status"] == "already_ran_today"
    assert r2["run_date"] == "2026-12-18"

    # Just before 05:00: 04:55 on Dec 19 is STILL 2026-12-18 -> gated
    t_0455 = datetime(2026, 12, 19, 4, 55, tzinfo=tz).astimezone(timezone.utc)
    r3 = daily_cognition_introspect.screen_and_introspect_persona(
        settings, "p1", trigger_source="nightly", now=t_0455, request_model=fake_gate,
    )
    assert r3["status"] == "already_ran_today"

    # Cross 05:00: 05:05 on Dec 19 rolls to 2026-12-19 -> allowed to run new nightly pass
    t_0505 = datetime(2026, 12, 19, 5, 5, tzinfo=tz).astimezone(timezone.utc)
    r4 = daily_cognition_introspect.screen_and_introspect_persona(
        settings, "p1", trigger_source="nightly", now=t_0505, request_model=fake_gate,
    )
    assert r4["status"] == "skipped"
    assert r4["reason"] == "no_new_atoms"


def test_stale_screening_late_writeback_fenced_and_wake_retries_backoff_to_failed(settings, tmp_path, monkeypatch):
    settings = _setup_world(settings, tmp_path)
    monkeypatch.setattr(
        daily_cognition_introspect, "get_chat_profile",
        lambda s, role="cognition_processing": {"model": "fake", "base_url": "http://x", "api_key": "k"},
    )

    # Part A: Late screening writeback after timeout recovery must abort without stamping atoms
    def slow_gatekeeper_interrupted(profile, messages):
        conn = connect(settings.db_path)
        try:
            with tx(conn):
                conn.execute(
                    "UPDATE daily_cognition_introspect_runs SET status='failed', reason='interrupted_during_screening' "
                    "WHERE persona_id='p1' AND status='screening'"
                )
        finally:
            conn.close()
        return {"content": json.dumps({"selected_quote_ids": ["Q1"], "reason_brief": "迟到结果"})}

    r_late = daily_cognition_introspect.screen_and_introspect_persona(
        settings, "p1", trigger_source="manual", now=FIXED_NOW, request_model=slow_gatekeeper_interrupted,
    )
    assert r_late["status"] == "stale_aborted"
    assert r_late["reason"] == "screening_lease_lost"
    conn = connect(settings.db_path)
    try:
        assert len(daily_cognition_introspect._collect_unscreened_atoms(conn, "p1")) == 1
    finally:
        conn.close()

    # Part B: Wake failures use bounded retries with backoff and settle into terminal failed
    t0 = FIXED_NOW
    wake_calls = []

    def failing_wake(*args):
        wake_calls.append(1)
        raise RuntimeError("upstream connection reset")

    r_first = daily_cognition_introspect.screen_and_introspect_persona(
        settings, "p1", trigger_source="manual", now=t0,
        request_model=lambda p, m: {"content": json.dumps({"selected_quote_ids": ["Q1"], "reason_brief": "选1段"})},
        run_introspect_turn=failing_wake,
    )
    assert r_first["status"] == "deferred"
    assert r_first["reason"].startswith("wake_retry:1:")
    assert len(wake_calls) == 1

    # Before backoff (30s < 60s): skipped due to retry_backoff, wake not called
    d_early = daily_cognition_introspect.dispatch_deferred_runs(
        settings, persona_id="p1", now=t0 + timedelta(seconds=30), run_introspect_turn=failing_wake,
    )
    assert d_early[0]["reason"] == "retry_backoff"
    assert len(wake_calls) == 1

    # After 1st backoff (2m): fails 2nd time -> wake_retry:2
    d_2nd = daily_cognition_introspect.dispatch_deferred_runs(
        settings, persona_id="p1", now=t0 + timedelta(minutes=2), run_introspect_turn=failing_wake,
    )
    assert d_2nd[0]["status"] == "deferred"
    assert d_2nd[0]["reason"].startswith("wake_retry:2:")
    assert len(wake_calls) == 2

    # After 2nd backoff (10m): fails 3rd time -> terminal failed
    d_3rd = daily_cognition_introspect.dispatch_deferred_runs(
        settings, persona_id="p1", now=t0 + timedelta(minutes=10), run_introspect_turn=failing_wake,
    )
    assert d_3rd[0]["status"] == "failed"
    assert d_3rd[0]["reason"] == "wake_max_retries_exceeded"
    assert len(wake_calls) == 3

    # No longer retried once terminal failed
    d_4th = daily_cognition_introspect.dispatch_deferred_runs(
        settings, persona_id="p1", now=t0 + timedelta(hours=1), run_introspect_turn=failing_wake,
    )
    assert d_4th == []


def test_upgrade_v143_handles_historical_v136_daily_turns_without_check(tmp_path):
    import importlib.util
    from pathlib import Path

    repo_root = Path(__file__).resolve().parents[2]
    upgrade_path = repo_root / "scripts" / "upgrade_v143.py"
    spec = importlib.util.spec_from_file_location("upgrade_v143", str(upgrade_path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    # Fixed minimal historical v142 fixture: daily_turns has v136-style turn_kind WITHOUT CHECK,
    # recall tables only allow ('topic_digest', 'atomic_memory'), and no v143 tables exist.
    historical_v142_ddl = """
    CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT NOT NULL);
    INSERT INTO meta (key, value, updated_at) VALUES ('schema_version', '142', '2026-12-18T00:00:00Z');
    CREATE TABLE daily_personas (id TEXT PRIMARY KEY, label TEXT NOT NULL);
    CREATE TABLE daily_conversations (id TEXT PRIMARY KEY, persona_id TEXT NOT NULL REFERENCES daily_personas(id));
    CREATE TABLE daily_source_messages (id TEXT PRIMARY KEY);
    CREATE TABLE daily_messages (id TEXT PRIMARY KEY);
    CREATE TABLE daily_self_awareness_revisions (self_awareness_id TEXT NOT NULL, id TEXT NOT NULL, PRIMARY KEY (self_awareness_id, id));
    CREATE TABLE daily_atomic_memories (id TEXT NOT NULL, persona_id TEXT NOT NULL, PRIMARY KEY (id, persona_id));
    CREATE TABLE daily_user_profile_jobs (id TEXT PRIMARY KEY, status TEXT NOT NULL);
    CREATE TABLE jobs (id TEXT PRIMARY KEY, status TEXT NOT NULL);
    CREATE TABLE daily_turn_attempts (id TEXT PRIMARY KEY, status TEXT NOT NULL);
    CREATE TABLE daily_distillations (id TEXT PRIMARY KEY, status TEXT NOT NULL);
    CREATE TABLE daily_reflection_reviews (id TEXT PRIMARY KEY, status TEXT NOT NULL);
    CREATE TABLE daily_cognition_review_runs (id TEXT PRIMARY KEY, status TEXT NOT NULL);
    CREATE TABLE daily_nightly_runs (id TEXT PRIMARY KEY, status TEXT NOT NULL);
    CREATE TABLE daily_chat_streams (id TEXT PRIMARY KEY, state TEXT NOT NULL);
    CREATE TABLE daily_tool_executions (id TEXT PRIMARY KEY, status TEXT NOT NULL);

    CREATE TABLE daily_turns (
        id TEXT PRIMARY KEY,
        conversation_id TEXT NOT NULL REFERENCES daily_conversations (id) ON DELETE RESTRICT,
        idempotency_key TEXT NOT NULL,
        request_digest TEXT NOT NULL,
        status TEXT NOT NULL CHECK (status IN ('pending', 'failed', 'completed')),
        seq INTEGER,
        user_message_id TEXT NOT NULL REFERENCES daily_source_messages (id) ON DELETE RESTRICT,
        assistant_message_id TEXT REFERENCES daily_messages (id) ON DELETE RESTRICT,
        turn_kind TEXT NOT NULL DEFAULT 'user',
        wake_meta_json TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    );
    CREATE TABLE daily_recall_index_jobs (
        id TEXT PRIMARY KEY,
        persona_id TEXT NOT NULL,
        source_kind TEXT NOT NULL CHECK (source_kind IN ('topic_digest', 'atomic_memory')),
        entity_id TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'pending'
    );
    CREATE TABLE daily_recall_passages (
        id TEXT PRIMARY KEY,
        persona_id TEXT NOT NULL,
        source_kind TEXT NOT NULL CHECK (source_kind IN ('topic_digest', 'atomic_memory')),
        topic_id TEXT,
        digest_id TEXT,
        atomic_memory_id TEXT,
        entity_id TEXT NOT NULL,
        CHECK ((source_kind='topic_digest' AND topic_id IS NOT NULL AND digest_id IS NOT NULL AND atomic_memory_id IS NULL) OR (source_kind='atomic_memory' AND atomic_memory_id IS NOT NULL AND topic_id IS NULL AND digest_id IS NULL))
    );
    CREATE TABLE daily_recall_state (
        persona_id TEXT NOT NULL,
        source_kind TEXT NOT NULL CHECK (source_kind IN ('topic_digest', 'atomic_memory')),
        entity_id TEXT NOT NULL,
        PRIMARY KEY (persona_id, source_kind, entity_id)
    );
    """

    db_path = tmp_path / "hist_v142_fixture.db"
    c = sqlite3.connect(str(db_path))
    c.executescript(historical_v142_ddl)
    c.commit()
    # Explicitly assert pre-migration state lacks target constraints and new tables
    turns_before = c.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='daily_turns'").fetchone()[0]
    passages_before = c.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='daily_recall_passages'").fetchone()[0]
    assert "cognition_introspect" not in turns_before
    assert "CHECK (turn_kind" not in turns_before
    assert "self_awareness" not in passages_before
    assert c.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='daily_cognition_introspect_runs'").fetchone() is None
    c.close()

    assert mod.upgrade(db_path) == "upgraded"
    assert mod.upgrade(db_path) == "already_v143"

    c2 = sqlite3.connect(str(db_path))
    turns_after = c2.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='daily_turns'").fetchone()[0]
    passages_after = c2.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='daily_recall_passages'").fetchone()[0]
    ver_after = c2.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0]
    new_tbl = c2.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='daily_cognition_introspect_runs'").fetchone()
    c2.close()
    assert ver_after == "143"
    assert "cognition_introspect" in turns_after
    assert "self_awareness" in passages_after
    assert new_tbl is not None

def test_nightly_screening_failure_cap_preserves_unscreened_atoms_and_allows_manual(settings, tmp_path, monkeypatch):
    settings = _setup_world(settings, tmp_path)
    monkeypatch.setattr(
        daily_cognition_introspect, "get_chat_profile",
        lambda s, role="cognition_processing": {"model": "fake", "base_url": "http://x", "api_key": "k"},
    )
    t0 = FIXED_NOW
    calls = []

    def broken_gate(profile, messages):
        calls.append(1)
        raise RuntimeError("screening provider 502")

    for i in range(daily_cognition_introspect.MAX_NIGHTLY_SCREEN_FAILURES):
        res = daily_cognition_introspect.screen_and_introspect_persona(
            settings, "p1", trigger_source="nightly", now=t0 + timedelta(minutes=i * 5),
            request_model=broken_gate,
        )
        assert res["status"] == "failed"

    assert len(calls) == daily_cognition_introspect.MAX_NIGHTLY_SCREEN_FAILURES

    # 4th automatic nightly call must be capped without invoking the model again
    capped = daily_cognition_introspect.screen_and_introspect_persona(
        settings, "p1", trigger_source="nightly", now=t0 + timedelta(minutes=20),
        request_model=broken_gate,
    )
    assert capped["status"] == "daily_failure_limit_reached"
    assert capped["failed_count"] == daily_cognition_introspect.MAX_NIGHTLY_SCREEN_FAILURES
    assert len(calls) == daily_cognition_introspect.MAX_NIGHTLY_SCREEN_FAILURES

    # Unscreened atoms must NOT be consumed by failed screening attempts
    conn = connect(settings.db_path)
    try:
        assert len(daily_cognition_introspect._collect_unscreened_atoms(conn, "p1")) == 1
    finally:
        conn.close()

    # Manual trigger stays independent and can still run & succeed
    manual_ok = daily_cognition_introspect.screen_and_introspect_persona(
        settings, "p1", trigger_source="manual", now=t0 + timedelta(minutes=25),
        request_model=lambda p, m: {"content": json.dumps({"selected_quote_ids": [], "reason_brief": "手动通过"})},
    )
    assert manual_ok["status"] == "skipped"
    assert manual_ok["reason"] == "手动通过"


def test_wake_retry_count_preserved_across_busy_and_recovery(settings, tmp_path, monkeypatch):
    from app.errors import Conflict
    settings = _setup_world(settings, tmp_path)
    monkeypatch.setattr(
        daily_cognition_introspect, "get_chat_profile",
        lambda s, role="cognition_processing": {"model": "fake", "base_url": "http://x", "api_key": "k"},
    )
    t0 = FIXED_NOW

    # Attempt 1 fails -> wake_retry:1 (60s backoff)
    r1 = daily_cognition_introspect.screen_and_introspect_persona(
        settings, "p1", trigger_source="manual", now=t0,
        request_model=lambda p, m: {"content": json.dumps({"selected_quote_ids": ["Q1"], "reason_brief": "选1段"})},
        run_introspect_turn=lambda *a: (_ for _ in ()).throw(RuntimeError("fail 1")),
    )
    assert r1["status"] == "deferred" and r1["reason"].startswith("wake_retry:1:")

    # Attempt 2 fails -> wake_retry:2 (300s backoff)
    d2 = daily_cognition_introspect.dispatch_deferred_runs(
        settings, persona_id="p1", now=t0 + timedelta(minutes=2),
        run_introspect_turn=lambda *a: (_ for _ in ()).throw(RuntimeError("fail 2")),
    )
    assert d2[0]["status"] == "deferred" and d2[0]["reason"].startswith("wake_retry:2:")

    # After 300s backoff, hits Conflict (conversation_busy) -> retry count MUST stay at 2
    d_busy = daily_cognition_introspect.dispatch_deferred_runs(
        settings, persona_id="p1", now=t0 + timedelta(minutes=8),
        run_introspect_turn=lambda *a: (_ for _ in ()).throw(Conflict("busy")),
    )
    assert d_busy[0]["status"] == "deferred"
    assert d_busy[0]["reason"] == "wake_retry:2::conversation_busy"

    # Simulate crash during waking -> recover_unfinished_runs MUST still preserve retry count at 2
    conn = connect(settings.db_path)
    stale_iso = (t0 - timedelta(minutes=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
    try:
        with tx(conn):
            conn.execute(
                "UPDATE daily_cognition_introspect_runs SET status='waking', updated_at=? WHERE id=?",
                (stale_iso, r1["run_id"]),
            )
    finally:
        conn.close()
    rec = daily_cognition_introspect.recover_unfinished_runs(settings, persona_id="p1", now=t0 + timedelta(minutes=10))
    assert rec["requeued_deferred"] == 1
    conn = connect(settings.db_path)
    try:
        reason_after_rec = conn.execute(
            "SELECT reason FROM daily_cognition_introspect_runs WHERE id=?", (r1["run_id"],)
        ).fetchone()["reason"]
        assert reason_after_rec == "wake_retry:2::recovered_from_waking"
    finally:
        conn.close()

    # Attempt 3 fails -> hits MAX_WAKE_RETRIES (3) and settles into terminal failed
    d3 = daily_cognition_introspect.dispatch_deferred_runs(
        settings, persona_id="p1", now=t0 + timedelta(minutes=11),
        run_introspect_turn=lambda *a: (_ for _ in ()).throw(RuntimeError("fail 3")),
    )
    assert d3[0]["status"] == "failed"
    assert d3[0]["reason"] == "wake_max_retries_exceeded"