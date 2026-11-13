"""自动召回的聊天入口：把新链（v2）串成一条线，并保留旧链（v1）作回退。

v2 流程（docs/26 §二）：

    双来源快照（批次 T1 + 当前主题摘要）
        → 关键词路 ∥ 向量路（`daily_recall_retrieval`）
        → RRF 融合 + 精排 + 去重（`daily_recall_rank`）
        → 注入前版本复核 + 统一预算 + 同轮预留（`daily_recall_context`）
        → 注入上下文

为什么需要这一层：三个模块各自只做一段，谁都不认识"聊天"这件事——不
发事件、不限制预算、不负责"失败了也不能挡住聊天"。这里就是那条接线，
`send_turn` 只认 ``prepare/release/finalize`` 三个动作，不关心底下是
v1 还是 v2。

失败口径（§九）：任何一步炸掉都返回空上下文并释放本轮预留，绝不抛出
——召回是背景补充，不能变成聊天的新故障点。

引擎选择：``Settings.recall_engine``（默认 ``v2``）。v1 保留旧加权检索
与 24 小时冷却，仅用于出问题时一条环境变量退回去；两套预留状态表不同
（``daily_recall_state`` / ``daily_memory_recall_state``），互不干扰。
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Callable

from ..config import Settings
from ..model_profiles import get_chat_profile
from . import daily_recall
from . import daily_recall_context as drc
from . import daily_recall_rank as drk
from . import daily_recall_retrieval as dret

log = logging.getLogger("aevora.daily.recall_engine")

#: 新链标识，写进事件与 prepared，收尾时据此选 finalize 分支。
ENGINE_V2 = "v2"

_Prepared = dict[str, Any]


def engine_name(settings: Settings) -> str:
    """当前生效的召回引擎（v1/v2）。测试通过打这个函数切换，不改配置对象。"""
    return str(getattr(settings, "recall_engine", ENGINE_V2) or ENGINE_V2)


def _empty(engine: str) -> _Prepared:
    return {
        "context": "", "reserved": [], "scores": {},
        "injected": [], "engine": engine,
    }


async def prepare(
    settings: Settings,
    persona_id: str,
    conversation_id: str,
    turn_id: str,
    current_message: str,
    request_model: Callable[..., dict[str, Any]],
    *,
    exclude_memory_ids: set[str] | None = None,
    max_chars: int = drc.MAX_CONTEXT_CHARS,
    visible_keys: set[tuple[str, str, str, int]] | None = None,
) -> _Prepared:
    """准备本轮自动召回，返回 ``{"context","reserved","scores","injected","engine"}``。

    ``max_chars`` 是自动召回这一路的容量上限，由调用方按"模型输入预算减
    已确定内容"给出（docs/26 §八：``min(20000, 当前剩余容量)``）。
    ``visible_keys`` 是本次最终输入中实际存在的段落键：v2 在注入前去重
    （同版同段不重复注入，后序候选补位）；v1 旧引擎不支持，忽略。
    """
    if engine_name(settings) == "v1":
        prepared = await daily_recall.prepare(
            settings, persona_id, conversation_id, turn_id, current_message,
            request_model, exclude_memory_ids=exclude_memory_ids,
        )
        prepared["engine"] = "v1"
        return prepared
    return await _prepare_v2(
        settings, persona_id, conversation_id, turn_id, current_message,
        request_model, exclude_memory_ids=exclude_memory_ids, max_chars=max_chars,
        visible_keys=visible_keys,
    )


async def _prepare_v2(
    settings: Settings,
    persona_id: str,
    conversation_id: str,
    turn_id: str,
    current_message: str,
    request_model: Callable[..., dict[str, Any]],
    *,
    exclude_memory_ids: set[str] | None,
    max_chars: int,
    visible_keys: set[tuple[str, str, str, int]] | None = None,
) -> _Prepared:

    def _event(kind: str, payload: dict[str, Any]) -> None:
        payload = {"engine": ENGINE_V2, **payload}
        try:
            daily_recall._record_event(
                settings, conversation_id, turn_id, kind, payload)
        except Exception:  # noqa: BLE001 —— 观测失败不改结论
            log.exception("无法记录召回事件；turn_id=%s", turn_id)

    prepared = _empty(ENGINE_V2)
    try:
        # 检索是同步 DB + 一次 embedding 网络调用：挪到线程里，别卡事件循环。
        retrieval = await asyncio.to_thread(
            dret.retrieve, settings,
            persona_id=persona_id, query=current_message,
            exclude_memory_ids=set(exclude_memory_ids or ()),
        )
        _event("daily.memory_recall.started", {
            "active_source_count": len(retrieval["sources"]),
            "dropped_sources": retrieval["dropped"][:20],
            "vector_mode": retrieval["vector_mode"],
        })
        if not retrieval["sources"]:
            _event("daily.memory_recall.skipped", {"reason": "no_active_sources"})
            return prepared

        # 路由：先问一句"这轮需不需要翻旧账"，省掉检索后的 embedding 与精排。
        try:
            router_profile = get_chat_profile(settings, "memory_processing")
            wanted = await daily_recall._route(
                request_model, router_profile, current_message)
        except Exception as exc:  # noqa: BLE001 —— §九：路由失败跳过召回
            log.warning("召回路由失败，本轮跳过自动召回（%s）", exc)
            _event("daily.memory_recall.skipped", {"reason": "router_failed"})
            return prepared
        if not wanted:
            _event("daily.memory_recall.skipped", {"reason": "router_declined"})
            return prepared

        ranked = await drk.rank(
            request_model, settings, message=current_message, retrieval=retrieval)
        # 复核/去重/预算/预留一起做：阈值用 rank 返回的"本次实际执行"的那一个。
        injection = await asyncio.to_thread(
            drc.build_injection, settings, persona_id, ranked["candidates"],
            turn_id=turn_id, max_chars=max_chars,
            threshold=ranked["rerank_threshold"], max_units=drk.MAX_INJECTED_UNITS,
            visible_keys=visible_keys,
        )
        injected = injection["injected"]
        if injected:
            prepared = {
                "context": injection["context"],
                "reserved": [
                    f"{u['source']['source_kind']}:{u['source']['entity_id']}"
                    for u in injected
                ],
                "scores": {
                    f"{u['source']['source_kind']}:{u['source']['entity_id']}": round(
                        float(u.get("score", 0.0)), 3)
                    for u in injected
                },
                "injected": injected,
                "engine": ENGINE_V2,
            }
        _event("daily.memory_recall.completed", {
            "retrieval_mode": ranked["mode"],
            "vector_mode": retrieval["vector_mode"],
            "rerank_mode": ranked["rerank_mode"],
            "rerank_threshold": ranked["rerank_threshold"],
            "fused_count": ranked["fused_count"],
            "candidate_count": len(ranked["candidates"]),
            "injected_units": len(injected),
            "dropped": injection["dropped"][:20],
            "max_chars": max_chars,
        })
        return prepared
    except Exception as exc:  # noqa: BLE001 —— 召回故障不阻断聊天
        log.exception(
            "自动召回失败（v2）；conversation_id=%s turn_id=%s", conversation_id, turn_id)
        release(settings, persona_id, turn_id)
        _event("daily.memory_recall.failed", {"error_code": type(exc).__name__})
        return _empty(ENGINE_V2)


def release(settings: Settings, persona_id: str, turn_id: str) -> None:
    """释放本轮预留。两套状态表都试着清一遍：

    调用方拿不到 ``prepared``（异常路径上就是它触发了释放），而引擎开关
    可能已经在两次调用之间变过；两张表各一条条件 UPDATE，没行就是 no-op，
    比按开关猜"该清哪张"更安全。
    """
    for release_one in (daily_recall.release, drc.release_reservations):
        try:
            release_one(settings, persona_id, turn_id)
        except Exception:  # noqa: BLE001 —— 尽力而为
            log.exception("无法释放自动召回预留；turn_id=%s", turn_id)


def finalize(
    conn, persona_id: str, conversation_id: str, turn_id: str, prepared: _Prepared,
) -> None:
    """回复成功后收尾：v2 只清预留 + 记观测（**无冷却**），v1 照旧写冷却。"""
    if prepared.get("engine") == ENGINE_V2:
        drc.finalize_reservations(
            conn, persona_id, conversation_id, turn_id,
            prepared.get("injected") or [],
        )
        return
    daily_recall.finalize(conn, persona_id, conversation_id, turn_id, prepared)
