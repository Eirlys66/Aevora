"""M23-R2: 正文指纹与短句跨实体去重边界（Python 缩进 / 字符串字面量空格 / 不同标题或日期下的同短句）。"""
from __future__ import annotations

from app.services import daily_recall_context as drc
from app.services.daily_recall_shared import conservative_body_fingerprint


def _unit(uid: str, content: str, *, title: str = "[工作] 2026-12-01", event_date: str = "", score: float = 0.9) -> dict:
    return {
        "key": ("atomic_memory", uid, f"rev_{uid}", 1),
        "source": {
            "source_kind": "atomic_memory",
            "entity_id": uid,
            "revision_id": f"rev_{uid}",
            "title": title,
            "event_date": event_date,
        },
        "content": content,
        "paragraph_no": 1,
        "score": score,
        "score_valid": True,
    }


def test_python_indentation_differences_must_not_collide() -> None:
    """反例 1：相同字符序列但不同 Python 缩进（语义完全不同），绝不能生成相同指纹或被误去重。"""
    code_a = "if ready:\n    run_task()\n    cleanup()"
    code_b = "if ready:\n    run_task()\ncleanup()"

    assert conservative_body_fingerprint(code_a) != conservative_body_fingerprint(code_b)

    _, injected, dropped = drc.build_context(
        [_unit("u_code_a", code_a, score=0.92), _unit("u_code_b", code_b, score=0.90)],
        max_chars=4000, max_units=4, threshold=0.5,
    )
    assert [u["source"]["entity_id"] for u in injected] == ["u_code_a", "u_code_b"]
    assert not any(d["reason"] == "duplicate_body_across_entities" for d in dropped)


def test_string_literal_internal_spaces_must_not_collide() -> None:
    """反例 2：引号内字符串字面量空格数量不同（如分隔符/精确 token），绝不能被折叠成同一指纹。"""
    lit_a = '配置项 DELIM = "a  b" 用于区分双空格字段，切勿改为单空格。'
    lit_b = '配置项 DELIM = "a b" 用于区分双空格字段，切勿改为单空格。'

    assert conservative_body_fingerprint(lit_a) != conservative_body_fingerprint(lit_b)

    _, injected, dropped = drc.build_context(
        [_unit("u_lit_a", lit_a, score=0.92), _unit("u_lit_b", lit_b, score=0.90)],
        max_chars=4000, max_units=4, threshold=0.5,
    )
    assert [u["source"]["entity_id"] for u in injected] == ["u_lit_a", "u_lit_b"]
    assert not any(d["reason"] == "duplicate_body_across_entities" for d in dropped)


def test_identical_short_sentence_under_different_titles_or_dates_must_both_survive() -> None:
    """反例 3：不同主题标题/不同日期下的相同短句（如“最后取消了”），语义依赖上下文，必须同时保留。"""
    u_hangzhou = _unit(
        "u_hz", "最后取消了",
        title="杭州出差", event_date="2026-09-12", score=0.92,
    )
    u_chengdu = _unit(
        "u_cd", "最后取消了",
        title="成都旅行", event_date="2026-11-03", score=0.90,
    )

    _, injected, dropped = drc.build_context(
        [u_hangzhou, u_chengdu],
        max_chars=4000, max_units=4, threshold=0.5,
    )
    assert [u["source"]["entity_id"] for u in injected] == ["u_hz", "u_cd"]
    assert not any(d["reason"] == "duplicate_body_across_entities" for d in dropped)


def test_normal_duplicate_prose_summaries_still_dedup_cleanly() -> None:
    """正向回归：普通重复摘要（仅尾部空格/换行/全角空白差异）仍应安全去重并给后序唯一项让位。"""
    dup_a = "星港工坊每周例会确认维持原有架构，无新增变更，暂无异常。"
    dup_b = "星港工坊每周例会确认维持原有架构，无新增变更，暂无异常。  \n"
    uniq = "星港工坊十月复盘确认需要补充跨层去重回归用例。"

    _, injected, dropped = drc.build_context(
        [
            _unit("u_dup_a", dup_a, title="[工作] 2026-11-01", event_date="2026-11-01", score=0.95),
            _unit("u_dup_b", dup_b, title="[工作] 2026-11-08", event_date="2026-11-08", score=0.93),
            _unit("u_uniq", uniq, title="[工作] 2026-11-10", event_date="2026-11-10", score=0.88),
        ],
        max_chars=4000, max_units=4, threshold=0.5,
    )
    assert [u["source"]["entity_id"] for u in injected] == ["u_dup_a", "u_uniq"]
    assert any(d["reason"] == "duplicate_body_across_entities" for d in dropped)
