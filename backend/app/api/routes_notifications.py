"""Private owner inbox. Viewing never retries or changes a model task."""
from typing import Literal, Annotated
from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, ConfigDict, Field
from ..config import Settings
from ..services import notifications
from .deps import settings_dep

router=APIRouter(prefix='/starcore',tags=['starcore'])

class SeenNotifications(BaseModel):
    model_config=ConfigDict(extra='forbid')
    ids:list[Annotated[int,Field(ge=1,le=9223372036854775807)]]=Field(min_length=1,max_length=100)

class SeenReplies(BaseModel):
    model_config=ConfigDict(extra='forbid')
    message_ids:list[Annotated[str,Field(min_length=1,max_length=128)]]=Field(min_length=1,max_length=100)

@router.get('/counts')
def counts(settings:Settings=Depends(settings_dep)):
    return notifications.counts(settings)

@router.get('/notifications')
def feed(category:Literal['action','reply','recovered']|None=None,before:int|None=Query(None,ge=1,le=9223372036854775807),limit:int=Query(25,ge=1,le=100),settings:Settings=Depends(settings_dep)):
    return notifications.feed(settings,category,before,limit)

@router.post('/read')
def read(payload:SeenNotifications,settings:Settings=Depends(settings_dep)):
    return notifications.mark_read(settings,payload.ids)

@router.post('/conversations/{conversation_id}/seen')
def seen(conversation_id:str,payload:SeenReplies,settings:Settings=Depends(settings_dep)):
    return notifications.mark_read(settings,payload.message_ids,conversation_id=conversation_id)
