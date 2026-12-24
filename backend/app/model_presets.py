"""已保存的 OpenAI 兼容 API 连接预设（URL + 密钥复用）。

密钥仅保存在服务器私有目录 ``model_api_presets.json``（权限 0600），
对外视图只返回脱敏后的 ``key_hint``，绝不向浏览器回传明文密钥。
"""
from __future__ import annotations

import hashlib
import json
import os
import tempfile
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .clock import utcnow_iso
from .config import Settings
from .errors import InvalidRequest, NotFound

MAX_PRESETS = 20


def _presets_path(settings: Settings) -> Path:
    return settings.db_path.parent / "model_api_presets.json"


def _write_private(path: Path, value: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".model_presets.", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        os.chmod(tmp, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(value, fh, ensure_ascii=False, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
        os.chmod(path, 0o600)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise


def _read_raw(settings: Settings) -> list[dict[str, Any]]:
    path = _presets_path(settings)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return []
    except (OSError, json.JSONDecodeError):
        return []
    return [item for item in data if isinstance(item, dict) and item.get("id") and item.get("base_url")] if isinstance(data, list) else []


def mask_key(api_key: str) -> str:
    key = (api_key or "").strip()
    if not key:
        return "无密钥"
    if len(key) <= 8:
        return key[:2] + "…" + key[-2:] if len(key) > 4 else "已配置"
    return f"{key[:5]}…{key[-4:]}"


def make_label(base_url: str) -> str:
    parsed = urlparse(base_url)
    host = parsed.netloc or base_url
    path = (parsed.path or "").rstrip("/")
    if path and path not in {"/v1", "/"}:
        return f"{host}{path}"
    return host


def preset_id_for(base_url: str, api_key: str) -> str:
    norm_url = base_url.strip().rstrip("/")
    digest = hashlib.sha256(f"{norm_url}\0{api_key.strip()}".encode("utf-8")).hexdigest()[:12]
    return f"preset_{digest}"


def _public_view(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": str(item["id"]),
        "label": str(item.get("label") or make_label(str(item["base_url"]))),
        "base_url": str(item["base_url"]),
        "key_hint": mask_key(str(item.get("api_key") or "")),
        "updated_at": str(item.get("updated_at") or ""),
    }


def upsert_preset(settings: Settings, base_url: str, api_key: str) -> dict[str, Any] | None:
    norm_url = (base_url or "").strip().rstrip("/")
    key = (api_key or "").strip()
    if not norm_url or not key:
        return None
    pid = preset_id_for(norm_url, key)
    now = utcnow_iso()
    items = [item for item in _read_raw(settings) if str(item.get("id")) != pid]
    entry = {
        "id": pid,
        "label": make_label(norm_url),
        "base_url": norm_url,
        "api_key": key,
        "updated_at": now,
    }
    items.insert(0, entry)
    items = items[:MAX_PRESETS]
    _write_private(_presets_path(settings), items)
    return _public_view(entry)


def list_presets(settings: Settings, *, seed_profiles: dict[str, dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    items = _read_raw(settings)
    if not items and seed_profiles:
        seen: set[str] = set()
        now = utcnow_iso()
        seeded: list[dict[str, Any]] = []
        for prof in seed_profiles.values():
            if not isinstance(prof, dict):
                continue
            if prof.get("provider", "openai_compatible") != "openai_compatible":
                continue
            url = str(prof.get("base_url") or "").strip().rstrip("/")
            key = str(prof.get("api_key") or "").strip()
            if not url or not key:
                continue
            pid = preset_id_for(url, key)
            if pid in seen:
                continue
            seen.add(pid)
            seeded.append({
                "id": pid,
                "label": make_label(url),
                "base_url": url,
                "api_key": key,
                "updated_at": now,
            })
        if seeded:
            items = seeded[:MAX_PRESETS]
            _write_private(_presets_path(settings), items)
    return [_public_view(item) for item in items]


def resolve_preset(settings: Settings, preset_id: str) -> dict[str, Any]:
    pid = (preset_id or "").strip()
    if not pid:
        raise InvalidRequest("preset_id 不能为空")
    for item in _read_raw(settings):
        if str(item.get("id")) == pid:
            return item
    raise InvalidRequest("所选已保存连接不存在或已被删除")


def delete_preset(settings: Settings, preset_id: str) -> dict[str, Any]:
    pid = (preset_id or "").strip()
    items = _read_raw(settings)
    kept = [item for item in items if str(item.get("id")) != pid]
    if len(kept) == len(items):
        raise NotFound("未找到该已保存连接")
    _write_private(_presets_path(settings), kept)
    return {"deleted": pid, "presets": [_public_view(item) for item in kept]}
