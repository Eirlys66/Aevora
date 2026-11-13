"""项目与任务集合路由。"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query, status

from ..config import Settings
from ..schemas import ProjectCreate, ProjectUpdate, TaskCreate
from ..services import projects as projects_svc
from ..services import tasks as tasks_svc
from .deps import settings_dep

router = APIRouter(tags=["projects"])


@router.get("/projects")
def list_projects(
    include_archived: bool = Query(default=False),
    settings: Settings = Depends(settings_dep),
) -> dict:
    return {"projects": projects_svc.list_projects(settings, include_archived=include_archived)}


@router.post("/projects", status_code=status.HTTP_201_CREATED)
def create_project(payload: ProjectCreate, settings: Settings = Depends(settings_dep)) -> dict:
    return projects_svc.create_project(settings, name=payload.name, goal=payload.goal)


@router.get("/projects/{project_id}")
def get_project(project_id: str, settings: Settings = Depends(settings_dep)) -> dict:
    return projects_svc.get_project(settings, project_id)


@router.patch("/projects/{project_id}")
def update_project(
    project_id: str, payload: ProjectUpdate, settings: Settings = Depends(settings_dep)
) -> dict:
    return projects_svc.update_project(
        settings,
        project_id,
        goal=payload.goal,
        current_summary=payload.current_summary,
        status=payload.status,
    )


@router.get("/projects/{project_id}/tasks")
def list_tasks(project_id: str, settings: Settings = Depends(settings_dep)) -> dict:
    return {"tasks": tasks_svc.list_tasks(settings, project_id)}


@router.post("/projects/{project_id}/tasks", status_code=status.HTTP_201_CREATED)
def create_task(
    project_id: str, payload: TaskCreate, settings: Settings = Depends(settings_dep)
) -> dict:
    return tasks_svc.create_task(
        settings,
        project_id,
        title=payload.title,
        goal=payload.goal,
        done_criteria=payload.done_criteria,
    )
