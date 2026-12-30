"""M1 记忆召回全链路诊断与回归基线测试（隔离临时库 + 虚构语料 + 固定向量/精排）。

覆盖两条真实链路：
1. 自动召回：daily_recall_engine.prepare（含 build_query_text / retrieve 四路 / RRF / 精排 / 去重 / build_injection）
2. 主动搜索：daily_memory_lookup.lookup（list_memories 工具，含 retrieve 四路 / RRF / 精排 / 去重）

说明：
- 仅使用虚构语料（"星港工坊 / StarPort"）与确定性模拟向量/精排分数，绝不读取真实数据或调用外部模型。
- 模拟排序只用于验证给定分数分布下的筛选、截断、去重、阈值与降级机制，不能证明线上真实模型的语义质量。
"""
from __future__ import annotations

import asyncio
import json
import os
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest

from app.clock import utcnow_iso
from app.db import connect, tx
from app.services import (
    daily_atomic_memories as atomic_svc,
    daily_domains,
    daily_memory_lookup,
    daily_recall_context as drc,
    daily_recall_engine as dre,
    daily_recall_fts,
    daily_recall_index,
    daily_recall_query,
    daily_recall_rank as drk,
    daily_recall_retrieval as drr,
    daily_recall_shared,
)
from tests.memory_fixtures import _configure, _conversation, _persona
from tests.recall_fixtures import make_digest

# 8-dim synthetic semantic space (strictly fictional topics):
# dim 0: SP-2B / 2B 优化
# dim 1: SP-2A / 2A 基线
# dim 2: 通用报告/测试/结论
# dim 3: 橘猫/小橘/柚子
# dim 4: 做饭/红烧肉
# dim 5: 海边日出/旅行
# dim 6: 饮食/咖啡/乌龙茶
# dim 7: 星港压测/迁移/例会
_DIM = 8


def _vec(*vals: float) -> list[float]:
    assert len(vals) == _DIM
    return [float(v) for v in vals]


def _embed_text(text: str) -> list[float]:
    """Deterministic bag-of-concept embedding for synthetic M1 diagnosis."""
    t = text.lower()
    v = [0.05] * _DIM
    if "sp-2b" in t or "2b" in t:
        v[0] += 1.0
    if "sp-2a" in t or "2a" in t:
        v[1] += 1.0
    if any(k in t for k in ("报告", "测试", "优化", "结论", "实验")):
        v[2] += 0.9
    if any(k in t for k in ("小橘", "橘猫", "柚子", "胃口", "挑食")):
        v[3] += 1.0
    if any(k in t for k in ("红烧肉", "焯水", "炖煮", "火候", "食谱")):
        v[4] += 1.2  # Strong weight to demonstrate short-query history pollution on sudden topic switch
    if any(k in t for k in ("海边", "日出", "爬山", "大雨", "下雨")):
        v[5] += 1.0
    if any(k in t for k in ("冰美式", "乌龙茶", "咖啡", "喝什么", "戒掉")):
        v[6] += 1.0
    if any(k in t for k in ("星港", "例会", "死锁", "压测", "迁移", "窗口")):
        v[7] += 1.0
    return v


def _seed_corpus(client, settings) -> dict[str, Any]:
    """Create isolated persona, conversation, 2 cooking history turns, atomic memories, digest, FTS & vectors."""
    persona = _persona(client)
    pid = persona["id"]
    conv = _conversation(client, pid)
    cid = conv["id"]

    _configure(client, "embedding")
    _configure(client, "reranker")
    _configure(client, "memory_processing")

    domains = daily_domains.list_domains(settings, pid)
    work_id = next(d["id"] for d in domains if d["system_key"] == "work")
    life_id = next(d["id"] for d in domains if d["system_key"] == "life")
    priv_id = next(d["id"] for d in domains if d["system_key"] == "private")

    now = utcnow_iso()
    spec_items = [
        ("atom_sp2b", work_id, "2026-11-20", ["SP-2B优化实测"], ["SP-2B"], 0.9,
         "SP-2B 实测报告结论：并行预取后首屏消息加载提前 95ms，请求总数零增长。"),
        ("atom_sp2a", work_id, "2026-11-18", ["SP-2A基线数据"], ["SP-2A"], 0.8,
         "SP-2A 基线数据：串行初始化需要 5 轮请求，100ms 延迟下首屏约 650ms。"),
        ("atom_sp3a", work_id, "2026-11-25", ["SP-3A长回复测绘"], ["SP-3A"], 0.8,
         "SP-3A 测绘报告结论：32k 富文本流式渲染脚本耗时 870ms。"),
        # 5 distractors sharing "测试/报告/优化/结论" WITHOUT SP-2B (to test FTS OR dilution)
        ("atom_dist_rep1", work_id, "2026-11-10", ["测试报告模板"], ["星港"], 0.5,
         "测试报告优化结论一：单元测试报告需要记录基线与最慢样本结论。"),
        ("atom_dist_rep2", work_id, "2026-11-11", ["实验报告规范"], ["星港"], 0.5,
         "优化实验报告结论二：每次性能实验报告都要对比前后测试结论。"),
        ("atom_dist_rep3", work_id, "2026-11-12", ["性能测试结论"], ["星港"], 0.5,
         "测试实验优化报告结论三：回归测试报告需注明环境与结论限制。"),
        ("atom_dist_rep4", work_id, "2026-11-13", ["报告复核清单"], ["星港"], 0.5,
         "优化测试报告结论四：实验报告发布前应复核指标与最终结论。"),
        ("atom_dist_rep5", work_id, "2026-11-14", ["实验结论归档"], ["星港"], 0.5,
         "测试报告实验优化结论五：归档报告必须附带匿名原始证据结论。"),
        # Nickname / alias
        ("atom_cat", life_id, "2026-11-22", ["小橘挑食"], ["小橘", "柚子"], 0.8,
         "家里橘猫小橘（平时也叫柚子）最近胃口很好，尤其爱吃冻干鸡肉。"),
        # Cooking distractor for sudden topic switch
        ("atom_cooking", life_id, "2026-11-26", ["红烧肉火候"], ["红烧肉"], 0.7,
         "周末做红烧肉食谱心得：五花肉先冷水焯水，小火慢炖四十分钟最入味。"),
        # Related but different events
        ("atom_beach_sunrise", life_id, "2026-10-05", ["海边看日出"], ["海边"], 0.8,
         "十月去海边看日出那天天气晴朗，没有下雨，拍到了橘色朝霞。"),
        ("atom_mountain_rain", life_id, "2026-10-12", ["爬山遇大雨"], ["青峰山"], 0.7,
         "十月去青峰山爬山半路遇到大雨，全身淋湿后提前下山了。"),
        # 4 near-duplicate summaries + 1 unique blocker (crowding test)
        ("atom_dup1", work_id, "2026-11-01", ["星港例会一"], ["星港例会"], 0.6,
         "星港例会纪要：本周各项星港例会任务进度正常，无异常汇报。"),
        ("atom_dup2", work_id, "2026-11-08", ["星港例会二"], ["星港例会"], 0.6,
         "星港例会纪要：本周各项星港例会任务进度正常，无异常汇报。"),
        ("atom_dup3", work_id, "2026-11-15", ["星港例会三"], ["星港例会"], 0.6,
         "星港例会纪要：本周各项星港例会任务进度正常，无异常汇报。"),
        ("atom_dup4", work_id, "2026-11-22", ["星港例会四"], ["星港例会"], 0.6,
         "星港例会纪要：本周各项星港例会任务进度正常，无异常汇报。"),
        ("atom_unique_blocker", work_id, "2026-11-29", ["星港例会死锁"], ["星港例会"], 0.9,
         "星港例会关键阻塞：压测时发现订单表出现数据库死锁，需要调整加锁顺序。"),
        # Old state vs new state
        ("atom_diet_old", life_id, "2026-08-01", ["冰美式习惯"], ["冰美式"], 0.7,
         "以前每天上午都要喝两杯冰美式咖啡提神。"),
        ("atom_diet_new", life_id, "2026-11-28", ["改喝热乌龙茶"], ["乌龙茶"], 0.9,
         "最近已经戒掉冰美式咖啡，平时改为喝热乌龙茶。"),
        # Explicit history date
        ("atom_sep_loadtest", work_id, "2026-09-18", ["九月星港压测"], ["星港压测"], 0.85,
         "2026年9月星港压测出现连接池耗尽告警，随后把上限调到了 200。"),
        ("atom_nov_loadtest", work_id, "2026-11-18", ["十一月星港压测"], ["星港压测"], 0.85,
         "2026年11月星港压测全程平稳，P99 延迟保持在 80ms 以内。"),
        # Recent direct-injected atomic memory
        ("atom_recent_direct", work_id, "2026-12-10", ["最新直注记忆"], ["星港发布"], 0.9,
         "刚刚整理完成的最新星港发布清单已经确认并归档。"),
        # Private domain memory (must NEVER leak)
        ("atom_private", priv_id, "2026-12-01", ["私密暗号"], ["X99"], 0.9,
         "私密保险箱密码暗号X99仅限私密域存放，绝不可被召回或搜索。"),
    ]

    id_map: dict[str, str] = {}
    rev_map: dict[str, str] = {}

    # 同分向量按 entity_id 决胜。按语料顺序固定原子编号，避免 C06 的
    # 低阈值干扰项随机落在前 20 之外，令阈值对照变成候选缺失。
    original_id = atomic_svc.new_id
    ordinals = iter(range(len(spec_items)))

    def corpus_id(prefix: str) -> str:
        if prefix == "atom":
            return f"atom_{next(ordinals):024x}"
        return original_id(prefix)

    with closing(connect(settings.db_path)) as conn, tx(conn), pytest.MonkeyPatch.context() as patch:
        patch.setattr(atomic_svc, "new_id", corpus_id)
        conn.execute('PRAGMA defer_foreign_keys = ON')
        conn.execute(
            "INSERT INTO daily_distillations "
            "(id,conversation_id,persona_id,status,retain_count,first_turn_seq,last_turn_seq,"
            "message_count,char_count,digest,scope_json,output_kind,created_at,updated_at) "
            "VALUES ('batch_m1',?,?,'succeeded',0,1,2,4,100,'dig_m1','{}','atomic',?,?)",
            (cid, pid, now, now),
        )
        created = atomic_svc.insert_batch_atomic_memories_tx(
            conn, settings, batch_id="batch_m1", persona_id=pid, conversation_id=cid,
            items=[
                {
                    "content": body, "domain_id": dom, "event_date": ev_date,
                    "event_date_precision": "day", "epistemic_status": "confirmed",
                    "cues": cues, "entities": ents, "importance": imp, "sources": [],
                }
                for _, dom, ev_date, cues, ents, imp, body in spec_items
            ],
            enqueue_index=True,
        )
        for (alias, *_), row in zip(spec_items, created):
            id_map[alias] = row["id"]
            rev_map[alias] = row["revision_id"]

        # Seed 2 completed cooking turns in conversation for sudden-topic-switch test (C05)
        for idx, (u_txt, a_txt) in enumerate([
            ("周末想做一锅红烧肉，五花肉怎么处理不腥？", "红烧肉先把五花肉冷水下锅加料酒姜片焯水，撇去浮沫再小火慢炖。"),
            ("那红烧肉炖煮火候一般要多久？", "红烧肉小火慢炖四十分钟左右再大火收汁，火候稳了最入味。"),
        ], 1):
            tid = f"turn_cook_{idx}"
            conn.execute(
                "INSERT INTO daily_turns (id,conversation_id,idempotency_key,request_digest,"
                "status,attempt_count,seq,user_message_id,assistant_message_id,created_at,updated_at) "
                "VALUES (?,?,?,?,'completed',1,?,?,?,?,?)",
                (tid, cid, f"cook-{idx}", "d", idx, f"src_cook_{idx}", f"msg_cook_{idx}", now, now),
            )
            conn.execute(
                "INSERT INTO daily_source_messages (id,conversation_id,turn_id,content,created_at) VALUES (?,?,?,?,?)",
                (f"src_cook_{idx}", cid, tid, u_txt, now),
            )
            conn.execute(
                "INSERT INTO daily_messages (id,conversation_id,turn_id,content,created_at) VALUES (?,?,?,?,?)",
                (f"msg_cook_{idx}", cid, tid, a_txt, now),
            )

    # Also create a topic_digest-only knowledge item (C11)
    dig = make_digest(
        settings, pid, "星港蓝图总览",
        "星港夜间迁移窗口定在周日凌晨三点，由值班同学确认只读切换。",
    )
    id_map["digest_blueprint"] = dig["id"]
    rev_map["digest_blueprint"] = dig["revision_id"]

    # Build FTS index + passage embeddings + cue embeddings using REAL indexing code with mocked _request_embeddings
    orig_shared = daily_recall_shared._request_embeddings
    orig_index = daily_recall_index._request_embeddings
    orig_ret = drr._request_embeddings
    fake_fn = lambda profile, texts: [_embed_text(t) for t in texts]
    daily_recall_shared._request_embeddings = fake_fn
    daily_recall_index._request_embeddings = fake_fn
    drr._request_embeddings = fake_fn
    try:
        for _ in range(20):
            res = daily_recall_index.run_index_round(settings, limit=50)
            if not res.get("claimed"):
                break
        daily_recall_fts.backfill_fts(settings, batch=200, max_batches=10)
        daily_recall_fts.backfill_cues(settings, batch=200, max_batches=10)
    finally:
        daily_recall_shared._request_embeddings = orig_shared
        daily_recall_index._request_embeddings = orig_index
        drr._request_embeddings = orig_ret

    rev_alias = {v: k for k, v in id_map.items()}
    return {"pid": pid, "cid": cid, "id_map": id_map, "rev_map": rev_map, "alias_of": rev_alias}


def _make_fake_rerank_model(score_rules: dict[str, float], *, fail: bool = False):
    """Deterministic chat-protocol reranker returning controlled scores by candidate text/title."""
    def _request_model(profile, messages, tools=None, **kwargs):
        if fail:
            raise RuntimeError("模拟精排不可用")
        payload = json.loads(messages[-1]["content"])
        scores = []
        for item in payload.get("candidates") or []:
            text = str(item.get("content") or "") + " " + str(item.get("title") or "")
            sc = 0.10
            for needle, val in score_rules.items():
                if needle in text:
                    sc = max(sc, val)
            scores.append({"ref": item["ref"], "score": sc})
        return {"content": json.dumps({"scores": scores}, ensure_ascii=False)}
    return _request_model


def _case_specs(alias_to_id: dict[str, str]) -> list[dict[str, Any]]:
    return [
        {
            "id": "C01_short_id_only",
            "label": "短编号单搜",
            "query": "SP-2B",
            "targets": ["atom_sp2b"],
            "distractors": ["atom_sp2a", "atom_sp3a"],
            "allow_empty": False,
            "score_rules": {"SP-2B 实测报告": 0.92, "SP-2A 基线": 0.45, "SP-3A 测绘": 0.30, "红烧肉": 0.15},
        },
        {
            "id": "C02_id_plus_natural_question",
            "label": "编号加自然问句",
            "query": "SP-2B 那个优化实验的实测报告结论是什么？",
            "targets": ["atom_sp2b"],
            "distractors": ["atom_dist_rep1", "atom_dist_rep2", "atom_dist_rep3", "atom_dist_rep4", "atom_dist_rep5"],
            "allow_empty": False,
            "score_rules": {"SP-2B 实测报告": 0.93, "报告": 0.35},
        },
        {
            "id": "C03_similar_id_disambiguation",
            "label": "近似编号",
            "query": "查一下 SP-2A 基线数据是多少",
            "targets": ["atom_sp2a"],
            "distractors": ["atom_sp2b"],
            "allow_empty": False,
            "score_rules": {"SP-2A 基线": 0.91, "SP-2B 实测": 0.48},
        },
        {
            "id": "C04_nickname_and_alias",
            "label": "昵称与别名",
            "query": "柚子最近胃口怎么样",
            "targets": ["atom_cat"],
            "distractors": [],
            "allow_empty": False,
            "score_rules": {"橘猫小橘": 0.90},
        },
        {
            "id": "C05_sudden_topic_switch_short",
            "label": "突然切话题（短句）",
            "query": "SP-2B 呢？",
            "targets": ["atom_sp2b"],
            "distractors": ["atom_cooking"],
            "allow_empty": False,
            "score_rules": {"SP-2B 实测报告": 0.92, "红烧肉": 0.20},
        },
        {
            "id": "C06_unrelated_chitchat",
            "label": "无关闲聊",
            "query": "今天天气不错，哈哈哈早安呀",
            "targets": [],
            "distractors": ["atom_cooking", "atom_cat"],
            "allow_empty": True,
            "score_rules": {"红烧肉": 0.50, "橘猫": 0.48},
        },
        {
            "id": "C07_related_but_different_event",
            "label": "相关但不同事件",
            "query": "十月去海边看日出那次下雨了吗",
            "targets": ["atom_beach_sunrise"],
            "distractors": ["atom_mountain_rain"],
            "allow_empty": False,
            "score_rules": {"海边看日出": 0.91, "青峰山爬山": 0.52},
        },
        {
            "id": "C08_duplicate_summaries_crowding",
            "label": "重复摘要挤占",
            "query": "星港例会有什么重要进度和阻塞问题",
            "targets": ["atom_unique_blocker"],
            "distractors": ["atom_dup1", "atom_dup2", "atom_dup3", "atom_dup4"],
            "allow_empty": False,
            # Simulate realistic reranker API (no redundant_with) giving 4 dupes slightly higher generic match than rank-5 unique blocker
            "score_rules": {"星港例会纪要": 0.86, "星港例会关键阻塞": 0.82},
        },
        {
            "id": "C09_old_state_vs_new_state",
            "label": "旧状态与新状态",
            "query": "我现在平时喝什么咖啡或茶",
            "targets": ["atom_diet_new"],
            "distractors": ["atom_diet_old"],
            "allow_empty": False,
            "score_rules": {"改喝热乌龙茶": 0.88, "戒掉冰美式": 0.88, "两杯冰美式": 0.78},
        },
        {
            "id": "C10_explicit_history_date",
            "label": "明确问历史日期",
            "query": "2026年9月那次星港压测发生了什么",
            "targets": ["atom_sep_loadtest"],
            "distractors": ["atom_nov_loadtest"],
            "allow_empty": False,
            "score_rules": {"2026年9月星港压测": 0.94, "2026年11月星港压测": 0.50},
        },
        {
            "id": "C11_topic_digest_only_query",
            "label": "仅主题摘要知识",
            "query": "星港夜间迁移窗口定在几点",
            "targets": ["digest_blueprint"],
            "distractors": [],
            "allow_empty": False,
            "score_rules": {"夜间迁移窗口": 0.93},
        },
        {
            "id": "C12_rerank_unavailable_single_path",
            "label": "精排不可用且单路命中",
            "query": "并行预取首屏消息加载提前",
            "targets": ["atom_sp2b"],
            "distractors": [],
            "allow_empty": False,
            "score_rules": {},
            "fail_rerank": True,
            "fail_embed": True,
        },
        {
            "id": "C13_direct_context_exclusion",
            "label": "最新直注原子去重",
            "query": "最新星港发布清单确认了吗",
            "targets": [],  # On auto-recall, excluded because already in direct_context!
            "active_targets": ["atom_recent_direct"],
            "distractors": ["atom_recent_direct"],
            "allow_empty": True,
            "exclude_aliases": ["atom_recent_direct"],
            "score_rules": {"星港发布清单": 0.93},
        },
        {
            "id": "C14_private_memory_isolation",
            "label": "私密域隔离",
            "query": "私密保险箱密码暗号X99",
            "targets": [],
            "distractors": ["atom_private"],
            "allow_empty": True,
            "score_rules": {"暗号X99": 0.99},
        },
    ]


def _run_case(
    settings,
    env: dict[str, Any],
    case: dict[str, Any],
    *,
    max_units: int = drk.MAX_INJECTED_UNITS,
    threshold: float = drk.RERANK_THRESHOLD,
) -> dict[str, Any]:
    pid, cid = env["pid"], env["cid"]
    id_map, alias_of = env["id_map"], env["alias_of"]
    query = case["query"]
    fail_embed = bool(case.get("fail_embed"))
    fail_rerank = bool(case.get("fail_rerank"))
    exclude_ids = {id_map[a] for a in case.get("exclude_aliases", [])}

    orig_embed = daily_recall_shared._request_embeddings
    orig_index_embed = daily_recall_index._request_embeddings
    orig_ret_embed = drr._request_embeddings
    orig_max_units = drk.MAX_INJECTED_UNITS
    orig_threshold = drk.RERANK_THRESHOLD

    def _fake_embed(profile, texts):
        if fail_embed:
            raise RuntimeError("模拟向量不可用")
        return [_embed_text(t) for t in texts]

    daily_recall_shared._request_embeddings = _fake_embed
    daily_recall_index._request_embeddings = _fake_embed
    drr._request_embeddings = _fake_embed
    drk.MAX_INJECTED_UNITS = max_units
    drk.RERANK_THRESHOLD = threshold
    req_model = _make_fake_rerank_model(case["score_rules"], fail=fail_rerank)

    try:
        # 1. Inspect auto-recall query text generation
        q_info = daily_recall_query.build_query_text(settings, cid, "turn_current", query)

        # 2. Run REAL auto-recall retrieval + rank + injection (same stages as daily_recall_engine)
        probe = drr.resolve_query_vector(settings, q_info["text"])
        ret = drr.retrieve(settings, persona_id=pid, query=query, exclude_atomic_ids=exclude_ids, probe=probe)
        ranked = asyncio.run(drk.rank(req_model, settings, message=query, retrieval=ret, threshold=threshold, max_units=max_units))
        inj = drc.build_injection(
            settings, pid, ranked["candidates"],
            turn_id=f"m1_{case['id']}", max_chars=8000, max_tokens=6000,
            threshold=ranked["rerank_threshold"], max_units=max_units,
        )
        drc.release_reservations(settings, pid, f"m1_{case['id']}")

        def _aliases(hits):
            return [alias_of.get(str(h["source"]["entity_id"]), str(h["source"]["entity_id"])) for h in hits]

        auto_injected = _aliases(inj["injected"])
        auto_paths = {
            "keyword": _aliases(ret["keyword"][:10]),
            "vector": _aliases(ret["vector"][:10]),
            "cue": _aliases(ret["cue"][:10]),
            "entity": _aliases(ret["entity"][:10]),
        }
        auto_fused = _aliases(ranked["pool"][:10])
        auto_reranked = [(alias_of.get(str(c["source"]["entity_id"]), str(c["source"]["entity_id"])), round(float(c.get("score", 0.0)), 3)) for c in ranked["kept"][:10]]
        auto_dropped = [
            {"id": alias_of.get(str(d["key"][1]), str(d["key"][1])) if d.get("key") else None, "reason": d.get("reason")}
            for d in inj["dropped"]
        ]

        # 3. Run REAL active search (list_memories tool via daily_memory_lookup.lookup)
        active_res = daily_memory_lookup.lookup(settings, pid, {"query": query, "limit": 10}, req_model)
        active_hits = [alias_of.get(str(m["id"]), str(m["id"])) for m in active_res["memories"]]

        targets = case["targets"]
        active_targets = case.get("active_targets", targets)
        distractors = set(case["distractors"])

        return {
            "id": case["id"],
            "label": case["label"],
            "allow_empty": case["allow_empty"],
            "query_mode": q_info["mode"],
            "query_turns_prepended": q_info["turns"],
            "targets": targets,
            "active_targets": active_targets,
            "auto": {
                "mode": ranked["mode"],
                "rerank_mode": ranked["rerank_mode"],
                "paths": auto_paths,
                "fused_top10": auto_fused,
                "reranked_top10": auto_reranked,
                "injected": auto_injected,
                "dropped": auto_dropped,
                "target_in_candidates": all(t in auto_fused for t in targets) if targets else None,
                "target_hit": all(t in auto_injected for t in targets) if targets else (len(auto_injected) == 0),
                "false_recall": bool(case["allow_empty"] and len(auto_injected) > 0),
                "distractor_count": sum(1 for x in auto_injected if x in distractors),
                "dup_count": sum(1 for x in auto_injected if x.startswith("atom_dup")),
            },
            "active": {
                "mode": active_res.get("mode"),
                "rerank_mode": active_res.get("rerank_mode"),
                "hits": active_hits,
                "target_hit": all(t in active_hits for t in active_targets) if active_targets else (len(active_hits) == 0),
                "false_recall": bool(case["allow_empty"] and not active_targets and len(active_hits) > 0),
            },
        }
    finally:
        daily_recall_shared._request_embeddings = orig_embed
        daily_recall_index._request_embeddings = orig_index_embed
        drr._request_embeddings = orig_ret_embed
        drk.MAX_INJECTED_UNITS = orig_max_units
        drk.RERANK_THRESHOLD = orig_threshold


def _aggregate(rows: list[dict[str, Any]], channel: str = "auto") -> dict[str, Any]:
    should_hit = [r for r in rows if (r["targets"] if channel == "auto" else r["active_targets"])]
    should_empty = [r for r in rows if r["allow_empty"] and not (r["targets"] if channel == "auto" else r["active_targets"])]
    hits = sum(1 for r in should_hit if r[channel]["target_hit"])
    false_recalls = sum(1 for r in should_empty if r[channel]["false_recall"])
    out = {
        "should_hit": f"{hits}/{len(should_hit)}",
        "should_empty_false_recall": f"{false_recalls}/{len(should_empty)}",
    }
    if channel == "auto":
        out["total_distractor_slots"] = sum(r["auto"]["distractor_count"] for r in rows)
        out["total_dup_slots"] = sum(r["auto"]["dup_count"] for r in rows)
    return out


def test_m1_recall_baseline_and_sensitivity(client, settings):
    env = _seed_corpus(client, settings)
    cases = _case_specs(env["id_map"])
    assert len(cases) >= 12

    # 1. Default baseline (max_units=4, threshold=0.65)
    baseline = [_run_case(settings, env, c, max_units=4, threshold=0.65) for c in cases]
    by_id = {r["id"]: r for r in baseline}

    # Core structural & safety invariants that MUST hold in baseline:
    assert by_id["C01_short_id_only"]["auto"]["target_hit"] is True
    assert by_id["C01_short_id_only"]["active"]["target_hit"] is True
    assert by_id["C02_id_plus_natural_question"]["auto"]["target_hit"] is True
    assert by_id["C03_similar_id_disambiguation"]["auto"]["target_hit"] is True
    assert by_id["C04_nickname_and_alias"]["auto"]["target_hit"] is True
    assert by_id["C06_unrelated_chitchat"]["auto"]["false_recall"] is False
    assert by_id["C07_related_but_different_event"]["auto"]["target_hit"] is True
    assert by_id["C10_explicit_history_date"]["auto"]["target_hit"] is True
    assert by_id["C13_direct_context_exclusion"]["auto"]["injected"] == []
    assert by_id["C13_direct_context_exclusion"]["active"]["target_hit"] is True
    assert by_id["C14_private_memory_isolation"]["auto"]["injected"] == []
    assert by_id["C14_private_memory_isolation"]["active"]["hits"] == []

    # Documented M1 diagnostic findings (reproduced mechanisms on current code):
    # (a) C05 (FIXED in M2-2): explicit short ID query stays mode='current', 0 old turns, vector #1 is atom_sp2b!
    assert by_id["C05_sudden_topic_switch_short"]["query_mode"] == "current"
    assert by_id["C05_sudden_topic_switch_short"]["query_turns_prepended"] == 0
    assert by_id["C05_sudden_topic_switch_short"]["auto"]["paths"]["vector"][0] == "atom_sp2b"
    # (b) C08 (FIXED in M2-1): duplicate summaries collapse to 1 slot & backfill unique blocker!
    assert by_id["C08_duplicate_summaries_crowding"]["auto"]["dup_count"] == 1
    assert by_id["C08_duplicate_summaries_crowding"]["auto"]["target_hit"] is True
    assert by_id["C08_duplicate_summaries_crowding"]["active"]["target_hit"] is True
    # (c) C09: old state co-injects alongside new state (no recency/supersession preference)
    assert "atom_diet_old" in by_id["C09_old_state_vs_new_state"]["auto"]["injected"]
    assert "atom_diet_new" in by_id["C09_old_state_vs_new_state"]["auto"]["injected"]
    # (d) C11: topic_digest hit on auto-recall, but 0 hits on active list_memories (atomic-only)!
    assert by_id["C11_topic_digest_only_query"]["auto"]["target_hit"] is True
    assert by_id["C11_topic_digest_only_query"]["active"]["hits"] == []
    # (e) C12: rerank unavailable + single path -> conservative_fallback returns [] (default gate=None)
    assert by_id["C12_rerank_unavailable_single_path"]["auto"]["injected"] == []
    assert by_id["C12_rerank_unavailable_single_path"]["active"]["hits"] == []

    # 2. Sensitivity sweeps (fixed input, vary ONLY limit or ONLY threshold)
    sweep_limit_2 = [_run_case(settings, env, c, max_units=2, threshold=0.65) for c in cases]
    sweep_limit_8 = [_run_case(settings, env, c, max_units=8, threshold=0.65) for c in cases]
    sweep_thr_045 = [_run_case(settings, env, c, max_units=4, threshold=0.45) for c in cases]
    sweep_thr_080 = [_run_case(settings, env, c, max_units=4, threshold=0.80) for c in cases]

    # Verify sensitivity signals:
    # Raising limit to 8 lets C08 target in (at cost of 4 duplicate slots), still does NOT fix C12
    assert {r["id"]: r for r in sweep_limit_8}["C08_duplicate_summaries_crowding"]["auto"]["target_hit"] is True
    assert {r["id"]: r for r in sweep_limit_8}["C12_rerank_unavailable_single_path"]["auto"]["injected"] == []
    # Lowering threshold to 0.45 causes false recall on C06 unrelated chitchat & distractor leakage on C07
    chitchat = {r["id"]: r for r in sweep_thr_045}["C06_unrelated_chitchat"]["auto"]
    assert chitchat["false_recall"] is True
    assert "atom_cat" in chitchat["injected"]
    assert {r["id"]: r for r in sweep_thr_045}["C07_related_but_different_event"]["auto"]["distractor_count"] >= 1

    dump_path = os.environ.get("AEVORA_M1_DUMP")
    if dump_path:
        payload = {
            "baseline_summary_auto": _aggregate(baseline, "auto"),
            "baseline_summary_active": _aggregate(baseline, "active"),
            "sweeps_auto": {
                "limit_2_thr_065": _aggregate(sweep_limit_2, "auto"),
                "limit_4_thr_065_default": _aggregate(baseline, "auto"),
                "limit_8_thr_065": _aggregate(sweep_limit_8, "auto"),
                "limit_4_thr_045": _aggregate(sweep_thr_045, "auto"),
                "limit_4_thr_080": _aggregate(sweep_thr_080, "auto"),
            },
            "baseline_cases": baseline,
            "sweep_c08_limit8": {r["id"]: r["auto"]["injected"] for r in sweep_limit_8 if r["id"] == "C08_duplicate_summaries_crowding"},
            "sweep_c06_thr045": {r["id"]: r["auto"]["injected"] for r in sweep_thr_045 if r["id"] == "C06_unrelated_chitchat"},
            "sweep_c09_thr080": {r["id"]: r["auto"]["injected"] for r in sweep_thr_080 if r["id"] == "C09_old_state_vs_new_state"},
        }
        Path(dump_path).parent.mkdir(parents=True, exist_ok=True)
        Path(dump_path).write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
