"""专用精排（rerank 协议）接入：协议选择、独立阈值、失败不退回聊天打分。

三条硬约束（用户口径）：
1. 配置并启用专用精排后**默认走专用接口**；
2. 专用接口失败 → 明确记录降级 + 保守检索兜底，**不**悄悄退回聊天模型评分；
3. 专用精排用独立阈值（0.40，实测校准），不照搬聊天打分的 0.65。
"""

from __future__ import annotations

import asyncio
import dataclasses
import json

import pytest

from app import model_profiles
from app.services import daily_recall_rank as rank
from app.services import daily_recall_rerank_api as rerank_api


def _pool(n: int = 3) -> list[dict]:
    return [
        {
            "key": ("atomic_memory", f"a{i}", "r1", 1),
            "content": f"第 {i} 条正文",
            "paragraph_no": 1,
            "rrf_score": 1.0 / (i + 1),
            "paths": {"keyword"},
            "source": {"source_kind": "atomic_memory", "entity_id": f"a{i}",
                       "revision_id": "r1", "title": f"标题{i}"},
        }
        for i in range(n)
    ]


def _api_profile(**extra) -> dict:
    return {"model": "BAAI/bge-reranker-v2-m3",
            "base_url": "https://api.siliconflow.cn/v1", "api_key": "k",
            "protocol": "api", **extra}


def _use_api(monkeypatch):
    """让 reranker 档案解析直接返回专用接口配置（不碰真实档案文件）。"""
    monkeypatch.setattr(rank, "get_chat_profile", lambda *_a, **_k: _api_profile())


def test_protocol_defaults_to_chat_and_accepts_api():
    assert rank.rerank_protocol({}) == "chat"
    assert rank.rerank_protocol({"protocol": "chat"}) == "chat"
    assert rank.rerank_protocol({"protocol": "API"}) == "api"
    assert rank.rerank_protocol({"protocol": "乱写"}) == "chat"


def test_api_threshold_is_independent_from_chat_threshold():
    assert rank._effective_threshold(_api_profile()) == rank.RERANK_API_THRESHOLD == 0.40
    assert rank._effective_threshold({"protocol": "chat"}) == 0.65
    # 档案显式阈值优先，两种协议都一样（换模型要能覆盖）。
    assert rank._effective_threshold(_api_profile(threshold=0.55)) == 0.55


def test_api_rerank_maps_scores_in_pool_order(monkeypatch):
    _use_api(monkeypatch)
    seen = {}

    def fake_api(profile, query, documents, **_kwargs):
        seen["documents"] = documents
        return {0: 0.12, 1: 0.87, 2: 0.44}

    monkeypatch.setattr(rerank_api, "rerank_documents", fake_api)
    scored, mode, threshold = asyncio.run(
        rank.rerank(lambda *_a, **_k: {}, None, "查询", _pool()))
    assert mode == "rerank_api" and threshold == 0.40
    assert [c["score"] for c in scored] == [0.87, 0.44, 0.12]
    assert all(c["score_valid"] for c in scored)
    assert seen["documents"][0].startswith("标题0"), "标题要一起送，正文才有指代对象"


def test_missing_score_is_not_silently_zero_but_flagged(monkeypatch):
    _use_api(monkeypatch)
    monkeypatch.setattr(rerank_api, "rerank_documents",
                        lambda *_a, **_k: {0: 0.9})
    scored, _mode, _threshold = asyncio.run(
        rank.rerank(lambda *_a, **_k: {}, None, "查询", _pool()))
    assert scored[0]["score_valid"] is True
    assert all(c["score_valid"] is False for c in scored[1:])


def test_api_failure_never_falls_back_to_chat_scoring(monkeypatch):
    _use_api(monkeypatch)
    """专用接口失败时，聊天模型连一次都不该被调用。"""
    chat_calls: list = []

    def boom(*_a, **_k):
        raise RuntimeError("无法连接重排模型或请求超时")

    def chat(*_a, **_k):
        chat_calls.append(1)
        raise AssertionError("专用精排失败不得退回聊天打分")

    monkeypatch.setattr(rerank_api, "rerank_documents", boom)
    result = asyncio.run(rank.rerank(chat, None, "查询", _pool()))
    assert result == (None, "rerank_api_failed", 0.40)
    assert chat_calls == []


def test_api_failure_degrades_to_conservative_selection(settings, monkeypatch):
    _use_api(monkeypatch)
    """失败后整条链路仍要给出保守候选，且标记来源可追溯。"""
    monkeypatch.setattr(rerank_api, "rerank_documents",
                        lambda *_a, **_k: (_ for _ in ()).throw(RuntimeError("down")))
    retrieval = {
        "sources": [{"source_kind": "atomic_memory", "entity_id": "a0",
                     "revision_id": "r1", "title": "标题0", "body": "第 0 条正文",
                     "spoken_at": "2026-11-01T00:00:00Z"}],
        "keyword": [{"source": {"source_kind": "atomic_memory", "entity_id": "a0",
                                "revision_id": "r1", "title": "标题0"},
                     "paragraph_no": 1, "content": "第 0 条正文", "score": 0.9,
                     "key": ("atomic_memory", "a0", "r1", 1)}],
        "vector": [{"source": {"source_kind": "atomic_memory", "entity_id": "a0",
                               "revision_id": "r1", "title": "标题0"},
                    "paragraph_no": 1, "content": "第 0 条正文", "score": 0.8,
                    "key": ("atomic_memory", "a0", "r1", 1)}],
        "cue": [], "entity": [], "mode": "keyword+vector", "vector_mode": "vector",
        "dropped": [],
    }
    result = asyncio.run(rank.rank(lambda *_a, **_k: {}, settings, message="查询",
                                   retrieval=retrieval))
    assert result["rerank_mode"] == "rerank_api_failed"
    assert [c["selection"] for c in result["selected"]] == ["conservative_rrf"]


def test_client_endpoint_normalization():
    assert rerank_api.endpoint("https://api.siliconflow.cn/v1") == \
        "https://api.siliconflow.cn/v1/rerank"
    assert rerank_api.endpoint("https://api.siliconflow.cn/v1/chat/completions") == \
        "https://api.siliconflow.cn/v1/rerank"
    assert rerank_api.endpoint("https://api.siliconflow.cn/v1/rerank/") == \
        "https://api.siliconflow.cn/v1/rerank"


def test_client_parses_results_and_rejects_missing_array(monkeypatch):
    class Response:
        def __init__(self, body: bytes):
            self.body = body

        def read(self, _limit=None):
            return self.body

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            return False

    body = json.dumps({"results": [{"index": 1, "relevance_score": 0.77},
                                   {"index": 9, "relevance_score": 0.5},
                                   {"index": 0, "relevance_score": "x"}]}).encode()
    monkeypatch.setattr(rerank_api.urllib.request, "urlopen",
                        lambda *_a, **_k: Response(body))
    assert rerank_api.rerank_documents(_api_profile(), "q", ["a", "b"]) == {1: 0.77}

    monkeypatch.setattr(rerank_api.urllib.request, "urlopen",
                        lambda *_a, **_k: Response(b'{"nope": 1}'))
    with pytest.raises(RuntimeError, match="results"):
        rerank_api.rerank_documents(_api_profile(), "q", ["a", "b"])


def test_profile_round_trip_persists_protocol(settings, tmp_path, monkeypatch):
    # 保存时会去上游探测窗口：这里只验协议字段，把网络那步替掉。
    monkeypatch.setattr(model_profiles, "validate_provider_wall",
                        lambda *_a, **_k: (None, ""))
    settings = dataclasses.replace(settings, root=tmp_path,
                                   db_path=tmp_path / "data" / "aevora.db")
    saved = model_profiles.save_profile(settings, "reranker", {
        "base_url": "https://api.siliconflow.cn/v1",
        "model": "BAAI/bge-reranker-v2-m3", "api_key": "secret",
        "protocol": "api", "threshold": 0.4,
    })
    assert saved["protocol"] == "api" and saved["threshold"] == 0.4
    assert model_profiles.get_chat_profile(settings, "reranker")["protocol"] == "api"

    with pytest.raises(model_profiles.InvalidRequest):
        model_profiles.save_profile(settings, "reranker", {
            "base_url": "https://api.siliconflow.cn/v1",
            "model": "BAAI/bge-reranker-v2-m3", "protocol": "grpc",
        })
