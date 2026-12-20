"""日常会话、回合、原子整理及记忆读侧／维护 API。"""
from __future__ import annotations

from ..services import daily_digest_reads
from fastapi import APIRouter, Body, Depends, Query, status
from ..config import Settings
from ..schemas import DailyConversationCreate, DailyConversationRename, DailyConversationSettingsUpdate, DailyDistillationRun, DailyDomainCreate, DailyDomainUpdate, DailyTurnCreate
from ..services import daily as daily_svc
from ..services import daily_conversations
from ..services import daily_message_recall
from ..services import daily_core_memories
from ..services import daily_domains
from ..services import daily_memory_audit, daily_emotion_cards, daily_self_awareness
from ..services import daily_private_letters
from .deps import settings_dep

router = APIRouter(prefix="/daily", tags=["daily"])


@router.get("/personas/{persona_id}/conversations")
def list_conversations(persona_id: str, settings: Settings = Depends(settings_dep)) -> dict:
    return {"conversations": daily_conversations.list_conversations(settings, persona_id)}



@router.post("/conversations", status_code=status.HTTP_201_CREATED)
def create_conversation(payload: DailyConversationCreate, settings: Settings = Depends(settings_dep)) -> dict:
    return daily_conversations.create_conversation(
        settings, payload.persona_id, payload.title,
        mode=payload.distill_mode,
        idle_minutes=payload.distill_idle_minutes,
        idle_min_messages=payload.distill_idle_min_messages,
    )



@router.get("/conversations/{conversation_id}")
def get_conversation(conversation_id: str, settings: Settings = Depends(settings_dep)) -> dict:
    return daily_conversations.conversation_detail(settings, conversation_id)



@router.patch("/conversations/{conversation_id}")
def update_conversation(
    conversation_id: str,
    payload: DailyConversationSettingsUpdate,
    settings: Settings = Depends(settings_dep),
) -> dict:
    """改整理模式 / 参数 / 现有模式的保留条数。只改显式传入的字段。"""
    fields = payload.model_dump(exclude_unset=True)
    return daily_conversations.update_conversation_settings(
        settings, conversation_id,
        retain_count=fields.get("retain_count", daily_conversations._UNSET),
        mode=fields.get("distill_mode", daily_conversations._UNSET),
        idle_minutes=fields.get("distill_idle_minutes", daily_conversations._UNSET),
        idle_min_messages=fields.get("distill_idle_min_messages", daily_conversations._UNSET),
    )


@router.patch("/conversations/{conversation_id}/title")
def rename_conversation(
    conversation_id: str, payload: DailyConversationRename,
    settings: Settings = Depends(settings_dep),
) -> dict:
    return daily_conversations.rename_conversation(settings, conversation_id, payload.title)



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
    paged: bool = False,
    before: str | None = None,
    after: str | None = None,
    around: str | None = None,
    settings: Settings = Depends(settings_dep),
) -> dict:
    if paged:
        from ..services.daily_message_history import list_page
        return list_page(settings, conversation_id, limit, before=before, after=after, around=around)
    return {"messages": daily_conversations.list_messages(settings, conversation_id, limit)}



@router.get("/conversations/{conversation_id}/messages/{message_id}/recall")
def message_recall(conversation_id: str, message_id: str, settings: Settings = Depends(settings_dep)) -> dict:
    return daily_message_recall.get_message_recall(settings, conversation_id, message_id)



@router.get('/conversations/{conversation_id}/messages/{message_id}/tools')
def get_message_tools(conversation_id: str, message_id: str,
                      offset: int = Query(0, ge=0), limit: int = Query(10, ge=1, le=20),
                      settings: Settings = Depends(settings_dep)):
    from ..services.daily_message_tools import get_message_tools as read_tools
    return read_tools(settings, conversation_id, message_id, offset=offset, limit=limit)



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



@router.get("/personas/{persona_id}/private-letters")
def list_private_letters(
    persona_id: str,
    limit: int = Query(default=20, ge=1, le=50),
    offset: int = Query(default=0, ge=0),
    settings: Settings = Depends(settings_dep),
) -> dict:
    # GET 只读：不顺手拆封、不改任何时间；ready_count 不受分页影响。
    return daily_private_letters.list_letters(
        settings, persona_id, limit=limit, offset=offset)



@router.get("/personas/{persona_id}/private-letters/{letter_id}")
def get_private_letter(
    persona_id: str, letter_id: str, settings: Settings = Depends(settings_dep),
) -> dict:
    return daily_private_letters.get_letter(settings, persona_id, letter_id)



@router.post("/personas/{persona_id}/private-letters/{letter_id}/open")
def open_private_letter(
    persona_id: str, letter_id: str, settings: Settings = Depends(settings_dep),
) -> dict:
    return daily_private_letters.open_letter(settings, persona_id, letter_id)



@router.post("/personas/{persona_id}/private-letters/{letter_id}/archive")
def archive_private_letter(
    persona_id: str, letter_id: str, settings: Settings = Depends(settings_dep),
) -> dict:
    return daily_private_letters.archive_letter(settings, persona_id, letter_id)



@router.post("/personas/{persona_id}/private-letters/{letter_id}/delete")
def delete_private_letter(
    persona_id: str, letter_id: str, settings: Settings = Depends(settings_dep),
) -> dict:
    return daily_private_letters.delete_letter(settings, persona_id, letter_id)



@router.get("/conversations/{conversation_id}/deletion-impact")
def conversation_deletion_impact(conversation_id: str, settings: Settings = Depends(settings_dep)) -> dict:
    return daily_memory_audit.deletion_impact(settings, "conversation", conversation_id)



@router.delete("/conversations/{conversation_id}")
def archive_conversation_window(
    conversation_id: str, payload: dict = Body(...), settings: Settings = Depends(settings_dep),
) -> dict:
    """Delete the visible window only; all stored backend records are preserved."""
    return daily_conversations.archive_conversation_window(
        settings, conversation_id, str(payload.get("plan_digest") or "")
    )



@router.get("/emotion-cards/{card_id}/deletion-impact")
def emotion_card_deletion_impact(card_id: str, settings: Settings = Depends(settings_dep)) -> dict:
    return daily_memory_audit.deletion_impact(settings, "card", card_id)



@router.get("/memory-store/integrity")
def inspect_memory_store(settings: Settings = Depends(settings_dep)) -> dict:
    """Read-only SQL/Markdown/hash/source consistency report."""
    return daily_memory_audit.inspect_store(settings)



@router.post("/memory-store/recover")
def recover_memory_store(settings: Settings = Depends(settings_dep)) -> dict:
    """Recover only pending revisions whose Markdown SHA-256 matches SQL."""
    recovered = daily_emotion_cards.recover_pending(settings)
    recovered_self_awareness = daily_self_awareness.recover_pending(settings)
    recovered_core_memories = daily_core_memories.recover_pending(settings)
    return {
        "recovered_revision_ids": recovered,
        "recovered_count": len(recovered),
        "recovered_self_awareness_revision_ids": recovered_self_awareness,
        "recovered_self_awareness_count": len(recovered_self_awareness),
        "recovered_core_memory_revision_ids": recovered_core_memories,
        "recovered_core_memory_count": len(recovered_core_memories),
        "integrity": daily_memory_audit.inspect_store(settings),
    }



@router.post("/conversations/{conversation_id}/turns")
async def send_turn(
    conversation_id: str, payload: DailyTurnCreate, settings: Settings = Depends(settings_dep)
) -> dict:
    return await daily_svc.send_turn(
        settings, conversation_id, payload.content, payload.idempotency_key,
        skip_distillation_check=payload.skip_distillation_check,
        asset_ids=payload.asset_ids,
        topic_ids=payload.topic_ids,
        quote=payload.quote.model_dump() if payload.quote else None,
    )



@router.get("/conversations/{conversation_id}/context-notice")
def context_notice(conversation_id: str, settings: Settings = Depends(settings_dep)) -> dict:
    return daily_conversations.context_notice(settings, conversation_id)


@router.get("/conversations/{conversation_id}/events")
def list_events(
    conversation_id: str,
    after: int = Query(default=0, ge=0),
    limit: int = Query(default=200, ge=1, le=500),
    settings: Settings = Depends(settings_dep),
) -> dict:
    return daily_conversations.list_events(settings, conversation_id, after, limit)



@router.get("/personas/{persona_id}/topics")
def get_topic_digests_overview(
    persona_id: str, settings: Settings = Depends(settings_dep),
) -> dict:
    """当前主题摘要目录与夜间巩固进程状态。"""
    return daily_digest_reads.topics_overview(settings, persona_id)



@router.get("/personas/{persona_id}/topics/{topic_id}/digest")
def get_topic_digest(
    persona_id: str, topic_id: str, settings: Settings = Depends(settings_dep),
) -> dict:
    """当前摘要正文与来源清单。来源读的是发布时冻结的段落快照。"""
    return daily_digest_reads.read_digest(settings, persona_id, topic_id)
