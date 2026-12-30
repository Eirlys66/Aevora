"""日常区附件资源路由：上传、元数据、原件、缩略图、相册。

鉴权沿用全局中间件；归属校验（人格/会话）在服务层做。
缩略图由 Pillow 生成并缓存（thumbs/ 目录）；不可用时降级返回原件。
"""

from __future__ import annotations

import base64

from fastapi import APIRouter, Depends, File, Form, Query, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel

from ..config import Settings
from ..errors import NotFound
from ..services import daily_assets
from .deps import settings_dep

router = APIRouter(prefix="/daily", tags=["daily"])


class GeneratedAssetCreate(BaseModel):
    """模型生成图片登记请求：字节走 base64（生成方在后端，不经 multipart）。"""

    data_base64: str
    # 可选声明类型，只作一致性校验；真实格式以字节判断。
    mime_type: str | None = None


@router.post("/conversations/{conversation_id}/assets", status_code=201)
def upload_asset(
    conversation_id: str,
    persona_id: str = Form(...),
    kind: str = Form(..., description="image 或 file"),
    file: UploadFile = File(...),
    settings: Settings = Depends(settings_dep),
) -> dict:
    """上传附件原件，返回 asset_id 与元数据。同会话同内容幂等返回既有资源。"""
    asset = daily_assets.upload_asset(
        settings, persona_id, conversation_id,
        stream=file.file, filename=file.filename,
        content_type=file.content_type, kind=kind,
        declared_size=getattr(file, "size", None),
    )
    return {"asset": asset}


@router.post("/conversations/{conversation_id}/generated-assets", status_code=201)
def register_generated_asset(
    conversation_id: str,
    payload: GeneratedAssetCreate,
    persona_id: str = Query(...),
    settings: Settings = Depends(settings_dep),
) -> dict:
    """模型生成图片统一登记（方案 §10）：校验字节 → 落盘 → origin=model_generated。

    绑定由生成链路处理（先关联 attempt，回答落库时再绑助手消息）；本接口
    只负责登记。当前没有生图工具时它是给未来接入方（如外部生图 MCP）的
    契约入口。同会话同内容幂等。
    """
    try:
        data = base64.b64decode(payload.data_base64, validate=True)
    except (ValueError, TypeError) as exc:
        from ..errors import InvalidRequest

        raise InvalidRequest("data_base64 不是合法的 base64") from exc
    asset = daily_assets.register_generated_asset(
        settings, persona_id, conversation_id,
        data=data, mime_type=payload.mime_type,
    )
    return {"asset": asset}


@router.get("/assets/{asset_id}")
def get_asset(asset_id: str, persona_id: str = Query(...), settings: Settings = Depends(settings_dep)) -> dict:
    return {"asset": daily_assets.get_asset(settings, persona_id, asset_id)}


@router.get("/assets/{asset_id}/content")
def get_asset_content(
    asset_id: str, persona_id: str = Query(...), settings: Settings = Depends(settings_dep),
) -> FileResponse:
    """原件下载/预览。浏览器传输与模型取图是两条路径，模型不使用本接口。"""
    asset, path = daily_assets.resolve_content(settings, persona_id, asset_id)
    return FileResponse(
        path, media_type=asset["mime_type"],
        filename=asset.get("original_filename") or asset_id,
    )


@router.get("/assets/{asset_id}/thumbnail")
def get_asset_thumbnail(
    asset_id: str, persona_id: str = Query(...), settings: Settings = Depends(settings_dep),
) -> FileResponse:
    """相册网格缩略图；Pillow 不可用或图片损坏时降级返回原件。"""
    asset, path = daily_assets.resolve_thumbnail(settings, persona_id, asset_id)
    mime = "image/jpeg" if path.suffix == ".jpg" else asset["mime_type"]
    return FileResponse(path, media_type=mime)


@router.get("/personas/{persona_id}/album")
def list_album(
    persona_id: str,
    conversation_id: str | None = Query(None),
    origin: str | None = Query(None),
    page: int = Query(1, ge=1),
    page_size: int = Query(30, ge=1, le=100),
    settings: Settings = Depends(settings_dep),
) -> dict:
    """日常区图片相册：只含已随消息进入聊天记录的图片；staging 不出现。"""
    return daily_assets.list_album(
        settings, persona_id,
        conversation_id=conversation_id, origin=origin,
        page=page, page_size=page_size,
    )


@router.get("/personas/{persona_id}/image-settings")
def image_settings(persona_id: str, settings: Settings = Depends(settings_dep)):
    from ..services.daily_image_settings import settings_view
    return settings_view(settings, persona_id)


@router.put("/personas/{persona_id}/image-settings")
def update_image_settings(persona_id: str, patch: dict, settings: Settings = Depends(settings_dep)):
    from ..services.daily_image_settings import settings_view
    return settings_view(settings, persona_id, patch)


class ImagePreview(BaseModel, extra="forbid"):
    preview_token: str


@router.post("/personas/{persona_id}/image-settings/preview")
async def preview_image(persona_id: str, payload: ImagePreview, settings: Settings = Depends(settings_dep)):
    from ..services import daily_persona_activity
    async with daily_persona_activity.async_activity(settings, persona_id, "image"):
        return await _preview_active_image(persona_id, payload, settings)


async def _preview_active_image(persona_id, payload, settings):
    import asyncio
    import time
    from fastapi.responses import JSONResponse
    from ..errors import InvalidRequest
    from ..services.daily_image_settings import reserve_preview
    from ..services.daily_image_providers import ImageSourceError, render_jpeg

    cfg = await asyncio.to_thread(reserve_preview, settings, persona_id, payload.preview_token)
    start = time.monotonic()
    try:
        data = await render_jpeg(settings, cfg, "白纸中央的蓝色水彩圆形，白色背景，无文字。", "square", persona_id=persona_id)
        result = {"image": base64.b64encode(data).decode("ascii")}
    except InvalidRequest as exc:
        result = {"error": exc.message}
    except ImageSourceError as exc:
        result = {"error": str(exc)}
    except TimeoutError:
        result = {"error": "试画超时，来源可能仍在处理，请先核对用量。"}
    except Exception:
        # Provider errors may contain keys, temporary image URLs or server paths.
        if cfg["provider"] == "codex":
            result = {"error": "未取得可用图片，请核对独立登录、账户生图权限和 CLI 输出。"}
        else:
            result = {"error": "未取得可用图片，请核对接口、模型、密钥和额度。"}
    result.update(provider=cfg["provider"], backup=bool(cfg.get("_backup")), elapsed_ms=round((time.monotonic() - start) * 1000))
    return JSONResponse(result, headers={"Cache-Control": "no-store"})
