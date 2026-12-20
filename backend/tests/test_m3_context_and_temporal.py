"""M3-5 (跨层与近期直注保守去重) & M3-6 (C09 时间状态保守边界反例) 回归测试。"""
from __future__ import annotations

from app.services import daily_recall_context as drc
from app.services.daily_recall_shared import conservative_body_fingerprint


def _unit(eid: str, content: str, score: float, *, kind: str = "atomic_memory") -> dict:
    return {
        "key": (kind, eid, f"rev_{eid}", 1),
        "source": {"source_kind": kind, "entity_id": eid, "topic_id": f"topic_{eid}", "revision_id": f"rev_{eid}", "title": f"标题_{eid}"},
        "paragraph_no": 1,
        "content": content,
        "score": score,
        "score_valid": True,
        "selection": None,
    }


def test_m3_cross_layer_dedup_suppresses_direct_body_and_backfills_unique():
    direct_body = "星港夜间迁移窗口已确认为周日凌晨三点。"
    direct_fps = {conservative_body_fingerprint(direct_body)}
    units = [
        _unit("old_copy", "  星港夜间迁移窗口已确认为周日凌晨三点。\n", 0.94),
        _unit("digest_unique", "星港压测连接池上限已调至 200。", 0.85, kind="topic_digest"),
    ]
    blocks, injected, dropped = drc.build_context(
        units, max_units=4, threshold=0.65, exclude_body_fingerprints=direct_fps,
    )
    assert [u["source"]["entity_id"] for u in injected] == ["digest_unique"]
    assert len(blocks) == 1
    assert dropped == [{"key": ("atomic_memory", "old_copy", "rev_old_copy", 1), "reason": "duplicate_body_across_entities"}]


def test_m3_cross_layer_never_drops_distinct_conclusions_or_open_items():
    direct_fps = {conservative_body_fingerprint("初步结论：暂不扩容连接池。")}
    units = [
        _unit("turnaround", "最终结论：已扩容连接池至 200，待复测。", 0.90),
        _unit("open_item", "未决项：需确认慢查询索引是否回填完成。", 0.86),
    ]
    _, injected, dropped = drc.build_context(
        units, max_units=4, threshold=0.65, exclude_body_fingerprints=direct_fps,
    )
    assert [u["source"]["entity_id"] for u in injected] == ["turnaround", "open_item"]
    assert dropped == []


def test_m3_c09_temporal_counterexamples_are_conservatively_preserved():
    """在缺乏结构化 (subject, attribute) 或 supersedes_memory_id 字段前，以下反例绝不可被启发式误删：
    1. 矛盾事实；2. 同名不同对象；3. 明确问历史回溯；4. 无日期记忆。
    """
    counterexample_pairs = [
        # Contradiction / state change without structured supersession edge
        ("2026-08 以前每天喝两杯冰美式。", "2026-11 最近改喝热乌龙茶。"),
        # Same-name different objects
        ("小橘（橘猫）最爱吃冻干鸡肉。", "小橘（旧自行车）去年已经卖掉了。"),
        # Undated memory + dated memory
        ("喜欢在安静的咖啡馆写代码。", "2026-11-20 在星港咖啡馆完成了代码审查。"),
    ]
    for a, b in counterexample_pairs:
        _, injected, dropped = drc.build_context(
            [_unit("m_a", a, 0.88), _unit("m_b", b, 0.82)], max_units=4, threshold=0.65,
        )
        assert len(injected) == 2
        assert dropped == []
