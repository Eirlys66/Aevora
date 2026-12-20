"""自主自唤醒预约管理：支持单次（上限1）、每天（上限2）、每周（上限3），按 persona_id 隔离。

本模块只负责预约 CRUD、限额校验与下一次触发时间计算；
实际到期触发由第二阶段 Worker 调度器消费 ``daily_self_wakeups`` 表完成。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import re
import sqlite3
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ..clock import utcnow, utcnow_iso
from ..config import Settings
from ..db import connect, tx
from ..errors import Conflict, InvalidRequest, NotFound
from ..ids import new_id
from . import daily_conversations
from . import daily_autonomy_config as cfg_mod

REPEAT_KINDS = frozenset({"once", "daily", "weekly"})
ACTIVE_LIMITS: dict[str, int] = {
    "once": 1,
    "daily": 2,
    "weekly": 3,
}
MAX_REASON_CHARS = 500
MAX_DELAY_MINUTES = 43200  # 30 天
MAX_LIST_LIMIT = 50
_HHMM_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")


def _iso_utc(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _zone(tz_name: str) -> ZoneInfo:
    try:
        return ZoneInfo(tz_name or "UTC")
    except ZoneInfoNotFoundError:
        return ZoneInfo("UTC")


def _parse_instant(value: str) -> datetime:
    text = str(value or "").strip()
    if not text:
        raise InvalidRequest("唤醒时间不能为空")
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        raise InvalidRequest("唤醒时间必须是带时区的 ISO 格式，例如 2026-12-06T21:00:00+08:00") from None
    if parsed.tzinfo is None:
        raise InvalidRequest("唤醒时间必须包含时区信息（如 +08:00 或 Z）")
    return parsed.astimezone(timezone.utc)


def _parse_local_time(value: str) -> tuple[int, int, str]:
    text = str(value or "").strip()
    match = _HHMM_RE.match(text)
    if not match:
        raise InvalidRequest("local_time 必须是 24 小时制 HH:MM，例如 09:00 或 21:30")
    hour, minute = int(match.group(1)), int(match.group(2))
    return hour, minute, f"{hour:02d}:{minute:02d}"


def compute_next_wake_at(
    repeat_kind: str,
    *,
    now: datetime,
    tz_name: str,
    local_time: str,
    weekday: int | None = None,
) -> datetime:
    """计算 daily / weekly 预约在 ``now`` 之后的下一次 UTC 触发时刻。"""
    hour, minute, _ = _parse_local_time(local_time)
    tz = _zone(tz_name)
    local_now = now.astimezone(tz)
    candidate = local_now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if repeat_kind == "daily":
        if candidate <= local_now:
            candidate += timedelta(days=1)
        return candidate.astimezone(timezone.utc)
    if repeat_kind == "weekly":
        if weekday is None or isinstance(weekday, bool) or not isinstance(weekday, int) or not (0 <= weekday <= 6):
            raise InvalidRequest("weekly 预约必须提供 weekday（0=周一 .. 6=周日）")
        days_ahead = (weekday - local_now.weekday()) % 7
        candidate += timedelta(days=days_ahead)
        if candidate <= local_now:
            candidate += timedelta(days=7)
        return candidate.astimezone(timezone.utc)
    raise InvalidRequest("不支持的循环类型")


def _require_persona(conn: sqlite3.Connection, persona_id: str) -> None:
    row = conn.execute(
        "SELECT 1 FROM daily_personas WHERE id=? AND status='active'",
        (persona_id,),
    ).fetchone()
    if row is None:
        raise NotFound("人格不存在或已不可用")


def _emit(
    conn: sqlite3.Connection,
    conversation_id: str,
    turn_id: str,
    event_type: str,
    payload: dict[str, Any],
) -> None:
    if conversation_id:
        daily_conversations._event(conn, conversation_id, turn_id or None, event_type, payload)


def _quota_notice(
    conn: sqlite3.Connection,
    settings: Settings,
    persona_id: str,
    target: datetime,
    moment: datetime,
) -> str | None:
    """预约落在本日但当日自唤醒额度已用满时，生成附在工具返回里的提示文本。

    背景：worker 每 60 秒扫一次，额度用满时 check_eligibility 静默 skip，
    预约会无声饿死到次日；这里把"今天触发不了"提前告知模型，引导改约。
    """
    cfg = cfg_mod.read_config(conn, settings, persona_id)
    row = conn.execute(
        "SELECT daily_wake_date, daily_scheduled_count FROM daily_autonomous_state WHERE persona_id=?",
        (persona_id,),
    ).fetchone()
    tz = _zone(str(cfg.get("timezone") or "UTC"))
    today = moment.astimezone(tz).strftime("%Y-%m-%d")
    wake_day = target.astimezone(tz).strftime("%Y-%m-%d")
    count = int(row["daily_scheduled_count"] or 0) if row is not None and row["daily_wake_date"] == today else 0
    limit = int(cfg["scheduled_wake_limit"])
    if wake_day != today or count < limit:
        return None
    text = f"提醒：今日自唤醒额度已用满（{count}/{limit}），这条预约今天不会被触发，明天额度重置后会自动执行"
    if cfg.get("quiet_hours_enabled"):
        text += f"（安静时段 {cfg['quiet_start']}-{cfg['quiet_end']} 结束前不派发）"
    text += "；也可以取消这条后改约明天。"
    return text


def _view(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "persona_id": row["persona_id"],
        "conversation_id": row["conversation_id"],
        "source_turn_id": row["source_turn_id"],
        "todo_id": row["todo_id"],
        "repeat_kind": row["repeat_kind"],
        "reason": row["reason"],
        "timezone": row["timezone"],
        "local_time": row["local_time"],
        "weekday": row["weekday"],
        "next_wake_at": row["next_wake_at"],
        "status": row["status"],
        "trigger_count": int(row["trigger_count"] or 0),
        "last_triggered_at": row["last_triggered_at"],
        "last_triggered_turn_id": row["last_triggered_turn_id"],
        "cancelled_at": row["cancelled_at"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def schedule_self_wakeup(
    settings: Settings,
    persona_id: str,
    *,
    reason: str,
    repeat_kind: str = "once",
    wake_at: str | None = None,
    delay_minutes: int | None = None,
    local_time: str | None = None,
    weekday: int | None = None,
    todo_id: str | None = None,
    conversation_id: str = "",
    turn_id: str = "",
    idempotency_key: str = "",
    now: datetime | None = None,
) -> dict[str, Any]:
    kind = str(repeat_kind or "once").strip()
    if kind not in REPEAT_KINDS:
        raise InvalidRequest("repeat_kind 只能是 once、daily 或 weekly")
    reason_text = str(reason or "").strip()
    if not reason_text:
        raise InvalidRequest("自唤醒原因不能为空")
    if len(reason_text) > MAX_REASON_CHARS:
        raise InvalidRequest(f"自唤醒原因 {len(reason_text)} 字超过 {MAX_REASON_CHARS} 字上限")

    moment = now.astimezone(timezone.utc) if now is not None else utcnow()
    tz_name = str(getattr(settings, "owner_timezone", "UTC") or "UTC")
    stored_local_time: str | None = None
    stored_weekday: int | None = None

    if kind == "once":
        has_wake = wake_at not in (None, "")
        has_delay = delay_minutes is not None
        if has_wake == has_delay:
            raise InvalidRequest("单次自唤醒必须在 wake_at 与 delay_minutes 中二选一")
        if local_time not in (None, "") or weekday is not None:
            raise InvalidRequest("单次自唤醒不需要 local_time 或 weekday")
        if has_wake:
            target = _parse_instant(str(wake_at))
            if target <= moment:
                raise InvalidRequest("唤醒时间必须晚于当前时间")
        else:
            if isinstance(delay_minutes, bool) or not isinstance(delay_minutes, int) or not (1 <= delay_minutes <= MAX_DELAY_MINUTES):
                raise InvalidRequest(f"delay_minutes 必须是 1 到 {MAX_DELAY_MINUTES} 之间的整数")
            target = moment + timedelta(minutes=delay_minutes)
        next_wake_iso = _iso_utc(target)
        schedule_sig = f"once:{wake_at or delay_minutes}"
    else:
        if wake_at not in (None, "") or delay_minutes is not None:
            raise InvalidRequest("循环自唤醒请使用 local_time（weekly 另配 weekday），不要传 wake_at 或 delay_minutes")
        if not local_time:
            raise InvalidRequest("循环自唤醒必须提供 local_time（HH:MM）")
        _, _, stored_local_time = _parse_local_time(local_time)
        if kind == "daily":
            if weekday is not None:
                raise InvalidRequest("daily 自唤醒不需要 weekday")
            target = compute_next_wake_at("daily", now=moment, tz_name=tz_name, local_time=stored_local_time)
            schedule_sig = f"daily:{stored_local_time}"
        else:
            if weekday is None or isinstance(weekday, bool) or not isinstance(weekday, int) or not (0 <= weekday <= 6):
                raise InvalidRequest("weekly 自唤醒必须提供 weekday（0=周一 .. 6=周日）")
            stored_weekday = weekday
            target = compute_next_wake_at("weekly", now=moment, tz_name=tz_name, local_time=stored_local_time, weekday=stored_weekday)
            schedule_sig = f"weekly:{stored_weekday}:{stored_local_time}"
        next_wake_iso = _iso_utc(target)

    clean_todo_id = str(todo_id or "").strip() or None
    key = str(idempotency_key or "").strip()
    if not key:
        if turn_id:
            raw = f"{schedule_sig}\0{reason_text}\0{clean_todo_id or ''}"
            key = f"{turn_id}:{hashlib.sha256(raw.encode('utf-8')).hexdigest()[:16]}"
        else:
            key = new_id("idem")

    conn = connect(settings.db_path)
    try:
        _require_persona(conn, persona_id)
        existing = conn.execute(
            "SELECT * FROM daily_self_wakeups WHERE persona_id=? AND idempotency_key=?",
            (persona_id, key),
        ).fetchone()
        if existing is not None:
            return {**_view(existing), "already_saved": True, "quota": cfg_mod.wake_quota(conn, settings, persona_id, now=moment)}

        with tx(conn):
            existing = conn.execute(
                "SELECT * FROM daily_self_wakeups WHERE persona_id=? AND idempotency_key=?",
                (persona_id, key),
            ).fetchone()
            if existing is not None:
                return {**_view(existing), "already_saved": True, "quota": cfg_mod.wake_quota(conn, settings, persona_id, now=moment)}

            if clean_todo_id is not None:
                todo_row = conn.execute(
                    "SELECT 1 FROM daily_todos WHERE id=? AND persona_id=? AND status!='deleted'",
                    (clean_todo_id, persona_id),
                ).fetchone()
                if todo_row is None:
                    raise NotFound("关联的待办不存在")

            active_count = int(conn.execute(
                "SELECT COUNT(*) FROM daily_self_wakeups WHERE persona_id=? AND repeat_kind=? AND status='scheduled'",
                (persona_id, kind),
            ).fetchone()[0])
            limit = ACTIVE_LIMITS[kind]
            if active_count >= limit:
                if kind == "once":
                    raise Conflict("当前已有未触发的单次自唤醒，须等本次叫醒或先取消后再设下一次")
                label = "每天" if kind == "daily" else "每周"
                raise Conflict(f"{label}自唤醒最多同时保留 {limit} 条，请先取消旧预约再新增")

            wakeup_id = new_id("wake")
            stamp = _iso_utc(moment) if now is not None else utcnow_iso()
            conn.execute(
                "INSERT INTO daily_self_wakeups "
                "(id,persona_id,conversation_id,source_turn_id,todo_id,repeat_kind,reason,"
                "timezone,local_time,weekday,next_wake_at,status,idempotency_key,created_at,updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,'scheduled',?,?,?)",
                (wakeup_id, persona_id, conversation_id or None, turn_id or None,
                 clean_todo_id, kind, reason_text, tz_name, stored_local_time,
                 stored_weekday, next_wake_iso, key, stamp, stamp),
            )
            _emit(conn, conversation_id, turn_id, "daily.autonomy.wakeup_scheduled", {
                "persona_id": persona_id,
                "wakeup_id": wakeup_id,
                "repeat_kind": kind,
                "next_wake_at": next_wake_iso,
                "todo_id": clean_todo_id,
                "turn_id": turn_id or None,
            })
            row = conn.execute("SELECT * FROM daily_self_wakeups WHERE id=?", (wakeup_id,)).fetchone()
            view = _view(row)
            view["quota"] = cfg_mod.wake_quota(conn, settings, persona_id, now=moment)
            notice = _quota_notice(conn, settings, persona_id, target, moment)
            if notice:
                view["quota_notice"] = notice
            return view
    finally:
        conn.close()


def list_self_wakeups(
    settings: Settings,
    persona_id: str,
    *,
    include_inactive: bool = False,
    limit: int = 20,
    offset: int = 0,
) -> dict[str, Any]:
    capped_limit = max(1, min(int(limit), MAX_LIST_LIMIT))
    capped_offset = max(0, int(offset))
    statuses = ("scheduled", "triggered", "cancelled") if include_inactive else ("scheduled",)
    placeholders = ",".join("?" for _ in statuses)
    conn = connect(settings.db_path)
    try:
        _require_persona(conn, persona_id)
        rows = conn.execute(
            f"SELECT * FROM daily_self_wakeups WHERE persona_id=? AND status IN ({placeholders}) "
            "ORDER BY next_wake_at ASC, id ASC LIMIT ? OFFSET ?",
            (persona_id, *statuses, capped_limit, capped_offset),
        ).fetchall()
        total = conn.execute(
            f"SELECT COUNT(*) FROM daily_self_wakeups WHERE persona_id=? AND status IN ({placeholders})",
            (persona_id, *statuses),
        ).fetchone()[0]
        return {
            "items": [_view(r) for r in rows],
            "total": int(total),
            "limit": capped_limit,
            "offset": capped_offset,
            "limits": dict(ACTIVE_LIMITS),
            "quota": cfg_mod.wake_quota(conn, settings, persona_id),
        }
    finally:
        conn.close()


def cancel_self_wakeup(
    settings: Settings,
    persona_id: str,
    wakeup_id: str,
    *,
    conversation_id: str = "",
    turn_id: str = "",
) -> dict[str, Any]:
    ident = str(wakeup_id or "").strip()
    if not ident:
        raise InvalidRequest("缺少 wakeup_id")
    conn = connect(settings.db_path)
    try:
        _require_persona(conn, persona_id)
        with tx(conn):
            row = conn.execute(
                "SELECT * FROM daily_self_wakeups WHERE id=? AND persona_id=?",
                (ident, persona_id),
            ).fetchone()
            if row is None:
                raise NotFound("自唤醒预约不存在")
            if row["status"] == "cancelled":
                return {**_view(row), "already_cancelled": True}
            if row["status"] == "triggered":
                raise Conflict("该单次自唤醒已经触发，无需取消")
            now = utcnow_iso()
            conn.execute(
                "UPDATE daily_self_wakeups SET status='cancelled', cancelled_at=?, updated_at=? "
                "WHERE id=? AND persona_id=?",
                (now, now, ident, persona_id),
            )
            _emit(conn, conversation_id, turn_id, "daily.autonomy.wakeup_cancelled", {
                "persona_id": persona_id,
                "wakeup_id": ident,
                "repeat_kind": row["repeat_kind"],
                "turn_id": turn_id or None,
            })
            updated = conn.execute("SELECT * FROM daily_self_wakeups WHERE id=?", (ident,)).fetchone()
            return _view(updated)
    finally:
        conn.close()
