"""Owner-only global memory prose settings; no model or task execution endpoints."""
from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict, Field
from ..config import Settings
from ..services import memory_prompts
from .deps import settings_dep

router = APIRouter(prefix='/daily/memory-prompts', tags=['memory-prompts'])

class Change(BaseModel):
    model_config = ConfigDict(extra='forbid')
    expected_revision: str = Field(min_length=1, max_length=128)
    request_id: str = Field(min_length=8, max_length=128)

class Save(Change):
    body: str = Field(min_length=1, max_length=memory_prompts.MAX_BODY_CHARS)

@router.get('')
def listing(settings: Settings = Depends(settings_dep)):
    return memory_prompts.list_prompts(settings)

@router.put('/{key}')
def save(key: str, payload: Save, settings: Settings = Depends(settings_dep)):
    return memory_prompts.change(settings, key, **payload.model_dump())

@router.post('/{key}/rollback')
def rollback(key: str, payload: Change, settings: Settings = Depends(settings_dep)):
    return memory_prompts.change(settings, key, rollback=True, **payload.model_dump())
