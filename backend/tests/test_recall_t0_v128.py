"""Phase 3 P3-E：T0 原文回捞与 token 预算。

覆盖：切片长度与命中窗口、最多 3 源、token 预算、哈希不符不回捞、没有来源
时记为 no_sources；以及 ``build_context`` 的 token 判据与引擎只在 require_detail
时才回捞、上下文顺序（浮现 → 回捞 → 精准召回）。
"""

from __future__ import annotations

import asyncio
import hashlib

from app.clock import utcnow_iso
from app.db import connect, tx
from app.ids import new_id
from app.services import daily_domains
from app.services import daily_recall_context as drc
from app.services import daily_recall_engine as engine
from app.services import daily_recall_retrieval as dret
from app.services import daily_recall_t0 as drt0


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _persona(client, settings, label: str = "回捞测试"):
    persona = client.post("/api/daily/personas", json={
        "label": label, "ai_persona": "客观",
    }).json()
    domains = daily_domains.list_domains(settings, persona["id"])
    return persona["id"], {d["system_key"]: d["id"] for d in domains}


def _conversation(client, pid: str) -> str:
    return client.post("/api/daily/conversations", json={
        "persona_id": pid, "title": "回捞"}).json()["id"]


def _user_message(conn, conversation_id: str, seq: int, content: str) -> str:
    """建一个已完成回合 + 一条用户消息，返回消息 id。"""
    turn_id, message_id, attempt_id = f"turn_{seq}", f"msg_{seq}", f"att_{seq}"
    now = utcnow_iso()
    conn.execute(
        "INSERT INTO daily_turns (id,conversation_id,idempotency_key,request_digest,"
        "status,seq,user_message_id,created_at,updated_at) "
        "VALUES (?,?,?,?,'completed',?,?,?,?)",
        (turn_id, conversation_id, f"k{seq}", f"d{seq}", seq, message_id, now, now))
    conn.execute(
        "INSERT INTO daily_source_messages (id,conversation_id,turn_id,content,created_at) "
        "VALUES (?,?,?,?,?)", (message_id, conversation_id, turn_id, content, now))
    conn.execute(
        "INSERT INTO daily_turn_attempts (id,turn_id,attempt_no,status,"
        "context_schema_version,created_at) VALUES (?,?,1,'completed','1',?)",
        (attempt_id, turn_id, now))
    return message_id


def _atomic_with_source(
    settings, pid: str, domain_id: str, *, content: str, message_id: str,
    message_content: str,
) -> tuple[str, str]:
    atom_id, revision_id = new_id("atomic"), new_id("atomicrev")
    now = utcnow_iso()
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conn.execute(
                "INSERT INTO daily_atomic_memories "
                "(id,persona_id,status,current_revision_id,domain_id,spoken_at,"
                "created_at,updated_at) VALUES (?,?,'active',?,?,?,?,?)",
                (atom_id, pid, revision_id, domain_id, now, now, now))
            conn.execute(
                "INSERT INTO daily_atomic_memory_revisions "
                "(id,atomic_memory_id,persona_id,revision_no,state,content,"
                "content_sha256,event_date,event_date_precision,epistemic_status,"
                "cues_json,entities_json,importance,edit_origin,created_at) "
                "VALUES (?,?,?,1,'current',?,?,'2026-11-22','day','reported',"
                "'[]','[]',0.8,'distill',?)",
                (revision_id, atom_id, pid, content, _sha(content), now))
            conn.execute(
                "INSERT INTO daily_atomic_memory_sources "
                "(atomic_memory_id,revision_id,persona_id,ordinal,source_user_message_id,"
                "source_content_sha256,created_at) VALUES (?,?,?,0,?,?,?)",
                (atom_id, revision_id, pid, message_id, _sha(message_content), now))
    finally:
        conn.close()
    return atom_id, revision_id


# ─────────────────────────────────────────────────────────────
# 切片与预算
# ─────────────────────────────────────────────────────────────


def test_t0_slice_is_bounded_and_centred_on_the_query(client, settings):
    pid, domains = _persona(client, settings, "回捞切片")
    conv = _conversation(client, pid)
    long_text = "前文铺垫。" * 200 + "他当时原话是先别急着定。" + "后文补充。" * 200
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            message_id = _user_message(conn, conv, 1, long_text)
    finally:
        conn.close()
    atom, revision = _atomic_with_source(
        settings, pid, domains["work"], content="他当时说先别急着定。",
        message_id=message_id, message_content=long_text)

    result = drt0.fetch_t0_slices(
        settings, pid, [{"atomic_memory_id": atom, "revision_id": revision}],
        query="他当时原话是什么？")
    assert len(result["items"]) == 1
    slice_text = result["items"][0]["content"]
    assert "先别急着定" in slice_text, "切片要落在命中位置附近"
    # 省略号是标记不是内容：400 字正文 + 首尾各一个「……」。
    assert len(slice_text) <= drt0.SLICE_CHARS + 4, "单源不超过 400 字（省略号另计）"
    assert result["items"][0]["tokens"] <= drt0.MAX_TOKENS
    assert result["context"].startswith("· 追问细节时想起来的当时原话")


def test_t0_caps_sources_and_budget(client, settings):
    pid, domains = _persona(client, settings, "回捞上限")
    conv = _conversation(client, pid)
    refs = []
    conn = connect(settings.db_path)
    try:
        for index in range(4):
            content = f"第 {index} 条原话记录。"
            with tx(conn):
                message_id = _user_message(conn, conv, index + 1, content)
            atom, revision = _atomic_with_source(
                settings, pid, domains["work"], content=f"记忆 {index}",
                message_id=message_id, message_content=content)
            refs.append({"atomic_memory_id": atom, "revision_id": revision})
    finally:
        conn.close()

    capped = drt0.fetch_t0_slices(settings, pid, refs, query="原话")
    assert len(capped["items"]) == drt0.MAX_SOURCES
    assert any(d["reason"] == "over_sources" for d in capped["dropped"])

    broke = drt0.fetch_t0_slices(settings, pid, refs, query="原话", max_tokens=1)
    assert broke["items"] == [] and broke["context"] == ""
    assert all(d["reason"] == "over_budget" for d in broke["dropped"][:1])


def test_t0_skips_unverifiable_and_missing_sources(client, settings):
    pid, domains = _persona(client, settings, "回捞核验")
    conv = _conversation(client, pid)
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            message_id = _user_message(conn, conv, 1, "原始内容。")
    finally:
        conn.close()
    atom, revision = _atomic_with_source(
        settings, pid, domains["work"], content="记忆", message_id=message_id,
        message_content="原始内容。")

    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conn.execute("UPDATE daily_source_messages SET content='被换掉的原文' WHERE id=?",
                         (message_id,))
    finally:
        conn.close()
    tampered = drt0.fetch_t0_slices(
        settings, pid, [{"atomic_memory_id": atom, "revision_id": revision}], query="原话")
    assert tampered["items"] == []
    assert tampered["dropped"][0]["reason"] == "unverifiable"

    missing = drt0.fetch_t0_slices(
        settings, pid, [{"atomic_memory_id": atom, "revision_id": "rev_gone"}], query="原话")
    assert missing["items"] == []
    # 引用不再是当前修订：回捞前复核会拒绝（审计 P1-3），不再走"找不到来源"这条。
    assert missing["dropped"][0]["reason"] == "stale_revision"


def test_build_context_enforces_token_ceiling():
    source = {"source_kind": "atomic_memory", "entity_id": "a1", "revision_id": "r1",
              "title": "[work] 2026-11-22"}
    unit = {
        "key": ("atomic_memory", "a1", "r1", 1), "source": source, "paragraph_no": 1,
        "content": "很长的内容。" * 400, "score": 0.9,
    }
    blocks, injected, dropped = drc.build_context(
        [unit], max_chars=20000, max_tokens=50)
    assert injected == [] and blocks == []
    assert dropped[0]["reason"] == "over_budget"

    # 不给 token 预算时退回纯字符核账（v2 与既有测试的行为）。
    blocks, injected, _ = drc.build_context([unit], max_chars=20000)
    assert len(injected) == 1 and blocks


def test_token_budget_for_matches_caller_conversion():
    assert drc.token_budget_for(20000) == 24000
    assert drc.token_budget_for(0) == 0


# ─────────────────────────────────────────────────────────────
# 引擎接线
# ─────────────────────────────────────────────────────────────


def test_engine_fetches_t0_only_when_detail_is_required(settings, monkeypatch):
    calls: dict[str, int] = {"t0": 0}

    monkeypatch.setattr(dret, "resolve_query_vector",
                        lambda *_a, **_k: {"vector": [1.0], "model": "m", "reason": "vector"})
    monkeypatch.setattr(dret, "retrieve", lambda *_a, **_k: {
        "sources": [{"source_kind": "batch", "entity_id": "m1", "revision_id": "r1",
                     "title": "t", "body": "正文"}],
        "dropped": [], "keyword": [], "vector": [], "cue": [], "entity": [],
        "vector_mode": "vector", "mode": "keyword_only", "cosine_scale": "raw"})
    monkeypatch.setattr(engine, "get_chat_profile", lambda *_a, **_k: {"model": "fake"})

    async def route(*_a, **_k):
        return True

    monkeypatch.setattr(engine.daily_recall_shared, "_route", route)

    async def fake_rank(*_a, **_k):
        # 追问原话时要有一个真候选可选：回捞的来源是"过阈值的精排候选"，
        # 空候选池时引擎连调用都不该发生（P2-3 起回捞是独立入口）。
        selected = [{"source": {"source_kind": "atomic_memory", "entity_id": "a1",
                                "revision_id": "r1"}, "score": 0.9, "paragraph_no": 1}]
        return {"candidates": selected, "selected": selected,
                "rerank_mode": "reranker", "rerank_threshold": 0.65,
                "fused_count": 1, "mode": "keyword_only"}

    monkeypatch.setattr(engine.drk, "rank", fake_rank)
    monkeypatch.setattr(engine.drc, "build_injection",
                        lambda *_a, **_k: {"context": "", "injected": [], "dropped": []})
    monkeypatch.setattr(engine.drc, "recent_injected_keys", lambda *_a, **_k: set())
    monkeypatch.setattr(engine.drs, "build_surface", lambda *_a, **_k: {
        "context": "", "surfaced": [], "keys": set(), "dropped": [], "mode": "empty"})
    monkeypatch.setattr(engine.daily_recall_shared, "_record_event", lambda *_a, **_k: None)

    def fake_t0(*_a, **_k):
        calls["t0"] += 1
        return {"context": "[原文回捞] 切片", "items": [{
            "atomic_memory_id": "a1", "revision_id": "r1", "message_id": "m",
            "role": "user", "ordinal": 0, "created_at": "", "content": "x", "tokens": 5,
        }], "dropped": [], "tokens": 5}

    monkeypatch.setattr(engine.drt0, "fetch_t0_slices", fake_t0)
    # 出站复核查的是真库，本用例只验接线：把复核当恒等（复核本身另有用例）。
    monkeypatch.setattr(engine.drt0, "revalidate", lambda _s, _p, t0: t0)

    import dataclasses
    v3 = dataclasses.replace(settings, )

    plain = asyncio.run(engine.prepare(
        v3, "p", "c", "t", "今天天气不错", lambda *_a, **_k: {}))
    assert calls["t0"] == 0, "普通消息不预捞原文"
    assert plain["context"] == ""

    detail = asyncio.run(engine.prepare(
        v3, "p", "c", "t2", "上次他原话是怎么说的？", lambda *_a, **_k: {}))
    assert calls["t0"] == 1
    assert detail["context"] == engine._RECALL_FRAME + "\n[原文回捞] 切片"
    assert detail["t0"]["ids"] == ["a1"]
