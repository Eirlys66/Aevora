"""召回底座第三步：RRF 融合、精排与去重（docs/26 §六/§九/§十一.3）。

覆盖：RRF 名次公式与缺路不贡献、精排成功/回退/失败/无档四态、分数
截断与非法 ref 丢弃、去重三因（段号/正文 hash/语义重复组）、互补细节
不误删（§六.5）、阈值选择、保守兜底两路/单路、端到端双来源排序。
不调用真实模型，也不发真实网络请求。
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
import hashlib
import json
import uuid
from pathlib import Path

import pytest

import pytest
from cleanup_fixtures import without_legacy_tables

@pytest.fixture(autouse=True)
def current_schema(client, settings):
    without_legacy_tables(settings)


from app.services import daily_model_io
from app.db import connect, tx
from recall_fixtures import make_digest, revise_digest
from app.services import daily_recall_index as dri
from app.services import daily_recall_rank as drr
from app.services import daily_recall_retrieval as dret


# ─────────────────────────────────────────────────────────────
# 夹具助手（与 test_recall_retrieval 同口径）
# ─────────────────────────────────────────────────────────────


def _persona(client):
    response = client.post("/api/daily/personas", json={"label": "排序测试人格", "ai_persona": "简洁"})
    assert response.status_code == 201, response.text
    return response.json()


def _conversation(client, persona_id: str):
    response = client.post("/api/daily/conversations", json={"persona_id": persona_id})
    assert response.status_code == 201, response.text
    return response.json()


def _configure(client, role: str, model: str | None = None):
    payload = {
        "base_url": "https://provider.invalid/v1",
        "model": model or f"test-{role}",
        "api_key": "secret",
    }
    response = client.put(f"/api/daily/model-profiles/{role}", json=payload)
    assert response.status_code == 200, response.text


def _pop_profile(settings, *roles):
    """client 夹具不清理 model_profiles.json：显式摘掉角色保证可复现。"""
    path = settings.db_path.parent / "model_profiles.json"
    data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    for role in roles:
        data.pop(role, None)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def _seed_one_turn(client, settings, monkeypatch, *, key="seed-turn-0001"):
    def fake(profile, messages, tools=None):
        return {"content": "收到。", "tool_calls": []}

    monkeypatch.setattr(daily_model_io, "_request_model", fake)
    for role in ("assistant_primary", "memory_processing"):
        _configure(client, role)
    persona = _persona(client)
    conv = _conversation(client, persona["id"])
    response = client.post(
        f"/api/daily/conversations/{conv['id']}/turns",
        json={"content": "排序测试的消息内容，一句话。", "idempotency_key": key},
    )
    assert response.status_code == 200, response.text
    conn = connect(settings.db_path)
    try:
        user_id = conn.execute("SELECT id FROM daily_source_messages LIMIT 1").fetchone()[0]
        asst_id = conn.execute("SELECT id FROM daily_messages LIMIT 1").fetchone()[0]
    finally:
        conn.close()
    return persona["id"], user_id, asst_id


T1_BODY = "# 搬家第一批\n\n签约文华苑，定金交了三成。\n\n物业说下月一号可以收房。"
DIGEST_BODY = "# 团子健康档案\n\n三针疫苗已全部接种，兽医说体重达标。\n\n下周约绝育手术。"


def _create_recall_digest(settings, persona_id, user_id, asst_id, *,
                     key="t1-key-00000001", body=T1_BODY):
    return make_digest(settings, persona_id, "搬家执行与待办", body)


def _create_active_digest(settings, persona_id, *, body=DIGEST_BODY):
    token = uuid.uuid4().hex[:12]
    topic_id, digest_id, rev_id = f"topic_{token}", f"dgst_{token}", f"drev_{token}"
    relative = f"personas/{persona_id}/topic-digests/{topic_id}/revisions/{rev_id}.md"
    root = Path(settings.db_path.parent) / "memories"
    target = root / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(body, encoding="utf-8")
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conn.execute(
                "INSERT INTO daily_topics (id,persona_id,name,normalized_name,status,origin,created_at,updated_at) VALUES (?,?,?,?,?,'model',?,?)",
                (topic_id,persona_id,f"主题{token}",f"主题{token}","active","2026-11-01T00:00:00+00:00","2026-11-01T00:00:00+00:00",),
            )
            conn.execute(
                "INSERT INTO daily_topic_digests (id,persona_id,topic_id,"
                "current_revision_id,status,created_at,updated_at) "
                "VALUES (?,?,?,NULL,'ok',?,?)",
                (digest_id, persona_id, topic_id,
                 "2026-11-01T00:00:00+00:00", "2026-11-01T00:00:00+00:00"),
            )
            conn.execute(
                "INSERT INTO daily_topic_digest_revisions (id,digest_id,persona_id,"
                "topic_id,revision_no,title,relative_path,sha256,body_chars,state,"
                "model_role,prompt_version,created_at) "
                "VALUES (?,?,?,?,1,'团子健康档案',?,?,?,?,'topic_digest','',?)",
                (rev_id, digest_id, persona_id, topic_id, relative,
                 hashlib.sha256(body.encode("utf-8")).hexdigest(),
                 len(body), "current", "2026-11-01T00:00:00+00:00"),
            )
            conn.execute(
                "UPDATE daily_topic_digests SET current_revision_id=? WHERE id=?",
                (rev_id, digest_id),
            )
    finally:
        conn.close()
    return digest_id


def _build_index_vectors(monkeypatch):
    def fake(profile, texts):
        return [[1.0, 0.0] if "文华苑" in t else [0.0, 1.0] for t in texts]
    monkeypatch.setattr(dri, "_request_embeddings", fake)


def _rerank_model(scores: dict[int, float], redundant: dict[int, list[int]] | None = None):
    def fake(profile, messages, tools=None):
        payload = {"scores": [
            {"ref": ref, "score": score, "redundant_with": (redundant or {}).get(ref, [])}
            for ref, score in scores.items()
        ]}
        return {"content": json.dumps(payload, ensure_ascii=False), "tool_calls": []}
    return fake


def _src(kind, entity, rev="rev1", title="标题"):
    return {"source_kind": kind, "entity_id": entity, "revision_id": rev, "title": title}


def _cand(kind, entity, para, *, rev="rev1", content="正文", score=0.0,
          rrf=0.01, paths=("keyword",), redundant=None, title="标题"):
    return {
        "key": (kind, entity, rev, para), "source": _src(kind, entity, rev, title),
        "paragraph_no": para, "content": content, "score": score,
        "rrf_score": rrf, "paths": set(paths),
        "redundant_refs": set(redundant or ()),
    }


# ─────────────────────────────────────────────────────────────
# RRF 融合
# ─────────────────────────────────────────────────────────────


def test_rrf_merge_formula_and_common_first():
    batch = _src("topic_digest", "m1")
    kw = [{"source": batch, "paragraph_no": 1, "content": "共同命中段落"},
          {"source": batch, "paragraph_no": 2, "content": "只在关键词路的段落"}]
    vec = [{"source": batch, "paragraph_no": 1, "content": "共同命中段落"}]
    fused = drr.rrf_merge_paths({"keyword": kw, "vector": vec})
    # 共同命中：1/(60+1) + 1/(60+1)；单路：1/(60+2)
    assert fused[0]["paragraph_no"] == 1
    assert abs(fused[0]["rrf_score"] - (1/61 + 1/61)) < 1e-12
    assert abs(fused[1]["rrf_score"] - 1/62) < 1e-12
    assert fused[0]["paths"] == {"keyword", "vector"}
    assert fused[1]["paths"] == {"keyword"}
    # 关键词名次：共同段第 1，单路段第 2
    assert fused[0]["keyword_rank"] == 1 and fused[0]["vector_rank"] == 1
    assert fused[1]["keyword_rank"] == 2 and "vector_rank" not in fused[1]


def test_rrf_merge_empty():
    assert drr.rrf_merge_paths({"keyword": [], "vector": []}) == []


# ─────────────────────────────────────────────────────────────
# 精排
# ─────────────────────────────────────────────────────────────


def test_rerank_success_with_redundant(client, settings):
    _configure(client, "reranker")
    pool = [_cand("topic_digest", "m1", 1), _cand("topic_digest", "m1", 2), _cand("topic_digest", "d1", 1)]
    scored, mode, _threshold = asyncio.run(drr.rerank(
        _rerank_model({1: 0.9, 2: 0.4}, {1: [2]}), settings, "当前消息", pool))
    assert mode == "reranker"
    assert scored[0]["paragraph_no"] == 1 and scored[0]["score"] == 0.9
    assert scored[0]["redundant_refs"] == {pool[1]["key"]}
    assert scored[1]["score"] == 0.4


def test_rerank_fallback_to_memory_processing(client, settings):
    _pop_profile(settings, "reranker")
    _configure(client, "memory_processing")
    pool = [_cand("topic_digest", "m1", 1)]
    scored, mode, _threshold = asyncio.run(drr.rerank(_rerank_model({1: 0.8}), settings, "消息", pool))
    assert mode == "memory_processing_fallback"
    assert scored[0]["score"] == 0.8


def test_rerank_invalid_output_degrades(client, settings):
    _configure(client, "reranker")

    def broken(profile, messages, tools=None):
        return {"content": "这不是 JSON", "tool_calls": []}
    scored, mode, _threshold = asyncio.run(drr.rerank(broken, settings, "消息", [_cand("topic_digest", "m1", 1)]))
    assert scored is None and mode == "rerank_failed"


def test_rerank_unavailable(client, settings):
    _pop_profile(settings, "reranker", "memory_processing")
    scored, mode, _threshold = asyncio.run(
        drr.rerank(_rerank_model({1: 0.8}), settings, "消息", [_cand("topic_digest", "m1", 1)]))
    assert scored is None and mode == "rerank_unavailable"


def test_rerank_clamps_and_ignores_invalid_refs(client, settings):
    _configure(client, "reranker")
    pool = [_cand("topic_digest", "m1", 1), _cand("topic_digest", "m1", 2)]

    def fake(profile, messages, tools=None):
        payload = {"scores": [
            {"ref": 1, "score": 2.5, "redundant_with": [2, 99, 1]},   # 截断/越界/自引
            {"ref": 9, "score": 0.9},                                  # 越界 ref 丢弃
        ]}
        return {"content": json.dumps(payload), "tool_calls": []}
    scored, mode, _threshold = asyncio.run(drr.rerank(fake, settings, "消息", pool))
    assert mode == "reranker"
    assert scored[0]["score"] == 1.0
    assert scored[0]["redundant_refs"] == {pool[1]["key"]}, "越界与自引必须剔除"
    assert scored[1]["score"] == 0.0, "未给分的候选按 0 分处理"


# ─────────────────────────────────────────────────────────────
# 去重与选择
# ─────────────────────────────────────────────────────────────


def test_dedupe_keeps_same_text_at_different_positions():
    """同一份批次 T1 里两段同文可能是两件事：不能按正文 hash 删。"""
    a = _cand("topic_digest", "m1", 1, content="最后我还是取消了。", score=0.9)
    b = _cand("topic_digest", "m1", 3, content="最后我还是取消了。", score=0.5)
    kept, dropped = drr.dedupe([a, b])
    assert [k["key"] for k in kept] == [a["key"], b["key"]]
    assert dropped == []


def test_dedupe_drops_same_position_only():
    """确定性去重只认"同一版本、同一段落位置"被重复命中。"""
    a = _cand("topic_digest", "m1", 1, content="同一段正文。", score=0.9)
    b = _cand("topic_digest", "m1", 1, content="同一段  正文。", score=0.5)
    kept, dropped = drr.dedupe([a, b])
    assert [k["key"] for k in kept] == [a["key"]]
    assert dropped[0]["reason"] == "duplicate_position"
    assert dropped[0]["candidate"]["key"] == b["key"]


def test_dedupe_keeps_same_text_from_another_source():
    """正文相同但来源不同：可能是两件事，裸 hash 不能删掉其中一条。"""
    a = _cand("topic_digest", "m1", 1, content="最后我还是取消了。", score=0.9, title="杭州出差")
    b = _cand("topic_digest", "d1", 3, content="最后我还是取消了。", score=0.8, title="成都旅行")
    kept, dropped = drr.dedupe([a, b])
    assert [k["key"] for k in kept] == [a["key"], b["key"]]
    assert dropped == []


def test_dedupe_redundant_group_keeps_highest():
    high = _cand("topic_digest", "m1", 1, content="完整版：定金三成，含收据编号。", score=0.9,
                 redundant={("topic_digest", "m1", "rev1", 2)})
    low = _cand("topic_digest", "m1", 2, content="定金三成。", score=0.6)
    kept, dropped = drr.dedupe([high, low])
    assert [k["key"] for k in kept] == [high["key"]]
    assert dropped[0]["reason"] == "redundant"


def test_dedupe_marks_from_lower_do_not_drop_higher():
    # 反向标记：低分项标了高分项；高分项先被保留，低分项因 redundant 丢弃
    high = _cand("topic_digest", "m1", 1, content="完整版正文。", score=0.9)
    low = _cand("topic_digest", "m1", 2, content="简略版正文。", score=0.6, redundant={high["key"]})
    kept, dropped = drr.dedupe([high, low])
    assert [k["key"] for k in kept] == [high["key"]]
    assert dropped[0]["reason"] == "redundant"


def test_dedupe_does_not_merge_partial_containment():
    """一方带额外纠正/细节不算重复（§六.5）：无显式标记就都保留。"""
    detail = _cand("topic_digest", "m1", 1,
                   content="后来确认：定金交了三成，比口头说的两成多。", score=0.8)
    brief = _cand("topic_digest", "d1", 1, content="定金交了三成。", score=0.7)
    kept, dropped = drr.dedupe([detail, brief])
    assert len(kept) == 2 and dropped == []


def test_select_threshold_and_units():
    kept = [
        _cand("topic_digest", "m1", 1, score=0.9),
        _cand("topic_digest", "m1", 2, score=0.66),
        _cand("topic_digest", "m1", 3, score=0.65),
        _cand("topic_digest", "m1", 4, score=0.64),
    ]
    selected = drr.select(kept)
    assert [c["paragraph_no"] for c in selected] == [1, 2, 3], "0.65 恰好在阈值上，三个达标单元均可注入"


def test_conservative_fallback_two_paths_common_first():
    batch = _src("topic_digest", "m1")
    fused = [
        {"key": ("topic_digest", "m1", "rev1", 1), "source": batch, "paragraph_no": 1,
         "content": "共同命中", "rrf_score": 0.03, "paths": {"keyword", "vector"}},
        {"key": ("topic_digest", "m1", "rev1", 2), "source": batch, "paragraph_no": 2,
         "content": "只关键词路", "rrf_score": 0.016, "paths": {"keyword"}},
    ]
    retrieval = {"mode": "keyword+vector", "keyword": [1], "vector": [1]}
    selected = drr.conservative_fallback(SimpleNamespace(), fused, retrieval)
    assert len(selected) == 1 and selected[0]["paragraph_no"] == 1
    assert selected[0]["selection"] == "conservative_rrf"


def test_conservative_fallback_no_common_hits_empty():
    batch = _src("topic_digest", "m1")
    fused = [
        {"key": ("topic_digest", "m1", "rev1", 1), "source": batch, "paragraph_no": 1,
         "content": "只关键词路", "rrf_score": 0.02, "paths": {"keyword"}},
    ]
    retrieval = {"mode": "keyword+vector", "keyword": [1], "vector": [1]}
    assert drr.conservative_fallback(SimpleNamespace(), fused, retrieval) == []


def test_conservative_fallback_single_path_tops_one():
    batch = _src("topic_digest", "m1")
    fused = [
        {"key": ("topic_digest", "m1", "rev1", 1), "source": batch, "paragraph_no": 1,
         "content": "第一名", "rrf_score": 0.02, "paths": {"keyword"},
         "keyword_score": 0.8},
        {"key": ("topic_digest", "m1", "rev1", 2), "source": batch, "paragraph_no": 2,
         "content": "第二名", "rrf_score": 0.01, "paths": {"keyword"},
         "keyword_score": 0.2},
    ]
    retrieval = {"mode": "keyword_only", "keyword": [1], "vector": []}
    selected = drr.conservative_fallback(
        SimpleNamespace(recall_fallback_min_keyword_score=0.5), fused, retrieval)
    assert len(selected) == 1 and selected[0]["selection"] == "single_path_fallback"


# ─────────────────────────────────────────────────────────────
# 端到端（真实检索输出 → rank）
# ─────────────────────────────────────────────────────────────


def _seed_dual_source(client, settings, monkeypatch):
    persona_id, user_id, asst_id = _seed_one_turn(client, settings, monkeypatch)
    _configure(client, "embedding")
    _create_recall_digest(settings, persona_id, user_id, asst_id)
    _create_active_digest(settings, persona_id)
    _build_index_vectors(monkeypatch)
    assert dri.run_index_round(settings)["succeeded"] >= 1
    monkeypatch.setattr(dret, "_request_embeddings",
                        lambda profile, texts: [[1.0, 0.0] for _ in texts])
    return persona_id


def test_rank_end_to_end(client, settings, monkeypatch):
    _configure(client, "reranker")
    persona_id = _seed_dual_source(client, settings, monkeypatch)
    retrieval = dret.retrieve(settings, persona_id=persona_id, query="文华苑 定金")
    assert retrieval["mode"] == "keyword+vector"
    result = asyncio.run(drr.rank(
        _rerank_model({1: 0.9, 2: 0.3}), settings, message="文华苑 定金",
        retrieval=retrieval))
    assert result["mode"] == "keyword+vector+rerank"
    assert result["rerank_mode"] == "reranker"
    assert result["selected"], "共同命中的文华苑单元应入选"
    assert result["selected"][0]["score"] >= drr.RERANK_THRESHOLD
    assert result["fused_count"] == len(result["pool"])


def test_rank_degrades_when_rerank_fails(client, settings, monkeypatch):
    persona_id = _seed_dual_source(client, settings, monkeypatch)
    retrieval = dret.retrieve(settings, persona_id=persona_id, query="文华苑 定金")

    def broken(profile, messages, tools=None):
        raise RuntimeError("reranker down")
    result = asyncio.run(drr.rank(broken, settings, message="文华苑 定金",
                                  retrieval=retrieval))
    assert result["mode"] == "keyword+vector+degraded"
    assert result["rerank_mode"] == "rerank_failed"
    assert result["selected"], "两路共同命中应保守入选"
    assert result["selected"][0]["selection"] == "conservative_rrf"
    assert all(c["paths"] == {"keyword", "vector"} for c in result["selected"])


# ─────────────────────────────────────────────────────────────
# 精排池：保底席位 + 精排前确定性去重 + 阈值随档案
# ─────────────────────────────────────────────────────────────


def _hit(kind, entity, para, *, rev="rev1", content="正文"):
    return {"source": _src(kind, entity, rev), "paragraph_no": para, "content": content}


def _configure_threshold(client, role: str, threshold):
    payload = {"base_url": "https://provider.invalid/v1", "model": f"test-{role}",
               "api_key": "secret", "threshold": threshold}
    response = client.put(f"/api/daily/model-profiles/{role}", json=payload)
    assert response.status_code == 200, response.text


def test_rerank_pool_protects_single_path_top():
    """RRF 共识偏好压不过保底席位：关键词第 1 的单路强命中必须进池。

    构造：向量路 20 个候选同时占据关键词路 4-23 名（双路共同命中，
    rrf ≥ 2/80 > 1/61），关键词 1-3 名是单路命中。不加保护时融合序前
    20 恰好全是双路候选，单路第一在进精排前就被挤掉。
    """
    shared = [_hit("topic_digest", f"m{i}", 1, content=f"共同候选{i}") for i in range(20)]
    kw = [_hit("topic_digest", "kw1", 1, content="关键词第一的单路命中"),
          _hit("topic_digest", "kw2", 1, content="关键词第二的单路命中"),
          _hit("topic_digest", "kw3", 1, content="关键词第三的单路命中")] + shared
    vec = list(shared)
    fused = drr.rrf_merge_paths({"keyword": kw, "vector": vec})
    assert len(fused) == 23
    assert all(c["paths"] == {"keyword", "vector"} for c in fused[:20])
    pool, pre_dropped = drr._rerank_pool(fused, {"keyword": kw, "vector": vec})
    keys = {c["key"] for c in pool}
    assert len(pool) == 20, "池总量仍受上限约束"
    for entity in ("kw1", "kw2", "kw3"):
        assert ("topic_digest", entity, "rev1", 1) in keys, f"{entity} 必须有保底席位"
    assert pre_dropped == []


def test_rerank_pool_keeps_same_text_at_different_paragraphs():
    """精排前也不按正文去重：同一张批次 T1 里两段同文可能是两件事。"""
    kw = [_hit("topic_digest", "m1", 1, content="最后我还是取消了。"),
          _hit("topic_digest", "m1", 2, content="最后我还是取消了。"),
          _hit("topic_digest", "m2", 1, content="另一段正文。")]
    fused = drr.rrf_merge_paths({"keyword": kw, "vector": []})
    pool, pre_dropped = drr._rerank_pool(fused, {"keyword": kw, "vector": []})
    assert pre_dropped == []
    assert [(c["source"]["entity_id"], c["paragraph_no"]) for c in pool] == [
        ("m1", 1), ("m1", 2), ("m2", 1)]


def test_rerank_pool_drops_duplicate_position_defensively():
    """同位置重复才是真副本（合并多版本命中时才可能出现），保留先到项。"""
    kw = [_hit("topic_digest", "m1", 1, content="甲"), _hit("topic_digest", "m2", 1, content="乙")]
    fused = drr.rrf_merge_paths({"keyword": kw, "vector": []})
    pool, pre_dropped = drr._rerank_pool(fused + [dict(fused[0])],
                                         {"keyword": kw, "vector": []})
    assert len(pool) == 2
    assert pre_dropped[0]["reason"] == "duplicate_position_pre_rerank"


def test_rerank_pool_no_dedup_on_distinct_content():
    kw = [_hit("topic_digest", "m1", 1, content="甲"), _hit("topic_digest", "m2", 1, content="乙")]
    fused = drr.rrf_merge_paths({"keyword": kw, "vector": []})
    pool, pre_dropped = drr._rerank_pool(fused, {"keyword": kw, "vector": []})
    assert len(pool) == 2 and pre_dropped == []


def test_rank_end_to_end_keeps_same_text_and_applies_profile_threshold(
        client, settings):
    """端到端：同文不同段都进精排；档案阈值覆盖选择。"""
    _pop_profile(settings, "reranker", "memory_processing")
    _configure_threshold(client, "reranker", 0.9)
    kw = [_hit("topic_digest", "m1", 1, content="最后我还是取消了。"),
          _hit("topic_digest", "m1", 2, content="最后我还是取消了。"),
          _hit("topic_digest", "m2", 1, content="独立正文。")]
    retrieval = {"keyword": kw, "vector": [], "mode": "keyword_only"}
    result = asyncio.run(drr.rank(
        _rerank_model({1: 0.8, 2: 0.7, 3: 0.6}), settings, message="消息",
        retrieval=retrieval))
    assert result["rerank_threshold"] == 0.9
    assert result["dropped"] == [], "同文不同段不是副本，精排前不该删"
    assert len(result["candidates"]) == 3, "三条都要过精排"
    assert result["selected"] == [], "0.8/0.7/0.6 都低于档案阈值 0.9"
    assert result["mode"] == "keyword_only+rerank"


def test_rank_explicit_threshold_overrides_profile(client, settings):
    _pop_profile(settings, "reranker", "memory_processing")
    _configure_threshold(client, "reranker", 0.9)
    kw = [_hit("topic_digest", "m1", 1, content="甲")]
    retrieval = {"keyword": kw, "vector": [], "mode": "keyword_only"}
    result = asyncio.run(drr.rank(
        _rerank_model({1: 0.8}), settings, message="消息", retrieval=retrieval,
        threshold=0.5))
    assert result["rerank_threshold"] == 0.5
    assert [c["key"] for c in result["selected"]] == [("topic_digest", "m1", "rev1", 1)]


def test_resolve_threshold_defaults_without_profiles(client, settings):
    _pop_profile(settings, "reranker", "memory_processing")
    assert drr.resolve_threshold(settings) == drr.RERANK_THRESHOLD


def test_resolve_threshold_follows_reranker_profile(client, settings):
    _pop_profile(settings, "reranker", "memory_processing")
    _configure_threshold(client, "reranker", 0.9)
    assert drr.resolve_threshold(settings) == 0.9


def test_resolve_threshold_fallback_uses_memory_processing(client, settings):
    """reranker 缺档回退 memory_processing 时，阈值也跟着回退档案走。"""
    _pop_profile(settings, "reranker")
    _configure_threshold(client, "memory_processing", 0.5)
    assert drr.resolve_threshold(settings) == 0.5


def test_resolve_threshold_ignores_invalid_profile_value(client, settings):
    """档案里塞了非法阈值（越界/非数字）→ 回退常量，不炸。"""
    _pop_profile(settings, "reranker", "memory_processing")
    _configure_threshold(client, "reranker", 0.9)
    path = settings.db_path.parent / "model_profiles.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["reranker"]["threshold"] = "not-a-number"
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    assert drr.resolve_threshold(settings) == drr.RERANK_THRESHOLD


def test_get_chat_profile_passes_threshold_through(client, settings):
    from app.model_profiles import get_chat_profile
    _pop_profile(settings, "reranker", "memory_processing")
    _configure_threshold(client, "reranker", 0.9)
    assert get_chat_profile(settings, "reranker")["threshold"] == 0.9
    _configure(client, "memory_processing")
    assert "threshold" not in get_chat_profile(settings, "memory_processing"), \
        "未配置阈值时不得出现该键"


def test_save_profile_threshold_validation_and_roundtrip(client, settings):
    import app.model_profiles as mp
    _pop_profile(settings, "reranker")
    base = {"base_url": "https://provider.invalid/v1", "model": "m", "api_key": "k"}
    with pytest.raises(mp.InvalidRequest):
        mp.save_profile(settings, "reranker", {**base, "threshold": 7})
    with pytest.raises(mp.InvalidRequest):
        mp.save_profile(settings, "reranker", {**base, "threshold": "abc"})
    saved = mp.save_profile(settings, "reranker", {**base, "threshold": 0.8})
    assert saved["threshold"] == 0.8
    # 未传保留旧值；显式 null 清除
    saved = mp.save_profile(settings, "reranker", dict(base))
    assert saved["threshold"] == 0.8
    saved = mp.save_profile(settings, "reranker", {**base, "threshold": None})
    assert saved["threshold"] is None
    # 清除后 JSON 里不残留键
    path = settings.db_path.parent / "model_profiles.json"
    assert "threshold" not in json.loads(path.read_text(encoding="utf-8"))["reranker"]
