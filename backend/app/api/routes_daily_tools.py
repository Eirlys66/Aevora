"""日常工具包、知识治理、停止与执行确认 API。"""
from __future__ import annotations

from fastapi import APIRouter, Depends, Query, status
from ..config import Settings
from ..schemas import (
    DailyToolApprovalDecision,
    DailyToolExperiencePropose,
    DailyToolExperiencePublishShared,
    DailyToolExperienceRetire,
    DailyToolExperienceRevise,
    DailyToolExperienceRollback,
    DailyToolExperienceUnshare,
    DailyToolGuidePropose,
    DailyToolKnowledgeReview,
    DailyToolPackageCreate,
    DailyToolPackagePreferenceUpdate,
    DailyToolPackageUpdate,
)
from ..services import (
    daily_tool_approvals,
    daily_tool_experience_store as exp_store,
    daily_tool_knowledge,
    daily_tool_segments,
    tool_packages,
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
    package_id: str,
    include_all: bool = Query(default=False),
    persona_id: str | None = Query(default=None),
    tool_name: str | None = Query(default=None),
    scope: str | None = Query(default=None),
    status_filter: str | None = Query(default=None, alias="status"),
    query: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=50),
    cursor: int = Query(default=0, ge=0),
    settings: Settings = Depends(settings_dep),
) -> dict:
    effective_status = status_filter or ("all" if include_all else "non_retired")
    res = exp_store.query_experiences(
        settings,
        package_id=package_id,
        persona_id=persona_id,
        tool_name=tool_name,
        scope=scope,
        status_filter=effective_status,
        query=query,
        limit=limit,
        cursor=cursor,
    )
    return {
        "experiences": res["items"],
        "total": res["total"],
        "cursor": res["cursor"],
        "next_cursor": res["next_cursor"],
        "has_more": res["has_more"],
        "counts": res["counts"],
    }


@router.post("/tool-packages/{package_id}/experiences", status_code=status.HTTP_201_CREATED)
def propose_tool_experience(
    package_id: str, payload: DailyToolExperiencePropose,
    settings: Settings = Depends(settings_dep),
) -> dict:
    return daily_tool_knowledge.propose_experience(
        settings, package_id, payload.body, tool_key=payload.tool_key,
        author=payload.author, evidence_execution_id=payload.evidence_execution_id,
        publish_now=payload.publish_now, scope=payload.scope,
        persona_id=payload.persona_id, suggest_share=payload.suggest_share,
        idempotency_key=payload.idempotency_key,
    )


@router.get("/tool-experiences/{experience_id}")
def get_tool_experience_detail(
    experience_id: str, settings: Settings = Depends(settings_dep),
) -> dict:
    return exp_store.get_experience_detail(settings, experience_id)


@router.patch("/tool-experiences/{experience_id}")
def revise_tool_experience(
    experience_id: str, payload: DailyToolExperienceRevise,
    settings: Settings = Depends(settings_dep),
) -> dict:
    return exp_store.revise_experience(
        settings, experience_id, payload.body, payload.expected_revision, actor_kind="user",
    )


@router.post("/tool-experiences/{experience_id}/retire")
def retire_tool_experience(
    experience_id: str, payload: DailyToolExperienceRetire,
    settings: Settings = Depends(settings_dep),
) -> dict:
    return exp_store.retire_experience(
        settings, experience_id,
        expected_revision=payload.expected_revision,
        reason=payload.reason,
        actor_kind="user",
    )


@router.post("/tool-experiences/{experience_id}/restore")
def restore_tool_experience(
    experience_id: str, settings: Settings = Depends(settings_dep),
) -> dict:
    return exp_store.restore_experience(settings, experience_id, actor="owner")


@router.post("/tool-experiences/{experience_id}/rollback")
def rollback_tool_experience(
    experience_id: str, payload: DailyToolExperienceRollback,
    settings: Settings = Depends(settings_dep),
) -> dict:
    return exp_store.rollback_experience(
        settings, experience_id, payload.expected_revision, actor_kind="user",
    )


@router.post("/tool-experiences/{experience_id}/publish-shared", status_code=status.HTTP_201_CREATED)
def publish_shared_tool_experience(
    experience_id: str, payload: DailyToolExperiencePublishShared,
    settings: Settings = Depends(settings_dep),
) -> dict:
    return exp_store.publish_shared_from_personal(
        settings, experience_id,
        body=payload.body,
        tool_key=payload.tool_key,
        package_level=payload.package_level,
        actor=payload.actor,
    )


@router.post("/tool-experiences/{experience_id}/unshare")
def unshare_tool_experience(
    experience_id: str, payload: DailyToolExperienceUnshare,
    settings: Settings = Depends(settings_dep),
) -> dict:
    return exp_store.unshare_experience(
        settings, experience_id, reason=payload.reason, actor=payload.actor,
    )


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
        fixed_injection=payload.fixed_injection, on_demand=payload.on_demand,
        allowed_tools=payload.allowed_tools,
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
async def decide_tool_approval(
    approval_id: str, payload: DailyToolApprovalDecision,
    settings: Settings = Depends(settings_dep),
) -> dict:
    """裁决一张确认卡。已裁决的不能再改（拒绝后不能原地改成同意）。"""
    from ..services.daily_approval_resume import decide_and_resume
    return await decide_and_resume(settings, approval_id, payload.approved)
