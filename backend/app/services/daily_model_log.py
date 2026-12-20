"""模型原始输出留痕：按天目录、原子写盘、按保留天数清理。

为什么单独模块：留痕不参与业务判定，写盘失败必须静默降级；也不该把
文件 I/O 塞进已承担整理流程的 daily_distillation。清理属于后台维护，
跟召回索引、夜间巩固一样由 worker 常驻线程负责。

三条边界：只记事实不记凭据；失败不影响主流程；清理只动自己的日期目录。
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
import json
import logging
import os
from pathlib import Path
import re
import shutil
from typing import Any

from ..config import Settings

log = logging.getLogger(__name__)

# 只认自己生成的日期目录名，避免把旁边的东西当垃圾清掉。
DAY_DIR_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_SAFE_RE = re.compile(r"[^A-Za-z0-9_.-]+")

#: 适配器的固定错误模板：只从这里取 HTTP 状态码，其余文字一律不落盘。
_ERROR_HTTP_RE = re.compile(r"(?:模型服务|向量模型|重排模型)返回 HTTP ([1-5][0-9]{2})")


def error_text(exc: BaseException) -> str:
    """异常留痕的白名单文本：类型名，外加固定模板里的 HTTP 状态码。

    审查 AF-R01：异常原文可能夹带网址、响应体或凭据，而留痕是持久化的，
    所以只保留可枚举的部分；需要细分原因时由调用方传自己的短码。
    """
    name = type(exc).__name__
    match = _ERROR_HTTP_RE.fullmatch(str(exc or ""))
    return f"{name} HTTP {match[1]}" if match else name


def _logs_root(settings: Settings) -> Path:
    return Path(settings.root) / "data" / "model_logs"


def _safe(value: Any, fallback: str = "na", limit: int = 64) -> str:
    text = _SAFE_RE.sub("_", str(value or "")).strip("_")[:limit]
    return text or fallback


def _write_atomic(path: Path, text: str) -> None:
    """临时文件 + fsync + 原子改名；不留半截文件。"""
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(text)
        fh.flush()
        os.fsync(fh.fileno())
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def record(
    settings: Settings,
    *,
    kind: str,
    status: str,
    batch_id: str = "",
    persona_id: str = "",
    conversation_id: str = "",
    model: str = "",
    request_chars: int = 0,
    response_chars: int = 0,
    duration_ms: int = 0,
    usage: dict | None = None,
    raw_content: str = "",
    error: str = "",
    trace: str = "",
    extra: dict | None = None,
) -> Path | None:
    """落一份模型交互记录；任何失败都只告警，不影响调用方。"""
    if not getattr(settings, "model_log_enabled", True):
        return None
    try:
        now = datetime.now(timezone.utc)
        folder = _logs_root(settings) / now.strftime("%Y-%m-%d")
        folder.mkdir(parents=True, exist_ok=True)
        os.chmod(folder, 0o700)

        limit = int(getattr(settings, "model_log_max_chars", 400_000) or 400_000)
        body = str(raw_content or "")
        truncated = len(body) > limit
        if truncated:
            head = int(limit * 0.7)
            tail = limit - head
            body = body[:head] + "\n...<truncated>...\n" + body[-tail:]

        entry: dict[str, Any] = {
            "ts": now.isoformat().replace("+00:00", "Z"),
            "kind": kind,
            "status": status,
            "trace": trace,
            "batch_id": batch_id,
            "persona_id": persona_id,
            "conversation_id": conversation_id,
            "model": model,
            "request_chars": int(request_chars or 0),
            "response_chars": int(response_chars or 0),
            "duration_ms": int(duration_ms or 0),
            "usage": usage or {},
            "truncated": truncated,
            "error": str(error or "")[:200],
            "content": body,
        }
        if extra:
            entry["extra"] = extra

        name = "__".join([
            now.strftime("%H%M%S"),
            _safe(status),
            _safe(batch_id),
            _safe(trace, fallback="trace", limit=12),
        ]) + ".json"
        path = folder / name
        _write_atomic(path, json.dumps(entry, ensure_ascii=False, indent=2) + "\n")
        return path
    except Exception:  # noqa: BLE001 - 留痕不得影响整理
        log.warning("模型输出留痕写入失败（本次整理继续）", exc_info=True)
        return None


def cleanup(
    settings: Settings,
    *,
    retention_days: int | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """删除超过保留天数的日期目录；只在 model_logs 根下活动。"""
    days = int(
        retention_days
        if retention_days is not None
        else getattr(settings, "model_log_retention_days", 7)
        or 0
    )
    root = _logs_root(settings)
    summary: dict[str, Any] = {
        "root": str(root),
        "retention_days": days,
        "removed": [],
        "kept": [],
        "failed": [],
    }
    if days <= 0:
        summary["skipped"] = "disabled"
        return summary
    if not root.is_dir():
        summary["skipped"] = "no_dir"
        return summary

    base = now or datetime.now(timezone.utc)
    cutoff = (base - timedelta(days=days)).date()
    for child in sorted(root.iterdir()):
        if not DAY_DIR_RE.match(child.name):
            continue
        if child.is_symlink() or not child.is_dir():
            continue
        try:
            day = date.fromisoformat(child.name)
        except ValueError:
            continue
        if day >= cutoff:
            summary["kept"].append(child.name)
            continue
        try:
            shutil.rmtree(child)
            summary["removed"].append(child.name)
        except OSError:
            summary["failed"].append(child.name)
            log.warning("模型输出留痕目录清理失败：%s", child, exc_info=True)
    return summary
