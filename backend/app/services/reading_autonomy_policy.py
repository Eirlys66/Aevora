"""列车读书室第四期 B：自主阅读权限策略、允许时段与消费额度上限。

原则：
- 默认关闭（enabled=False），必须由用户显式开启；
- 额度是消费上限（不是必须完成的指标）；
- 模型无权修改策略、开关门或扩大书籍授权；
- 复用 daily_autonomy_config 的夜间静默时段判断，不重复维护两套作息规则。
"""

from __future__ import annotations

import json
import re
import sqlite3
from contextlib import closing, nullcontext
from datetime import datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ..clock import utcnow, utcnow_iso
from ..config import Settings
from ..db import connect, tx
from ..errors import Forbidden, InvalidRequest
from ..ids import new_id
from . import daily_autonomy_config as daily_cfg
from .reading_door import assert_door_open_for_persona, get_door_state_conn

_HHMM_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
DEFAULT_TZ = "Asia/Shanghai"
BOOL_FIELDS = ("enabled", "allow_auto_note", "allow_auto_reply", "allow_daily_mention", "quiet_hours_respect", "allowed_window_enabled")
INT_FIELDS = ("daily_session_limit", "daily_char_limit", "per_session_char_limit")


def default_policy(settings: Settings | None = None, persona_id: str = "") -> dict[str, Any]:
    tz_name = str(getattr(settings, "owner_timezone", "") or DEFAULT_TZ)
    return {
        "persona_id": persona_id,
        "enabled": False,
        "allow_auto_note": True,
        "allow_auto_reply": True,
        "allow_daily_mention": True,
        "quiet_hours_respect": True,
        "allowed_window_enabled": False,
        "allowed_window_start": "08:00",
        "allowed_window_end": "23:00",
        "timezone": tz_name,
        "daily_session_limit": 3,
        "daily_char_limit": 30000,
        "per_session_char_limit": 12000,
        "daily_cost_limit_usd": 0.50,
        "updated_at": None,
    }


def _zone(tz_name: str) -> ZoneInfo:
    try:
        return ZoneInfo(tz_name or DEFAULT_TZ)
    except ZoneInfoNotFoundError:
        return ZoneInfo(DEFAULT_TZ)


def _hhmm_minutes(hhmm: str) -> int:
    h, m = str(hhmm).split(":")
    return int(h) * 60 + int(m)


def _validate_hhmm(value: Any, field: str) -> str:
    txt = str(value or "").strip()
    if not _HHMM_RE.match(txt):
        raise InvalidRequest(f"{field} 必须是 24 小时制 HH:MM")
    return txt


def local_date_str(policy: dict[str, Any], moment: datetime | None = None) -> str:
    dt = (moment or utcnow()).astimezone(_zone(str(policy.get("timezone") or DEFAULT_TZ)))
    return dt.strftime("%Y-%m-%d")


def is_within_allowed_window(policy: dict[str, Any], moment: datetime | None = None) -> bool:
    if not policy.get("allowed_window_enabled"):
        return True
    dt = (moment or utcnow()).astimezone(_zone(str(policy.get("timezone") or DEFAULT_TZ)))
    cur = dt.hour * 60 + dt.minute
    start = _hhmm_minutes(policy.get("allowed_window_start") or "08:00")
    end = _hhmm_minutes(policy.get("allowed_window_end") or "23:00")
    if start == end:
        return True
    if start < end:
        return start <= cur < end
    return cur >= start or cur < end


def get_policy_conn(conn: sqlite3.Connection, settings: Settings, persona_id: str) -> dict[str, Any]:
    base = default_policy(settings, persona_id)
    row = conn.execute("SELECT * FROM reading_autonomy_policies WHERE persona_id = ?", (persona_id,)).fetchone()
    if row is None:
        return base
    d = dict(row)
    for f in BOOL_FIELDS:
        d[f] = bool(d.get(f))
    for f in INT_FIELDS:
        d[f] = max(0, int(d.get(f) or 0))
    d["daily_cost_limit_usd"] = max(0.0, float(d.get("daily_cost_limit_usd") or 0.0))
    return d


def get_policy(settings: Settings, persona_id: str) -> dict[str, Any]:
    with closing(connect(settings.db_path)) as conn:
        return get_policy_conn(conn, settings, persona_id)


def update_policy(settings: Settings, persona_id: str, patch: dict[str, Any]) -> dict[str, Any]:
    now = utcnow_iso()
    with closing(connect(settings.db_path)) as conn, tx(conn):
        p = conn.execute("SELECT id FROM daily_personas WHERE id = ?", (persona_id,)).fetchone()
        if p is None:
            raise InvalidRequest("未找到对应人格")
        cur = get_policy_conn(conn, settings, persona_id)
        for f in BOOL_FIELDS:
            if f in patch and patch[f] is not None:
                cur[f] = bool(patch[f])
        for f in ("allowed_window_start", "allowed_window_end"):
            if f in patch and patch[f] is not None:
                cur[f] = _validate_hhmm(patch[f], f)
        if "timezone" in patch and patch["timezone"] is not None:
            tz_txt = str(patch["timezone"]).strip() or DEFAULT_TZ
            _zone(tz_txt)
            cur["timezone"] = tz_txt
        for f in INT_FIELDS:
            if f in patch and patch[f] is not None:
                val = int(patch[f])
                if val < 0:
                    raise InvalidRequest(f"{f} 不能为负数")
                cur[f] = val
        if "daily_cost_limit_usd" in patch and patch["daily_cost_limit_usd"] is not None:
            cval = float(patch["daily_cost_limit_usd"])
            if cval < 0:
                raise InvalidRequest("daily_cost_limit_usd 不能为负数")
            cur["daily_cost_limit_usd"] = round(cval, 4)
        conn.execute(
            """
            INSERT INTO reading_autonomy_policies
                (persona_id, enabled, allow_auto_note, allow_auto_reply, allow_daily_mention,
                 quiet_hours_respect, allowed_window_enabled, allowed_window_start, allowed_window_end,
                 timezone, daily_session_limit, daily_char_limit, per_session_char_limit, daily_cost_limit_usd, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(persona_id) DO UPDATE SET
                enabled=excluded.enabled, allow_auto_note=excluded.allow_auto_note,
                allow_auto_reply=excluded.allow_auto_reply, allow_daily_mention=excluded.allow_daily_mention,
                quiet_hours_respect=excluded.quiet_hours_respect, allowed_window_enabled=excluded.allowed_window_enabled,
                allowed_window_start=excluded.allowed_window_start, allowed_window_end=excluded.allowed_window_end,
                timezone=excluded.timezone, daily_session_limit=excluded.daily_session_limit,
                daily_char_limit=excluded.daily_char_limit, per_session_char_limit=excluded.per_session_char_limit,
                daily_cost_limit_usd=excluded.daily_cost_limit_usd, updated_at=excluded.updated_at
            """,
            (
                persona_id, int(cur["enabled"]), int(cur["allow_auto_note"]), int(cur["allow_auto_reply"]),
                int(cur["allow_daily_mention"]), int(cur["quiet_hours_respect"]), int(cur["allowed_window_enabled"]),
                cur["allowed_window_start"], cur["allowed_window_end"], cur["timezone"],
                int(cur["daily_session_limit"]), int(cur["daily_char_limit"]),
                int(cur["per_session_char_limit"]), float(cur["daily_cost_limit_usd"]), now,
            ),
        )
        return get_policy_conn(conn, settings, persona_id)


def _compute_usage_today_conn(
    conn: sqlite3.Connection, persona_id: str, today: str, session_key: str = "",
) -> dict[str, Any]:
    rows = conn.execute(
        "SELECT session_key, action_kind, chars_consumed, estimated_cost_usd FROM reading_autonomy_usage "
        "WHERE persona_id = ? AND local_date = ?",
        (persona_id, today),
    ).fetchall()
    session_keys = {str(r["session_key"]) for r in rows if str(r["session_key"] or "")}
    empty_sessions = sum(1 for r in rows if not str(r["session_key"] or ""))
    # P4B-03: 仅实际读取的正文（read_range）计入阅读字数额度，手记/回复/书签不挤占正文额度
    chars_used = sum(int(r["chars_consumed"] or 0) for r in rows if str(r["action_kind"]) == "read_range")
    cost_used = round(sum(float(r["estimated_cost_usd"] or 0.0) for r in rows), 6)
    sess_chars = sum(
        int(r["chars_consumed"] or 0)
        for r in rows
        if session_key and str(r["session_key"]) == session_key and str(r["action_kind"]) == "read_range"
    )
    return {
        "local_date": today,
        "sessions_used": len(session_keys) + empty_sessions,
        "session_is_existing": bool(session_key and session_key in session_keys),
        "chars_used": chars_used,
        "session_chars_used": sess_chars,
        "cost_used_usd": cost_used,
    }


def _evaluate_block_reason(
    conn: sqlite3.Connection, settings: Settings, policy: dict[str, Any],
    usage: dict[str, Any], door: dict[str, Any], moment: datetime,
) -> str:
    if door["is_locked"]:
        return "door_locked"
    if not policy["enabled"]:
        return "policy_disabled"
    if policy["quiet_hours_respect"]:
        d_cfg = daily_cfg.read_config(conn, settings, str(policy["persona_id"]))
        if daily_cfg.is_quiet_hours(d_cfg, moment):
            return "quiet_hours"
    if not is_within_allowed_window(policy, moment):
        return "outside_window"
    if not usage["session_is_existing"] and usage["sessions_used"] >= int(policy["daily_session_limit"]):
        return "daily_session_limit_reached"
    if usage["chars_used"] >= int(policy["daily_char_limit"]):
        return "daily_char_limit_reached"
    return "ok"


def get_quota_status(
    settings: Settings, persona_id: str, *, session_key: str = "", now: datetime | None = None,
) -> dict[str, Any]:
    moment = (now or utcnow()).astimezone(timezone.utc)
    with closing(connect(settings.db_path)) as conn:
        policy = get_policy_conn(conn, settings, persona_id)
        door = get_door_state_conn(conn, persist_expiry=False)
        today = local_date_str(policy, moment)
        usage = _compute_usage_today_conn(conn, persona_id, today, session_key=session_key)
        reason = _evaluate_block_reason(conn, settings, policy, usage, door, moment)
        recent = [
            dict(r) for r in conn.execute(
                "SELECT id, space_id, wake_source, action_kind, chars_consumed, estimated_cost_usd, session_key, created_at "
                "FROM reading_autonomy_usage WHERE persona_id = ? AND local_date = ? ORDER BY created_at DESC LIMIT 20",
                (persona_id, today),
            ).fetchall()
        ]
        spaces = [
            {
                **dict(r),
                "free_reading_enabled": bool(r["free_reading_enabled"]),
                "allow_ahead": bool(r["allow_ahead"]),
                "allow_auto_note": bool(r["allow_auto_note"]),
                "allow_auto_reply": bool(r["allow_auto_reply"]),
            }
            for r in conn.execute(
                """
                SELECT s.id AS space_id, s.book_id, b.title, s.boundary_mode, s.allow_ahead,
                       s.free_reading_enabled, s.allow_auto_note, s.allow_auto_reply, s.persona_reading_state
                FROM reading_spaces s
                JOIN reading_books b ON b.id = s.book_id
                WHERE s.persona_id = ? AND s.space_kind IN ('coread','persona_own') AND s.status = 'active'
                  AND s.persona_access_allowed = 1 AND b.deleted_at IS NULL
                ORDER BY s.updated_at DESC
                """,
                (persona_id,),
            ).fetchall()
        ]
    return {
        "policy": policy,
        "door": door,
        "allowed_now": reason == "ok",
        "block_reason": reason,
        "usage_today": {
            **usage,
            "daily_session_limit": policy["daily_session_limit"],
            "daily_char_limit": policy["daily_char_limit"],
            "per_session_char_limit": policy["per_session_char_limit"],
            "daily_cost_limit_usd": policy["daily_cost_limit_usd"],
            "cost_limit_active": False,
            "remaining_chars": max(0, policy["daily_char_limit"] - usage["chars_used"]),
        },
        "recent_records": recent,
        "eligible_spaces": spaces,
    }


def enforce_autonomous_tool_access(
    settings: Settings,
    persona_id: str,
    *,
    space_id: str | None,
    action_kind: str,
    autonomy_ctx: dict[str, Any] | None,
    now: datetime | None = None,
    connection: sqlite3.Connection | None = None,
) -> dict[str, Any]:
    """在自然/预约自主唤醒回合内执行权限、时段与额度上限检查；普通对话不额外拦截。"""
    if not autonomy_ctx or not autonomy_ctx.get("is_autonomous_wake"):
        return {"enforced": False}
    moment = (now or utcnow()).astimezone(timezone.utc)
    sess_key = str(autonomy_ctx.get("session_key") or "")
    # 需要在写入时复核的调用方传入本次事务的连接，仍由调用方负责关闭。
    with (nullcontext(connection) if connection is not None else closing(connect(settings.db_path))) as conn:
        door = assert_door_open_for_persona(conn)
        policy = get_policy_conn(conn, settings, persona_id)
        if not policy["enabled"]:
            raise Forbidden("主人尚未开启自主阅读许可")
        if policy["quiet_hours_respect"]:
            d_cfg = daily_cfg.read_config(conn, settings, persona_id)
            if daily_cfg.is_quiet_hours(d_cfg, moment):
                raise Forbidden("当前处于静默时段，暂不进行自主阅读")
        if not is_within_allowed_window(policy, moment):
            raise Forbidden("当前不在允许的自主阅读时段内")

        if space_id:
            sp = conn.execute(
                "SELECT s.status, s.persona_access_allowed, s.free_reading_enabled, s.allow_auto_note, s.allow_auto_reply, b.deleted_at "
                "FROM reading_spaces s JOIN reading_books b ON b.id = s.book_id WHERE s.id = ? AND s.persona_id = ?",
                (space_id, persona_id),
            ).fetchone()
            if sp is None or sp["deleted_at"] is not None or sp["status"] != "active" or not sp["persona_access_allowed"]:
                raise Forbidden("没有该共读空间的访问权限")
            if not sp["free_reading_enabled"]:
                raise Forbidden("这本书尚未开启自由阅读许可")
            if action_kind == "write_note" and (not policy["allow_auto_reply"] or not sp["allow_auto_reply"]):
                raise Forbidden("当前未开启主动回复留言许可")
            if action_kind in ("create_highlight", "write_journal", "leave_bookmark", "add_memorial_item") and (not policy["allow_auto_note"] or not sp["allow_auto_note"]):
                raise Forbidden("当前未开启主动批注或手记许可")

        today = local_date_str(policy, moment)
        usage = _compute_usage_today_conn(conn, persona_id, today, session_key=sess_key)
        reason = _evaluate_block_reason(conn, settings, policy, usage, door, moment)
        if action_kind == "set_willingness":
            return {"enforced": True, "remaining_chars": 0, "session_key": sess_key, "wake_source": str(autonomy_ctx.get("source") or "natural")}
        if reason == "daily_session_limit_reached":
            raise Forbidden("今日自主阅读次数已达上限，可先记为待办下次再继续")
        rem_daily = max(0, int(policy["daily_char_limit"]) - usage["chars_used"])
        rem_sess = max(0, int(policy["per_session_char_limit"]) - usage["session_chars_used"])
        if action_kind == "read_range" and (rem_daily <= 0 or rem_sess <= 0):
            raise Forbidden("今日或本轮自主阅读字数已达上限，可先记为待办下次再继续")
        return {
            "enforced": True,
            "remaining_chars": min(rem_daily, rem_sess),
            "session_key": sess_key,
            "wake_source": str(autonomy_ctx.get("source") or "natural"),
        }


def record_autonomous_usage(
    settings: Settings,
    persona_id: str,
    *,
    space_id: str | None,
    action_kind: str,
    chars_consumed: int,
    autonomy_ctx: dict[str, Any] | None,
    estimated_cost_usd: float = 0.0,
    detail: dict[str, Any] | None = None,
    now: datetime | None = None,
) -> None:
    if not autonomy_ctx or not autonomy_ctx.get("is_autonomous_wake"):
        return
    moment = (now or utcnow()).astimezone(timezone.utc)
    with closing(connect(settings.db_path)) as conn, tx(conn):
        policy = get_policy_conn(conn, settings, persona_id)
        today = local_date_str(policy, moment)
        conn.execute(
            """
            INSERT INTO reading_autonomy_usage
                (id, persona_id, local_date, space_id, wake_source, action_kind,
                 chars_consumed, estimated_cost_usd, session_key, detail_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                new_id("rau"),
                persona_id,
                today,
                space_id or None,
                str(autonomy_ctx.get("source") or "natural"),
                action_kind,
                max(0, int(chars_consumed)),
                max(0.0, float(estimated_cost_usd)),
                str(autonomy_ctx.get("session_key") or ""),
                json.dumps(detail or {}, ensure_ascii=False),
                utcnow_iso(),
            ),
        )
