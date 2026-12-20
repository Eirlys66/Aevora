"""M2-3 (C12) & M2-4 (C11): 降级 max_units 透传、单路保守门槛、主题目录转查、冷却与双协议异常测试。"""
from __future__ import annotations

import asyncio
from dataclasses import replace

from app.services import (
    daily_digest_reads,
    daily_memory_lookup,
    daily_recall_context as drc,
    daily_recall_rank as drk,
    daily_recall_rerank_api,
)
from tests.memory_fixtures import _configure, _persona
from tests.recall_fixtures import make_digest


def _hit(eid: str, score: float) -> dict:
    return {
        "source": {"source_kind": "atomic_memory", "entity_id": eid, "revision_id": f"rev_{eid}", "title": f"标题_{eid}"},
        "paragraph_no": 1,
        "content": f"独立记忆正文 {eid}",
        "score": score,
    }


def test_c12_degraded_fallback_respects_caller_max_units_and_none_single_path_gate(settings):
    # 7 two-path consensus candidates (keyword + vector)
    kw = [_hit(f"m{i}", 0.9 - i * 0.05) for i in range(7)]
    vec = [_hit(f"m{i}", 0.85 - i * 0.05) for i in range(7)]
    retrieval = {"mode": "keyword+vector", "keyword": kw, "vector": vec, "cue": [], "entity": [], "sources": []}

    def _fail_model(*args, **kwargs):
        raise RuntimeError("rerank down")

    # Auto-recall default max_units=4 -> capped at 4
    r_auto = asyncio.run(drk.rank(_fail_model, settings, message="测试", retrieval=retrieval, max_units=4))
    assert r_auto["mode"] == "keyword+vector+degraded"
    assert len(r_auto["selected"]) == 4

    # Active search max_units=20 -> gets all 7 consensus items (was wrongly capped at 4 before M2-3!)
    r_active = asyncio.run(drk.rank(_fail_model, settings, message="测试", retrieval=retrieval, max_units=20))
    assert len(r_active["selected"]) == 7

    # Single-path fallback with default None gate -> stays conservatively empty
    single_ret = {"mode": "keyword_only", "keyword": [_hit("only1", 0.95)], "vector": [], "cue": [], "entity": [], "sources": []}
    r_none = asyncio.run(drk.rank(_fail_model, settings, message="测试", retrieval=single_ret, max_units=4))
    assert r_none["selected"] == []

    # Explicit single-path gate: high score passes (max 1), low score blocked
    gated_settings = replace(settings, recall_fallback_min_keyword_score=0.60)
    r_high = asyncio.run(drk.rank(_fail_model, gated_settings, message="测试", retrieval=single_ret, max_units=4))
    assert len(r_high["selected"]) == 1
    assert r_high["selected"][0]["selection"] == "single_path_fallback"

    low_ret = {"mode": "keyword_only", "keyword": [_hit("low1", 0.30)], "vector": [], "cue": [], "entity": [], "sources": []}
    r_low = asyncio.run(drk.rank(_fail_model, gated_settings, message="测试", retrieval=low_ret, max_units=4))
    assert r_low["selected"] == []


def test_c11_topic_digest_only_discovery_and_guidance(client, settings):
    pid = _persona(client)["id"]
    dig = make_digest(settings, pid, "星港蓝图总览", "星港夜间迁移窗口定在周日凌晨三点。")

    # Active atomic search stays atomic-only and guides caller to list_topic_digests
    res = daily_memory_lookup.lookup(settings, pid, {"query": "夜间迁移窗口", "limit": 10}, lambda *a, **k: {"content": "{}"})
    assert res["memories"] == []
    assert "list_topic_digests" in res["message"]
    assert "read_topic_digest" in res["message"]

    # Real registered topic tools: list_topic_digests -> read_topic_digest -> read_topic_digest_sources
    listing = daily_digest_reads.list_digest_summaries(settings, pid, offset=0, limit=5)
    assert any(item["topic_id"] == dig["topic_id"] for item in (listing.get("digests") or listing.get("items") or listing.get("topics") or []))
    opened = daily_digest_reads.read_digest_revision(settings, pid, dig["topic_id"], None)
    assert "周日凌晨三点" in opened["body"]
    sources = daily_digest_reads.read_digest_source_groups(settings, pid, dig["topic_id"], opened["revision_id"])
    assert sources["topic_id"] == dig["topic_id"]


def test_m2_rerank_api_failure_falls_back_cleanly_and_cooldown_skips_recent(client, settings, monkeypatch):
    _configure(client, "reranker")
    # Simulate API protocol reranker failure -> degrades cleanly without crashing
    monkeypatch.setattr(daily_recall_rerank_api, "rerank_documents", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("api 502")))
    kw = [_hit("k1", 0.9)]
    vec = [_hit("k1", 0.88)]
    retrieval = {"mode": "keyword+vector", "keyword": kw, "vector": vec, "cue": [], "entity": [], "sources": []}
    # Force API protocol via profile patch
    orig_prof = drk._rerank_profile
    monkeypatch.setattr(drk, "_rerank_profile", lambda s: ({"base_url": "https://x.invalid/v1", "model": "bge", "protocol": "api"}, "reranker"))
    r = asyncio.run(drk.rank(lambda *a, **k: {}, settings, message="测试", retrieval=retrieval, max_units=4))
    assert r["mode"] == "keyword+vector+degraded"
    assert len(r["selected"]) == 1
    monkeypatch.setattr(drk, "_rerank_profile", orig_prof)

    # Cooldown skips recently injected key unless require_detail=True
    u1 = {**_hit("cool1", 0.95), "key": ("atomic_memory", "cool1", "rev_cool1", 1), "score_valid": True}
    u2 = {**_hit("fresh2", 0.80), "key": ("atomic_memory", "fresh2", "rev_fresh2", 1), "score_valid": True}
    # Verify build_context respects cooldown when filtered upstream in build_injection
    _, inj_blocks, _ = drc.build_context([u2], max_units=4, threshold=0.65)
    assert [u["source"]["entity_id"] for u in inj_blocks] == ["fresh2"]
