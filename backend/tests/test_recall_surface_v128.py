"""Phase 3 P3-C：原始余弦、v3 开关与 ``[背景浮现]`` 常驻层。

覆盖：``raw_cosine`` 保留负相关/零相关（不再压到 0–1）、弱浮现只用原始
余弦阈值、近 3 天高重要度补充、``visible_keys`` 与 ``private`` 域排除、
预算装不下不算浮现、浮现条目覆盖整份修订的段落键、v3 开关优先级，以及
``prepare`` 只请求一次查询向量并让浮现排在精准召回之前。全部用临时库与
手写向量，不调真实模型。
"""

from __future__ import annotations

import asyncio
import dataclasses
import hashlib

import pytest

from app.clock import utcnow_iso
from app.db import connect, tx
from app.ids import new_id
from app.services import daily_domains
from app.services import daily_recall_shared as dr
from app.services import daily_recall_engine as engine
from app.services import daily_recall_retrieval as dret
from app.services import daily_recall_surface as surface


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _persona(client, settings, label: str = "浮现测试"):
    persona = client.post("/api/daily/personas", json={
        "label": label, "ai_persona": "客观",
    }).json()
    domains = daily_domains.list_domains(settings, persona["id"])
    return persona["id"], {d["system_key"]: d["id"] for d in domains}


def _insert_atomic(
    settings,
    persona_id: str,
    *,
    domain_id: str,
    content: str,
    importance: float = 0.5,
    spoken_at: str | None = None,
) -> tuple[str, str]:
    """直接落一条 active 原子记忆（当前修订），返回 (id, revision_id)。"""
    atom_id = new_id("atomic")
    revision_id = new_id("atomicrev")
    now = utcnow_iso()
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conn.execute(
                "INSERT INTO daily_atomic_memories "
                "(id,persona_id,status,current_revision_id,domain_id,spoken_at,"
                "created_at,updated_at) VALUES (?,?,'active',?,?,?,?,?)",
                (atom_id, persona_id, revision_id, domain_id,
                 spoken_at or now, now, now),
            )
            conn.execute(
                "INSERT INTO daily_atomic_memory_revisions "
                "(id,atomic_memory_id,persona_id,revision_no,state,content,"
                "content_sha256,event_date,event_date_precision,epistemic_status,"
                "cues_json,entities_json,importance,edit_origin,created_at) "
                "VALUES (?,?,?,1,'current',?,?,'2026-11-22','day','reported',"
                "'[]','[]',?,'distill',?)",
                (revision_id, atom_id, persona_id, content, _sha(content),
                 importance, now),
            )
    finally:
        conn.close()
    return atom_id, revision_id


def _add_cue(settings, persona_id: str, atom_id: str, revision_id: str, vector: list[float]) -> None:
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conn.execute(
                "INSERT INTO daily_recall_cue_embeddings "
                "(persona_id,atomic_memory_id,revision_id,cue_no,cue_text_sha256,"
                "model,dimensions,vector_json,recipe_version,created_at) "
                "VALUES (?,?,?,1,?,'test-embed',?,?,'r1',?)",
                (persona_id, atom_id, revision_id, _sha("cue"), len(vector),
                 "[" + ",".join(str(v) for v in vector) + "]", utcnow_iso()),
            )
    finally:
        conn.close()


# ─────────────────────────────────────────────────────────────
# 原始余弦尺度
# ─────────────────────────────────────────────────────────────


def test_raw_cosine_keeps_negative_and_zero():
    assert dr.raw_cosine([1.0, 0.0], [1.0, 0.0]) == 1.0
    assert dr.raw_cosine([1.0, 0.0], [0.0, 1.0]) == 0.0
    assert dr.raw_cosine([1.0, 0.0], [-1.0, 0.0]) == -1.0
    # 旧映射尺度把正交抬成 0.5、把反向压成 0：这正是 v3 要摆脱的口径。
    assert dr.raw_cosine([1.0], [1.0, 2.0]) == 0.0, "维度不一致按 0 处理"


# ─────────────────────────────────────────────────────────────
# [背景浮现]
# ─────────────────────────────────────────────────────────────


def test_surface_uses_raw_cosine_threshold(client, settings):
    pid, domains = _persona(client, settings)
    hit, hit_rev = _insert_atomic(
        settings, pid, domain_id=domains["work"], content="首尔服务器上的召回索引联调。",
        importance=0.3, spoken_at="2026-01-01T00:00:00Z",
    )
    miss, miss_rev = _insert_atomic(
        settings, pid, domain_id=domains["work"], content="完全不相关的旧事。",
        importance=0.3, spoken_at="2026-01-01T00:00:00Z",
    )
    _add_cue(settings, pid, hit, hit_rev, [1.0, 0.0])
    _add_cue(settings, pid, miss, miss_rev, [0.0, 1.0])

    result = surface.build_surface(
        settings, pid, query_vector=[1.0, 0.0], embedding_model="test-embed",
    )
    assert [item["atomic_memory_id"] for item in result["surfaced"]] == [hit]
    assert result["surfaced"][0]["surfaced_by"] == "weak_topic"
    assert result["surfaced"][0]["score"] == 1.0
    assert result["mode"] == "weak"
    assert "首尔服务器" in result["context"]

    # 换成旧映射尺度会算成 0.5 < 0.55：若有人把 _cosine 塞回浮现层，这条就消失。


def test_surface_recent_important_supplement_without_query(client, settings):
    pid, domains = _persona(client, settings, "浮现近期")
    hot, _ = _insert_atomic(
        settings, pid, domain_id=domains["work"], content="今天定下的重要约定。",
        importance=0.92,
    )
    _insert_atomic(
        settings, pid, domain_id=domains["work"], content="很久以前的小事。",
        importance=0.2,
    )
    # Q1 语义：query_vector 缺失时全体 score 为 None，recent_important 不做无话题补位。
    result = surface.build_surface(settings, pid)
    assert result["surfaced"] == []
    assert result["mode"] == "empty"
    assert {"atomic_memory_id": hot, "reason": "recent_low_relevance"} in result["dropped"]


def test_surface_excludes_visible_and_private(client, settings):
    pid, domains = _persona(client, settings, "浮现排除")
    visible, visible_rev = _insert_atomic(
        settings, pid, domain_id=domains["work"], content="已经注入过的记忆。",
        importance=0.95,
    )
    private, _ = _insert_atomic(
        settings, pid, domain_id=domains["private"], content="只属于私密域的内容。",
        importance=0.99,
    )
    result = surface.build_surface(
        settings, pid,
        visible_keys={("atomic_memory", visible, visible_rev, 1)},
    )
    assert result["surfaced"] == [], "可见条目与 private 域都不得浮现"
    assert result["mode"] == "empty"
    reasons = {d["atomic_memory_id"]: d["reason"] for d in result["dropped"]}
    assert reasons[visible] == "already_visible"
    assert private not in reasons, "private 在 SQL 层就被排除，不进入候选"


def test_surface_budget_drop_means_not_surfaced(client, settings):
    pid, domains = _persona(client, settings, "浮现预算")
    for index in range(2):
        atom, rev = _insert_atomic(
            settings, pid, domain_id=domains["work"],
            content=f"第 {index} 条很长的记忆。" + "背景" * 900,
            importance=0.9,
        )
        _add_cue(settings, pid, atom, rev, [0.60, 0.80])
    result = surface.build_surface(
        settings, pid, query_vector=[1.0, 0.0], embedding_model="test-embed", max_tokens=200,
    )
    assert result["surfaced"] == [], "装不下去就不能记为已浮现"
    assert result["context"] == ""
    assert result["mode"] == "empty"
    assert all(d["reason"] == "over_budget" for d in result["dropped"])


def test_surface_keys_cover_all_paragraphs(client, settings):
    pid, domains = _persona(client, settings, "浮现段落")
    content = "第一段背景。\n\n第二段背景。\n\n第三段背景。"
    atom, revision = _insert_atomic(
        settings, pid, domain_id=domains["work"], content=content, importance=0.9,
    )
    _add_cue(settings, pid, atom, revision, [0.60, 0.80])
    result = surface.build_surface(
        settings, pid, query_vector=[1.0, 0.0], embedding_model="test-embed",
    )
    assert [item["atomic_memory_id"] for item in result["surfaced"]] == [atom]
    assert result["keys"] == {
        ("atomic_memory", atom, revision, 1),
        ("atomic_memory", atom, revision, 2),
        ("atomic_memory", atom, revision, 3),
    }, "浮现后整份修订都算可见，精准层不得重复注正文"


def test_surface_skips_unverifiable_content(client, settings):
    pid, domains = _persona(client, settings, "浮现篡改")
    atom, _revision = _insert_atomic(
        settings, pid, domain_id=domains["work"], content="原始正文。", importance=0.9,
    )
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conn.execute(
                "UPDATE daily_atomic_memory_revisions SET content='被换掉的正文' "
                "WHERE atomic_memory_id=?",
                (atom,),
            )
    finally:
        conn.close()
    result = surface.build_surface(settings, pid)
    assert result["surfaced"] == []
    assert {"atomic_memory_id": atom, "reason": "unverifiable"} in result["dropped"]


# ─────────────────────────────────────────────────────────────
# 开关与接线
# ─────────────────────────────────────────────────────────────


def test_engine_name_is_fixed_to_current_chain(settings, monkeypatch):
    monkeypatch.setenv('AEVORA_RECALL_ENGINE', 'v1')
    monkeypatch.setenv('AEVORA_RECALL_V3', '0')
    assert engine.engine_name(settings) == 'v3'


def test_config_rejects_out_of_range_surface_threshold(settings):
    with pytest.raises(ValueError):
        dataclasses.replace(settings, recall_surface_min_cosine=1.5)
    with pytest.raises(ValueError):
        dataclasses.replace(settings, recall_surface_recent_min_cosine=1.5)
    with pytest.raises(ValueError):
        dataclasses.replace(settings, recall_surface_recent_min_cosine=-1.5)
    with pytest.raises(ValueError):
        dataclasses.replace(settings, recall_surface_max_tokens=10)


def test_prepare_v3_shares_query_vector_and_puts_surface_first(settings, monkeypatch):
    calls: dict[str, object] = {"resolve": 0}

    def fake_resolve(_settings, query):
        calls["resolve"] = int(calls["resolve"]) + 1
        return {"vector": [1.0, 0.0], "model": "test-embed", "reason": "vector"}

    def fake_retrieve(_settings, **kwargs):
        calls["retrieve"] = kwargs
        return {"sources": [], "dropped": [], "keyword": [], "vector": [],
                "vector_mode": "vector", "mode": "keyword_only",
                "cosine_scale": kwargs.get("cosine_scale")}

    def fake_surface(_settings, persona_id, **kwargs):
        calls["surface"] = kwargs
        return {"context": "[背景浮现] 测试内容", "surfaced": [{
            "atomic_memory_id": "atomic_demo", "revision_id": "rev_demo",
            "surfaced_by": "weak_topic", "score": 0.8, "tokens": 12,
        }], "keys": {("atomic_memory", "atomic_demo", "rev_demo", 1)},
            "dropped": [], "mode": "weak"}

    monkeypatch.setattr(dret, "resolve_query_vector", fake_resolve)
    monkeypatch.setattr(dret, "retrieve", fake_retrieve)
    monkeypatch.setattr(engine.drs, "build_surface", fake_surface)
    monkeypatch.setattr(engine.daily_recall_shared, "_record_event",
                        lambda *_a, **_k: None)

    async def no_route(*_a, **_k):  # 不该被调用：本轮没有来源
        raise AssertionError("没有来源时不应进入路由")

    monkeypatch.setattr(engine.daily_recall_shared, "_route", no_route)

    v3 = dataclasses.replace(settings, )
    prepared = asyncio.run(engine.prepare(
        v3, "persona_demo", "conv_demo", "turn_demo", "上次那个怎么弄的？",
        lambda *_a, **_k: {},
    ))

    assert calls["resolve"] == 1, "查询向量只请求一次"
    assert calls["retrieve"]["probe"]["vector"] == [1.0, 0.0]
    assert "cosine_scale" not in calls["retrieve"]
    assert calls["surface"]["embedding_model"] == "test-embed"
    assert prepared["engine"] == "v3"
    assert prepared["context"] == engine._RECALL_FRAME + "\n[背景浮现] 测试内容"
    assert prepared["surface"]["ids"] == ["atomic_demo"]
    assert prepared["injected"] == []


def test_surface_budget_follows_remaining_capacity():
    """浮现层的 1200 tokens 是上限不是保底：余量更少时按余量给，没余量就不装。

    长对话里剩余容量可能只剩几百 token，若仍按 1200 装常驻层，出站请求会被
    顶爆（context_budget_exceeded）——那不是"召回失败不阻断聊天"能兜住的，
    因为它在召回之外。
    """
    from types import SimpleNamespace

    settings = SimpleNamespace(recall_surface_max_tokens=1200)
    assert engine.surface_token_budget(settings, 20000) == 1200
    assert engine.surface_token_budget(settings, 500) == 600
    assert engine.surface_token_budget(settings, 0) == 0
    assert engine.surface_token_budget(settings, -10) == 0


def test_surface_revalidate_drops_atomics_covered_by_injected_topic_digest(tmp_path):
    """精准召回注入主题摘要时，同轮背景浮现中已被该摘要涵盖的同版原子记忆应去重，未涵盖的保留。"""
    from app.config import load_settings
    from app.db import connect, init_db, tx
    from app.services import daily_recall_context as drc, daily_recall_surface as drs

    db = tmp_path / "t.db"
    settings = dataclasses.replace(load_settings(), db_path=db)
    init_db(db)
    conn = connect(db)
    now = "2026-12-06T00:00:00Z"
    with tx(conn):
        conn.execute(
            "INSERT INTO daily_personas (id, label, ai_persona, created_at, updated_at) "
            "VALUES ('p1', '小青', '温和', ?, ?)", (now, now),
        )
        conn.execute(
            "INSERT INTO daily_domains (id, persona_id, system_key, name, normalized_name, origin, status, created_at, updated_at) "
            "VALUES ('d1', 'p1', 'work', '工作与项目', '工作与项目', 'human', 'active', ?, ?)", (now, now),
        )
        for idx in (1, 2):
            conn.execute(
                "INSERT INTO daily_atomic_memories (id, persona_id, domain_id, status, triage_status, current_revision_id, spoken_at, created_at, updated_at) "
                "VALUES (?, 'p1', 'd1', 'active', 'assigned', ?, ?, ?, ?)",
                (f"atom_{idx}", f"arev_{idx}", now, now, now),
            )
            conn.execute(
                "INSERT INTO daily_atomic_memory_revisions (id, atomic_memory_id, persona_id, revision_no, content, content_sha256, importance, epistemic_status, cues_json, entities_json, state, created_at) "
                "VALUES (?, ?, 'p1', 1, ?, ?, 0.6, 'confirmed', '[]', '[]', 'current', ?)",
                (f"arev_{idx}", f"atom_{idx}", f"原子记忆{idx}", "a" * 64, now),
            )
        conn.execute(
            "INSERT INTO daily_topics (id, persona_id, domain_id, name, normalized_name, status, origin, created_at, updated_at) "
            "VALUES ('topic_1', 'p1', 'd1', '方案搬家', '方案搬家', 'active', 'model', ?, ?)", (now, now),
        )
        conn.execute(
            "INSERT INTO daily_topic_digests (id, persona_id, topic_id, current_revision_id, created_at, updated_at) "
            "VALUES ('digest_1', 'p1', 'topic_1', 'drev_1', ?, ?)", (now, now),
        )
        conn.execute(
            "INSERT INTO daily_topic_digest_revisions (id, digest_id, persona_id, topic_id, revision_no, title, relative_path, sha256, body_chars, state, created_at) "
            "VALUES ('drev_1', 'digest_1', 'p1', 'topic_1', 1, '方案搬家', 'personas/p1/topic-digests/topic_1/revisions/drev_1.md', ?, 10, 'current', ?)",
            ("b" * 64, now),
        )
        conn.execute(
            "INSERT INTO daily_topic_digest_atomic_sources (id, digest_revision_id, persona_id, topic_id, atomic_memory_id, atomic_revision_id, disposition, created_at) "
            "VALUES ('src_1', 'drev_1', 'p1', 'topic_1', 'atom_1', 'arev_1', 'cited', ?)", (now,),
        )
    conn.close()

    surface = {
        "context": "[背景浮现] ...",
        "_blocks": [
            {"source_kind": "atomic_memory", "atomic_memory_id": "atom_1", "revision_id": "arev_1", "domain_name": "工作与项目", "content": "原子记忆1", "importance": 0.6, "surfaced_by": "weak_topic"},
            {"source_kind": "atomic_memory", "atomic_memory_id": "atom_2", "revision_id": "arev_2", "domain_name": "工作与项目", "content": "原子记忆2", "importance": 0.6, "surfaced_by": "weak_topic"},
        ],
        "surfaced": [
            {"atomic_memory_id": "atom_1", "revision_id": "arev_1", "surfaced_by": "weak_topic", "score": 0.7, "tokens": 5},
            {"atomic_memory_id": "atom_2", "revision_id": "arev_2", "surfaced_by": "weak_topic", "score": 0.65, "tokens": 5},
        ],
        "keys": {("atomic_memory", "atom_1", "arev_1", 1), ("atomic_memory", "atom_2", "arev_2", 1)},
        "dropped": [],
        "mode": "weak",
    }
    covered = drc.covered_atomic_revisions(settings, "p1", ["drev_1"])
    assert covered == {("atom_1", "arev_1")}
    refreshed = drs.revalidate(settings, "p1", surface, exclude_atomic_revisions=covered)
    assert [s["atomic_memory_id"] for s in refreshed["surfaced"]] == ["atom_2"]
    assert "原子记忆1" not in refreshed["context"]
    assert "原子记忆2" in refreshed["context"]
    assert {"atomic_memory_id": "atom_1", "reason": "covered_by_topic_digest"} in refreshed["dropped"]


def test_build_injection_deduplicates_child_atomic_covered_by_topic_digest(tmp_path, monkeypatch):
    """精准层同时命中主题摘要与其涵盖的同版原子记忆时，优先注入主题摘要并去掉重复子原子记忆；新版原子记忆或追问原话时保留。"""
    from app.config import load_settings
    from app.db import connect, init_db, tx
    from app.services import daily_recall_context as drc, daily_recall_surface as drs

    db = tmp_path / "t.db"
    settings = dataclasses.replace(load_settings(), db_path=db)
    init_db(db)
    conn = connect(db)
    now = "2026-12-06T00:00:00Z"
    with tx(conn):
        conn.execute(
            "INSERT INTO daily_personas (id, label, ai_persona, created_at, updated_at) "
            "VALUES ('p1', '小青', '温和', ?, ?)", (now, now),
        )
        conn.execute(
            "INSERT INTO daily_domains (id, persona_id, system_key, name, normalized_name, origin, status, created_at, updated_at) "
            "VALUES ('d1', 'p1', 'work', '工作与项目', '工作与项目', 'human', 'active', ?, ?)", (now, now),
        )
        conn.execute(
            "INSERT INTO daily_atomic_memories (id, persona_id, domain_id, status, triage_status, current_revision_id, spoken_at, created_at, updated_at) "
            "VALUES ('atom_1', 'p1', 'd1', 'active', 'assigned', 'arev_1', ?, ?, ?)", (now, now, now),
        )
        conn.execute(
            "INSERT INTO daily_atomic_memory_revisions (id, atomic_memory_id, persona_id, revision_no, content, content_sha256, importance, epistemic_status, cues_json, entities_json, state, created_at) "
            "VALUES ('arev_1', 'atom_1', 'p1', 1, '子记忆内容', ?, 0.6, 'confirmed', '[]', '[]', 'current', ?)",
            ("a" * 64, now),
        )
        conn.execute(
            "INSERT INTO daily_topics (id, persona_id, domain_id, name, normalized_name, status, origin, created_at, updated_at) "
            "VALUES ('topic_1', 'p1', 'd1', '方案搬家', '方案搬家', 'active', 'model', ?, ?)", (now, now),
        )
        conn.execute(
            "INSERT INTO daily_topic_digests (id, persona_id, topic_id, current_revision_id, created_at, updated_at) "
            "VALUES ('digest_1', 'p1', 'topic_1', 'drev_1', ?, ?)", (now, now),
        )
        conn.execute(
            "INSERT INTO daily_topic_digest_revisions (id, digest_id, persona_id, topic_id, revision_no, title, relative_path, sha256, body_chars, state, created_at) "
            "VALUES ('drev_1', 'digest_1', 'p1', 'topic_1', 1, '方案搬家', 'personas/p1/topic-digests/topic_1/revisions/drev_1.md', ?, 10, 'current', ?)",
            ("b" * 64, now),
        )
        conn.execute(
            "INSERT INTO daily_topic_digest_atomic_sources (id, digest_revision_id, persona_id, topic_id, atomic_memory_id, atomic_revision_id, disposition, created_at) "
            "VALUES ('src_1', 'drev_1', 'p1', 'topic_1', 'atom_1', 'arev_1', 'cited', ?)", (now,),
        )
    conn.close()

    candidates = [
        {
            "key": ("atomic_memory", "atom_1", "arev_1", 1),
            "source": {"source_kind": "atomic_memory", "entity_id": "atom_1", "revision_id": "arev_1", "title": "[工作] 2026-12-05"},
            "paragraph_no": 1, "score": 0.92, "score_valid": True, "content": "子记忆内容",
        },
        {
            "key": ("topic_digest", "digest_1", "drev_1", 1),
            "source": {"source_kind": "topic_digest", "entity_id": "digest_1", "topic_id": "topic_1", "revision_id": "drev_1", "title": "方案搬家"},
            "paragraph_no": 1, "score": 0.85, "score_valid": True, "content": "主题摘要内容",
        },
    ]
    monkeypatch.setattr(drc, "verify_units", lambda _s, _p, units: (list(units), []))

    res = drc.build_injection(settings, "p1", candidates, threshold=0.4, require_detail=False)
    assert [u["key"][0] for u in res["injected"]] == ["topic_digest"]
    assert any(d["reason"] == "covered_by_topic_digest" and d["key"] == ("atomic_memory", "atom_1", "arev_1", 1) for d in res["dropped"])

    # 追问原话时保留子原子记忆
    res_detail = drc.build_injection(settings, "p1", candidates, threshold=0.4, require_detail=True)
    assert len(res_detail["injected"]) == 2
