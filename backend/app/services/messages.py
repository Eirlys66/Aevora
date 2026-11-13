"""任务消息。

两条不可退让的约束：

**一、角色不由客户端决定（2026-10-21 修订）**
公共接口只接受 ``user`` 消息。``assistant`` / ``system`` 消息只能由服务端内部写入
（:func:`create_internal_message`）——目前的唯一调用方是讨论区回复
（:mod:`app.services.discussion`）。
理由是首版没有身份认证：如果让客户端自选角色，任何人传 ``role="assistant"``
就能跳过每日确认，把授权模型变成装饰品。所以限制做在三层——
请求模型只允许 ``user``、路由不转发 ``role``、服务层入口函数写死为 ``user``。

**二、每日首次确认是全局的（2026-10-21 修订）**
设计文档 §8：

> 勾选状态下发送任务消息时，按用户时区每个自然日首次弹窗：
> 「当前已勾选默认同意授权，是否继续？」当日后续不重复提示。
> 取消弹窗则不发送消息、不创建授权。

原文的「每个自然日首次」是**系统级**语义，不是每个任务各一次。状态记在
``daily_acks``（day 为主键），与任务无关；详见 :mod:`app.services.daily_acks`。

判定放在**服务端**：不带凭据的请求一律 409 拒绝，消息不落库——这就是"取消则不发送"。
"""

from __future__ import annotations

import json
from typing import Any

from ..config import Settings
from ..db import tx
from ..errors import DailyAckRequired, Forbidden, InvalidRequest
from ..events import EventType, append_event
from ..ids import new_id
from ..clock import utcnow_iso
from . import daily_acks
from .authorizations import active_default_consent
from .common import db, load_task, row_to_dict

DAILY_ACK_PROMPT = "当前已勾选默认同意授权，是否继续？"

# 只有这几种角色能落库；公共接口只放行 user。
ALL_ROLES = ("user", "assistant", "system")
INTERNAL_ROLES = ("assistant", "system")


def _serialize(row) -> dict[str, Any]:
    data = row_to_dict(row) or {}
    data["attachments"] = json.loads(data.get("attachments") or "[]")
    return data


def create_user_message(
    settings: Settings,
    task_id: str,
    *,
    content: str,
    attachments: list[str] | None = None,
    daily_ack_authorization_id: str | None = None,
) -> dict[str, Any]:
    """公共接口入口：只写 user 消息。角色不是参数，客户端无处可传。"""
    return _create(
        settings,
        task_id,
        role="user",
        content=content,
        attachments=attachments,
        daily_ack_authorization_id=daily_ack_authorization_id,
    )


def create_internal_message(
    settings: Settings,
    task_id: str,
    *,
    role: str,
    content: str,
    attachments: list[str] | None = None,
) -> dict[str, Any]:
    """服务端内部写入 assistant / system 消息。

    目前唯一调用方是讨论区回复（:mod:`app.services.discussion`）：助手说的话
    只能由服务端写，公共接口永远只收 user。留着这个入口也是为了让将来的
    Worker 或提案生成器有唯一正规通道，而不是去放宽公共接口的角色限制。

    内部消息不触发每日确认：确认针对的是「用户在默认同意下发指令」，
    服务端自己写日志或助手回复与此无关。
    """
    if role not in INTERNAL_ROLES:
        raise InvalidRequest(
            f"内部消息只允许 {INTERNAL_ROLES}，收到 {role!r}；user 消息请走公共接口"
        )
    return _create(
        settings,
        task_id,
        role=role,
        content=content,
        attachments=attachments,
        daily_ack_authorization_id=None,
    )


def _create(
    settings: Settings,
    task_id: str,
    *,
    role: str,
    content: str,
    attachments: list[str] | None,
    daily_ack_authorization_id: str | None,
) -> dict[str, Any]:
    if role not in ALL_ROLES:
        raise InvalidRequest(f"未知角色：{role!r}")

    with db(settings) as conn, tx(conn):
        task = load_task(conn, task_id)

        daily_ack_auth: str | None = None

        # 每日确认只针对"用户在默认同意下继续"这一件事
        if role == "user":
            consent = active_default_consent(conn, task_id)
            if consent is not None:
                day = daily_acks.today(settings)

                # 全局判定：整个 Aevora 今天已确认过就不再问
                if not daily_acks.is_confirmed(conn, settings):
                    if daily_ack_authorization_id is None:
                        raise DailyAckRequired(
                            authorization_id=consent["id"],
                            prompt=DAILY_ACK_PROMPT,
                            day=day,
                        )
                    if daily_ack_authorization_id != consent["id"]:
                        raise Forbidden(
                            "每日确认凭据与当前生效的默认同意不匹配，请刷新后重试",
                            detail={"expected_authorization_id": consent["id"]},
                        )

                    daily_acks.record(
                        conn,
                        settings,
                        day=day,
                        task_id=task_id,
                        project_id=task["project_id"],
                        authorization_id=consent["id"],
                        actor=settings.owner_id,
                    )
                    # 这条消息就是"今日确认"的落点，留痕便于审计
                    daily_ack_auth = consent["id"]

        message_id = new_id("msg")
        now = utcnow_iso()
        conn.execute(
            "INSERT INTO messages (id, task_id, role, author, content, attachments, daily_ack_auth, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                message_id,
                task_id,
                role,
                settings.owner_id if role == "user" else role,
                content,
                json.dumps(list(attachments or []), ensure_ascii=False),
                daily_ack_auth,
                now,
            ),
        )

        append_event(
            conn,
            type_=EventType.MESSAGE_CREATED,
            project_id=task["project_id"],
            task_id=task_id,
            payload={
                "message_id": message_id,
                "role": role,
                "chars": len(content),
                "under_default_consent": daily_ack_auth is not None,
            },
            actor=settings.owner_id if role == "user" else role,
        )

        row = conn.execute("SELECT * FROM messages WHERE id = ?", (message_id,)).fetchone()
        return _serialize(row)


def list_messages(settings: Settings, task_id: str, *, limit: int = 200) -> list[dict[str, Any]]:
    with db(settings) as conn:
        load_task(conn, task_id)
        limit = max(1, min(int(limit), 500))
        rows = conn.execute(
            "SELECT * FROM messages WHERE task_id = ? ORDER BY created_at DESC, rowid DESC LIMIT ?",
            (task_id, limit),
        ).fetchall()
        return [_serialize(r) for r in reversed(rows)]
