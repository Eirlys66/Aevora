"""M2-1 (C08): 保守归一化正文跨实体去重与补位回归测试。"""
from __future__ import annotations

from app.services import daily_recall_context as drc
from app.services.daily_recall_shared import conservative_body_fingerprint


def _unit(eid: str, content: str, score: float, *, selection: str | None = None) -> dict:
    return {
        "key": ("atomic_memory", eid, f"rev_{eid}", 1),
        "source": {
            "source_kind": "atomic_memory",
            "entity_id": eid,
            "revision_id": f"rev_{eid}",
            "title": f"标题_{eid}",
        },
        "paragraph_no": 1,
        "content": content,
        "score": score,
        "score_valid": True,
        "selection": selection,
    }


def test_c08_dedupe_identical_summaries_and_backfill_unique_target():
    units = [
        _unit("dup1", "星港例会纪要：本周进度正常。", 0.88),
        _unit("dup2", "  星港例会纪要：本周进度正常。\n", 0.87),
        _unit("dup3", "星港例会纪要：本周进度正常。\u200b", 0.86),
        _unit("dup4", "星港例会纪要：\u3000本周进度正常。", 0.85),
        _unit("unique_blocker", "星港例会关键阻塞：订单表发生数据库死锁。", 0.82),
    ]
    blocks, injected, dropped = drc.build_context(units, max_units=4, threshold=0.65)
    assert [u["source"]["entity_id"] for u in injected] == ["dup1", "unique_blocker"]
    assert len(blocks) == 2
    assert sum(1 for d in dropped if d["reason"] == "duplicate_body_across_entities") == 3


def test_c08_dedupe_works_under_degraded_fallback_and_api_threshold():
    units = [
        _unit("dup1", "星港例会纪要：进度正常。", 0.0, selection="conservative_rrf"),
        _unit("dup2", "星港例会纪要：进度正常。", 0.0, selection="conservative_rrf"),
        _unit("blocker", "星港例会阻塞：死锁。", 0.0, selection="conservative_rrf"),
    ]
    _, injected, dropped = drc.build_context(units, max_units=2, threshold=0.40)
    assert [u["source"]["entity_id"] for u in injected] == ["dup1", "blocker"]
    assert [d["reason"] for d in dropped] == ["duplicate_body_across_entities"]


def test_c08_counterexamples_never_fold_factual_differences():
    pairs = [
        ("首屏延迟 95ms", "首屏延迟 85ms"),
        ("2026-09 压测正常", "2026-11 压测正常"),
        ("今天去海边下雨了", "今天去海边没下雨了"),
        ("SP-2A 基线完成", "SP-2B 基线完成"),
        ("小橘爱吃鸡肉", "大黄爱吃鸡肉"),
        ("调用 getToken() 返回空", "调用 gettoken() 返回空"),
        ("杭州出差最后取消了", "成都旅行最后取消了"),
    ]
    for a, b in pairs:
        assert conservative_body_fingerprint(a) != conservative_body_fingerprint(b)
        _, injected, dropped = drc.build_context(
            [_unit("a", a, 0.90), _unit("b", b, 0.89)], max_units=4, threshold=0.65
        )
        assert len(injected) == 2
        assert dropped == []
