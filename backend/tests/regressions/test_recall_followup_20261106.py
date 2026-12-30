"""复验二轮（2026-11-06）：同批次同文去重、召回真实余量、被占用后补名。

三个缺口来自外部复验（``/tmp/aevora-recall-review-20261106/test_followup.py``）：

1. [P1] 同一份批次 T1 内不同段落同文被当成副本：去重键是"来源+正文"，可
   批次 T1 本来就"一张里装好几件事"；
2. [P1] 召回容量仍被高估：用固定 8000 字余量代替工具定义等实际开销，与
   出站核账不是同一口径——能发出去的聊天被自己加的召回顶成 413；
3. [P2] 候选被占用后没真补下一名：先选两条再预留，被占一条就少一条。

每条各钉一条，另加"别修过头"的对照：同位置重复仍要去、装不下的单元不许
预留、预算口径两处必须一致。
"""

from __future__ import annotations

from app.services import daily_chat_context
from app.services import daily_distillation
from app.services import token_count

from app.services import daily_tool_definitions

import asyncio
import json
from types import SimpleNamespace

import pytest

from app.services import daily_recall_context as drc
from app.services import daily_recall_rank as drk


# ─────────────────────────────────────────────────────────────
# 夹具助手
# ─────────────────────────────────────────────────────────────


def _cand(entity, para, content, score=0.9, kind="atomic_memory", rev="rev1"):
    return {"key": (kind, entity, rev, para),
            "source": {"source_kind": kind, "entity_id": entity,
                       "revision_id": rev, "title": "今日经历"},
            "paragraph_no": para, "content": content,
            "score": score, "rrf_score": 0.02, "paths": {"keyword"}}


def _hit(entity, para, content, score=0.9):
    return {"source": {"source_kind": "atomic_memory", "entity_id": entity,
                       "revision_id": "rev1", "title": "今日经历"},
            "paragraph_no": para, "content": content, "score": score}


# ─────────────────────────────────────────────────────────────
# 1. 同一份 T1 内不同段落的同文必须都留下
# ─────────────────────────────────────────────────────────────


def test_same_batch_different_paragraphs_survive_pre_rerank():
    """杭州出差与成都旅行各有一句"最后我还是取消了"——两件事，都要进精排。"""
    hits = [_hit("m1", 2, "最后我还是取消了。"), _hit("m1", 4, "最后我还是取消了。")]
    fused = drk.rrf_merge_paths({"keyword": hits, "vector": []})
    pool, dropped = drk._rerank_pool(fused, {"keyword": hits, "vector": []})
    assert [(c["source"]["entity_id"], c["paragraph_no"]) for c in pool] == [
        ("m1", 2), ("m1", 4)]
    assert dropped == []


def test_dedupe_keeps_same_text_and_drops_same_position():
    """精排后同口径：同文不同段保留，同段重复才丢。"""
    first = _cand("m1", 2, "最后我还是取消了。", score=0.9)
    second = _cand("m1", 4, "最后我还是取消了。", score=0.8)
    kept, dropped = drk.dedupe([first, second])
    assert [c["paragraph_no"] for c in kept] == [2, 4]
    assert dropped == []

    duplicate = _cand("m1", 2, "最后我还是取消了。", score=0.1)
    kept, dropped = drk.dedupe([first, duplicate])
    assert [c["paragraph_no"] for c in kept] == [2]
    assert dropped[0]["reason"] == "duplicate_position"


def test_rerank_sees_position_and_neighbours(monkeypatch):
    """光给正文，模型只能把两段同文判成重复；位置与前后段才是判据。"""
    blocks = {1: "周六去露营。", 2: "最后我还是取消了。",
              3: "成都旅行改期。", 4: "最后我还是取消了。"}
    monkeypatch.setattr(drk, "split_passages", lambda body: [
        {"paragraph_no": no, "char_start": 0, "content": text}
        for no, text in blocks.items()])
    hits = [_hit("m1", 2, blocks[2]), _hit("m1", 4, blocks[4])]
    retrieval = {"keyword": hits, "vector": [], "mode": "keyword_only",
                 "sources": [{"source_kind": "atomic_memory", "entity_id": "m1",
                              "revision_id": "rev1", "title": "今日经历",
                              "body": "整篇正文"}]}
    pool, _ = drk._rerank_pool(drk.rrf_merge_paths({"keyword": hits, "vector": []}), retrieval)
    assert [c["paragraph_no"] for c in pool] == [2, 4]
    assert pool[0]["context_before"] == "周六去露营。"
    assert pool[0]["context_after"] == "成都旅行改期。"
    assert pool[1]["context_before"] == "成都旅行改期。"


def test_rerank_payload_carries_paragraph_no(client, settings, monkeypatch):
    seen: dict = {}

    def fake(profile, messages, tools=None):
        seen["payload"] = json.loads(messages[1]["content"])
        return {"content": json.dumps({"scores": [{"ref": 1, "score": 0.9}]}),
                "tool_calls": []}

    monkeypatch.setattr(drk, "_rerank_profile",
                        lambda settings: ({"model": "fake"}, "reranker"))
    asyncio.run(drk.rerank(fake, settings, "消息",
                           [_cand("m1", 2, "最后我还是取消了。")]))
    assert seen["payload"]["candidates"][0]["paragraph_no"] == 2


# ─────────────────────────────────────────────────────────────
# 2. 召回容量 = 真实剩余容量（含工具定义与外部说明）
# ─────────────────────────────────────────────────────────────


def _persona():
    return {"id": None, "ai_persona": "简洁", "user_persona": "", "prompt_enabled": False,
            "system_prompt": ""}


def test_recall_allowance_does_not_overflow_actual_request(monkeypatch):
    persona = _persona()
    history = [{"role": "user", "content": "请回忆之前的事情"}]
    tools = daily_tool_definitions.resident_builtin_tools() + daily_tool_definitions.EXTERNAL_TOOLS
    baseline = daily_chat_context._payload_tokens(
        daily_chat_context._openai_messages(persona, history, memory_tools=True), tools)
    profile = {"max_input_tokens": token_count.with_margin(baseline + 500) + daily_chat_context.CONTEXT_OUTPUT_RESERVE_TOKENS}
    monkeypatch.setattr(daily_chat_context, "get_chat_profile", lambda *a, **k: profile)

    allowed = daily_chat_context._recall_max_chars(SimpleNamespace(), persona, history, "")
    assert 0 < allowed <= 500, allowed
    messages = daily_chat_context._openai_messages(
        persona, history, memory_tools=True, recall_context="忆" * allowed)
    assert daily_chat_context._payload_tokens(messages, tools) <= baseline + 500


def test_recall_allowance_subtracts_external_tool_context(monkeypatch):
    """已确定的外部工具说明同样是"已占用的容量"，不能当余量花掉。"""
    persona = _persona()
    history = [{"role": "user", "content": "请回忆之前的事情"}]
    external = "工具说明" * 40
    tools = daily_tool_definitions.resident_builtin_tools() + daily_tool_definitions.EXTERNAL_TOOLS
    baseline = daily_chat_context._payload_tokens(
        daily_chat_context._openai_messages(
            persona, history, memory_tools=True, external_tool_context=external), tools)
    profile = {"max_input_tokens": token_count.with_margin(baseline + 300) + daily_chat_context.CONTEXT_OUTPUT_RESERVE_TOKENS}
    monkeypatch.setattr(daily_chat_context, "get_chat_profile", lambda *a, **k: profile)

    allowed = daily_chat_context._recall_max_chars(
        SimpleNamespace(), persona, history, "", external_tool_context=external)
    assert 0 < allowed <= 300, allowed
    messages = daily_chat_context._openai_messages(
        persona, history, memory_tools=True, recall_context="忆" * allowed,
        external_tool_context=external)
    assert daily_chat_context._payload_tokens(messages, tools) <= baseline + 300


def test_recall_allowance_is_zero_when_no_room(monkeypatch):
    persona = _persona()
    history = [{"role": "user", "content": "请回忆之前的事情"}]
    tools = daily_tool_definitions.resident_builtin_tools() + daily_tool_definitions.EXTERNAL_TOOLS
    baseline = daily_chat_context._payload_tokens(
        daily_chat_context._openai_messages(persona, history, memory_tools=True), tools)
    monkeypatch.setattr(daily_chat_context, "get_chat_profile",
                        lambda *a, **k: {"max_input_tokens":
                                         token_count.with_margin(baseline) + daily_chat_context.CONTEXT_OUTPUT_RESERVE_TOKENS})
    assert daily_chat_context._recall_max_chars(SimpleNamespace(), persona, history, "") == 0


def test_context_budget_counts_tool_definitions():
    """两处必须同一口径：核账过的量与召回算余量用的量是同一个数。"""
    persona = _persona()
    history = [{"role": "user", "content": "你好"}]
    actual = daily_chat_context._first_request_tokens(persona, history)
    budget = token_count.with_margin(actual) + daily_chat_context.CONTEXT_OUTPUT_RESERVE_TOKENS

    daily_chat_context._assert_context_within_budget({"max_input_tokens": budget},
                                            persona, history, "")
    with pytest.raises(daily_distillation.DistillationRequired):
        daily_chat_context._assert_context_within_budget({"max_input_tokens": budget - 1},
                                                persona, history, "")


# ─────────────────────────────────────────────────────────────
# 3. 被占用后接着找下一名，且不多预留
# ─────────────────────────────────────────────────────────────


def _three_units():
    return [_cand("m1", 1, "第一条"), _cand("m2", 2, "第二条"), _cand("m3", 3, "第三条")]


def test_reserved_candidate_replaced_with_next_available(monkeypatch):
    units = _three_units()
    monkeypatch.setattr(drc, "verify_units", lambda *a: (units, []))

    def reserve(settings, persona_id, turn_id, selected):
        return ([u for u in selected if u["paragraph_no"] != 1],
                [{"key": u["key"], "reason": "reserved_by_other_turn"}
                 for u in selected if u["paragraph_no"] == 1])

    monkeypatch.setattr(drc, "reserve_units", reserve)
    result = drc.build_injection(SimpleNamespace(), "p", units,
                                 turn_id="t", threshold=0.5, max_units=2)
    assert [u["paragraph_no"] for u in result["injected"]] == [2, 3]
    assert result["reserved"] == result["injected"], "不能留下没注入的预留"


def test_over_budget_unit_is_never_reserved(monkeypatch):
    """装不下的单元不该占名额——先装配后预留的意义就在这里。"""
    units = [_cand("m1", 1, "字" * 900), _cand("m2", 2, "第二条")]
    monkeypatch.setattr(drc, "verify_units", lambda *a: (units, []))
    tried: list = []

    def reserve(settings, persona_id, turn_id, selected):
        tried.extend(u["key"] for u in selected)
        return (list(selected), [])

    monkeypatch.setattr(drc, "reserve_units", reserve)
    budget = len(drc._CONTEXT_PREAMBLE) + 400
    result = drc.build_injection(SimpleNamespace(), "p", units, turn_id="t",
                                 threshold=0.5, max_units=2, max_chars=budget)
    assert [u["paragraph_no"] for u in result["injected"]] == [2]
    assert tried == [units[1]["key"]], "装不下的单元连预留都不该尝试"
