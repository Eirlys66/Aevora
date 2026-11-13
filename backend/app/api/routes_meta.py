"""健康检查与元信息。

``/api/meta`` 是前端的"能力说明书"：所有者、时区、能力注册表、
已注册执行器、首版明确不做的事情。前端不该把这些常量抄一遍。
"""

from __future__ import annotations

from fastapi import APIRouter, Depends

from .. import __version__
from ..capabilities import describe
from ..config import Settings
from ..db import SCHEMA_VERSION, connect, get_meta
from ..executor import get_executor, registered
from .deps import settings_dep
from ..services.sqlite_maintenance import wal_size, CHECKPOINT_INTERVAL_SECONDS

router = APIRouter(tags=["meta"])


@router.get("/access")
def access_status(settings: Settings = Depends(settings_dep)) -> dict:
    """公开的登录引导状态，不返回令牌或其他配置。"""
    return {"token_required": bool(settings.api_token)}


@router.get("/health")
def health(settings: Settings = Depends(settings_dep)) -> dict:
    db_ok = True
    schema_version = None
    try:
        conn = connect(settings.db_path)
        try:
            schema_version = get_meta(conn, "schema_version")
        finally:
            conn.close()
    except Exception:  # noqa: BLE001 - 健康检查要如实说"连不上"
        db_ok = False

    return {
        "status": "ok" if db_ok else "degraded",
        "version": __version__,
        "database": {"ok": db_ok, "path": str(settings.db_path), "schema_version": schema_version,
                     "expected_schema_version": SCHEMA_VERSION},
        "executors": registered(),
        "api_host": settings.api_host,
        "api_port": settings.api_port,
    }


@router.get("/maintenance")
def maintenance(settings: Settings = Depends(settings_dep)) -> dict:
    return {"wal_bytes": wal_size(settings), "checkpoint_mode": "TRUNCATE",
            "idle_interval_seconds": CHECKPOINT_INTERVAL_SECONDS}


@router.get("/meta")
def meta(settings: Settings = Depends(settings_dep)) -> dict:
    null_exec = get_executor("null").inspect()
    return {
        "app": "Aevora",
        "release": "0.1.0-skeleton",
        "owner": {
            "id": settings.owner_id,
            "display_name": settings.owner_display_name,
            "timezone": settings.owner_timezone,
        },
        "paths": {
            "root": str(settings.root),
            "projects": str(settings.projects_dir),
            "artifacts": str(settings.artifacts_dir),
        },
        "artifacts": {
            "dir": str(settings.artifacts_dir),
            "max_upload_bytes": settings.max_upload_bytes,
            "kinds": ["upload", "job_output"],
            "writable_kinds": ["upload", "job_output"] if settings.sandbox_executor_enabled else ["upload"],
            "path_owner": "server",
            "download_disposition": "attachment",
        },
        "capabilities": describe(sandbox_executor_enabled=settings.sandbox_executor_enabled),
        "execution": {
            "sandbox_executor_enabled": settings.sandbox_executor_enabled,
            "default_executor": "null",
            "note": "执行器开关默认关闭；仅用户明确确认且含结构化 argv 的 run_project_command 提案会进入沙盒。",
        },
        "executors": {
            "registered": registered(), "null": null_exec,
            "sandbox": get_executor("sandbox", settings).inspect(),
        },
        "release_1_boundaries": [
            "不接入 Codex App Server",
            "不接入 OpenAI Agents SDK",
            "SandboxExecutor 默认关闭；仅显式开启后按确认的 argv 运行沙盒作业",
            "所有沙盒作业结果仍需人工核实；异常或中断不自动重跑",
            "不部署、不重启系统服务、不改系统权限",
            "参考实现仅作选择性借鉴；不迁移参考项目数据、配置或凭据",
            "产物只支持上传、列表、下载；不做在线预览、删除与版本比对",
        ],
    }
