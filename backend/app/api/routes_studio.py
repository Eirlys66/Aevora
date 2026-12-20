"""人格创作工作室 HTTP API（A2 基础：作品、归属、文件浏览与受保护版本快照）。"""
from __future__ import annotations

from typing import Any, Optional

from fastapi import APIRouter, Depends, Query, status
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict

from ..config import Settings
from ..services import studio_controls
from ..errors import InvalidRequest
from ..services import studio_codex, studio_creations, studio_events, studio_preview, studio_publish
from .deps import settings_dep

router = APIRouter(prefix="/studio", tags=["studio"])


class CreationCreatePayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    persona_id: str
    title: str
    summary: str = ""
    kind: str = "web"
    entry_path: str = "index.html"


class CreationUpdatePayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    persona_id: Optional[str] = None
    title: Optional[str] = None
    summary: Optional[str] = None
    kind: Optional[str] = None
    entry_path: Optional[str] = None


class CreationLifecyclePayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    lifecycle_status: str
    persona_id: Optional[str] = None


class SnapshotCreatePayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    persona_id: Optional[str] = None
    source_kind: str = "self"
    expected_base_sha256: Optional[str] = None


class PreviewPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    persona_id: Optional[str] = None
    version_id: Optional[str] = None


def _assert_creation_owner_enabled(settings: Settings, creation_id: str, action: str) -> None:
    item = studio_creations.get_creation(settings, creation_id)
    studio_controls.assert_persona_studio_enabled(settings, item["persona_id"], action=action)


@router.get("/creations")
def list_creations(
    persona_id: Optional[str] = Query(default=None),
    lifecycle_status: Optional[str] = Query(default=None),
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    settings: Settings = Depends(settings_dep),
) -> dict:
    return studio_creations.list_creations(
        settings,
        persona_id=persona_id,
        lifecycle_status=lifecycle_status,
        limit=limit,
        offset=offset,
    )


@router.post("/creations", status_code=status.HTTP_201_CREATED)
def create_creation(payload: CreationCreatePayload, settings: Settings = Depends(settings_dep)) -> dict:
    studio_controls.assert_persona_studio_enabled(settings, payload.persona_id, action="create_creation")
    return studio_creations.create_creation(
        settings,
        payload.persona_id,
        title=payload.title,
        summary=payload.summary,
        kind=payload.kind,
        entry_path=payload.entry_path,
    )


@router.get("/creations/{creation_id}")
def get_creation(
    creation_id: str,
    persona_id: Optional[str] = Query(default=None),
    settings: Settings = Depends(settings_dep),
) -> dict:
    return studio_creations.get_creation(settings, creation_id, persona_id=persona_id)


@router.patch("/creations/{creation_id}")
def update_creation(
    creation_id: str,
    payload: CreationUpdatePayload,
    settings: Settings = Depends(settings_dep),
) -> dict:
    _assert_creation_owner_enabled(settings, creation_id, 'update_creation')
    return studio_creations.update_creation(
        settings,
        creation_id,
        persona_id=payload.persona_id,
        title=payload.title,
        summary=payload.summary,
        kind=payload.kind,
        entry_path=payload.entry_path,
    )


@router.post("/creations/{creation_id}/lifecycle")
def set_lifecycle(
    creation_id: str,
    payload: CreationLifecyclePayload,
    settings: Settings = Depends(settings_dep),
) -> dict:
    return studio_creations.set_lifecycle_status(
        settings,
        creation_id,
        payload.lifecycle_status,
        persona_id=payload.persona_id,
    )


@router.get("/creations/{creation_id}/files")
def list_files(
    creation_id: str,
    persona_id: Optional[str] = Query(default=None),
    settings: Settings = Depends(settings_dep),
) -> dict:
    return studio_creations.list_creation_files(settings, creation_id, persona_id=persona_id)


@router.get("/creations/{creation_id}/file")
def read_file(
    creation_id: str,
    path: str = Query(...),
    persona_id: Optional[str] = Query(default=None),
    settings: Settings = Depends(settings_dep),
) -> dict:
    return studio_creations.read_creation_file(settings, creation_id, path, persona_id=persona_id)


@router.post("/creations/{creation_id}/snapshots", status_code=status.HTTP_201_CREATED)
def create_snapshot(
    creation_id: str,
    payload: SnapshotCreatePayload,
    settings: Settings = Depends(settings_dep),
) -> dict:
    _assert_creation_owner_enabled(settings, creation_id, 'create_snapshot')
    return studio_creations.create_snapshot(
        settings,
        creation_id,
        persona_id=payload.persona_id,
        source_kind=payload.source_kind,
        expected_base_sha256=payload.expected_base_sha256,
    )


@router.post("/creations/{creation_id}/preview")
def preview_creation(
    creation_id: str,
    payload: PreviewPayload,
    settings: Settings = Depends(settings_dep),
) -> dict:
    _assert_creation_owner_enabled(settings, creation_id, 'preview_creation')
    return studio_preview.preview_creation(
        settings,
        creation_id,
        persona_id=payload.persona_id,
        version_id=payload.version_id,
        include_image_paths=False,
    )


@router.get("/preview/health")
def preview_health(settings: Settings = Depends(settings_dep)) -> dict:
    return studio_preview.self_check(settings)


@router.get("/creations/{creation_id}/versions/{version_id}/preview/{viewport}")
def get_preview_screenshot(
    creation_id: str,
    version_id: str,
    viewport: str,
    persona_id: Optional[str] = Query(default=None),
    run_id: Optional[str] = Query(default=None),
    settings: Settings = Depends(settings_dep),
):
    studio_creations.get_creation(settings, creation_id, persona_id=persona_id)
    img_path = studio_preview.preview_image_path(settings, creation_id, version_id, viewport, run_id=run_id)
    if not img_path.is_file():
        from ..errors import NotFound
        raise NotFound("预览截图不存在，请先触发预览")
    return FileResponse(img_path, media_type="image/png", headers={"Cache-Control": "no-store"})


class ReviewPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version_id: str
    decision: str
    note: str = ""
    persona_id: Optional[str] = None


class VisibilityPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: str
    version_id: Optional[str] = None
    actor: str = "owner"
    reason: str = ""
    persona_id: Optional[str] = None


@router.post("/creations/{creation_id}/review")
def review_creation(
    creation_id: str,
    payload: ReviewPayload,
    settings: Settings = Depends(settings_dep),
) -> dict:
    _assert_creation_owner_enabled(settings, creation_id, 'review_creation')
    return studio_publish.review_creation(
        settings,
        creation_id,
        payload.version_id,
        payload.decision,
        persona_id=payload.persona_id,
        note=payload.note,
    )


@router.post("/creations/{creation_id}/visibility")
def set_creation_visibility(
    creation_id: str,
    payload: VisibilityPayload,
    settings: Settings = Depends(settings_dep),
) -> dict:
    if payload.action != 'unpublish':
        _assert_creation_owner_enabled(settings, creation_id, 'publish_creation')
    return studio_publish.set_creation_visibility(
        settings,
        creation_id,
        payload.action,
        persona_id=payload.persona_id,
        version_id=payload.version_id,
        actor=payload.actor,
        reason=payload.reason,
    )


@router.get("/gallery")
def list_gallery(
    persona_id: Optional[str] = Query(default=None),
    kind: Optional[str] = Query(default=None),
    sort: str = Query(default="updated_desc"),
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    settings: Settings = Depends(settings_dep),
) -> dict:
    return studio_publish.list_gallery(
        settings, persona_id=persona_id, kind=kind, sort=sort, limit=limit, offset=offset
    )


@router.post("/gallery/{creation_id}/view-ticket")
def issue_gallery_view_ticket(creation_id: str, settings: Settings = Depends(settings_dep)) -> dict:
    return studio_publish.issue_view_ticket(settings, creation_id, mode="gallery")


@router.post("/creations/{creation_id}/versions/{version_id}/view-ticket")
def issue_version_view_ticket(
    creation_id: str,
    version_id: str,
    persona_id: Optional[str] = Query(default=None),
    settings: Settings = Depends(settings_dep),
) -> dict:
    return studio_publish.issue_view_ticket(
        settings, creation_id, mode="version", version_id=version_id, persona_id=persona_id
    )


class StudioCodexTurnPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    persona_id: str
    message: str
    mode: str = "discuss"
    request_id: Optional[str] = None
    acceptance_criteria: list[str] = []
    notify_when_finished: bool = False


class StudioCodexInterruptPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    persona_id: Optional[str] = None
    actor: str = "owner"
    turn_id: Optional[str] = None


@router.get("/creations/{creation_id}/codex/status")
def get_codex_status(
    creation_id: str,
    persona_id: Optional[str] = Query(default=None),
    settings: Settings = Depends(settings_dep),
) -> dict:
    return studio_codex.get_codex_status(settings, creation_id, persona_id=persona_id)


@router.get("/codex/health")
def codex_health(settings: Settings = Depends(settings_dep)) -> dict:
    return studio_codex.check_codex_availability(settings)


@router.get("/codex/catalog")
def codex_catalog(
    refresh: bool = Query(False),
    settings: Settings = Depends(settings_dep),
) -> dict:
    return studio_codex.get_studio_codex_catalog(settings, refresh=refresh)


@router.get("/creations/{creation_id}/codex/chat")
def read_codex_chat(
    creation_id: str,
    persona_id: Optional[str] = Query(default=None),
    limit: int = Query(default=30, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    q: str = Query(default=""),
    after_seq: int = Query(default=0, ge=0),
    page_mode: str = Query(default="latest"),
    before_seq: Optional[int] = Query(default=None, ge=1),
    after_turn_seq: Optional[int] = Query(default=None, ge=0),
    settings: Settings = Depends(settings_dep),
) -> dict:
    return studio_codex.read_codex_chat(
        settings,
        creation_id,
        persona_id=persona_id,
        limit=limit,
        offset=offset,
        query=q,
        after_seq=after_seq,
        page_mode=page_mode,
        before_seq=before_seq,
        after_turn_seq=after_turn_seq,
    )


@router.post("/creations/{creation_id}/codex/turns", status_code=status.HTTP_202_ACCEPTED)
def create_codex_turn(
    creation_id: str,
    payload: StudioCodexTurnPayload,
    settings: Settings = Depends(settings_dep),
) -> dict:
    return studio_codex.ask_codex(
        settings,
        creation_id,
        persona_id=payload.persona_id,
        message=payload.message,
        mode=payload.mode,
        request_id=payload.request_id,
        acceptance_criteria=payload.acceptance_criteria,
        notify_when_finished=payload.notify_when_finished,
        background=True,
    )


@router.post("/creations/{creation_id}/codex/interrupt")
def interrupt_codex_turn(
    creation_id: str,
    payload: StudioCodexInterruptPayload,
    settings: Settings = Depends(settings_dep),
) -> dict:
    if payload.actor != "persona" and not (payload.turn_id or "").strip():
        raise InvalidRequest("用户中断操作必须绑定目标回合编号（turn_id），请刷新后重试")
    return studio_codex.interrupt_codex(
        settings, creation_id, persona_id=payload.persona_id, actor=payload.actor, turn_id=payload.turn_id
    )


class StudioEventsConsumePayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    persona_id: str
    event_ids: list[str]


@router.get("/events")
def list_studio_events(
    persona_id: str = Query(...),
    limit: int = Query(default=20, ge=1, le=100),
    settings: Settings = Depends(settings_dep),
) -> dict:
    return {"events": studio_events.list_pending_events(settings, persona_id, limit=limit)}


@router.post("/events/consume")
def consume_studio_events(
    payload: StudioEventsConsumePayload,
    settings: Settings = Depends(settings_dep),
) -> dict:
    count = studio_events.mark_events_consumed(settings, payload.persona_id, payload.event_ids)
    return {"consumed": count}


@router.get("/cards/{creation_id}")
def get_studio_share_card(creation_id: str, settings: Settings = Depends(settings_dep)) -> dict:
    return studio_publish.get_share_card_status(settings, creation_id)


class ResolveRecoveryPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    persona_id: Optional[str] = None
    actor: str = "owner"
    note: str = ""


@router.post("/creations/{creation_id}/resolve-recovery")
def resolve_creation_recovery(
    creation_id: str,
    payload: ResolveRecoveryPayload,
    settings: Settings = Depends(settings_dep),
) -> dict:
    return studio_creations.resolve_unrecovered_journal(
        settings,
        creation_id,
        persona_id=payload.persona_id,
        actor=payload.actor,
        note=payload.note,
    )


@router.get("/personas/{persona_id}/controls")
def get_persona_studio_controls(
    persona_id: str,
    settings: Settings = Depends(settings_dep),
) -> dict:
    # P1: Never spawn a live Codex catalog subprocess during GET /controls so Pause/Interrupt
    # controls ALWAYS render immediately even if Codex CLI is hung or unreachable!
    cached_cat = studio_codex.get_cached_studio_codex_catalog(settings)
    if cached_cat is not None:
        return studio_controls.get_persona_studio_status(
            settings, persona_id, include_catalog_check=False, catalog_snapshot=cached_cat,
        )
    return studio_controls.get_persona_studio_status(
        settings, persona_id, include_catalog_check=False,
    )


@router.patch("/personas/{persona_id}/controls")
def patch_persona_studio_controls(
    persona_id: str,
    body: dict[str, Any],
    settings: Settings = Depends(settings_dep),
) -> dict:
    if not isinstance(body, dict):
        raise InvalidRequest("请求体必须是 JSON 对象")
    unknown = set(body.keys()) - {"enabled", "daily_delegation_limit", "codex_model", "codex_reasoning_effort"}
    if unknown:
        raise InvalidRequest(f"不支持的设置字段：{', '.join(sorted(unknown))}")
    enabled_arg = body["enabled"] if "enabled" in body else studio_controls._UNSET
    limit_arg = body["daily_delegation_limit"] if "daily_delegation_limit" in body else studio_controls._UNSET
    model_arg = body["codex_model"] if "codex_model" in body else studio_controls._UNSET
    effort_arg = body["codex_reasoning_effort"] if "codex_reasoning_effort" in body else studio_controls._UNSET
    return studio_controls.update_persona_studio_controls(
        settings,
        persona_id,
        enabled=enabled_arg,
        daily_delegation_limit=limit_arg,
        codex_model=model_arg,
        codex_reasoning_effort=effort_arg,
    )
