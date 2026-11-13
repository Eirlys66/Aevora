"""产物的上传、列表、详情与下载。

上传走 ``multipart/form-data``：``file`` 必填，``task_id`` / ``job_id`` 可选。
文件名由客户端给，但只当"名字"用——服务端会重新生成存储路径，
含路径分隔符或控制字符的名字直接 422（详见 ``security.sanitize_filename``）。

下载**一律按附件返回**（``Content-Disposition: attachment``，
``Content-Type: application/octet-stream`` + ``nosniff``）：
产物是同源内容，若按上传时的 MIME 直接内联渲染，传一个 HTML 就等于
在同源下执行脚本。不做在线预览是刻意的取舍，不是没做完。
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, File, Form, Query, UploadFile, status
from fastapi.responses import FileResponse

from ..config import Settings
from ..services import artifacts as artifacts_svc
from .deps import settings_dep

router = APIRouter(tags=["artifacts"])


@router.get("/projects/{project_id}/artifacts")
def list_project_artifacts(
    project_id: str,
    limit: int = Query(default=200, ge=1, le=500),
    settings: Settings = Depends(settings_dep),
) -> dict:
    return {
        "artifacts": artifacts_svc.list_artifacts(
            settings, project_id=project_id, limit=limit
        )
    }


@router.post("/projects/{project_id}/artifacts", status_code=status.HTTP_201_CREATED)
def upload_artifact(
    project_id: str,
    file: UploadFile = File(..., description="要保存的文件"),
    task_id: str | None = Form(default=None),
    job_id: str | None = Form(default=None),
    settings: Settings = Depends(settings_dep),
) -> dict:
    return artifacts_svc.save_upload(
        settings,
        project_id,
        stream=file.file,
        filename=file.filename or "",
        content_type=file.content_type,
        declared_size=getattr(file, "size", None),
        task_id=task_id,
        job_id=job_id,
        actor=settings.owner_id,
    )


@router.get("/tasks/{task_id}/artifacts")
def list_task_artifacts(
    task_id: str,
    limit: int = Query(default=200, ge=1, le=500),
    settings: Settings = Depends(settings_dep),
) -> dict:
    return {"artifacts": artifacts_svc.list_artifacts(settings, task_id=task_id, limit=limit)}


@router.get("/artifacts/{artifact_id}")
def get_artifact(artifact_id: str, settings: Settings = Depends(settings_dep)) -> dict:
    return artifacts_svc.get_artifact(settings, artifact_id)


@router.get("/artifacts/{artifact_id}/download")
def download_artifact(artifact_id: str, settings: Settings = Depends(settings_dep)) -> FileResponse:
    data, path = artifacts_svc.resolve_download(settings, artifact_id)
    return FileResponse(
        path,
        media_type="application/octet-stream",
        filename=data["filename"],
        headers={
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "sandbox; default-src 'none'",
            "Cache-Control": "private, no-store",
        },
    )
