"""Debug 面板逐条去向：四路命中 / 原始分 / 精排分 / 阈值 / 结论。

面板的可信度取决于"看到的 = 真发出去的"：这份测试盯三件事——

1. 每条候选都有结论（注入 / 某个具体丢弃原因 / 名额之外），不出现静默消失；
2. 精排侧已经剔除的候选（去重/语义重复）也进表，否则候选池条数与去向表
   条数对不上，看着像丢数据；
3. 直注与"实际发送"是两层单独的记录：直注发生在召回之外，发送是复核之后
   的结果，两者都不能混进"召回注入"里。
"""

from __future__ import annotations

import asyncio

from app.services import daily_recall_context as drc
from app.services import daily_recall_diagnostics as diag
from app.services import daily_recall_engine as engine


def _unit(atom: str, score: float, *, paths=("keyword",), **extra):
    return {
        "key": ("atomic_memory", atom, "r1", 1),
        "score": score,
        "rrf_score": 0.5,
        "paths": set(paths),
        "content": f"正文-{atom}",
        "source": {"source_kind": "atomic_memory", "entity_id": atom,
                   "revision_id": "r1", "title": f"记忆-{atom}"},
        "paragraph_no": 1,
        **extra,
    }


def test_decisions_cover_every_candidate():
    candidates = [_unit("a", 0.9), _unit("b", 0.2), _unit("c", 0.8)]
    injected = [candidates[0]]
    dropped = [
        {"key": candidates[1]["key"], "reason": "below_threshold"},
        {"key": candidates[2]["key"], "reason": "over_budget"},
    ]
    rows = drc._decisions(candidates, injected, dropped, 0.65)
    assert [row["decision"] for row in rows] == ["injected", "below_threshold", "over_budget"]
    assert rows[0]["threshold"] == 0.65
    assert rows[0]["paths"] == ["keyword"]
    assert rows[0]["score"] == 0.9


def test_candidate_beyond_unit_limit_is_reported():
    """名额之外也要有结论：默认值不能是"什么都不说"。"""
    rows = drc._decisions([_unit("a", 0.9)], [], [], 0.65)
    assert rows[0]["decision"] == "over_units"


def test_merge_dropped_decisions_adds_deduped_candidates_once():
    injected = [_unit("a", 0.9)]
    decisions = drc._decisions(injected, injected, [], 0.65)
    deduped = [{"candidate": _unit("b", 0.4), "reason": "redundant"},
               {"candidate": injected[0], "reason": "duplicate_position"}]
    merged = drc.merge_dropped_decisions(decisions, deduped)
    assert [row["key"][1] for row in merged] == ["a", "b"], "已在表里的不重复追加"
    assert merged[1]["decision"] == "redundant"


def test_engine_emits_direct_and_sent_stages(client, settings, monkeypatch):
    """直注与发送各一层：直注只记清单，发送记复核之后的三层条数。"""
    stages: list[dict] = []
    monkeypatch.setattr(diag, "emit", lambda stage, **kw: stages.append({"stage": stage, **kw}))
    monkeypatch.setattr(engine.dret, "retrieve", lambda *a, **kw: {
        "sources": [{}], "dropped": [], "vector_mode": "vector", "mode": "keyword_only",
        "keyword": [], "vector": [], "cue": [], "entity": [], "cosine_scale": "raw"})

    async def declined(*_a, **_k):
        return False

    monkeypatch.setattr(engine.daily_recall_shared, "_route", declined)
    monkeypatch.setattr(engine.daily_recall_shared, "_record_event", lambda *_a, **_k: None)
    monkeypatch.setattr(engine, "get_chat_profile", lambda *_a, **_k: {})
    asyncio.run(engine.prepare(
        settings, "p", "c", "t", "普通一句话，不需要翻旧账", None,
        direct={"memory_ids": ["m1"], "atomic_ids": ["a1", "a2"]}))
    names = [item["stage"] for item in stages]
    assert "direct" in names and "sent" in names
    direct = next(item for item in stages if item["stage"] == "direct")
    assert direct["memory_count"] == 1 and direct["atomic_count"] == 2
    sent = next(item for item in stages if item["stage"] == "sent")
    assert sent["surface_count"] == 0 and sent["recall_count"] == 0


def test_contract_keeps_decisions_and_drops_unknown_fields():
    payload = {
        "engine": "v3", "query_chars": 12,
        "stages": [
            {"stage": "injection", "max_chars": 9000,
             "decisions": [{"key": ["atomic_memory", "a1", "r1", 1], "decision": "injected",
                            "threshold": 0.65, "score": 0.81, "keyword_score": 0.42,
                            "paths": ["vector", "keyword"], "content": "正文不该出现"}],
             "injected": [], "dropped": []},
            {"stage": "sent", "surface_count": 2, "t0_count": 1, "recall_count": 3,
             "total_chars": 4210, "surface_ids": ["a1", "a2"], "secret": "x"},
            {"stage": "direct", "memory_count": 1, "atomic_count": 0, "memory_ids": ["m1"]},
            {"stage": "leak", "content": "正文" * 40},
        ],
    }
    trace = diag.contract(payload)
    by_name = {stage["stage"]: stage for stage in trace["stages"]}
    row = by_name["injection"]["decisions"][0]
    assert row["decision"] == "injected" and row["paths"] == ["keyword", "vector"]
    assert "content" not in row, "白名单里没有的字段一律不进载荷"
    assert by_name["sent"]["surface_ids"] == ["a1", "a2"] and "secret" not in by_name["sent"]
    assert by_name["direct"]["memory_ids"] == ["m1"]
    assert by_name["leak"] == {"stage": "leak"}
