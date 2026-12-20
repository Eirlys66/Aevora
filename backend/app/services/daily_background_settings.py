"""日常后台活动开关；数据库覆盖启动默认值，API 与 Worker 逐轮读取。"""
from __future__ import annotations

import json

from ..clock import utcnow_iso
from ..config import Settings
from ..db import connect, tx
from ..errors import InvalidRequest

META_KEY = "daily_background_settings"
KEYS = frozenset({"nightly_consolidation_enabled", "cognition_review_enabled", "cognition_introspect_enabled"})


def read(conn, settings: Settings) -> dict[str, bool]:
    result = {
        "nightly_consolidation_enabled": settings.nightly_consolidation_enabled,
        "cognition_review_enabled": settings.cognition_review_enabled,
        "cognition_introspect_enabled": False,
    }
    row = conn.execute("SELECT value FROM meta WHERE key=?", (META_KEY,)).fetchone()
    try:
        saved = json.loads(row["value"]) if row else {}
    except (TypeError, ValueError):
        saved = {}
    if isinstance(saved, dict):
        result.update({key: saved[key] for key in KEYS if isinstance(saved.get(key), bool)})
    return result


def scheduler_status(conn, settings):
    from . import daily_autonomy_config
    return {**read(conn, settings), "wake_active": settings.autonomous_wake_enabled or daily_autonomy_config.any_natural(conn, settings)}


def get(settings: Settings, *, include_scheduler=False) -> dict[str, bool]:
    conn = connect(settings.db_path)
    try:
        return scheduler_status(conn, settings) if include_scheduler else read(conn, settings)
    finally:
        conn.close()


def update(settings: Settings, patch: dict) -> dict[str, bool]:
    if patch.keys() - KEYS or any(not isinstance(value, bool) for value in patch.values()):
        raise InvalidRequest("后台活动设置只接受合法开关的布尔值")
    conn = connect(settings.db_path)
    try:
        # Read/merge/write under the same lock so updates to separate switches survive.
        with tx(conn):
            current = read(conn, settings)
            current.update(patch)
            conn.execute(
                "INSERT INTO meta(key,value,updated_at) VALUES(?,?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at",
                (META_KEY, json.dumps(current), utcnow_iso()),
            )
            return current
    finally:
        conn.close()
