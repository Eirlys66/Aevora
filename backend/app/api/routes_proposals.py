"""提案、确认、默认同意路由。"""

from __future__ import annotations

from fastapi import APIRouter, Depends, status

from ..config import Settings
from ..schemas import ProposalCreate, ProposalDraftRequest
from ..services import authorizations as authz_svc
from ..services import proposal_drafts as drafts_svc
from ..services import proposals as proposals_svc
from .deps import settings_dep

router = APIRouter(tags=["proposals"])


@router.get("/tasks/{task_id}/proposals")
def list_proposals(task_id: str, settings: Settings = Depends(settings_dep)) -> dict:
    return {"proposals": proposals_svc.list_proposals(settings, task_id)}


# ── 模型辅助起草 ──────────────────────────────────────────────
# 这是**只读**接口：读任务与讨论消息、调模型、返回一份草稿。
# 它不会创建提案、授权或作业，也不写事件——草稿只活在这一份响应里。
# 换个说法：调用它一万次，库里的 proposals / authorizations / jobs 一行都不会变。
@router.post("/tasks/{task_id}/proposal-drafts")
def create_proposal_draft(
    task_id: str, payload: ProposalDraftRequest, settings: Settings = Depends(settings_dep)
) -> dict:
    """让模型起草一份提案，返回可编辑的表单数据。

    失败语义（前端要分开提示）：
    - **503** 起草模型没配置（缺 base_url / model / api_key）；
    - **502** 模型超时、连不上、返回非 JSON 或结构不合规；
    - **409** 任务已结束，或有进行中的作业——这两种情况下草稿提交不了，
      所以不浪费一次模型调用。
    """
    return drafts_svc.create_draft(
        settings, task_id, message_limit=payload.message_limit
    )


@router.post("/tasks/{task_id}/proposals", status_code=status.HTTP_201_CREATED)
def create_proposal(
    task_id: str, payload: ProposalCreate, settings: Settings = Depends(settings_dep)
) -> dict:
    return proposals_svc.create_proposal(
        settings,
        task_id,
        goal=payload.goal,
        scope=payload.scope,
        command_argv=payload.command_argv,
        capabilities=payload.capabilities,
        done_criteria=payload.done_criteria,
        risk_notes=payload.risk_notes,
    )


@router.post("/proposals/{proposal_id}/confirm")
def confirm_proposal(proposal_id: str, settings: Settings = Depends(settings_dep)) -> dict:
    """「按此方案执行」：记录授权 + 创建作业（原子）。"""
    return proposals_svc.confirm_proposal(settings, proposal_id)


@router.post("/proposals/{proposal_id}/default-consent")
def grant_default_consent(proposal_id: str, settings: Settings = Depends(settings_dep)) -> dict:
    """「同范围后续操作默认同意」：只覆盖低风险能力，绑定当前版本与项目目录。"""
    return proposals_svc.grant_default_consent(settings, proposal_id)


@router.delete("/authorizations/{authorization_id}")
def revoke_authorization(
    authorization_id: str,
    reason: str = "manual_revoke",
    settings: Settings = Depends(settings_dep),
) -> dict:
    """取消默认同意 / 撤销授权。"""
    return authz_svc.invalidate_manually(settings, authorization_id, reason)
