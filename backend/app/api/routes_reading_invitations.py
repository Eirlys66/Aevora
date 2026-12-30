"""列车读书室第四期 C REST API：双向共读邀请卡片与独立邀请簿。"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field

from ..config import Settings
from ..services import reading_invitations
from .deps import settings_dep

router = APIRouter(prefix="/reading/invitations", tags=["reading-invitations"])


class PreviewInvitationBody(BaseModel):
    book_id: str
    persona_id: str


class SendInvitationBody(BaseModel):
    book_id: str
    persona_id: str
    invitation_text: str = Field(..., min_length=1, max_length=2000)
    conversation_id: str | None = None
    idempotency_key: str | None = None
    post_to_chat: bool = True


class RespondInvitationBody(BaseModel):
    action: str
    note: str = Field(default="", max_length=1000)


@router.post("/preview")
def preview_invitation(body: PreviewInvitationBody, settings: Settings = Depends(settings_dep)) -> dict[str, Any]:
    return reading_invitations.preview_invitation(settings, book_id=body.book_id, persona_id=body.persona_id)


@router.post("")
def send_invitation(body: SendInvitationBody, settings: Settings = Depends(settings_dep)) -> dict[str, Any]:
    inv = reading_invitations.send_invitation(
        settings,
        book_id=body.book_id,
        persona_id=body.persona_id,
        sender_kind="user",
        sender_id=settings.owner_id,
        invitation_text=body.invitation_text,
        conversation_id=body.conversation_id,
        idempotency_key=body.idempotency_key,
        post_to_chat=body.post_to_chat,
    )
    return {"invitation": inv}


@router.get("")
def list_invitations(
    persona_id: str = Query(...),
    direction: str = Query("all"),
    status: str | None = Query(None),
    q: str | None = Query(None),
    book_id: str | None = Query(None),
    limit: int = Query(100, ge=1, le=300),
    offset: int = Query(0, ge=0),
    settings: Settings = Depends(settings_dep),
) -> dict[str, Any]:
    return reading_invitations.list_invitations(
        settings,
        persona_id=persona_id,
        direction=direction,
        status=status or None,
        q=q,
        book_id=book_id,
        viewer_kind="user",
        limit=limit,
        offset=offset,
    )


@router.get("/book/{book_id}")
def get_book_history(
    book_id: str,
    persona_id: str = Query(...),
    settings: Settings = Depends(settings_dep),
) -> dict[str, Any]:
    return reading_invitations.get_book_invitation_history(settings, book_id, persona_id=persona_id, viewer_kind="user")


@router.get("/{invitation_id}")
def get_invitation(
    invitation_id: str,
    persona_id: str | None = Query(None),
    settings: Settings = Depends(settings_dep),
) -> dict[str, Any]:
    return reading_invitations.get_invitation_detail(settings, invitation_id, persona_id=persona_id, viewer_kind="user")


@router.post("/{invitation_id}/respond")
def respond_invitation(
    invitation_id: str,
    body: RespondInvitationBody,
    settings: Settings = Depends(settings_dep),
) -> dict[str, Any]:
    inv = reading_invitations.respond_invitation(
        settings,
        invitation_id,
        actor_kind="user",
        actor_id=settings.owner_id,
        action=body.action,
        note=body.note,
    )
    return {"invitation": inv}
