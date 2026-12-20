"""Single-owner authenticated, globally shared recent user profile."""
from typing import Any, Literal

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict, Field, StrictInt

from ..config import Settings
from ..services import daily_user_profile, daily_user_profile_store, daily_user_profile_initialize, daily_user_profile_jobs
from .deps import settings_dep

router = APIRouter(prefix='/daily/user-profile', tags=['daily-user-profile'])


class Change(BaseModel):
    model_config = ConfigDict(extra='forbid')
    expected_revision: StrictInt = Field(ge=1)
    request_id: str = Field(min_length=1, max_length=100)
    op: Literal['enabled','save','delete','state','clear']
    value: Any = None


class Initialize(BaseModel):
    model_config = ConfigDict(extra='forbid')
    expected_revision: StrictInt = Field(ge=1)
    request_id: str = Field(min_length=1, max_length=100)


@router.get('')
def get_profile(settings: Settings = Depends(settings_dep)):
    return daily_user_profile.view(settings)


@router.put('')
def change_profile(payload: Change, settings: Settings = Depends(settings_dep)):
    daily_user_profile_store.change(settings, **payload.model_dump())
    return daily_user_profile.view(settings)


@router.post('/initialize')
def initialize_profile(payload: Initialize, settings: Settings = Depends(settings_dep)):
    daily_user_profile_initialize.start(settings, **payload.model_dump())
    return daily_user_profile.view(settings)


@router.post('/jobs/{seq}/retry')
def retry_job(seq: int, settings: Settings = Depends(settings_dep)):
    daily_user_profile_jobs.retry(settings, seq)
    return daily_user_profile.view(settings)


@router.get('/sources/{message_id}')
def get_source(message_id: str, settings: Settings = Depends(settings_dep)):
    return daily_user_profile.source_view(settings, message_id)
