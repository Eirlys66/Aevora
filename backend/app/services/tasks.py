"""任务。

阶段流转（设计文档 §3）：
    discussion  --提交提案-->  proposal
    proposal    --确认提案-->  authorized（同事务创建作业）
    authorized  --Worker领取--> executing
    executing   --执行结束-->  awaiting_review / failed / needs_verification
    awaiting_review --用户验收--> accepted
任意阶段 --取消--> cancelled

关键约束：**讨论阶段不可能有作业**。创建作业的唯一入口是「确认提案」，
且服务层会再核对一次授权与提案摘要。
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from ..clock import utcnow_iso
from ..config import Settings
from ..db import tx
from ..errors import Conflict
from ..events import EventType, append_event
from ..ids import new_id
from .authorizations import active_default_consent, serialize as serialize_auth
from .common import db, load_project, load_task, row_to_dict
from . import daily_acks

# 终态：这两个阶段之后任务不再接受任何推进。
#
# ``failed`` **不在**这里，是有意的——它表示"某次执行失败了"，不是"任务关闭"。
# 用户应当能改一版提案重试，所以 ``failed`` 仍可提交新提案、也仍可起草。
# 这个集合是全仓唯一一份终态定义：``proposals.create_proposal``、
# ``proposals.confirm_proposal``、``proposal_drafts.create_draft`` 都 import 它，
# 任何一处另写一份都会造成"同一种状态、两个入口给相反答案"。
TERMINAL_PHASES = {"accepted", "cancelled"}


def _serialize(row: sqlite3.Row) -> dict[str, Any]:
    return row_to_dict(row) or {}


def set_phase(conn: sqlite3.Connection, task_id: str, phase: str, *, actor: str = "system") -> None:
    """内部使用：在已有事务里改阶段并记事件。"""
    before = conn.execute("SELECT phase, project_id FROM tasks WHERE id = ?", (task_id,)).fetchone()
    conn.execute(
        "UPDATE tasks SET phase = ?, updated_at = ? WHERE id = ?",
        (phase, utcnow_iso(), task_id),
    )
    append_event(
        conn,
        type_=EventType.TASK_PHASE_CHANGED,
        project_id=before["project_id"] if before else None,
        task_id=task_id,
        payload={"from": before["phase"] if before else None, "to": phase},
        actor=actor,
    )


def create_task(
    settings: Settings,
    project_id: str,
    *,
    title: str,
    goal: str = "",
    done_criteria: str = "",
) -> dict[str, Any]:
    now = utcnow_iso()
    task_id = new_id("task")
    with db(settings) as conn, tx(conn):
        project = load_project(conn, project_id)
        if project["status"] == "archived":
            raise Conflict("项目已归档，不能新建任务")

        conn.execute(
            "INSERT INTO tasks (id, project_id, title, goal, done_criteria, phase, current_proposal_id, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, 'discussion', NULL, ?, ?)",
            (task_id, project_id, title, goal, done_criteria, now, now),
        )
        append_event(
            conn,
            type_=EventType.TASK_CREATED,
            project_id=project_id,
            task_id=task_id,
            payload={"title": title, "phase": "discussion"},
            actor="owner",
        )
        return _serialize(load_task(conn, task_id))


def list_tasks(settings: Settings, project_id: str) -> list[dict[str, Any]]:
    with db(settings) as conn:
        load_project(conn, project_id)
        rows = conn.execute(
            "SELECT * FROM tasks WHERE project_id = ? ORDER BY created_at DESC",
            (project_id,),
        ).fetchall()
        return [_serialize(r) for r in rows]


def get_task(settings: Settings, task_id: str) -> dict[str, Any]:
    """任务详情：任务本体 + 提案列表 + 授权 + 最近作业 + 默认同意状态。

    前端一个请求就能画出整个工作台，不用来回拼。
    """
    with db(settings) as conn:
        task = load_task(conn, task_id)

        proposals = [
            {
                **row_to_dict(r),
                "capabilities": json.loads(r["capabilities"] or "[]"),
            }
            for r in conn.execute(
                "SELECT * FROM proposals WHERE task_id = ? ORDER BY version DESC",
                (task_id,),
            ).fetchall()
        ]

        consents = conn.execute(
            "SELECT * FROM authorizations WHERE task_id = ? AND kind = 'default_consent' "
            "ORDER BY confirmed_at DESC",
            (task_id,),
        ).fetchall()

        job = conn.execute(
            "SELECT * FROM jobs WHERE task_id = ? ORDER BY created_at DESC LIMIT 1",
            (task_id,),
        ).fetchone()

        result = _serialize(task)
        result["proposals"] = proposals
        result["default_consent"] = serialize_auth(active_default_consent(conn, task_id))
        result["consent_history"] = [serialize_auth(r) for r in consents]
        result["latest_job"] = row_to_dict(job)
        # 全局的「今日是否已确认」，与任务无关——同一天其他任务确认过，这里也是 true
        result["daily_ack"] = daily_acks.status(conn, settings)
        return result


def accept_task(settings: Settings, task_id: str) -> dict[str, Any]:
    """用户验收：更新任务阶段并回写项目概述。"""
    with db(settings) as conn, tx(conn):
        task = load_task(conn, task_id)
        if task["phase"] != "awaiting_review":
            raise Conflict(f"当前阶段不可验收：{task['phase']}")
        set_phase(conn, task_id, "accepted", actor="owner")
        return _serialize(load_task(conn, task_id))
