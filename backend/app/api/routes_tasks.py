"""任务详情、消息、作业路由。

注意 ``POST /tasks/{id}/messages`` 可能返回 **409 daily_ack_required**：
这不是错误，而是「每日首次确认」的握手请求。前端必须弹出确认框，
用户点确认后再带 ``daily_ack_authorization_id`` 重发一次。

该接口**只写 user 消息**：``role`` 不从这里转发给服务层，硬编码在
``create_user_message`` 里。即使请求模型将来被放宽，客户端也无法伪造角色。
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query, status

from ..config import Settings
from ..schemas import DiscussionReplyRequest, MessageCreate, VerificationCreate
from ..services import authorizations as authz_svc
from ..services import discussion as discussion_svc
from ..services import jobs as jobs_svc
from ..services import messages as messages_svc
from ..services import tasks as tasks_svc
from ..services import verifications as verifications_svc
from .deps import settings_dep

router = APIRouter(tags=["tasks"])


@router.get("/tasks/{task_id}")
def get_task(task_id: str, settings: Settings = Depends(settings_dep)) -> dict:
    return tasks_svc.get_task(settings, task_id)


@router.get("/tasks/{task_id}/messages")
def list_messages(
    task_id: str,
    limit: int = Query(default=200, ge=1, le=500),
    settings: Settings = Depends(settings_dep),
) -> dict:
    return {"messages": messages_svc.list_messages(settings, task_id, limit=limit)}


@router.post("/tasks/{task_id}/messages", status_code=status.HTTP_201_CREATED)
def create_message(
    task_id: str, payload: MessageCreate, settings: Settings = Depends(settings_dep)
) -> dict:
    # 不传 payload.role：公共接口恒为 user。模型层已限制 Literal["user"]，
    # 这里是第二道闸——即使模型被放宽，角色也不会从请求里流进服务层。
    return messages_svc.create_user_message(
        settings,
        task_id,
        content=payload.content,
        attachments=payload.attachments,
        daily_ack_authorization_id=payload.daily_ack_authorization_id,
    )


@router.post("/tasks/{task_id}/discussion", status_code=status.HTTP_201_CREATED)
def reply_in_discussion(
    task_id: str,
    payload: DiscussionReplyRequest | None = None,
    settings: Settings = Depends(settings_dep),
) -> dict:
    """让模型就当前讨论回一句，并把回复写成一条 ``assistant`` 消息。

    **唯一副作用是那条消息。** 不建提案、不建授权、不建作业——讨论里模型说什么
    都不构成"要做的事"，要变成提案得用户自己点「让模型起草」再点「提交提案」。

    先由前端调 ``POST /messages`` 存下用户消息（那条要过每日确认），成功后再调这里：
    分成两步是有意的，模型慢（默认 60s、上限 180s）不该让用户的消息卡在界面外面，
    也不该让模型失败把用户刚打的字一起丢掉。
    """
    return discussion_svc.generate_reply(
        settings,
        task_id,
        message_limit=(payload.message_limit if payload is not None else 20),
    )


@router.post("/tasks/{task_id}/accept")
def accept_task(task_id: str, settings: Settings = Depends(settings_dep)) -> dict:
    return tasks_svc.accept_task(settings, task_id)


@router.get("/tasks/{task_id}/jobs")
def list_jobs(task_id: str, settings: Settings = Depends(settings_dep)) -> dict:
    return {"jobs": jobs_svc.list_jobs(settings, task_id)}


@router.post("/tasks/{task_id}/jobs/{job_id}/cancel")
def cancel_job(
    task_id: str, job_id: str, settings: Settings = Depends(settings_dep)
) -> dict:
    return jobs_svc.request_cancel(settings, task_id, job_id)


# ── 核实：needs_verification 的唯一出口 ────────────────────────────────
# 这两个接口是**追加**语义：POST 每次都插一条不可改的记录，绝不更新旧记录。
# 改判不是错误，是正常操作——但每次都要留痕，界面靠 revisions 显示「已改判 N 次」。
@router.get("/tasks/{task_id}/jobs/{job_id}/verifications")
def list_verifications(
    task_id: str, job_id: str, settings: Settings = Depends(settings_dep)
) -> dict:
    return verifications_svc.list_verifications(settings, job_id, task_id=task_id)


@router.post(
    "/tasks/{task_id}/jobs/{job_id}/verifications", status_code=status.HTTP_201_CREATED
)
def create_verification(
    task_id: str,
    job_id: str,
    payload: VerificationCreate,
    settings: Settings = Depends(settings_dep),
) -> dict:
    return verifications_svc.record_verification(
        settings,
        job_id,
        task_id=task_id,
        verdict=payload.verdict,
        note=payload.note,
        evidence=payload.evidence,
    )


@router.get("/tasks/{task_id}/authorizations")
def list_authorizations(task_id: str, settings: Settings = Depends(settings_dep)) -> dict:
    return {"authorizations": authz_svc.list_for_task(settings, task_id)}
