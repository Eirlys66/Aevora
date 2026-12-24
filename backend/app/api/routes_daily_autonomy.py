"""自主唤醒设置与内部唤醒触发路由。"""

from __future__ import annotations

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict, Field, StrictBool

from ..config import Settings
from ..services import daily_autonomy_config, daily_autonomy_wake, daily_background_settings
from .deps import settings_dep

router = APIRouter(prefix="/daily", tags=["daily-autonomy"])


class AutonomySettingsUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)
    natural_wake_enabled: bool | None = None
    natural_wake_probability: float | None = Field(None, ge=0, le=1)
    natural_check_interval_minutes: int | None = Field(None, ge=1, le=1440)
    cooldown_minutes: int | None = Field(None, ge=0, le=1440)
    natural_wake_limit: int | None = Field(None, ge=1, le=100)
    scheduled_wake_limit: int | None = Field(None, ge=1, le=99)
    quiet_hours_enabled: bool | None = None
    quiet_start: str | None = Field(default=None, max_length=10)
    quiet_end: str | None = Field(default=None, max_length=10)


class AutonomyWakeRequest(BaseModel):
    source: str = Field(default="natural", max_length=32)
    reason: str = Field(default="", max_length=500)
    wakeup_id: str | None = Field(default=None, max_length=128)
    idempotency_key: str | None = Field(default=None, max_length=200)
    studio_event_ids: list[str] | None = Field(default=None, max_length=20)
    studio_notify_event_ids: list[str] | None = Field(default=None, max_length=20)


class BackgroundSettingsUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    nightly_consolidation_enabled: StrictBool | None = None
    cognition_review_enabled: StrictBool | None = None
    cognition_introspect_enabled: StrictBool | None = None


@router.get("/background/settings")
def get_background_settings(settings: Settings = Depends(settings_dep)):
    return daily_background_settings.get(settings)


@router.put("/background/settings")
def update_background_settings(payload: BackgroundSettingsUpdate, settings: Settings = Depends(settings_dep)):
    return daily_background_settings.update(settings, payload.model_dump(exclude_unset=True))


@router.get("/autonomy/settings")
def get_autonomy_settings(settings: Settings = Depends(settings_dep)):
    return daily_autonomy_config.list_configs(settings)


@router.put("/autonomy/settings")
def update_autonomy_settings(
    persona_id: str,
    payload: AutonomySettingsUpdate,
    settings: Settings = Depends(settings_dep),
):
    return daily_autonomy_config.update_config(settings, persona_id, payload.model_dump(exclude_unset=True))


@router.post("/conversations/{conversation_id}/wake")
async def trigger_conversation_wake(
    conversation_id: str,
    payload: AutonomyWakeRequest,
    settings: Settings = Depends(settings_dep),
):
    return await daily_autonomy_wake.trigger_wake(
        settings,
        conversation_id,
        source=payload.source,
        reason=payload.reason,
        wakeup_id=payload.wakeup_id,
        idempotency_key=payload.idempotency_key,
        studio_event_ids=payload.studio_event_ids,
        studio_notify_event_ids=payload.studio_notify_event_ids,
    )
