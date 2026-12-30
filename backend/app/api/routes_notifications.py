"""Private owner inbox. Viewing never retries or changes a model task."""
from typing import Literal, Annotated
from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, ConfigDict, Field
from ..config import Settings
from ..services import notifications
from ..services import notification_activity
from ..services import notification_attention
from ..services import notification_health
from ..services import worker_heartbeat
from .deps import settings_dep

router=APIRouter(prefix='/starcore',tags=['starcore'])

class SeenNotifications(BaseModel):
    model_config=ConfigDict(extra='forbid')
    ids:list[Annotated[int,Field(ge=1,le=9223372036854775807)]]=Field(min_length=1,max_length=100)
    category:Literal['action','recovered']|None=None

class SeenReplies(BaseModel):
    model_config=ConfigDict(extra='forbid')
    message_ids:list[Annotated[str,Field(min_length=1,max_length=128)]]=Field(min_length=1,max_length=100)

class SeenActivities(BaseModel):
    model_config=ConfigDict(extra='forbid')
    ids:list[Annotated[str,Field(min_length=1,max_length=1024)]]=Field(min_length=1,max_length=100)

@router.get('/activities')
def activities(
    before:str|None=Query(None,max_length=2048),
    limit:int=Query(20,ge=1,le=100),
    persona_id:str|None=Query(None,max_length=128),
    kind:str|None=Query(None,max_length=128),
    status:str|None=Query(None,max_length=64),
    include_noop:bool=Query(False),
    settings:Settings=Depends(settings_dep),
):
    return notification_activity.feed(
        settings,before=before,limit=limit,persona_id=persona_id,kind=kind,status=status,include_noop=include_noop,
    )

@router.get('/activities/{activity_id}/process')
def activity_process(activity_id:str,settings:Settings=Depends(settings_dep)):
    return notification_activity.activity_process(settings,activity_id)

@router.post('/activities/read')
def read_activities(payload:SeenActivities,settings:Settings=Depends(settings_dep)):
    return notification_activity.mark_read(settings,payload.ids)

@router.get('/attention')
def attention(limit:int=Query(50,ge=1,le=100),offset:int=Query(0,ge=0,le=2147483647),settings:Settings=Depends(settings_dep)):
    return notification_attention.collect_attention(settings,limit=limit,offset=offset)

@router.post('/attention/read')
def read_attention(payload:SeenActivities,settings:Settings=Depends(settings_dep)):
    return notification_attention.mark_attention_read(settings,payload.ids)

@router.get('/health')
def health(settings:Settings=Depends(settings_dep)):
    return notification_health.runtime_health(settings)

@router.get('/counts')
def counts(settings:Settings=Depends(settings_dep)):
    base = notifications.counts(settings)
    att = notification_attention.collect_attention(settings, limit=0)
    base['attention'] = {'total': att['total'], 'unread': att['unread']}
    base['worker_running'] = bool(worker_heartbeat.read(settings).get('running', False))
    return base

@router.get('/notifications')
def feed(category:Literal['action','reply','recovered']|None=None,before:int|None=Query(None,ge=1,le=9223372036854775807),limit:int=Query(25,ge=1,le=100),settings:Settings=Depends(settings_dep)):
    return notifications.feed(settings,category,before,limit)

@router.post('/read')
def read(payload:SeenNotifications,settings:Settings=Depends(settings_dep)):
    return notifications.mark_read(settings,payload.ids,category=payload.category)

@router.post('/conversations/{conversation_id}/seen')
def seen(conversation_id:str,payload:SeenReplies,settings:Settings=Depends(settings_dep)):
    return notifications.mark_read(settings,payload.message_ids,conversation_id=conversation_id)
