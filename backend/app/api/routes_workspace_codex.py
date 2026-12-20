from __future__ import annotations
from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, ConfigDict, Field
from ..config import Settings
from ..services.workspace_codex import call
from .deps import settings_dep

router=APIRouter(prefix='/workspace/codex',tags=['workspace-codex'])

class TurnCreate(BaseModel):
    model_config=ConfigDict(extra='forbid')
    content: str=Field(min_length=1,max_length=16000)
    idempotency_key: str=Field(min_length=8,max_length=100,pattern=r'^[a-zA-Z0-9_-]+$')

@router.get('/status')
def inspect(settings: Settings=Depends(settings_dep)):
    return call(settings,'inspect')

class ModelSelect(BaseModel):
    model_config=ConfigDict(extra='forbid')
    model: str=Field(max_length=120)

@router.get('/models')
def models(settings:Settings=Depends(settings_dep)):
    return call(settings,'models')

@router.post('/models/refresh')
def refresh_models(settings:Settings=Depends(settings_dep)):
    return call(settings,'refresh_models')

@router.put('/model')
def select_model(payload:ModelSelect,settings:Settings=Depends(settings_dep)):
    return call(settings,'select_model',model=payload.model)

class EffortSelect(ModelSelect):
    effort: str=Field(max_length=32)

@router.put('/reasoning-effort')
def select_effort(payload:EffortSelect,settings:Settings=Depends(settings_dep)):
    return call(settings,'select_effort',model=payload.model,effort=payload.effort)

@router.get('/tasks/{task_id}')
def history(task_id:str,before:str|None=Query(default=None,max_length=100),settings:Settings=Depends(settings_dep)):
    return call(settings,'history',task_id=task_id,before=before)

@router.get('/tasks/{task_id}/turns/{run_id}')
def detail(task_id:str,run_id:str,settings:Settings=Depends(settings_dep)):
    return call(settings,'detail',task_id=task_id,run_id=run_id)

@router.post('/tasks/{task_id}/turns/{run_id}/steer',status_code=202)
def steer(task_id:str,run_id:str,payload:TurnCreate,settings:Settings=Depends(settings_dep)):
    return call(settings,'steer',task_id=task_id,run_id=run_id,content=payload.content,key=payload.idempotency_key)

@router.post('/tasks/{task_id}/turns',status_code=202)
def start(task_id:str,payload:TurnCreate,settings:Settings=Depends(settings_dep)):
    return call(settings,'start',task_id=task_id,content=payload.content,key=payload.idempotency_key)

@router.post('/tasks/{task_id}/turns/{run_id}/stop')
def stop(task_id:str,run_id:str,settings:Settings=Depends(settings_dep)):
    return call(settings,'stop',task_id=task_id,run_id=run_id)
