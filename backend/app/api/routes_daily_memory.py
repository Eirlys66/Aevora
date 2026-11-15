"""Memory browser: scoped owner views, explicit versioned text corrections."""
from typing import Literal

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, ConfigDict, Field

from ..config import Settings
from ..services import daily_memory_browser as browser, daily_memory_edit as editor
from .deps import settings_dep

router = APIRouter(prefix='/daily/personas/{persona_id}/memory-center', tags=['daily-memory'])


class TextCorrection(BaseModel):
    model_config = ConfigDict(extra='forbid')
    title: str = Field(min_length=1, max_length=200)
    body: str = Field(min_length=1, max_length=100000)
    expected_revision_id: str = Field(min_length=1, max_length=128)
    idempotency_key: str = Field(min_length=8, max_length=128)


@router.get('')
def overview(persona_id: str, settings: Settings = Depends(settings_dep)):
    return browser.overview(settings, persona_id)


@router.get('/items/{kind}')
def listing(persona_id: str, kind: str, offset: int = Query(0, ge=0), limit: int = Query(25, ge=1, le=100), q: str = Query('', max_length=200), conversation: str | None = Query(None, max_length=128), status: str = Query('', max_length=40), since: str = Query('', max_length=10), until: str = Query('', max_length=10), settings: Settings = Depends(settings_dep)):
    return browser.listing(settings, persona_id, kind, offset=offset, limit=limit, query=q, conversation=conversation, status=status, since=since, until=until)


@router.get('/items/{kind}/{ident}')
def detail(persona_id: str, kind: str, ident: str, revision: str | None = Query(None, max_length=128), link_offset: int = Query(0, ge=0), expected_sha256: str | None = Query(None, pattern=r'^[a-f0-9]{64}$'), settings: Settings = Depends(settings_dep)):
    return browser.detail(settings, persona_id, kind, ident, revision=revision, link_offset=link_offset, expected_sha256=expected_sha256)


@router.get('/items/{kind}/{ident}/revisions')
def revisions(persona_id: str, kind: str, ident: str, offset: int = Query(0, ge=0), settings: Settings = Depends(settings_dep)):
    return browser.revisions(settings, persona_id, kind, ident, offset=offset)


@router.post('/items/{kind}/{ident}/revisions')
def revise(persona_id: str, kind: Literal['memory', 'card', 'cognition', 'core', 'topic'], ident: str, payload: TextCorrection, settings: Settings = Depends(settings_dep)):
    return editor.revise(settings, persona_id, kind, ident, payload.title, payload.body, payload.expected_revision_id, payload.idempotency_key)
