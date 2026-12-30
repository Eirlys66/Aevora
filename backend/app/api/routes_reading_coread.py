"""列车读书室二期 HTTP 路由（门锁、讨论串、三种互动、共同书签、通知）。"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel, Field

from ..config import Settings
from ..services import reading_bookmarks, reading_door, reading_notifications, reading_threads
from ..services.reading_permissions import owner_reader, persona_reader
from .deps import settings_dep

router = APIRouter(prefix="/reading", tags=["reading-coread"])


class DoorLockRequest(BaseModel):
    reason: str = ""


class DoorPauseRequest(BaseModel):
    resume_at: str
    resume_timezone: str = "Asia/Shanghai"
    reason: str = "今晚先不读了"


class ReplyCreate(BaseModel):
    body: str
    parent_id: str | None = None
    visibility: str = "space"
    idempotency_key: str | None = None


class LeaveForPartnerRequest(BaseModel):
    body: str
    parent_id: str | None = None
    idempotency_key: str | None = None


class AskPartnerRequest(BaseModel):
    question: str
    parent_id: str | None = None
    idempotency_key: str | None = None


class SendToChatRequest(BaseModel):
    persona_id: str
    conversation_id: str | None = None
    note: str = ""


class BookmarkCreate(BaseModel):
    para_index: int = Field(ge=0)
    char_offset: int = Field(default=0, ge=0)
    kind: str = "wait"
    message: str = ""
    waiting_for_kind: str = "persona"
    idempotency_key: str | None = None


@router.get("/door")
def get_door(settings: Settings = Depends(settings_dep)) -> dict[str, Any]:
    return {"door": reading_door.get_door_state(settings)}


@router.put("/door/lock")
def lock_door(body: DoorLockRequest, settings: Settings = Depends(settings_dep)) -> dict[str, Any]:
    return {"door": reading_door.set_manual_lock(settings, reason=body.reason, updated_by=settings.owner_id)}


@router.put("/door/pause")
def pause_door(body: DoorPauseRequest, settings: Settings = Depends(settings_dep)) -> dict[str, Any]:
    return {"door": reading_door.set_scheduled_pause(
        settings, resume_at=body.resume_at, resume_timezone=body.resume_timezone, reason=body.reason, updated_by=settings.owner_id,
    )}


@router.post("/door/open")
def open_door(settings: Settings = Depends(settings_dep)) -> dict[str, Any]:
    return {"door": reading_door.open_door(settings, updated_by=settings.owner_id)}


@router.get("/highlights/{highlight_id}/thread")
def get_thread(highlight_id: str, as_persona_id: str | None = Query(None), settings: Settings = Depends(settings_dep)) -> dict[str, Any]:
    reader = persona_reader(as_persona_id) if as_persona_id else owner_reader(settings.owner_id)
    return reading_threads.list_thread(settings, highlight_id, reader)


@router.post("/highlights/{highlight_id}/replies", status_code=201)
def create_reply(highlight_id: str, body: ReplyCreate, settings: Settings = Depends(settings_dep)) -> dict[str, Any]:
    return {"reply": reading_threads.add_reply(
        settings, highlight_id, owner_reader(settings.owner_id),
        body=body.body, parent_id=body.parent_id, visibility=body.visibility, idempotency_key=body.idempotency_key,
    )}


@router.post("/highlights/{highlight_id}/leave-for-partner", status_code=201)
def leave_for_partner(highlight_id: str, body: LeaveForPartnerRequest, settings: Settings = Depends(settings_dep)) -> dict[str, Any]:
    return {"reply": reading_threads.add_reply(
        settings, highlight_id, owner_reader(settings.owner_id),
        body=body.body, parent_id=body.parent_id, interaction_mode="leave_for_partner",
        visibility="space", idempotency_key=body.idempotency_key,
    )}


@router.post("/highlights/{highlight_id}/ask", status_code=201)
def ask_partner(highlight_id: str, body: AskPartnerRequest, settings: Settings = Depends(settings_dep)) -> dict[str, Any]:
    return reading_threads.ask_partner_now(
        settings, highlight_id, owner_reader(settings.owner_id),
        question=body.question, parent_id=body.parent_id, idempotency_key=body.idempotency_key,
    )


@router.post("/highlights/{highlight_id}/send-to-chat/preview")
def preview_chat(highlight_id: str, body: SendToChatRequest | None = None, settings: Settings = Depends(settings_dep)) -> dict[str, Any]:
    note = body.note if body else ""
    return reading_threads.preview_send_to_chat(settings, highlight_id, owner_reader(settings.owner_id), note=note)


@router.post("/highlights/{highlight_id}/send-to-chat", status_code=201)
def send_to_chat(highlight_id: str, body: SendToChatRequest, settings: Settings = Depends(settings_dep)) -> dict[str, Any]:
    return reading_threads.confirm_send_to_chat(
        settings, highlight_id, owner_reader(settings.owner_id),
        persona_id=body.persona_id, conversation_id=body.conversation_id, note=body.note,
    )


@router.get("/spaces/{space_id}/bookmarks")
def list_bookmarks(space_id: str, as_persona_id: str | None = Query(None), settings: Settings = Depends(settings_dep)) -> dict[str, Any]:
    reader = persona_reader(as_persona_id) if as_persona_id else owner_reader(settings.owner_id)
    return {"bookmarks": reading_bookmarks.list_bookmarks(settings, space_id, reader)}


@router.post("/spaces/{space_id}/bookmarks", status_code=201)
def create_bookmark(space_id: str, body: BookmarkCreate, settings: Settings = Depends(settings_dep)) -> dict[str, Any]:
    return {"bookmark": reading_bookmarks.create_bookmark(settings, space_id, owner_reader(settings.owner_id), **body.model_dump())}


@router.post("/bookmarks/{bookmark_id}/release")
def release_bookmark(bookmark_id: str, as_persona_id: str | None = Query(None), settings: Settings = Depends(settings_dep)) -> dict[str, Any]:
    reader = persona_reader(as_persona_id) if as_persona_id else owner_reader(settings.owner_id)
    return {"bookmark": reading_bookmarks.release_bookmark(settings, bookmark_id, reader)}


@router.delete("/bookmarks/{bookmark_id}")
def delete_bookmark(bookmark_id: str, settings: Settings = Depends(settings_dep)) -> dict[str, Any]:
    return reading_bookmarks.delete_bookmark(settings, bookmark_id, owner_reader(settings.owner_id))


@router.get("/notifications")
def list_notifications(only_unread: bool = Query(False), settings: Settings = Depends(settings_dep)) -> dict[str, Any]:
    return {"notifications": reading_notifications.list_reading_notifications(settings, only_unread=only_unread)}


@router.post("/notifications/{notice_id}/open")
def open_notification(notice_id: str, settings: Settings = Depends(settings_dep)) -> dict[str, Any]:
    return reading_notifications.open_reading_notification(settings, notice_id)
