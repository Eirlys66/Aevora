"""修理区任务基础服务（创建、列表、详情）。"""

from __future__ import annotations

import sqlite3
from typing import Any

from ..clock import utcnow_iso
from ..config import Settings
from ..db import tx
from ..errors import Conflict
from ..events import EventType, append_event
from ..ids import new_id
from .common import db, load_project, load_task


def _serialize(row: sqlite3.Row) -> dict[str, Any]:
    """Return active base Task contract without legacy ticket state-machine fields."""
    return {
        "id": row["id"],
        "project_id": row["project_id"],
        "title": row["title"],
        "goal": row["goal"],
        "done_criteria": row["done_criteria"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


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
    """任务基础详情：仅读取 tasks 本体，不查询任何旧提单/授权/作业/每日确认表。"""
    with db(settings) as conn:
        return _serialize(load_task(conn, task_id))
