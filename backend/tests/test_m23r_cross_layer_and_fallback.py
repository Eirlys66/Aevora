"""M23-R1: 真实装配链路跨层去重（direct / surface / recall + revalidate）与降级兜底截断回归。"""
from __future__ import annotations

import asyncio
import hashlib
import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from app.clock import utcnow_iso
from app.config import Settings, load_settings
from app.db import connect, init_db
from app.services import (
    daily_recall_engine,
    daily_recall_index,
    daily_recall_rank,
    daily_recall_retrieval,
    daily_recall_shared,
)
from app.services.daily_recall_index import EMBED_RECIPE_VERSION
from app.services.daily_recall_shared import conservative_body_fingerprint


def _iso_ago(*, hours: int = 1) -> str:
    return (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat(timespec="seconds")


def _make_settings(tmp_path: Path) -> Settings:
    base = load_settings()
    settings = replace(
        base,
        root=tmp_path,
        projects_dir=tmp_path / "projects",
        artifacts_dir=tmp_path / "artifacts",
        daily_media_dir=tmp_path / "daily_media",
        db_path=tmp_path / "m23r1.db",
    )
    init_db(settings.db_path)
    return settings


def _seed_persona_and_domain(settings: Settings, persona_id: str = "p1") -> tuple[str, str]:
    now = utcnow_iso()
    conn = connect(settings.db_path)
    try:
        conn.execute(
            "INSERT INTO daily_personas(id, label, ai_persona, user_persona, status, created_at, updated_at) "
            "VALUES(?,?,?,?,?,?,?)",
            (persona_id, "阿青", "test", "user", "active", now, now),
        )
        conn.execute(
            "INSERT INTO daily_domains(id, persona_id, system_key, name, normalized_name, scope, "
            "aliases_json, origin, status, is_fallback, created_at, updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            ("dom_work", persona_id, "work", "工作", "工作", "persona", "[]", "human", "active", 0, now, now),
        )
        conn.execute(
            "INSERT INTO daily_domains(id, persona_id, system_key, name, normalized_name, scope, "
            "aliases_json, origin, status, is_fallback, created_at, updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            ("dom_priv", persona_id, "private", "私密", "私密", "persona", "[]", "human", "active", 0, now, now),
        )
        conn.execute(
            "INSERT INTO daily_conversations(id, persona_id, title, created_at, updated_at) "
            "VALUES(?,?,?,?,?)",
            ("conv1", persona_id, "test", now, now),
        )
        conn.commit()
    finally:
        conn.close()
    return persona_id, "dom_work"


def _insert_atomic(
    settings: Settings,
    *,
    persona_id: str,
    domain_id: str,
    atomic_id: str,
    rev_id: str,
    content: str,
    importance: float = 0.5,
    hours_ago: int = 2,
    event_date: str | None = "2026-12-10",
    vector: list[float] | None = None,
    embedding_model: str = "fake-emb",
) -> None:
    now = utcnow_iso()
    spoken_at = _iso_ago(hours=hours_ago)
    sha = hashlib.sha256(content.encode("utf-8")).hexdigest()
    conn = connect(settings.db_path)
    try:
        conn.execute(
            "INSERT INTO daily_atomic_memories("
            "id, batch_id, item_ordinal, persona_id, conversation_id, status, current_revision_id, "
            "domain_id, spoken_at, created_at, updated_at"
            ") VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (atomic_id, None, 0, persona_id, "conv1", "active", None,
             domain_id, spoken_at, now, now),
        )
        conn.execute(
            "INSERT INTO daily_atomic_memory_revisions("
            "id, atomic_memory_id, persona_id, revision_no, state, content, content_sha256, "
            "event_date, entities_json, cues_json, importance, edit_origin, created_at"
            ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (rev_id, atomic_id, persona_id, 1, "current", content, sha,
             event_date, "[]", "[]", importance, "human", now),
        )
        conn.execute(
            "UPDATE daily_atomic_memories SET current_revision_id=? WHERE id=?",
            (rev_id, atomic_id),
        )
        if vector is not None:
            passage_id = f"psg_{atomic_id}_0"
            conn.execute(
                "INSERT INTO daily_recall_passages("
                "id, persona_id, source_kind, atomic_memory_id, entity_id, revision_id, paragraph_no, "
                "char_start, char_end, parser_version, generation, body_sha256, passage_sha256, "
                "content, state, created_at"
                ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (passage_id, persona_id, "atomic_memory", atomic_id, atomic_id, rev_id, 1,
                 0, len(content), "v1", 1, sha, sha, content, "active", now),
            )
            conn.execute(
                "INSERT INTO daily_recall_passage_embeddings("
                "passage_id, model, dimensions, vector_json, passage_sha256, created_at, recipe_version"
                ") VALUES(?,?,?,?,?,?,?)",
                (passage_id, embedding_model, len(vector), json.dumps(vector), sha, now, EMBED_RECIPE_VERSION),
            )
        conn.commit()
    finally:
        conn.close()


def _patch_fake_embeddings(monkeypatch, vec: list[float], model: str = "fake-emb") -> None:
    def _fake_req(*args, **kwargs):
        texts = kwargs.get("texts") if "texts" in kwargs else (args[1] if len(args) > 1 else [""])
        return ([list(vec) for _ in texts], None)

    monkeypatch.setattr(daily_recall_shared, "_request_embeddings", _fake_req)
    monkeypatch.setattr(daily_recall_index, "_request_embeddings", _fake_req)
    monkeypatch.setattr(daily_recall_retrieval, "_request_embeddings", _fake_req)
    monkeypatch.setattr(
        daily_recall_retrieval,
        "resolve_query_vector",
        lambda settings, text: {"vector": list(vec), "model": model, "reason": "ok"},
    )


def _patch_fake_router_and_rerank(monkeypatch, score_fn) -> None:
    async def _fake_route(*args, **kwargs):
        return True

    async def _fake_rerank(request_model, settings, message, pool):
        scored = []
        for item in pool:
            s = float(score_fn(item))
            scored.append({**item, "score": s, "score_valid": True})
        scored.sort(key=lambda x: -x["score"])
        return scored, "llm", 0.5

    monkeypatch.setattr(daily_recall_engine, "get_chat_profile", lambda *a, **kw: {"model": "fake"})
    monkeypatch.setattr(daily_recall_shared, "_route", _fake_route)
    monkeypatch.setattr(daily_recall_rank, "rerank", _fake_rerank)


async def _dummy_model(*args, **kwargs):
    return {}


def test_real_surface_to_recall_dedup_different_ids_same_body(tmp_path: Path, monkeypatch) -> None:
    settings = _make_settings(tmp_path)
    persona_id, dom_id = _seed_persona_and_domain(settings)

    shared_body = "项目里程碑M23已确定于本周五下午三点进行最终验收评审，重点核查跨层去重与召回边界。"
    other_body = "项目里程碑M23的回滚脚本已经放置在独立测试目录，验证通过后才会进入发布流程。"

    _insert_atomic(
        settings, persona_id=persona_id, domain_id=dom_id,
        atomic_id="atom_surf", rev_id="rev_surf", content=shared_body,
        importance=0.95, hours_ago=1, vector=[1.0, 0.0, 0.0],
    )
    _insert_atomic(
        settings, persona_id=persona_id, domain_id=dom_id,
        atomic_id="atom_dup", rev_id="rev_dup", content=shared_body + "  \n",
        importance=0.5, hours_ago=10, vector=[0.99, 0.01, 0.0],
    )
    _insert_atomic(
        settings, persona_id=persona_id, domain_id=dom_id,
        atomic_id="atom_other", rev_id="rev_other", content=other_body,
        importance=0.5, hours_ago=12, vector=[0.95, 0.05, 0.0],
    )

    _patch_fake_embeddings(monkeypatch, [1.0, 0.0, 0.0])
    _patch_fake_router_and_rerank(monkeypatch, lambda item: 0.92 if "atom_dup" in str(item["key"]) else 0.85)

    prepared = asyncio.run(
        daily_recall_engine.prepare(
            settings=settings, request_model=_dummy_model,
            persona_id=persona_id, conversation_id="conv1", turn_id="turn_r1",
            current_message="项目里程碑M23验收评审和回滚脚本准备得怎么样了？",
            max_chars=8000,
        )
    )

    surface_ids = (prepared.get("surface") or {}).get("ids") or []
    recall_ids = [u["source"]["entity_id"] for u in (prepared.get("injected") or [])]

    assert "atom_surf" in surface_ids
    assert "atom_dup" not in recall_ids, f"atom_dup 与 surface 同正文不同ID，却仍被注入 recall: {recall_ids}"
    assert "atom_other" in recall_ids


def test_real_direct_to_surface_and_three_layer_dedup_with_backfill(tmp_path: Path, monkeypatch) -> None:
    settings = _make_settings(tmp_path)
    persona_id, dom_id = _seed_persona_and_domain(settings)

    body_a = "阿青决定把每日复盘时间固定在晚上十点半，避免打断白天集中编码节奏。"
    body_b = "测试环境数据库每周日凌晨自动快照备份，保留最近七天的隔离副本。"
    body_c = "线上只读巡检脚本已经接入健康检查，不触碰任何真实用户聊天记录。"

    _insert_atomic(
        settings, persona_id=persona_id, domain_id=dom_id,
        atomic_id="atom_surf_dupA", rev_id="rev_sa", content=body_a,
        importance=0.95, hours_ago=1, vector=[1.0, 0.0, 0.0],
    )
    _insert_atomic(
        settings, persona_id=persona_id, domain_id=dom_id,
        atomic_id="atom_surf_B", rev_id="rev_sb", content=body_b,
        importance=0.92, hours_ago=2, vector=[0.95, 0.05, 0.0],
    )
    _insert_atomic(
        settings, persona_id=persona_id, domain_id=dom_id,
        atomic_id="atom_rec_dupA", rev_id="rev_ra", content=body_a + "\n",
        importance=0.4, hours_ago=20, vector=[0.98, 0.02, 0.0],
    )
    _insert_atomic(
        settings, persona_id=persona_id, domain_id=dom_id,
        atomic_id="atom_rec_dupB", rev_id="rev_rb", content=body_b + " ",
        importance=0.4, hours_ago=21, vector=[0.94, 0.06, 0.0],
    )
    _insert_atomic(
        settings, persona_id=persona_id, domain_id=dom_id,
        atomic_id="atom_rec_C", rev_id="rev_rc", content=body_c,
        importance=0.4, hours_ago=22, vector=[0.90, 0.10, 0.0],
    )

    _patch_fake_embeddings(monkeypatch, [1.0, 0.0, 0.0])
    _patch_fake_router_and_rerank(monkeypatch, lambda item: 0.88)

    direct_fps = {conservative_body_fingerprint(body_a)}
    prepared = asyncio.run(
        daily_recall_engine.prepare(
            settings=settings, request_model=_dummy_model,
            persona_id=persona_id, conversation_id="conv1", turn_id="turn_3layer",
            current_message="复盘时间、测试环境数据库备份和巡检脚本怎么安排的？",
            max_chars=8000,
            exclude_body_fingerprints=direct_fps,
        )
    )

    surface_ids = (prepared.get("surface") or {}).get("ids") or []
    recall_ids = [u["source"]["entity_id"] for u in (prepared.get("injected") or [])]

    assert "atom_surf_dupA" not in surface_ids, f"surface 未跳过与 direct 同正文的条目: {surface_ids}"
    assert "atom_surf_B" in surface_ids, f"surface 跳过重复项后未合法补位: {surface_ids}"
    assert "atom_rec_dupA" not in recall_ids
    assert "atom_rec_dupB" not in recall_ids
    assert "atom_rec_C" in recall_ids


def test_surface_revalidate_removal_does_not_suppress_valid_recall_copy(tmp_path: Path, monkeypatch) -> None:
    settings = _make_settings(tmp_path)
    persona_id, dom_id = _seed_persona_and_domain(settings)

    shared_body = "下周二上午需要核对灰度发布清单，确认所有回滚点均已打标。"
    _insert_atomic(
        settings, persona_id=persona_id, domain_id=dom_id,
        atomic_id="atom_surf", rev_id="rev_surf", content=shared_body,
        importance=0.96, hours_ago=1, vector=[1.0, 0.0, 0.0],
    )
    _insert_atomic(
        settings, persona_id=persona_id, domain_id=dom_id,
        atomic_id="atom_valid_copy", rev_id="rev_valid", content=shared_body + " ",
        importance=0.5, hours_ago=10, vector=[0.98, 0.02, 0.0],
    )

    _patch_fake_embeddings(monkeypatch, [1.0, 0.0, 0.0])

    async def _fake_route(*args, **kwargs):
        return True

    async def _fake_rerank_and_invalidate(request_model, settings_arg, message, pool):
        conn = connect(settings_arg.db_path)
        try:
            conn.execute(
                "UPDATE daily_atomic_memories SET domain_id='dom_priv' WHERE id='atom_surf'"
            )
            conn.commit()
        finally:
            conn.close()
        scored = [{**item, "score": 0.9, "score_valid": True} for item in pool]
        return scored, "llm", 0.5

    monkeypatch.setattr(daily_recall_engine, "get_chat_profile", lambda *a, **kw: {"model": "fake"})
    monkeypatch.setattr(daily_recall_shared, "_route", _fake_route)
    monkeypatch.setattr(daily_recall_rank, "rerank", _fake_rerank_and_invalidate)

    prepared = asyncio.run(
        daily_recall_engine.prepare(
            settings=settings, request_model=_dummy_model,
            persona_id=persona_id, conversation_id="conv1", turn_id="turn_reval",
            current_message="下周二灰度发布清单和回滚点怎么核对？",
            max_chars=8000,
        )
    )

    surface_ids = (prepared.get("surface") or {}).get("ids") or []
    recall_ids = [u["source"]["entity_id"] for u in (prepared.get("injected") or [])]

    assert "atom_surf" not in surface_ids, "移入私密域的 atom_surf 必须被 revalidate 移除"
    assert "atom_valid_copy" in recall_ids, (
        f"atom_surf 已被 revalidate 移除，不应再压制合法副本 atom_valid_copy: {recall_ids}"
    )


def test_degraded_fallback_retains_candidates_for_dedup_backfill(tmp_path: Path, monkeypatch) -> None:
    settings = _make_settings(tmp_path)
    persona_id, dom_id = _seed_persona_and_domain(settings)

    dup_base = "接口限流策略维持每秒六十次请求，超限时返回四二九并附带重试等待头。"
    target_body = "关键故障排查结论：连接池泄漏源于未关闭的异步读流句柄，已在补丁四号彻底修复。"

    for idx in range(1, 5):
        _insert_atomic(
            settings, persona_id=persona_id, domain_id=dom_id,
            atomic_id=f"atom_dup_{idx}", rev_id=f"rev_dup_{idx}",
            content=dup_base + (" " * idx),
            importance=0.5, hours_ago=10 + idx, vector=[1.0, 0.0, 0.0],
        )
    _insert_atomic(
        settings, persona_id=persona_id, domain_id=dom_id,
        atomic_id="atom_rank5_target", rev_id="rev_r5",
        content=target_body,
        importance=0.5, hours_ago=20, vector=[0.92, 0.08, 0.0],
    )

    def _make_cand(aid: str, rev: str, content: str, rank_pos: int) -> dict[str, Any]:
        sha = hashlib.sha256(content.encode("utf-8")).hexdigest()
        return {
            "key": ("atomic_memory", aid, rev, 1),
            "source": {
                "source_kind": "atomic_memory",
                "entity_id": aid,
                "revision_id": rev,
                "title": "[工作] 2026-12-10",
                "body": content,
                "body_sha256": sha,
            },
            "content": content,
            "paragraph_no": 1,
            "score": 1.0 - rank_pos * 0.05,
        }

    cands = [
        _make_cand(f"atom_dup_{i}", f"rev_dup_{i}", dup_base + (" " * i), i)
        for i in range(1, 5)
    ] + [
        _make_cand("atom_rank5_target", "rev_r5", target_body, 5)
    ]
    retrieval = {
        "mode": "hybrid",
        "vector_mode": "ok",
        "sources": [c["source"] for c in cands],
        "dropped": [],
        "vector": list(cands),
        "keyword": list(cands),
        "cue": [],
    }

    async def _fail_rerank(*args, **kwargs):
        return None, "failed", 0.5

    monkeypatch.setattr(daily_recall_rank, "rerank", _fail_rerank)

    ranked = asyncio.run(
        daily_recall_rank.rank(
            _dummy_model, settings,
            message="限流策略与连接池泄漏排查结论",
            retrieval=retrieval,
            max_units=4,
        )
    )
    assert ranked["mode"].endswith("+degraded")
    cand_ids = [c["source"]["entity_id"] for c in ranked["candidates"]]
    assert "atom_rank5_target" in cand_ids, (
        f"降级分支在去重前就按 max_units=4 截断了 candidates，丢掉了第5名唯一目标: {cand_ids}"
    )


def test_failed_surface_degrades_gracefully_without_blocking_recall(tmp_path: Path, monkeypatch) -> None:
    """surface 构筑抛异常时应优雅降级为空，不影响精准召回正常注入。"""
    from app.services import daily_recall_surface

    settings = _make_settings(tmp_path)
    persona_id, dom_id = _seed_persona_and_domain(settings)
    body = "紧急回滚方案要求保留上一版本的只读索引快照，确保切换无损。"
    _insert_atomic(
        settings, persona_id=persona_id, domain_id=dom_id,
        atomic_id="atom_keep", rev_id="rev_keep", content=body,
        importance=0.6, hours_ago=5, vector=[1.0, 0.0, 0.0],
    )
    _patch_fake_embeddings(monkeypatch, [1.0, 0.0, 0.0])
    _patch_fake_router_and_rerank(monkeypatch, lambda item: 0.9)

    def _boom(*args, **kwargs):
        raise RuntimeError("simulated surface failure")

    monkeypatch.setattr(daily_recall_surface, "build_surface", _boom)

    prepared = asyncio.run(
        daily_recall_engine.prepare(
            settings=settings, request_model=_dummy_model,
            persona_id=persona_id, conversation_id="conv1", turn_id="turn_surf_err",
            current_message="紧急回滚方案和只读索引快照怎么做的？",
            max_chars=8000,
        )
    )
    assert not ((prepared.get("surface") or {}).get("ids") or [])
    recall_ids = [u["source"]["entity_id"] for u in (prepared.get("injected") or [])]
    assert "atom_keep" in recall_ids
