"""健康检查与元信息。

保留 access、health、maintenance、meta 现役接口，不依赖旧提单执行器注册表或旧能力清单。
"""

from __future__ import annotations

from fastapi import APIRouter, Depends

from .. import __version__
from ..config import Settings
from ..db import SCHEMA_VERSION, connect, get_meta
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
        "database": {
            "ok": db_ok,
            "path": str(settings.db_path),
            "schema_version": schema_version,
            "expected_schema_version": SCHEMA_VERSION,
        },
        "api_host": settings.api_host,
        "api_port": settings.api_port,
    }


@router.get("/maintenance")
def maintenance(settings: Settings = Depends(settings_dep)) -> dict:
    return {
        "wal_bytes": wal_size(settings),
        "checkpoint_mode": "TRUNCATE",
        "idle_interval_seconds": CHECKPOINT_INTERVAL_SECONDS,
    }


@router.get("/meta")
def meta(settings: Settings = Depends(settings_dep)) -> dict:
    return {
        "app": "Aevora",
        "release": __version__,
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
    }
