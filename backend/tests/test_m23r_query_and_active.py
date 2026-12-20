"""M23-R3: 话题/指代边界（长追问、标点边界、独立短编号切换）与主动搜索（list_memories）对照回归。"""
from __future__ import annotations

import asyncio
import hashlib
import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

from app.clock import utcnow_iso
from app.config import Settings, load_settings
from app.db import connect, init_db
from app.services import (
    daily_memory_lookup,
    daily_recall_index,
    daily_recall_query,
    daily_recall_rank,
    daily_recall_retrieval,
    daily_recall_shared,
)
from app.services.daily_recall_index import EMBED_RECIPE_VERSION


def _make_settings(tmp_path: Path) -> Settings:
    base = load_settings()
    settings = replace(
        base,
        root=tmp_path,
        projects_dir=tmp_path / "projects",
        artifacts_dir=tmp_path / "artifacts",
        daily_media_dir=tmp_path / "daily_media",
        db_path=tmp_path / "m23r3.db",
    )
    init_db(settings.db_path)
    return settings


def _seed_conversation_with_options(settings: Settings) -> tuple[str, str]:
    now = utcnow_iso()
    conn = connect(settings.db_path)
    try:
        conn.execute(
            "INSERT INTO daily_personas(id, label, ai_persona, user_persona, status, created_at, updated_at) "
            "VALUES(?,?,?,?,?,?,?)",
            ("p1", "阿青", "test", "user", "active", now, now),
        )
        conn.execute(
            "INSERT INTO daily_domains(id, persona_id, system_key, name, normalized_name, scope, "
            "aliases_json, origin, status, is_fallback, created_at, updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            ("dom_work", "p1", "work", "工作", "工作", "persona", "[]", "human", "active", 0, now, now),
        )
        conn.execute(
            "INSERT INTO daily_conversations(id, persona_id, title, created_at, updated_at) "
            "VALUES(?,?,?,?,?)",
            ("conv1", "p1", "test", now, now),
        )
        conn.execute("PRAGMA foreign_keys = OFF")
        conn.execute(
            "INSERT INTO daily_turns(id, conversation_id, idempotency_key, request_digest, status, seq, user_message_id, turn_kind, created_at, updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?)",
            ("t1", "conv1", "ik1", "rd1", "completed", 1, "sm1", "user", now, now),
        )
        conn.execute(
            "INSERT INTO daily_source_messages(id, conversation_id, turn_id, content, created_at) "
            "VALUES(?,?,?,?,?)",
            ("sm1", "conv1", "t1", "缓存策略有两个备选：A是本地LRU，B是SQLite持久缓存。", now),
        )
        conn.execute(
            "INSERT INTO daily_messages(id, conversation_id, turn_id, role, content, created_at) "
            "VALUES(?,?,?,?,?,?)",
            ("m1", "conv1", "t1", "assistant", "本地LRU更快但重启会丢，SQLite持久缓存稳妥但稍慢。", now),
        )
        conn.commit()
    finally:
        conn.close()
    return "p1", "conv1"


def test_long_referential_followup_prepends_recent_context(tmp_path: Path) -> None:
    """较长追问（如“那我该选哪一个比较好？”）不含旧词表中的“这个/那个”，但明显回指上文备选方案，应进入 anaphora 模式并拼入上文。"""
    settings = _make_settings(tmp_path)
    _, conv_id = _seed_conversation_with_options(settings)

    q = daily_recall_query.build_query_text(settings, conv_id, "t2", "那我该选哪一个比较好？")
    assert q["mode"] == "anaphora", f"长追问应命中 anaphora 而不是 {q['mode']}"
    assert q["turns"] >= 1
    assert "本地LRU" in q["text"] or "SQLite持久缓存" in q["text"]
    assert "那我该选哪一个比较好？" in q["text"]


def test_punctuation_inflated_short_question_still_recognized_as_short(tmp_path: Path) -> None:
    """标点边界：有效正文不足 8 字但末尾多标点（如“还有吗？？？？？？”）不应因标点凑满长度而被误判为独立长句。"""
    settings = _make_settings(tmp_path)
    _, conv_id = _seed_conversation_with_options(settings)

    q = daily_recall_query.build_query_text(settings, conv_id, "t2", "还有吗？？？？？？")
    assert q["mode"] == "short", f"有效正文仅3字，不应因标点被判为 {q['mode']}"
    assert q["turns"] == 1


def test_independent_short_id_topic_switch_stays_current_only(tmp_path: Path) -> None:
    """独立话题切换短编号（如“3B呢”“SP-2B”）必须保持 mode='current'、不拼接旧话题上文。"""
    settings = _make_settings(tmp_path)
    _, conv_id = _seed_conversation_with_options(settings)

    for msg in ("3B呢", "SP-2B", "SP-2B？"):
        q = daily_recall_query.build_query_text(settings, conv_id, "t2", msg)
        assert q["mode"] == "current", f"独立编号切换 {msg!r} 不应拼上文: {q}"
        assert q["turns"] == 0
        assert q["text"] == msg


def test_active_search_short_id_vs_id_plus_natural_question(tmp_path: Path, monkeypatch) -> None:
    """核查主动搜索（daily_memory_lookup.lookup / list_memories）：
    对照纯短编号（'SP-2B'）与编号+自然问句（'SP-2B 那个优化实验的实测报告结论是什么？'）。
    """
    settings = _make_settings(tmp_path)
    persona_id, _ = _seed_conversation_with_options(settings)
    now = utcnow_iso()
    body = "SP-2B 并发初始化优化实验实测报告结论：首屏接口耗时下降 42%，无竞态回归。"
    sha = hashlib.sha256(body.encode("utf-8")).hexdigest()
    vec = [1.0, 0.0, 0.0]

    conn = connect(settings.db_path)
    try:
        conn.execute(
            "INSERT INTO daily_atomic_memories("
            "id, batch_id, item_ordinal, persona_id, conversation_id, status, current_revision_id, "
            "domain_id, spoken_at, created_at, updated_at"
            ") VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            ("atom_sp2b", None, 0, persona_id, "conv1", "active", None, "dom_work", now, now, now),
        )
        conn.execute(
            "INSERT INTO daily_atomic_memory_revisions("
            "id, atomic_memory_id, persona_id, revision_no, state, content, content_sha256, "
            "event_date, entities_json, cues_json, importance, edit_origin, created_at"
            ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ("rev_sp2b", "atom_sp2b", persona_id, 1, "current", body, sha,
             "2026-12-12", '["SP-2B"]', '["SP-2B 优化实验"]', 0.8, "human", now),
        )
        conn.execute(
            "UPDATE daily_atomic_memories SET current_revision_id=? WHERE id=?",
            ("rev_sp2b", "atom_sp2b"),
        )
        conn.execute(
            "INSERT INTO daily_recall_passages("
            "id, persona_id, source_kind, atomic_memory_id, entity_id, revision_id, paragraph_no, "
            "char_start, char_end, parser_version, generation, body_sha256, passage_sha256, "
            "content, state, created_at"
            ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ("psg_sp2b_1", persona_id, "atomic_memory", "atom_sp2b", "atom_sp2b", "rev_sp2b", 1,
             0, len(body), "v1", 1, sha, sha, body, "active", now),
        )
        conn.execute(
            "INSERT INTO daily_recall_passage_embeddings("
            "passage_id, model, dimensions, vector_json, passage_sha256, created_at, recipe_version"
            ") VALUES(?,?,?,?,?,?,?)",
            ("psg_sp2b_1", "fake-emb", 3, json.dumps(vec), sha, now, EMBED_RECIPE_VERSION),
        )
        conn.commit()
    finally:
        conn.close()

    def _fake_req(*args, **kwargs):
        texts = kwargs.get("texts") if "texts" in kwargs else (args[1] if len(args) > 1 else [""])
        return ([list(vec) for _ in texts], None)

    async def _fake_rerank(request_model, settings_arg, message, pool):
        return [{**item, "score": 0.92, "score_valid": True} for item in pool], "llm", 0.5

    monkeypatch.setattr(daily_recall_shared, "_request_embeddings", _fake_req)
    monkeypatch.setattr(daily_recall_index, "_request_embeddings", _fake_req)
    monkeypatch.setattr(daily_recall_retrieval, "_request_embeddings", _fake_req)
    monkeypatch.setattr(
        daily_recall_retrieval,
        "resolve_query_vector",
        lambda settings_arg, text: {"vector": list(vec), "model": "fake-emb", "reason": "ok"},
    )
    monkeypatch.setattr(daily_recall_rank, "rerank", _fake_rerank)

    async def _dummy_model(*args, **kwargs):
        return {}

    res_short = daily_memory_lookup.lookup(
        settings, persona_id, {"query": "SP-2B", "limit": 5}, _dummy_model,
    )
    res_natural = daily_memory_lookup.lookup(
        settings, persona_id,
        {"query": "SP-2B 那个优化实验的实测报告结论是什么？", "limit": 5}, _dummy_model,
    )

    def _ids(res: dict) -> list[str]:
        rows = res.get("memories") or res.get("items") or res.get("results") or []
        return [str(r.get("id") or r.get("atomic_memory_id") or "") for r in rows]

    short_ids = _ids(res_short)
    natural_ids = _ids(res_natural)
    assert "atom_sp2b" in short_ids, f"主动搜索纯短编号未命中: {res_short}"
    assert "atom_sp2b" in natural_ids, f"主动搜索编号+自然问句未命中: {res_natural}"
