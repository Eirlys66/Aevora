"""认知、核心记忆与反思整理 API。"""
from __future__ import annotations

from typing import Any
from fastapi import APIRouter, Depends, Query, status
from pydantic import BaseModel, Field
from ..config import Settings
from ..schemas import DailyReflectionReviewCreate, DailyCoreMemoryCreate, DailyCoreMemoryMerge, DailyCoreMemoryRevision, DailyCoreMemoryT3Links, DailySelfAwarenessCreate, DailySelfAwarenessMerge, DailySelfAwarenessRevision, DailySelfAwarenessStatusUpdate
from ..services import daily_background_settings, daily_chat_stream, daily_core_memories
from ..services import daily_cognition_review
from ..services import daily_greenhouse, daily_reflection_review
from ..services import daily_self_awareness
from .deps import settings_dep

router = APIRouter(prefix="/daily", tags=["daily"])


@router.get("/personas/{persona_id}/self-awareness")
def list_self_awareness(
    persona_id: str, include_inactive: bool = Query(default=False),
    settings: Settings = Depends(settings_dep),
) -> dict:
    return daily_self_awareness.list_self_awareness(
        settings, persona_id, include_inactive=include_inactive,
    )


@router.get("/personas/{persona_id}/core-memories")
def list_core_memories(persona_id: str, settings: Settings = Depends(settings_dep)) -> dict:
    return daily_core_memories.list_core_memories(settings, persona_id)


@router.post("/personas/{persona_id}/core-memories", status_code=status.HTTP_201_CREATED)
def create_core_memory(
    persona_id: str, payload: DailyCoreMemoryCreate, settings: Settings = Depends(settings_dep),
) -> dict:
    return daily_core_memories.create_core_memory(
        settings, persona_id, payload.title, payload.body, payload.t3_ids, payload.idempotency_key,
    )


@router.get("/core-memories/{core_memory_id}")
def get_core_memory(core_memory_id: str, settings: Settings = Depends(settings_dep)) -> dict:
    return daily_core_memories.read_core_memory(settings, core_memory_id)


@router.get("/core-memories/{core_memory_id}/revisions")
def list_core_memory_revisions(core_memory_id: str, settings: Settings = Depends(settings_dep)) -> dict:
    return {"revisions": daily_core_memories.list_core_memory_revisions(settings, core_memory_id)}


@router.patch("/core-memories/{core_memory_id}/revision")
def revise_core_memory(
    core_memory_id: str, payload: DailyCoreMemoryRevision,
    settings: Settings = Depends(settings_dep),
) -> dict:
    current = daily_core_memories.read_core_memory(settings, core_memory_id)
    return daily_core_memories.revise_core_memory(
        settings, core_memory_id, str(current["persona_id"]), payload.title, payload.body,
        payload.expected_revision_id, payload.idempotency_key,
    )


@router.post("/core-memories/{core_memory_id}/merge")
def merge_core_memories(
    core_memory_id: str, payload: DailyCoreMemoryMerge,
    settings: Settings = Depends(settings_dep),
) -> dict:
    current = daily_core_memories.read_core_memory(settings, core_memory_id)
    return daily_core_memories.merge_core_memories(
        settings, core_memory_id, str(current["persona_id"]), payload.source_t4_ids,
        payload.title, payload.body, payload.idempotency_key, payload.expected_revision_id,
    )


@router.delete("/core-memories/{core_memory_id}")
def delete_core_memory(core_memory_id: str, settings: Settings = Depends(settings_dep)) -> dict:
    current = daily_core_memories.read_core_memory(settings, core_memory_id)
    return daily_core_memories.delete_core_memory(
        settings, core_memory_id, str(current["persona_id"]),
    )


@router.post("/core-memories/{core_memory_id}/t3-links")
def add_core_memory_t3_links(
    core_memory_id: str, payload: DailyCoreMemoryT3Links, settings: Settings = Depends(settings_dep),
) -> dict:
    current = daily_core_memories.read_core_memory(settings, core_memory_id)
    return daily_core_memories.add_t3_links(
        settings, core_memory_id, str(current["persona_id"]), payload.t3_ids,
    )


@router.post("/personas/{persona_id}/self-awareness", status_code=status.HTTP_201_CREATED)
def create_self_awareness(
    persona_id: str, payload: DailySelfAwarenessCreate,
    settings: Settings = Depends(settings_dep),
) -> dict:
    return daily_self_awareness.create_self_awareness(
        settings, persona_id, payload.title, payload.body,
        payload.idempotency_key,
    )


@router.get("/self-awareness/{self_awareness_id}")
def get_self_awareness(
    self_awareness_id: str,
    source_offset: int = Query(default=0, ge=0),
    source_limit: int = Query(default=5, ge=1, le=5),
    revision_id: str | None = Query(default=None, max_length=128),
    settings: Settings = Depends(settings_dep),
) -> dict:
    return daily_self_awareness.read_self_awareness(
        settings, self_awareness_id, offset=source_offset, limit=source_limit,
        revision_id=revision_id,
    )


@router.get("/self-awareness/{self_awareness_id}/revisions")
def list_self_awareness_revisions(
    self_awareness_id: str, settings: Settings = Depends(settings_dep),
) -> dict:
    return {"revisions": daily_self_awareness.list_self_awareness_revisions(
        settings, self_awareness_id,
    )}


@router.post("/self-awareness/{self_awareness_id}/revisions")
def revise_self_awareness(
    self_awareness_id: str, payload: DailySelfAwarenessRevision,
    settings: Settings = Depends(settings_dep),
) -> dict:
    entity = daily_self_awareness.read_self_awareness(settings, self_awareness_id)
    return daily_self_awareness.revise_self_awareness(
        settings, self_awareness_id, str(entity["persona_id"]), payload.title, payload.body,
        payload.idempotency_key, payload.expected_revision_id,
    )


@router.post("/self-awareness/{self_awareness_id}/merge")
def merge_self_awareness(
    self_awareness_id: str, payload: DailySelfAwarenessMerge,
    settings: Settings = Depends(settings_dep),
) -> dict:
    entity = daily_self_awareness.read_self_awareness(settings, self_awareness_id)
    return daily_self_awareness.merge_self_awareness(
        settings, self_awareness_id, str(entity["persona_id"]), payload.source_t3_ids,
        payload.title, payload.body, payload.idempotency_key, payload.expected_revision_id,
    )


@router.patch("/self-awareness/{self_awareness_id}/status")
def set_self_awareness_status(
    self_awareness_id: str, payload: DailySelfAwarenessStatusUpdate,
    settings: Settings = Depends(settings_dep),
) -> dict:
    entity = daily_self_awareness.read_self_awareness(settings, self_awareness_id)
    return daily_self_awareness.set_self_awareness_status(
        settings, self_awareness_id, str(entity["persona_id"]), payload.status,
    )


@router.get("/personas/{persona_id}/reflection-cards")
def get_reflection_cards(
    persona_id: str,
    state: str = Query("pending", pattern="^(pending|reviewed)$"),
    limit: int = Query(50, ge=1, le=200),
    settings: Settings = Depends(settings_dep),
) -> dict:
    """反思心语卡列表：pending = 还没整理过，reviewed = 已整理及结论。"""
    if state == "reviewed":
        return {"state": state, "cards": daily_reflection_review.reviewed_cards(
            settings, persona_id, limit=limit)}
    return {"state": state, "cards": daily_reflection_review.pending_cards(
        settings, persona_id, limit=limit)}


@router.get("/personas/{persona_id}/reflection-overview")
def get_reflection_overview(
    persona_id: str, settings: Settings = Depends(settings_dep),
) -> dict:
    """待整理数量、是否到提醒阈值、最近几轮整理。"""
    return daily_reflection_review.overview(settings, persona_id)


@router.post("/personas/{persona_id}/reflection-reviews", status_code=status.HTTP_201_CREATED)
def create_reflection_review(
    persona_id: str, payload: DailyReflectionReviewCreate,
    settings: Settings = Depends(settings_dep),
) -> dict:
    """用户整理：把选中的反思卡交给模型判断（一次调用，同步返回结论）。

    和月度整理不同，这条链路只调一次模型、不产生批次、不推 miss，所以可以放在
    请求里同步跑；失败整轮作废，不会留下半成品。
    """
    return daily_reflection_review.run_review(settings, persona_id, payload.card_ids)


@router.get("/reflection-reviews/{review_id}")
def get_reflection_review(
    review_id: str, settings: Settings = Depends(settings_dep),
) -> dict:
    """单轮用户整理的逐卡结论。"""
    return daily_reflection_review.read_review(settings, review_id)


@router.get("/personas/{persona_id}/cognition-review")
def get_cognition_review(
    persona_id: str, settings: Settings = Depends(settings_dep),
) -> dict:
    """月度认知整理的进度与最近一批的日志（动作/对象/原因/时间）。

    只读：整理本身由 worker 在到期时跑，或手工脚本触发；一次跑要多次调模型，
    不放在 HTTP 请求里。
    """
    return {
        "enabled": daily_background_settings.get(settings)["cognition_review_enabled"],
        "batch_chars": settings.cognition_review_batch_chars,
        "state": daily_cognition_review.review_state(settings, persona_id),
        "latest": daily_cognition_review.latest_review(settings, persona_id),
    }


@router.get("/personas/{persona_id}/greenhouse")
def get_greenhouse(
    persona_id: str, settings: Settings = Depends(settings_dep),
) -> dict:
    """温室花房统一视图：反思卡、T3 认知、T4 核心记忆、整理日志与模型状态。"""
    return daily_greenhouse.overview(settings, persona_id)


@router.post("/personas/{persona_id}/cognition-review/run")
def run_cognition_review_now(
    persona_id: str, settings: Settings = Depends(settings_dep),
) -> dict:
    """手动立即跑一轮认知整理（跳过到期闸门，仍遵守封批预算与租约）。"""
    return daily_greenhouse.trigger_cognition_review(settings, persona_id)


@router.post("/personas/{persona_id}/core-memories/review-residency")
def run_residency_review_now(
    persona_id: str, settings: Settings = Depends(settings_dep),
) -> dict:
    """手动立即执行一次 T4 核心记忆常驻评选。"""
    return daily_greenhouse.trigger_residency_review(settings, persona_id)


@router.post("/personas/{persona_id}/cognition-introspect/run")
def run_cognition_introspect(
    persona_id: str, settings: Settings = Depends(settings_dep),
) -> dict:
    """手动立即扫描自我/关系域未筛新记忆并在活跃窗口发起夜间认知内省。"""
    return daily_greenhouse.trigger_cognition_introspect(settings, persona_id)


class CognitionIntrospectTurnIn(BaseModel):
    prompt_text: str = Field(..., min_length=1, max_length=200000)
    idempotency_key: str = Field(..., min_length=1, max_length=200)
    wake_meta: dict[str, Any] = Field(default_factory=dict)


@router.post("/conversations/{conversation_id}/cognition-introspect-turn")
async def run_cognition_introspect_turn(
    conversation_id: str,
    payload: CognitionIntrospectTurnIn,
    settings: Settings = Depends(settings_dep),
) -> dict:
    """内部委托接口：由 Worker 夜间认知内省经本机 API 提交内省回合，避免跨进程争抢聊天执行锁。"""
    wake_meta = {**payload.wake_meta, "turn_kind": "cognition_introspect"}
    return await daily_chat_stream.submit(
        settings,
        conversation_id,
        payload.prompt_text,
        payload.idempotency_key,
        streaming=False,
        wait=True,
        skip_distillation_check=True,
        wake_meta=wake_meta,
    )
