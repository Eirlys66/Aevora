"""统一时间工具。

约定：数据库内一律存 UTC ISO-8601（秒精度，带 Z 后缀）；
只在"用户自然日"判定时才切到所有者时区。
"""

from __future__ import annotations

from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso_utc(value: datetime) -> str:
    """Canonical database timestamp: UTC, seconds, Z. Legacy naive values are UTC."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def utcnow_iso() -> str:
    return iso_utc(utcnow())


def to_local(value: str, tz_name: str) -> datetime:
    """把库里的 UTC 字符串转成指定时区的时间。"""
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(ZoneInfo(tz_name))


def local_day(value: str | None, tz_name: str) -> date:
    """取某个 UTC 时刻在所有者时区下的自然日。

    value 为 None 时取"当前"。
    """
    if value is None:
        dt = utcnow()
    else:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(ZoneInfo(tz_name)).date()


def local_today(tz_name: str) -> date:
    return utcnow().astimezone(ZoneInfo(tz_name)).date()
