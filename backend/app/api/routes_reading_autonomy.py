"""列车读书室第四期 B REST API：自主阅读策略、消费额度与独立整理 Worker 开关。"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends
from pydantic import BaseModel

from ..config import Settings
from ..services import reading_autonomy_policy, reading_organize_worker
from .deps import settings_dep

router = APIRouter(prefix="/reading/autonomy", tags=["reading-autonomy"])


class AutonomyPolicyPatch(BaseModel):
    enabled: bool | None = None
    allow_auto_note: bool | None = None
    allow_auto_reply: bool | None = None
    allow_daily_mention: bool | None = None
    quiet_hours_respect: bool | None = None
    allowed_window_enabled: bool | None = None
    allowed_window_start: str | None = None
    allowed_window_end: str | None = None
    timezone: str | None = None
    daily_session_limit: int | None = None
    daily_char_limit: int | None = None
    per_session_char_limit: int | None = None
    daily_cost_limit_usd: float | None = None


class WorkerToggleBody(BaseModel):
    enabled: bool


@router.get("/policies/{persona_id}")
def get_reading_autonomy_policy(persona_id: str, settings: Settings = Depends(settings_dep)) -> dict[str, Any]:
    return reading_autonomy_policy.get_quota_status(settings, persona_id)


@router.put("/policies/{persona_id}")
def update_reading_autonomy_policy(
    persona_id: str,
    body: AutonomyPolicyPatch,
    settings: Settings = Depends(settings_dep),
) -> dict[str, Any]:
    reading_autonomy_policy.update_policy(settings, persona_id, body.model_dump(exclude_unset=True))
    return reading_autonomy_policy.get_quota_status(settings, persona_id)


@router.get("/usage/{persona_id}")
def get_reading_autonomy_usage(persona_id: str, settings: Settings = Depends(settings_dep)) -> dict[str, Any]:
    st = reading_autonomy_policy.get_quota_status(settings, persona_id)
    return {"usage_today": st["usage_today"], "recent_records": st["recent_records"], "block_reason": st["block_reason"]}


@router.get("/organize-worker")
def get_organize_worker_state(settings: Settings = Depends(settings_dep)) -> dict[str, Any]:
    return {"enabled": reading_organize_worker.get_worker_enabled(settings)}


@router.put("/organize-worker")
def set_organize_worker_state(body: WorkerToggleBody, settings: Settings = Depends(settings_dep)) -> dict[str, Any]:
    return reading_organize_worker.set_worker_enabled(settings, body.enabled)


@router.post("/organize-worker/run")
def run_organize_worker_once(settings: Settings = Depends(settings_dep)) -> dict[str, Any]:
    return reading_organize_worker.run_organize_worker_round(settings, max_jobs=3, force_opt_in_check=True)
