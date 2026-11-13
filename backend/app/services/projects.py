"""项目管理。

项目工作目录是工作区业务数据，与「日常区/创作区」的存储策略隔离（见设计文档 §2）。
本模块只负责创建与读取，不做任何执行动作。
"""

from __future__ import annotations

from typing import Any

from ..clock import utcnow_iso
from ..config import Settings
from ..db import tx
from ..errors import Conflict, InvalidRequest
from ..events import EventType, append_event
from ..ids import new_id
from ..security import resolve_within, validate_project_name
from .common import db, load_project, row_to_dict


def _serialize(row) -> dict[str, Any]:
    data = row_to_dict(row) or {}
    return data


def create_project(settings: Settings, *, name: str, goal: str = "") -> dict[str, Any]:
    clean = validate_project_name(name)
    # 再走一遍路径校验：白名单之外还有一道 realpath 兜底
    work_root = resolve_within(settings.projects_dir, clean)

    now = utcnow_iso()
    project_id = new_id("prj")

    with db(settings) as conn, tx(conn):
        exists = conn.execute("SELECT id FROM projects WHERE name = ?", (clean,)).fetchone()
        if exists is not None:
            raise Conflict(f"项目名已被占用：{clean}")

        conn.execute(
            "INSERT INTO projects (id, name, goal, work_root, current_summary, status, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, '', 'active', ?, ?)",
            (project_id, clean, goal, str(work_root), now, now),
        )
        # 目录创建放在事务内：失败则回滚，不留半条记录。
        # 注意：文件系统操作本身不可回滚，极端情况下可能留下空目录（幂等，可复用）。
        work_root.mkdir(parents=True, exist_ok=True)

        append_event(
            conn,
            type_=EventType.PROJECT_CREATED,
            project_id=project_id,
            payload={"name": clean, "work_root": str(work_root)},
            actor="owner",
        )

        row = load_project(conn, project_id)
        return _serialize(row)


def list_projects(settings: Settings, *, include_archived: bool = False) -> list[dict[str, Any]]:
    with db(settings) as conn:
        sql = "SELECT * FROM projects"
        params: list[Any] = []
        if not include_archived:
            sql += " WHERE status = 'active'"
        sql += " ORDER BY created_at DESC"
        rows = conn.execute(sql, params).fetchall()
        return [_serialize(r) for r in rows]


def get_project(settings: Settings, project_id: str) -> dict[str, Any]:
    with db(settings) as conn:
        return _serialize(load_project(conn, project_id))


def update_project(
    settings: Settings,
    project_id: str,
    *,
    goal: str | None = None,
    current_summary: str | None = None,
    status: str | None = None,
) -> dict[str, Any]:
    with db(settings) as conn, tx(conn):
        load_project(conn, project_id)

        fields: list[str] = []
        params: list[Any] = []
        if goal is not None:
            fields.append("goal = ?")
            params.append(goal)
        if current_summary is not None:
            fields.append("current_summary = ?")
            params.append(current_summary)
        if status is not None:
            if status not in {"active", "archived"}:
                raise InvalidRequest("status 只能是 active 或 archived")
            fields.append("status = ?")
            params.append(status)

        if not fields:
            raise InvalidRequest("没有需要更新的字段")

        fields.append("updated_at = ?")
        params.append(utcnow_iso())
        params.append(project_id)

        conn.execute(f"UPDATE projects SET {', '.join(fields)} WHERE id = ?", params)
        append_event(
            conn,
            type_=EventType.PROJECT_UPDATED,
            project_id=project_id,
            payload={"changed": [f.split(" = ")[0] for f in fields if "updated_at" not in f]},
            actor="owner",
        )
        return _serialize(load_project(conn, project_id))
