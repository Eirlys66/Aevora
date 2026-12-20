"""第三批 Q1：背景浮现 recent_important 相关性下限验收测试。"""
from __future__ import annotations

import dataclasses
import hashlib
import json
import math
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from app.clock import utcnow_iso
from app.config import Settings, load_settings
from app.db import connect, init_db
from app.services import daily_recall_surface as surface
from app.services.daily_recall_index import EMBED_RECIPE_VERSION
from app.services.daily_recall_shared import atomic_dedup_key


def _vec_for_cosine(c: float) -> list[float]:
    """与 query_vector=[1.0, 0.0] 精确成原始余弦 c 的二维单位向量。"""
    return [float(c), math.sqrt(max(0.0, 1.0 - float(c) * float(c)))]


def _make_settings(tmp_path: Path, **overrides) -> Settings:
    base = load_settings()
    settings = dataclasses.replace(
        base,
        root=tmp_path,
        projects_dir=tmp_path / "projects",
        artifacts_dir=tmp_path / "artifacts",
        daily_media_dir=tmp_path / "daily_media",
        db_path=tmp_path / "q1.db",
        **overrides,
    )
    init_db(settings.db_path)
    return settings


def _seed_persona(settings: Settings, persona_id: str = "p_q1") -> tuple[str, str, str]:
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
    return persona_id, "dom_work", "dom_priv"


def _insert_atomic(
    settings: Settings,
    *,
    persona_id: str,
    domain_id: str,
    atomic_id: str,
    content: str,
    importance: float,
    cosine: float | None = None,
    hours_ago: int = 12,
    model: str = "q1-embed",
) -> str:
    now = utcnow_iso()
    spoken_at = (datetime.now(timezone.utc) - timedelta(hours=hours_ago)).isoformat(timespec="seconds")
    rev_id = f"rev_{atomic_id}"
    sha = hashlib.sha256(content.encode("utf-8")).hexdigest()
    conn = connect(settings.db_path)
    try:
        conn.execute(
            "INSERT INTO daily_atomic_memories("
            "id, batch_id, item_ordinal, persona_id, conversation_id, status, current_revision_id, "
            "domain_id, spoken_at, created_at, updated_at"
            ") VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (atomic_id, None, 0, persona_id, "conv1", "active", None, domain_id, spoken_at, now, now),
        )
        conn.execute(
            "INSERT INTO daily_atomic_memory_revisions("
            "id, atomic_memory_id, persona_id, revision_no, state, content, content_sha256, "
            "event_date, entities_json, cues_json, importance, edit_origin, created_at"
            ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (rev_id, atomic_id, persona_id, 1, "current", content, sha,
             "2026-12-12", "[]", "[]", importance, "human", now),
        )
        conn.execute(
            "UPDATE daily_atomic_memories SET current_revision_id=? WHERE id=?",
            (rev_id, atomic_id),
        )
        if cosine is not None:
            vec = _vec_for_cosine(cosine)
            psg_id = f"psg_{atomic_id}_1"
            conn.execute(
                "INSERT INTO daily_recall_passages("
                "id, persona_id, source_kind, atomic_memory_id, entity_id, revision_id, paragraph_no, "
                "char_start, char_end, parser_version, generation, body_sha256, passage_sha256, "
                "content, state, created_at"
                ") VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (psg_id, persona_id, "atomic_memory", atomic_id, atomic_id, rev_id, 1,
                 0, len(content), "v1", 1, sha, sha, content, "active", now),
            )
            conn.execute(
                "INSERT INTO daily_recall_passage_embeddings("
                "passage_id, model, dimensions, vector_json, passage_sha256, created_at, recipe_version"
                ") VALUES(?,?,?,?,?,?,?)",
                (psg_id, model, len(vec), json.dumps(vec), sha, now, EMBED_RECIPE_VERSION),
            )
        conn.commit()
    finally:
        conn.close()
    return rev_id


def test_q1_recent_important_low_cosine_0459_blocked(tmp_path: Path) -> None:
    """importance=0.95、余弦=0.459（低于默认 0.55）：本轮不浮现，mode 不含 recent，dropped 记 recent_low_relevance。"""
    settings = _make_settings(tmp_path)
    pid, work, _ = _seed_persona(settings)
    _insert_atomic(
        settings, persona_id=pid, domain_id=work,
        atomic_id="atom_render_report",
        content="2026-12-12 渲染性能测试报告结论：长回复流式解析耗时下降 60%。",
        importance=0.95, cosine=0.459, hours_ago=18,
    )
    res = surface.build_surface(
        settings, pid, query_vector=[1.0, 0.0], embedding_model="q1-embed",
    )
    assert res["surfaced"] == []
    assert "recent" not in res["mode"]
    assert res["mode"] == "empty"
    assert {"atomic_memory_id": "atom_render_report", "reason": "recent_low_relevance"} in res["dropped"]


def test_q1_recent_important_cosine_060_surfaces_as_recent(tmp_path: Path) -> None:
    """importance=0.95、余弦=0.60（介于 0.55 与 0.65 之间）：仍浮现且 surfaced_by=recent_important。"""
    settings = _make_settings(tmp_path)
    pid, work, _ = _seed_persona(settings)
    _insert_atomic(
        settings, persona_id=pid, domain_id=work,
        atomic_id="atom_recent_ok",
        content="昨晚约好本周优先收口背景浮现的相关性下限与边界验证。",
        importance=0.95, cosine=0.60, hours_ago=12,
    )
    res = surface.build_surface(
        settings, pid, query_vector=[1.0, 0.0], embedding_model="q1-embed",
    )
    assert len(res["surfaced"]) == 1
    assert res["surfaced"][0]["atomic_memory_id"] == "atom_recent_ok"
    assert res["surfaced"][0]["surfaced_by"] == "recent_important"
    assert res["mode"] == "recent"


def test_q1_weak_topic_ge_065_unchanged(tmp_path: Path) -> None:
    """弱浮现（>= 0.65）行为保持不变，不受 recent_min_cosine 干扰。"""
    settings = _make_settings(tmp_path)
    pid, work, _ = _seed_persona(settings)
    _insert_atomic(
        settings, persona_id=pid, domain_id=work,
        atomic_id="atom_weak",
        content="晚饭计划去吃热腾腾的番茄牛腩面，顺便买点水果。",
        importance=0.4, cosine=0.72, hours_ago=96,
    )
    res = surface.build_surface(
        settings, pid, query_vector=[1.0, 0.0], embedding_model="q1-embed",
    )
    assert len(res["surfaced"]) == 1
    assert res["surfaced"][0]["atomic_memory_id"] == "atom_weak"
    assert res["surfaced"][0]["surfaced_by"] == "weak_topic"
    assert res["mode"] == "weak"


def test_q1_boundaries_zero_budget_dedup_private_visibility_unchanged(tmp_path: Path) -> None:
    """边界复核：0 条允许 / 预算不足 / 跨层去重 / private 排除 / visible_keys 排除均保持不变。"""
    settings = _make_settings(tmp_path)
    pid, work, priv = _seed_persona(settings)

    # 1) 空库 -> 0 条允许
    res_empty = surface.build_surface(settings, pid, query_vector=[1.0, 0.0], embedding_model="q1-embed")
    assert res_empty["surfaced"] == [] and res_empty["mode"] == "empty"

    # 2) private + visible + duplicate + valid backfill
    dup_body = "已经直注在上下文里的近期高优记忆，浮现层应当跳过并顺位补位。"
    vis_rev = _insert_atomic(
        settings, persona_id=pid, domain_id=work,
        atomic_id="atom_vis", content="可见条目不应重复浮现。",
        importance=0.98, cosine=0.90,
    )
    _insert_atomic(
        settings, persona_id=pid, domain_id=priv,
        atomic_id="atom_priv", content="私密域内容绝不浮现。",
        importance=0.99, cosine=0.95,
    )
    _insert_atomic(
        settings, persona_id=pid, domain_id=work,
        atomic_id="atom_dup", content=dup_body,
        importance=0.96, cosine=0.62,
    )
    _insert_atomic(
        settings, persona_id=pid, domain_id=work,
        atomic_id="atom_ok", content="合法补位的近期高优记忆，与当前话题有一定相关度。",
        importance=0.95, cosine=0.58,
    )

    dup_fp = atomic_dedup_key(dup_body, domain_name="工作", event_date="2026-12-12")
    res = surface.build_surface(
        settings, pid,
        query_vector=[1.0, 0.0], embedding_model="q1-embed",
        visible_keys={("atomic_memory", "atom_vis", vis_rev, 1)},
        exclude_body_fingerprints={dup_fp},
    )
    assert [i["atomic_memory_id"] for i in res["surfaced"]] == ["atom_ok"]
    assert res["mode"] == "recent"
    drop_map = {d["atomic_memory_id"]: d["reason"] for d in res["dropped"]}
    assert drop_map["atom_vis"] == "already_visible"
    assert drop_map["atom_dup"] == "duplicate_body_across_entities"
    assert "atom_priv" not in drop_map  # SQL 层直接排除

    # 3) 预算不足 -> over_budget 且不浮现
    _insert_atomic(
        settings, persona_id=pid, domain_id=work,
        atomic_id="atom_huge", content="超长记忆" * 500,
        importance=0.97, cosine=0.61,
    )
    res_budget = surface.build_surface(
        settings, pid,
        query_vector=[1.0, 0.0], embedding_model="q1-embed",
        exclude_atomic_ids=("atom_vis", "atom_dup", "atom_ok"),
        max_tokens=200,
    )
    assert res_budget["surfaced"] == [] and res_budget["mode"] == "empty"
    assert {"atomic_memory_id": "atom_huge", "reason": "over_budget"} in res_budget["dropped"]


def test_q1_config_default_and_invalid_bounds(monkeypatch) -> None:
    """配置缺失取默认 0.55；非法值（> 1 或 < -1）启动报错。"""
    monkeypatch.delenv("AEVORA_RECALL_SURFACE_RECENT_MIN_COSINE", raising=False)
    default_cfg = load_settings()
    assert default_cfg.recall_surface_recent_min_cosine == pytest.approx(0.55)

    monkeypatch.setenv("AEVORA_RECALL_SURFACE_RECENT_MIN_COSINE", "0.52")
    assert load_settings().recall_surface_recent_min_cosine == pytest.approx(0.52)

    for bad in ("1.01", "-1.01"):
        monkeypatch.setenv("AEVORA_RECALL_SURFACE_RECENT_MIN_COSINE", bad)
        with pytest.raises(ValueError):
            load_settings()


def test_q1_missing_query_vector_surfaces_zero_without_error(tmp_path: Path) -> None:
    """query_vector 缺失时全体 score 为 None，本轮 0 条浮现且不报错（不做无话题补位）。"""
    settings = _make_settings(tmp_path)
    pid, work, _ = _seed_persona(settings)
    _insert_atomic(
        settings, persona_id=pid, domain_id=work,
        atomic_id="atom_recent_novec",
        content="近三天重要事项，但本轮无查询向量时不应做无话题补位。",
        importance=0.96, cosine=0.80, hours_ago=6,
    )
    res = surface.build_surface(settings, pid, query_vector=None, embedding_model="")
    assert res["surfaced"] == []
    assert res["mode"] == "empty"
    assert {"atomic_memory_id": "atom_recent_novec", "reason": "recent_low_relevance"} in res["dropped"]
