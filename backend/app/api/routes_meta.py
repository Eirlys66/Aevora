"""健康检查与元信息。

保留 access、health、maintenance、meta 现役接口，不依赖旧提单执行器注册表或旧能力清单。
"""

from __future__ import annotations

from pathlib import Path
from fastapi import APIRouter, Depends

from .. import __version__
from ..config import Settings
from ..db import SCHEMA_VERSION, connect, get_meta
from .deps import settings_dep
from ..services.sqlite_maintenance import wal_size, CHECKPOINT_INTERVAL_SECONDS


def _read_git_commit(repo_root: Path) -> str:
    """进程启动时只读解析当前代码目录的 Git 短提交号；兼容普通仓库与 worktree，异常返回 unknown。"""
    try:
        dot_git = repo_root / ".git"
        if dot_git.is_file():
            first = dot_git.read_text(encoding="utf-8").strip()
            if not first.startswith("gitdir:"):
                return "unknown"
            git_dir = Path(first.split(":", 1)[1].strip())
            if not git_dir.is_absolute():
                git_dir = (repo_root / git_dir).resolve()
        elif dot_git.is_dir():
            git_dir = dot_git
        else:
            return "unknown"
        head = (git_dir / "HEAD").read_text(encoding="utf-8").strip()
        if head.startswith("ref:"):
            ref_name = head.split(":", 1)[1].strip()
            ref_file = git_dir / ref_name
            if not ref_file.is_file():
                common = git_dir / "commondir"
                if common.is_file():
                    common_dir = Path(common.read_text(encoding="utf-8").strip())
                    if not common_dir.is_absolute():
                        common_dir = (git_dir / common_dir).resolve()
                    ref_file = common_dir / ref_name
                    if not ref_file.is_file():
                        packed = common_dir / "packed-refs"
                        if packed.is_file():
                            for line in packed.read_text(encoding="utf-8").splitlines():
                                if line.startswith("#") or " " not in line:
                                    continue
                                sha, name = line.split(" ", 1)
                                if name.strip() == ref_name and len(sha) >= 7:
                                    return sha[:12]
                        return "unknown"
                else:
                    packed = git_dir / "packed-refs"
                    if packed.is_file():
                        for line in packed.read_text(encoding="utf-8").splitlines():
                            if line.startswith("#") or " " not in line:
                                continue
                            sha, name = line.split(" ", 1)
                            if name.strip() == ref_name and len(sha) >= 7:
                                return sha[:12]
                    return "unknown"
            sha = ref_file.read_text(encoding="utf-8").strip()
            return sha[:12] if len(sha) >= 7 else "unknown"
        return head[:12] if len(head) >= 7 else "unknown"
    except OSError:
        return "unknown"


BUILD_COMMIT = _read_git_commit(Path(__file__).resolve().parents[3])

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
        "build_commit": BUILD_COMMIT,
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
        "build_commit": BUILD_COMMIT,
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
