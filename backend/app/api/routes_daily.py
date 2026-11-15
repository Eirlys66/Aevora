"""日常区 API：人格、会话、消息、模型配置与真实处理事件。"""

from __future__ import annotations

from fastapi import APIRouter, Body, Depends, Query, status

from ..config import Settings
from .. import chatgpt_auth
from ..model_profiles import ROLE_TITLES, list_available_models, list_profiles, save_profile
from ..schemas import (
    DailyConversationCreate, DailyConversationSettingsUpdate,
    DailyDistillationRun,
    DailyDomainCreate, DailyDomainUpdate,
    DailyPersonaCreate, DailyPersonaUpdate, DailyHomeCardBind,
    DailyReflectionReviewCreate,
    DailyCoreMemoryCreate, DailyCoreMemoryMerge, DailyCoreMemoryRevision, DailyCoreMemoryT3Links,
    DailySelfAwarenessCreate, DailySelfAwarenessMerge, DailySelfAwarenessRevision,
    DailySelfAwarenessStatusUpdate,
    DailyTurnCreate, ModelProfileUpdate,
    DailyToolApprovalDecision,
    DailyToolExperiencePropose, DailyToolGuidePropose, DailyToolKnowledgeReview,
    DailyToolPackageCreate, DailyToolPackagePreferenceUpdate, DailyToolPackageUpdate,
)
from ..services import daily as daily_svc
from ..services import daily_home
from ..services import daily_message_recall
from ..services import daily_core_memories
from ..services import daily_domains
from ..services import daily_materials
from ..services import daily_topic_digests
from ..services import daily_cognition_review
from ..services import daily_reflection_review
from ..services import daily_memories, daily_self_awareness
from ..services import (
    daily_tool_approvals, daily_tool_knowledge, daily_tool_segments, tool_packages,
)
from ..db import connect, tx
from .deps import settings_dep

router = APIRouter(prefix="/daily", tags=["daily"])


@router.get("/personas/{persona_id}/tool-packages")
def get_tool_packages(persona_id: str, settings: Settings = Depends(settings_dep)) -> dict:
    """只读库。目录刷新是显式 POST，打开面板不再逐个出网。"""
    return {"packages": tool_packages.list_packages(settings, persona_id)}


@router.post("/tool-packages", status_code=status.HTTP_201_CREATED)
def create_tool_package(payload: DailyToolPackageCreate, settings: Settings = Depends(settings_dep)) -> dict:
    # Connection and tools/list must succeed before credentials are persisted.
    return tool_packages.add_package(settings, payload.model_dump())


@router.patch("/tool-packages/{package_id}")
def update_tool_package(
    package_id: str, payload: DailyToolPackageUpdate, settings: Settings = Depends(settings_dep),
) -> dict:
    data = payload.model_dump(exclude_unset=True)
    expected = data.pop("expected_config_revision", None)
    return tool_packages.update_package(
        settings, package_id, data, expected_config_revision=expected,
    )


@router.post("/tool-packages/{package_id}/test")
def test_tool_package(package_id: str, settings: Settings = Depends(settings_dep)) -> dict:
    """显式连通性检查；不改动已发布目录。"""
    return tool_packages.test_package(settings, package_id)


@router.post("/tool-packages/{package_id}/refresh")
def refresh_tool_package(package_id: str, settings: Settings = Depends(settings_dep)) -> dict:
    """重新拉目录并升版；Schema 变了的工具需要重新授权。"""
    return tool_packages.refresh_package(settings, package_id)


# ------------------------------------------------------------------ 工具包知识（批 6）


@router.get("/tool-packages/{package_id}/guides")
def list_tool_guides(
    package_id: str, include_all: bool = Query(default=False),
    settings: Settings = Depends(settings_dep),
) -> dict:
    return {"guides": daily_tool_knowledge.list_guides(
        settings, package_id, include_all=include_all)}


@router.post("/tool-packages/{package_id}/guides", status_code=status.HTTP_201_CREATED)
def propose_tool_guide(
    package_id: str, payload: DailyToolGuidePropose,
    settings: Settings = Depends(settings_dep),
) -> dict:
    return daily_tool_knowledge.propose_guide(
        settings, package_id, payload.body,
        author=payload.author, publish_now=payload.publish_now)


@router.post("/tool-guides/{guide_id}/review")
def review_tool_guide(
    guide_id: str, payload: DailyToolKnowledgeReview,
    settings: Settings = Depends(settings_dep),
) -> dict:
    return daily_tool_knowledge.review_guide(
        settings, guide_id, publish=payload.publish,
        actor=payload.actor, expected_sha256=payload.expected_sha256)


@router.get("/tool-packages/{package_id}/experiences")
def list_tool_experiences(
    package_id: str, include_all: bool = Query(default=False),
    settings: Settings = Depends(settings_dep),
) -> dict:
    return {"experiences": daily_tool_knowledge.list_experiences(
        settings, package_id, include_all=include_all)}


@router.post("/tool-packages/{package_id}/experiences", status_code=status.HTTP_201_CREATED)
def propose_tool_experience(
    package_id: str, payload: DailyToolExperiencePropose,
    settings: Settings = Depends(settings_dep),
) -> dict:
    return daily_tool_knowledge.propose_experience(
        settings, package_id, payload.body, tool_key=payload.tool_key,
        author=payload.author, evidence_execution_id=payload.evidence_execution_id,
        publish_now=payload.publish_now)


@router.post("/tool-experiences/{experience_id}/review")
def review_tool_experience(
    experience_id: str, payload: DailyToolKnowledgeReview,
    settings: Settings = Depends(settings_dep),
) -> dict:
    return daily_tool_knowledge.review_experience(
        settings, experience_id, publish=payload.publish,
        actor=payload.actor, expected_sha256=payload.expected_sha256)


@router.delete("/tool-packages/{package_id}")
def delete_tool_package(package_id: str, settings: Settings = Depends(settings_dep)) -> dict:
    tool_packages.remove_package(settings, package_id)
    return {"deleted": True, "package_id": package_id}


@router.put("/personas/{persona_id}/tool-packages/{package_id}")
def update_persona_tool_package(
    persona_id: str, package_id: str, payload: DailyToolPackagePreferenceUpdate,
    settings: Settings = Depends(settings_dep),
) -> dict:
    return tool_packages.set_persona_package(
        settings, persona_id, package_id, enabled=payload.enabled,
        fixed_injection=payload.fixed_injection, allowed_tools=payload.allowed_tools,
        expected_policy_revision=payload.expected_policy_revision,
    )


@router.get("/conversations/{conversation_id}/tool-status")
def get_tool_status(conversation_id: str, settings: Settings = Depends(settings_dep)) -> dict:
    """最近一段工具执行的进度与待确认：状态页据此显示"停在哪儿、能不能继续"。"""
    conn = connect(settings.db_path)
    try:
        return daily_tool_segments.conversation_status(conn, conversation_id)
    finally:
        conn.close()


@router.post("/conversations/{conversation_id}/stop")
def stop_daily_turn(conversation_id: str, settings: Settings = Depends(settings_dep)) -> dict:
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            result = daily_tool_segments.request_stop(conn, conversation_id)
            conn.execute("UPDATE daily_chat_streams SET cancel_requested=1,state='stopping' WHERE turn_id IN (SELECT id FROM daily_turns WHERE conversation_id=? AND status='pending') AND state NOT IN ('completed','failed','interrupted')", (conversation_id,))
        from ..services.daily_chat_stream import manager
        result["stop_requested"] = manager(settings).cancel(conversation_id) or result["stop_requested"]
        return result
    finally:
        conn.close()


@router.post("/tool-approvals/{approval_id}")
def decide_tool_approval(
    approval_id: str, payload: DailyToolApprovalDecision,
    settings: Settings = Depends(settings_dep),
) -> dict:
    """裁决一张确认卡。已裁决的不能再改（拒绝后不能原地改成同意）。"""
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            row = daily_tool_approvals.decide(
                conn, approval_id, approved=payload.approved)
        return daily_tool_approvals.describe(row)
    finally:
        conn.close()


@router.get("/home-cards")
def list_home_cards(settings: Settings = Depends(settings_dep)) -> dict:
    return {"bindings": daily_home.list_bindings(settings)}


@router.put("/home-cards/{card_key}")
def bind_home_card(card_key: str, payload: DailyHomeCardBind, settings: Settings = Depends(settings_dep)) -> dict:
    return {"bindings": daily_home.bind_persona(settings, card_key, payload.persona_id)}


@router.get("/personas")
def list_personas(settings: Settings = Depends(settings_dep)) -> dict:
    return {"personas": daily_svc.list_personas(settings)}


@router.post("/personas", status_code=status.HTTP_201_CREATED)
def create_persona(payload: DailyPersonaCreate, settings: Settings = Depends(settings_dep)) -> dict:
    return daily_svc.create_persona(settings, payload.model_dump())


@router.patch("/personas/{persona_id}")
def update_persona(persona_id: str, payload: DailyPersonaUpdate, settings: Settings = Depends(settings_dep)) -> dict:
    return daily_svc.update_persona(settings, persona_id, payload.model_dump(exclude_unset=True))


@router.get("/personas/{persona_id}/conversations")
def list_conversations(persona_id: str, settings: Settings = Depends(settings_dep)) -> dict:
    return {"conversations": daily_svc.list_conversations(settings, persona_id)}


@router.post("/conversations", status_code=status.HTTP_201_CREATED)
def create_conversation(payload: DailyConversationCreate, settings: Settings = Depends(settings_dep)) -> dict:
    return daily_svc.create_conversation(
        settings, payload.persona_id, payload.title,
        mode=payload.distill_mode,
        idle_minutes=payload.distill_idle_minutes,
        idle_min_messages=payload.distill_idle_min_messages,
    )


@router.get("/conversations/{conversation_id}")
def get_conversation(conversation_id: str, settings: Settings = Depends(settings_dep)) -> dict:
    return daily_svc.conversation_detail(settings, conversation_id)


@router.patch("/conversations/{conversation_id}")
def update_conversation(
    conversation_id: str,
    payload: DailyConversationSettingsUpdate,
    settings: Settings = Depends(settings_dep),
) -> dict:
    """改整理模式 / 参数 / 现有模式的保留条数。只改显式传入的字段。"""
    fields = payload.model_dump(exclude_unset=True)
    return daily_svc.update_conversation_settings(
        settings, conversation_id,
        retain_count=fields.get("retain_count", daily_svc._UNSET),
        mode=fields.get("distill_mode", daily_svc._UNSET),
        idle_minutes=fields.get("distill_idle_minutes", daily_svc._UNSET),
        idle_min_messages=fields.get("distill_idle_min_messages", daily_svc._UNSET),
    )


@router.post("/conversations/{conversation_id}/distillations")
async def run_conversation_distillation(
    conversation_id: str,
    payload: DailyDistillationRun | None = None,
    settings: Settings = Depends(settings_dep),
) -> dict:
    """整理当前会话的未处理原文。

    缺省 ``intent="auto"``：由服务层按当前模式核验自动条件（现有模式看阈值，
    空闲模式看空闲资格）。``intent="manual"`` 是用户主动点击，跳过自动门槛。
    """
    intent = payload.intent if payload is not None else "auto"
    return await daily_svc.run_distillation(settings, conversation_id, intent=intent)


@router.get("/conversations/{conversation_id}/distillations/latest")
def latest_distillation(conversation_id: str, settings: Settings = Depends(settings_dep)) -> dict:
    from ..services import daily_distillation

    return daily_distillation.latest_status(settings, conversation_id)


@router.get("/conversations/{conversation_id}/messages")
def list_messages(
    conversation_id: str,
    limit: int = Query(default=500, ge=1, le=1000),
    settings: Settings = Depends(settings_dep),
) -> dict:
    return {"messages": daily_svc.list_messages(settings, conversation_id, limit)}


@router.get("/conversations/{conversation_id}/messages/{message_id}/recall")
def message_recall(conversation_id: str, message_id: str, settings: Settings = Depends(settings_dep)) -> dict:
    return daily_message_recall.get_message_recall(settings, conversation_id, message_id)


@router.get("/personas/{persona_id}/domains")
def list_domains(persona_id: str, settings: Settings = Depends(settings_dep)) -> dict:
    return {"domains": daily_domains.list_domains(settings, persona_id)}


@router.post("/personas/{persona_id}/domains", status_code=status.HTTP_201_CREATED)
def create_domain(
    persona_id: str, payload: DailyDomainCreate, settings: Settings = Depends(settings_dep),
) -> dict:
    return daily_domains.create_domain(
        settings, persona_id, payload.name, scope=payload.scope, aliases=payload.aliases,
    )


@router.patch("/personas/{persona_id}/domains/{domain_id}")
def update_domain(
    persona_id: str, domain_id: str, payload: DailyDomainUpdate,
    settings: Settings = Depends(settings_dep),
) -> dict:
    """改名 / 改范围 / 改别名。改名不动 ID，所以已挂靠的卡片归属不变。"""
    provided = payload.model_fields_set
    return daily_domains.update_domain(
        settings, persona_id, domain_id,
        name=payload.name if "name" in provided else None,
        scope=payload.scope if "scope" in provided else None,
        aliases=payload.aliases if "aliases" in provided else None,
    )


@router.get("/personas/{persona_id}/memories")
def list_memories(persona_id: str, settings: Settings = Depends(settings_dep)) -> dict:
    return {"memories": daily_memories.list_memories(settings, persona_id)}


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
        payload.source_memory_ids, payload.idempotency_key,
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


@router.get("/self-awareness/{self_awareness_id}/t2/{memory_id}")
def read_self_awareness_t2(
    self_awareness_id: str, memory_id: str,
    revision_id: str | None = Query(default=None, max_length=128),
    settings: Settings = Depends(settings_dep),
) -> dict:
    return daily_self_awareness.read_self_awareness_t2(
        settings, self_awareness_id, memory_id, revision_id,
    )


@router.post("/self-awareness/{self_awareness_id}/revisions")
def revise_self_awareness(
    self_awareness_id: str, payload: DailySelfAwarenessRevision,
    settings: Settings = Depends(settings_dep),
) -> dict:
    entity = daily_self_awareness.read_self_awareness(settings, self_awareness_id)
    return daily_self_awareness.revise_self_awareness(
        settings, self_awareness_id, str(entity["persona_id"]), payload.title, payload.body,
        payload.add_memory_ids, payload.idempotency_key, payload.expected_revision_id,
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


@router.get("/conversations/{conversation_id}/deletion-impact")
def conversation_deletion_impact(conversation_id: str, settings: Settings = Depends(settings_dep)) -> dict:
    return daily_memories.deletion_impact(settings, "conversation", conversation_id)


@router.delete("/conversations/{conversation_id}")
def archive_conversation_window(
    conversation_id: str, payload: dict = Body(...), settings: Settings = Depends(settings_dep),
) -> dict:
    """Delete the visible window only; all stored backend records are preserved."""
    return daily_svc.archive_conversation_window(
        settings, conversation_id, str(payload.get("plan_digest") or "")
    )


@router.get("/memories/{memory_id}/deletion-impact")
def memory_deletion_impact(memory_id: str, settings: Settings = Depends(settings_dep)) -> dict:
    return daily_memories.deletion_impact(settings, "memory", memory_id)


@router.delete("/memories/{memory_id}")
def delete_memory(
    memory_id: str, payload: dict = Body(...), settings: Settings = Depends(settings_dep),
) -> dict:
    """Delete a T1 body and attached emotion cards after dependency confirmation."""
    return daily_memories.delete_memory(
        settings, memory_id, str(payload.get("plan_digest") or "")
    )


@router.get("/emotion-cards/{card_id}/deletion-impact")
def emotion_card_deletion_impact(card_id: str, settings: Settings = Depends(settings_dep)) -> dict:
    return daily_memories.deletion_impact(settings, "card", card_id)


@router.get("/memory-store/integrity")
def inspect_memory_store(settings: Settings = Depends(settings_dep)) -> dict:
    """Read-only SQL/Markdown/hash/source consistency report."""
    return daily_memories.inspect_store(settings)


@router.post("/memory-store/recover")
def recover_memory_store(settings: Settings = Depends(settings_dep)) -> dict:
    """Recover only pending revisions whose Markdown SHA-256 matches SQL."""
    recovered = daily_memories.recover_pending(settings)
    recovered_self_awareness = daily_self_awareness.recover_pending(settings)
    recovered_core_memories = daily_core_memories.recover_pending(settings)
    deleted = daily_memories.recover_pending_deletions(settings)
    return {
        "recovered_revision_ids": recovered,
        "recovered_count": len(recovered),
        "recovered_self_awareness_revision_ids": recovered_self_awareness,
        "recovered_self_awareness_count": len(recovered_self_awareness),
        "recovered_core_memory_revision_ids": recovered_core_memories,
        "recovered_core_memory_count": len(recovered_core_memories),
        "deletion_recovery": deleted,
        "integrity": daily_memories.inspect_store(settings),
    }


@router.get("/memories/{memory_id}")
def get_memory(memory_id: str, settings: Settings = Depends(settings_dep)) -> dict:
    return daily_memories.read_memory(settings, memory_id)


@router.post("/conversations/{conversation_id}/turns")
async def send_turn(
    conversation_id: str, payload: DailyTurnCreate, settings: Settings = Depends(settings_dep)
) -> dict:
    return await daily_svc.send_turn(
        settings, conversation_id, payload.content, payload.idempotency_key,
        skip_distillation_check=payload.skip_distillation_check,
        asset_ids=payload.asset_ids,
        topic_ids=payload.topic_ids,
    )


@router.get("/conversations/{conversation_id}/events")
def list_events(
    conversation_id: str,
    after: int = Query(default=0, ge=0),
    limit: int = Query(default=200, ge=1, le=500),
    settings: Settings = Depends(settings_dep),
) -> dict:
    return daily_svc.list_events(settings, conversation_id, after, limit)


@router.get("/model-profiles")
def get_model_profiles(settings: Settings = Depends(settings_dep)) -> dict:
    return {"profiles": list_profiles(settings), "roles": ROLE_TITLES}


@router.put("/model-profiles/{role}")
def put_model_profile(
    role: str, payload: ModelProfileUpdate, settings: Settings = Depends(settings_dep)
) -> dict:
    try:
        return save_profile(settings, role, payload.model_dump(exclude_unset=True))
    except chatgpt_auth.ChatGPTError as error:
        from .routes_chatgpt import failure
        raise failure(error) from None


@router.get("/model-profiles/{role}/available-models")
def get_available_models(role: str, settings: Settings = Depends(settings_dep)) -> dict:
    try:
        return {"models": list_available_models(settings, role)}
    except chatgpt_auth.ChatGPTError as error:
        from .routes_chatgpt import failure
        raise failure(error) from None


# ── 主题材料池（第一步：只读）────────────────────────────────
# 这三个接口都不触发模型调用、不写库。想在隔离实例上手工跑一轮判定，
# 用 Worker 的 --judge-once（并且要显式打开 AEVORA_MATERIAL_JUDGE）。
@router.get("/personas/{persona_id}/material-pool")
def get_material_pool(persona_id: str, settings: Settings = Depends(settings_dep)) -> dict:
    """材料池概览：数量、状态分布、滞留分桶、判定模型配置情况。"""
    return daily_materials.pool_overview(settings, persona_id)


@router.get("/personas/{persona_id}/material-pool/queue")
def get_material_pool_queue(
    persona_id: str, limit: int = Query(20, ge=1, le=100),
    settings: Settings = Depends(settings_dep),
) -> dict:
    """还没判或需要补判的材料。只读，不领取、不调模型。"""
    return daily_materials.queue_preview(settings, persona_id, limit=limit)


@router.get("/personas/{persona_id}/material-pool/judgements")
def get_material_pool_judgements(
    persona_id: str, limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0), material_id: str | None = Query(None),
    settings: Settings = Depends(settings_dep),
) -> dict:
    """判定列表：哪几段、归到哪个主题、理由、时间。段落原文现切，不存副本。"""
    return daily_materials.list_judgements(
        settings, persona_id, limit=limit, offset=offset, material_id=material_id,
    )


# ── 主题摘要（第二步：只读）──────────────────────────────────
# 同样不触发模型调用、不写库：综合与到期由 Worker 的循环跑（要显式打开
# AEVORA_TOPIC_DIGEST），接口只负责把"现在什么状态"如实读出来。
@router.get("/personas/{persona_id}/topics")
def get_topic_digests_overview(
    persona_id: str, settings: Settings = Depends(settings_dep),
) -> dict:
    """候选（等待天数 / 本轮材料数 / 受阻原因）与已转正主题的摘要标题。"""
    return daily_topic_digests.topics_overview(settings, persona_id)


@router.get("/personas/{persona_id}/topics/{topic_id}/digest")
def get_topic_digest(
    persona_id: str, topic_id: str, settings: Settings = Depends(settings_dep),
) -> dict:
    """当前摘要正文与来源清单。来源读的是发布时冻结的段落快照。"""
    return daily_topic_digests.read_digest(settings, persona_id, topic_id)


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
        "enabled": settings.cognition_review_enabled,
        "batch_chars": settings.cognition_review_batch_chars,
        "state": daily_cognition_review.review_state(settings, persona_id),
        "latest": daily_cognition_review.latest_review(settings, persona_id),
    }
