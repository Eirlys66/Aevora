"""自主唤醒人格配置与额度。"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import re
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ..clock import utcnow_iso
from ..config import Settings
from ..db import connect, tx
from ..errors import InvalidRequest

META_KEY = "autonomy_wake_settings"

# 新人格默认值
COOLDOWN_MINUTES = 120
SCHEDULED_WAKE_LIMIT = 20
NATURAL_WAKE_LIMIT = 5
NATURAL_CHECK_INTERVAL_MINUTES = 15
NATURAL_WAKE_PROBABILITY = 0.20

DEFAULT_QUIET_ENABLED = True
DEFAULT_QUIET_START = "23:00"
DEFAULT_QUIET_END = "08:00"
DEFAULT_TIMEZONE = "Asia/Shanghai"

_HHMM_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")


def _validate_hhmm(value: Any, *, field: str) -> str:
    text = str(value or "").strip()
    if not _HHMM_RE.match(text):
        raise InvalidRequest(f"{field} 必须是 24 小时制 HH:MM，例如 23:00 或 08:00")
    return text


def _minutes(hhmm: str) -> int:
    hour, minute = hhmm.split(":")
    return int(hour) * 60 + int(minute)


def _zone(tz_name: str) -> ZoneInfo:
    try:
        return ZoneInfo(tz_name or DEFAULT_TIMEZONE)
    except ZoneInfoNotFoundError:
        return ZoneInfo(DEFAULT_TIMEZONE)


def default_config(settings: Settings | None = None) -> dict[str, Any]:
    tz_name = str(getattr(settings, "owner_timezone", "") or DEFAULT_TIMEZONE)
    return {
        "quiet_hours_enabled": DEFAULT_QUIET_ENABLED,
        "quiet_start": DEFAULT_QUIET_START,
        "quiet_end": DEFAULT_QUIET_END,
        "timezone": tz_name,
        "cooldown_minutes": COOLDOWN_MINUTES,
        "scheduled_wake_limit": SCHEDULED_WAKE_LIMIT,
        "natural_wake_limit": NATURAL_WAKE_LIMIT,
        "natural_check_interval_minutes": NATURAL_CHECK_INTERVAL_MINUTES,
        "natural_wake_probability": NATURAL_WAKE_PROBABILITY,
    }


def _legacy_config(conn, settings) -> dict[str, Any]:
    base = default_config(settings)
    row = conn.execute("SELECT value FROM meta WHERE key=?", (META_KEY,)).fetchone()
    if row is None or not row["value"]:
        return base
    try:
        saved = json.loads(row["value"])
    except (ValueError, TypeError):
        return base
    if not isinstance(saved, dict):
        return base
    if isinstance(saved.get("quiet_hours_enabled"), bool):
        base["quiet_hours_enabled"] = saved["quiet_hours_enabled"]
    if isinstance(saved.get("quiet_start"), str) and _HHMM_RE.match(saved["quiet_start"]):
        base["quiet_start"] = saved["quiet_start"]
    if isinstance(saved.get("quiet_end"), str) and _HHMM_RE.match(saved["quiet_end"]):
        base["quiet_end"] = saved["quiet_end"]
    if isinstance(saved.get("timezone"), str) and saved["timezone"].strip():
        try:
            ZoneInfo(saved["timezone"].strip())
            base["timezone"] = saved["timezone"].strip()
        except ZoneInfoNotFoundError:
            pass
    return base


PREFIX = "persona_wake:"


def _save(conn, pid, cfg):
    conn.execute(
        "INSERT INTO meta(key,value,updated_at) VALUES(?,?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
        (PREFIX + pid, json.dumps(cfg), utcnow_iso()),
    )


def initialize_persona(conn, settings, pid):
    _save(conn, pid, {**default_config(settings), "natural_wake_enabled": False})


def _legacy_enabled(conn, settings):
    row = conn.execute("SELECT value FROM meta WHERE key='daily_background_settings'").fetchone()
    try:
        saved = json.loads(row["value"]) if row else {}
    except (TypeError, ValueError):
        saved = {}
    enabled = saved.get("natural_wake_enabled") if isinstance(saved, dict) else None
    return enabled if isinstance(enabled, bool) else bool(getattr(settings, "autonomous_wake_enabled", False))


def inherit_existing(settings):
    """Freeze pre-upgrade defaults once. New personas have an explicit row from creation."""
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            missing = conn.execute(
                "SELECT id FROM daily_personas WHERE NOT EXISTS "
                "(SELECT 1 FROM meta WHERE key=? || daily_personas.id)", (PREFIX,)
            ).fetchall()
            if missing:
                cfg = _legacy_config(conn, settings)
                cfg["natural_wake_enabled"] = _legacy_enabled(conn, settings)
                for row in missing:
                    _save(conn, row["id"], cfg)
    finally:
        conn.close()


def read_config(conn, settings, persona_id):
    row = conn.execute("SELECT value FROM meta WHERE key=?", (PREFIX + persona_id,)).fetchone()
    if row is None:
        # Worker may start before API on upgrade.
        return {**_legacy_config(conn, settings), "natural_wake_enabled": _legacy_enabled(conn, settings)}
    return json.loads(row["value"])


def any_natural(conn, settings):
    return any(read_config(conn, settings, r["id"])["natural_wake_enabled"]
               for r in conn.execute("SELECT id FROM daily_personas WHERE status='active'"))


def list_configs(settings):
    conn = connect(settings.db_path)
    try:
        return [{**read_config(conn, settings, row["id"]), "persona_id": row["id"], "label": row["label"]}
                for row in conn.execute("SELECT id,label FROM daily_personas WHERE status='active' ORDER BY created_at,id")]
    finally:
        conn.close()


def update_config(settings, persona_id, data):
    if not data or None in data.values():
        raise InvalidRequest("请提供有效的唤醒设置")
    for key in ("quiet_start", "quiet_end"):
        if key in data:
            data[key] = _validate_hhmm(data[key], field=key)
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            row = conn.execute("SELECT label FROM daily_personas WHERE id=? AND status='active'", (persona_id,)).fetchone()
            if not row:
                raise InvalidRequest("人格不存在或已归档")
            cfg = read_config(conn, settings, persona_id)
            cfg.update(data)
            _save(conn, persona_id, cfg)
            return {**cfg, "persona_id": persona_id, "label": row["label"]}
    finally:
        conn.close()


def local_date_str(cfg: dict[str, Any], now: datetime) -> str:
    tz = _zone(str(cfg.get("timezone") or DEFAULT_TIMEZONE))
    return now.astimezone(tz).strftime("%Y-%m-%d")


def is_quiet_hours(cfg: dict[str, Any], now: datetime) -> bool:
    if not cfg.get("quiet_hours_enabled", True):
        return False
    start_m = _minutes(str(cfg.get("quiet_start") or DEFAULT_QUIET_START))
    end_m = _minutes(str(cfg.get("quiet_end") or DEFAULT_QUIET_END))
    if start_m == end_m:
        return False
    tz = _zone(str(cfg.get("timezone") or DEFAULT_TIMEZONE))
    local_now = now.astimezone(tz)
    cur_m = local_now.hour * 60 + local_now.minute
    if start_m < end_m:
        return start_m <= cur_m < end_m
    # 跨午夜（例如 23:00 - 08:00）
    return cur_m >= start_m or cur_m < end_m


def wake_quota(conn, settings=None, persona_id: str = "", *, now=None) -> dict[str, Any]:
    """今日唤醒额度（按来源拆分）：scheduled=预约自唤醒，natural=系统自然唤醒。"""
    cfg = read_config(conn, settings, persona_id)
    moment = now or datetime.now(timezone.utc)
    today = local_date_str(cfg, moment)
    scheduled_limit = int(cfg["scheduled_wake_limit"])
    natural_limit = int(cfg["natural_wake_limit"])
    scheduled_used = 0
    natural_used = 0
    if persona_id:
        row = conn.execute(
            "SELECT daily_wake_date, daily_scheduled_count, daily_natural_count "
            "FROM daily_autonomous_state WHERE persona_id=?",
            (persona_id,),
        ).fetchone()
        if row is not None and row["daily_wake_date"] == today:
            scheduled_used = int(row["daily_scheduled_count"] or 0)
            natural_used = int(row["daily_natural_count"] or 0)
    return {
        "date": today,
        "scheduled_used": scheduled_used,
        "scheduled_limit": scheduled_limit,
        "scheduled_remaining": max(0, scheduled_limit - scheduled_used),
        "natural_used": natural_used,
        "natural_limit": natural_limit,
        "natural_remaining": max(0, natural_limit - natural_used),
    }
