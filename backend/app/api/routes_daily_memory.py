"""Memory browser: scoped owner views, explicit versioned text corrections."""
from typing import Literal

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, ConfigDict, Field

from ..config import Settings
from ..services import daily_atomic_memories as atomic_svc, daily_memory_browser as browser, daily_memory_edit as editor
from ..services import daily_topic_links as topic_links
from ..services import daily_memory_domains, daily_topic_review, daily_topic_review_publish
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
def listing(persona_id: str, kind: str, offset: int = Query(0, ge=0), limit: int = Query(25, ge=1, le=100), q: str = Query('', max_length=200), conversation: str | None = Query(None, max_length=128), status: str = Query('', max_length=40), since: str = Query('', max_length=10), until: str = Query('', max_length=10), domain_id: str | None = Query(None, max_length=128), settings: Settings = Depends(settings_dep)):
    return browser.listing(settings, persona_id, kind, offset=offset, limit=limit, query=q, conversation=conversation, status=status, since=since, until=until, domain_id=domain_id)


@router.get('/domains')
def domain_overview(persona_id: str, settings: Settings = Depends(settings_dep)):
    return daily_memory_domains.overview(settings, persona_id)


@router.get('/items/{kind}/{ident}')
def detail(persona_id: str, kind: str, ident: str, revision: str | None = Query(None, max_length=128), link_offset: int = Query(0, ge=0), expected_sha256: str | None = Query(None, pattern=r'^[a-f0-9]{64}$'), offset_chars: int = Query(0, ge=0), settings: Settings = Depends(settings_dep)):
    return browser.detail(settings, persona_id, kind, ident, revision=revision, link_offset=link_offset, expected_sha256=expected_sha256, offset_chars=offset_chars)


@router.get('/items/{kind}/{ident}/revisions')
def revisions(persona_id: str, kind: str, ident: str, offset: int = Query(0, ge=0), settings: Settings = Depends(settings_dep)):
    return browser.revisions(settings, persona_id, kind, ident, offset=offset)


@router.post('/items/{kind}/{ident}/revisions')
def revise(persona_id: str, kind: Literal['memory', 'card', 'cognition', 'core', 'topic'], ident: str, payload: TextCorrection, settings: Settings = Depends(settings_dep)):
    return editor.revise(settings, persona_id, kind, ident, payload.title, payload.body, payload.expected_revision_id, payload.idempotency_key)


class AtomicRevisionPatch(BaseModel):
    model_config = ConfigDict(extra='forbid')
    content: str = Field(min_length=1, max_length=1200)
    expected_revision_id: str = Field(min_length=1, max_length=128)
    expected_sha256: str = Field(pattern=r'^[a-f0-9]{64}$')
    domain_id: str | None = Field(default=None, max_length=128)
    event_date: str | None = Field(default=None, max_length=32)
    event_date_precision: Literal['day', 'month', 'year', 'range', 'unknown'] | None = None
    event_date_end: str | None = Field(default=None, max_length=32)
    epistemic_status: Literal['confirmed', 'reported', 'suggestion', 'speculation'] | None = None
    cues: list[str] | None = None
    entities: list[str] | None = None
    importance: float | None = Field(default=None, ge=0.0, le=1.0)


@router.get('/atomic')
def list_atomic(
    persona_id: str,
    domain_id: str | None = Query(None, max_length=128),
    status: str = Query('active', max_length=40),
    triage_status: str | None = Query(None, max_length=40),
    cognition_status: str | None = Query(None, max_length=32),
    q: str = Query('', max_length=200),
    offset: int = Query(0, ge=0),
    limit: int = Query(25, ge=1, le=100),
    settings: Settings = Depends(settings_dep),
):
    return atomic_svc.list_atomic_memories(
        settings, persona_id, domain_id=domain_id, status=status,
        triage_status=triage_status, cognition_status=cognition_status,
        q=q, offset=offset, limit=limit,
    )


@router.get('/atomic/{atomic_id}')
def detail_atomic(
    persona_id: str,
    atomic_id: str,
    revision: str | None = Query(None, max_length=128),
    settings: Settings = Depends(settings_dep),
):
    item = atomic_svc.read_atomic_memory(settings, atomic_id, persona_id=persona_id, revision_id=revision)
    item['emotion_cards'] = atomic_svc.list_atomic_memory_emotion_cards(settings, persona_id, atomic_id)
    item['source_messages'] = atomic_svc.list_atomic_sources_for_ui(settings, persona_id, atomic_id, revision_id=revision)
    return item


@router.get('/atomic/{atomic_id}/revisions')
def revisions_atomic(persona_id: str, atomic_id: str, settings: Settings = Depends(settings_dep)):
    return {'revisions': atomic_svc.list_atomic_memory_revisions(settings, persona_id, atomic_id)}


@router.post('/atomic/{atomic_id}/revisions')
def revise_atomic(
    persona_id: str,
    atomic_id: str,
    payload: AtomicRevisionPatch,
    settings: Settings = Depends(settings_dep),
):
    return atomic_svc.revise_atomic_memory(
        settings,
        persona_id,
        atomic_id,
        content=payload.content,
        expected_revision_id=payload.expected_revision_id,
        expected_sha256=payload.expected_sha256,
        domain_id=payload.domain_id,
        event_date=(payload.event_date or "") if "event_date" in payload.model_fields_set else None,
        event_date_precision=payload.event_date_precision,
        event_date_end=(payload.event_date_end or "") if "event_date_end" in payload.model_fields_set else None,
        epistemic_status=payload.epistemic_status,
        cues=payload.cues,
        entities=payload.entities,
        importance=payload.importance,
    )


@router.delete('/atomic/{atomic_id}')
def delete_atomic(persona_id: str, atomic_id: str, settings: Settings = Depends(settings_dep)):
    return atomic_svc.delete_atomic_memory(settings, persona_id, atomic_id)


@router.post('/atomic/{atomic_id}/emotion-cards/{card_id}')
def link_atomic_emotion_card(
    persona_id: str,
    atomic_id: str,
    card_id: str,
    settings: Settings = Depends(settings_dep),
):
    return atomic_svc.link_emotion_card_to_atomic_memory(settings, persona_id, atomic_id, card_id)


class TopicLinkCreate(BaseModel):
    model_config = ConfigDict(extra='forbid')
    source_topic_id: str = Field(min_length=1, max_length=128)
    target_topic_id: str = Field(min_length=1, max_length=128)
    relation_note: str = Field(default='', max_length=200)
    created_by: Literal['model', 'human'] = 'human'


@router.get('/topic-links')
def list_topic_links(
    persona_id: str,
    topic_id: str | None = Query(None, max_length=128),
    settings: Settings = Depends(settings_dep),
):
    return topic_links.list_links(settings, persona_id, topic_id=topic_id)


@router.post('/topic-links')
def create_topic_link(
    persona_id: str,
    payload: TopicLinkCreate,
    settings: Settings = Depends(settings_dep),
):
    return topic_links.create_link(
        settings, persona_id, payload.source_topic_id, payload.target_topic_id,
        relation_note=payload.relation_note, created_by=payload.created_by,
    )


@router.delete('/topic-links/{link_id}')
def remove_topic_link(
    persona_id: str,
    link_id: str,
    settings: Settings = Depends(settings_dep),
):
    return topic_links.remove_link(settings, persona_id, link_id)


class TopicReviewUndo(BaseModel):
    model_config = ConfigDict(extra='forbid')
    output: str = Field(min_length=1, max_length=128)


@router.get('/topic-reviews')
def list_topic_reviews(
    persona_id: str,
    limit: int = Query(20, ge=1, le=100),
    settings: Settings = Depends(settings_dep),
):
    return daily_topic_review.list_reviews(settings, persona_id, limit=limit)


@router.post('/topic-reviews/{review_id}/undo')
def undo_topic_review(
    persona_id: str,
    review_id: str,
    payload: TopicReviewUndo,
    settings: Settings = Depends(settings_dep),
):
    daily_topic_review_publish.undo(settings, persona_id, review_id, payload.output)
    return {'ok': True, 'review_id': review_id, 'output': payload.output}
