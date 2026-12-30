"""列车读书室第四期 D REST API：统计与日历、我们读过的书纪念页、导出与便携备份恢复。"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, File, Query, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import Response
from pydantic import BaseModel, Field

from ..config import Settings
from ..errors import ServiceUnavailable
from ..services import reading_export_backup, reading_memorial, reading_stats
from ..services.reading_permissions import owner_reader
from .deps import settings_dep

router = APIRouter(prefix="/reading", tags=["reading-memorial"])


class ActivityBody(BaseModel):
    engagement_kind: str = "deep_read"
    active_seconds: int = Field(default=0, ge=0)
    chars_processed: int = Field(default=0, ge=0)
    paragraphs_processed: int = Field(default=0, ge=0)
    latency_ms: int = Field(default=0, ge=0)
    chapter_index: int | None = None


class CompleteBody(BaseModel):
    evidence_note: str = Field(default="", max_length=500)


class MemorialItemBody(BaseModel):
    kind: str
    title: str = Field(default="", max_length=160)
    body: str = Field(..., min_length=1, max_length=3000)
    author_kind: str = "user"
    source_kind: str = ""
    source_id: str | None = None
    anchor_para_index: int | None = None


class MemorialHiddenPatch(BaseModel):
    is_hidden: bool


@router.post("/spaces/{space_id}/activity")
def record_activity(space_id: str, body: ActivityBody, settings: Settings = Depends(settings_dep)) -> dict[str, Any]:
    return reading_stats.record_reading_activity(
        settings, space_id, actor_kind="user", actor_id=settings.owner_id, **body.model_dump()
    )


@router.post("/spaces/{space_id}/complete")
def mark_completed(space_id: str, body: CompleteBody, settings: Settings = Depends(settings_dep)) -> dict[str, Any]:
    return reading_stats.mark_reader_completed(
        settings, space_id, owner_reader(settings.owner_id), evidence_note=body.evidence_note
    )


@router.get("/stats")
def get_stats(
    persona_id: str | None = Query(None),
    space_id: str | None = Query(None),
    settings: Settings = Depends(settings_dep),
) -> dict[str, Any]:
    return reading_stats.get_reading_stats(
        settings, persona_id=persona_id, space_id=space_id, viewer_reader=owner_reader(settings.owner_id)
    )


@router.get("/memorials")
def list_memorials(persona_id: str = Query(...), settings: Settings = Depends(settings_dep)) -> dict[str, Any]:
    return reading_memorial.list_books_we_read(
        settings, persona_id=persona_id, viewer_reader=owner_reader(settings.owner_id)
    )


@router.get("/spaces/{space_id}/memorial/sources")
def list_memorial_sources(space_id: str, settings: Settings = Depends(settings_dep)) -> dict[str, Any]:
    return reading_memorial.list_memorial_sources(settings, space_id, owner_reader(settings.owner_id))


@router.get("/spaces/{space_id}/memorial")
def get_memorial(
    space_id: str,
    include_hidden: bool = Query(False),
    settings: Settings = Depends(settings_dep),
) -> dict[str, Any]:
    return reading_memorial.get_memorial_page(
        settings, space_id, owner_reader(settings.owner_id), include_hidden=include_hidden
    )


@router.post("/spaces/{space_id}/memorial/items")
def add_memorial_item(space_id: str, body: MemorialItemBody, settings: Settings = Depends(settings_dep)) -> dict[str, Any]:
    return {"item": reading_memorial.add_memorial_item(settings, space_id, owner_reader(settings.owner_id), body.model_dump())}


@router.patch("/memorial/items/{item_id}")
def patch_memorial_item(item_id: str, body: MemorialHiddenPatch, settings: Settings = Depends(settings_dep)) -> dict[str, Any]:
    return reading_memorial.set_memorial_item_hidden(settings, item_id, body.is_hidden)


@router.delete("/memorial/items/{item_id}")
def delete_memorial_item(item_id: str, settings: Settings = Depends(settings_dep)) -> dict[str, Any]:
    return reading_memorial.delete_memorial_item(settings, item_id)


@router.get("/export")
def export_data(
    space_id: str | None = Query(None),
    persona_id: str | None = Query(None),
    fmt: str = Query("json"),
    include_private: bool = Query(False),
    settings: Settings = Depends(settings_dep),
) -> dict[str, Any]:
    return reading_export_backup.export_reading_data(
        settings, space_id=space_id, persona_id=persona_id, fmt=fmt, include_private=include_private
    )


@router.post("/backup/export")
def export_backup(settings: Settings = Depends(settings_dep)) -> Response:
    bundle, _manifest = reading_export_backup.create_reading_backup_bundle(settings)
    return Response(
        content=bundle,
        media_type="application/zip",
        headers={"Content-Disposition": 'attachment; filename="aevora-reading-backup.zip"'},
    )


@router.post("/backup/preview")
async def preview_backup(file: UploadFile = File(...), settings: Settings = Depends(settings_dep)) -> dict[str, Any]:
    raw = await file.read()
    return await run_in_threadpool(reading_export_backup.preview_reading_backup_restore, settings, raw)


@router.post("/backup/restore")
async def restore_backup(
    file: UploadFile = File(...),
    confirm: bool = Query(False),
    settings: Settings = Depends(settings_dep),
) -> dict[str, Any]:
    raw = await file.read()
    try:
        return await run_in_threadpool(reading_export_backup.restore_reading_backup_bundle, settings, raw, confirm=confirm)
    except OSError as exc:
        raise ServiceUnavailable("恢复未完成，无法读写资源文件。请检查可用空间和文件权限后重试。") from exc
