"""任务基础查询路由（修理区共用）。"""

from __future__ import annotations

from fastapi import APIRouter, Depends

from ..config import Settings
from ..services import tasks as tasks_svc
from .deps import settings_dep

router = APIRouter(tags=["tasks"])


@router.get("/tasks/{task_id}")
def get_task(task_id: str, settings: Settings = Depends(settings_dep)) -> dict:
    return tasks_svc.get_task(settings, task_id)
