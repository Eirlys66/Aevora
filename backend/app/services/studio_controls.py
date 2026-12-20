"""Per-persona autonomous creation master switch, daily Codex delegation quota,
consecutive failure protection, and rework streak helpers (v145).

Design principles:
- All state lives in SQLite ``studio_persona_controls`` (never frontend-only or process-only).
- GET / status computation is strictly read-only (never mutates DB state on read).
- Daily delegation quota is hard-capped to 1..10 per UTC natural day; failed and
  cancelled-before-start turns release their original-day reservation.
- Failure protection: 3 consecutive ``failed`` turns across all creations of a persona
  = 1 round. Round 1 of the UTC day sets a 2-hour lock (``locked_until = now + 2h``).
  Round 2+ of the same UTC day atomically disables the persona's master switch
  (``enabled = 0, disabled_reason = 'auto_failure_guard'``). Only an explicit user
  re-enable can restore ``enabled = 1``; midnight, restart, or saving quota alone NEVER re-enables.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any

from ..config import Settings
from ..db import connect, tx
from ..errors import Conflict, InvalidRequest, NotFound


def utcnow() -> datetime:
    return datetime.now(timezone.utc)

MIN_DAILY_DELEGATION_LIMIT = 1
MAX_DAILY_DELEGATION_LIMIT = 10
FAILURE_STREAK_THRESHOLD = 3
FIRST_ROUND_LOCK_SECONDS = 2 * 3600
SECOND_ROUND_DISABLE_THRESHOLD = 2

_UNSET = object()


def _utc_iso(moment: datetime | None = None) -> str:
    dt = (moment or utcnow()).astimezone(timezone.utc)
    return dt.replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _utc_day(moment: datetime | None = None) -> str:
    return (moment or utcnow()).astimezone(timezone.utc).strftime("%Y-%m-%d")


def next_utc_reset_at(moment: datetime | None = None) -> str:
    dt = (moment or utcnow()).astimezone(timezone.utc)
    nxt = dt.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
    return nxt.isoformat().replace("+00:00", "Z")


def _parse_utc(raw: str | None) -> datetime | None:
    if not raw or not isinstance(raw, str):
        return None
    s = raw.strip()
    if not s:
        return None
    try:
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def default_daily_limit(settings: Settings) -> int:
    try:
        raw = int(settings.studio_codex_daily_limit)
    except (TypeError, ValueError):
        raw = 3
    return max(MIN_DAILY_DELEGATION_LIMIT, min(MAX_DAILY_DELEGATION_LIMIT, raw))


def validate_daily_delegation_limit(value: Any) -> int:
    """Strictly validate user-configured daily delegation limit (integer 1..10; reject bool/float/str)."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise InvalidRequest("每日 Codex 委托次数上限必须是 1～10 的整数")
    if value < MIN_DAILY_DELEGATION_LIMIT or value > MAX_DAILY_DELEGATION_LIMIT:
        raise InvalidRequest(
            f"每日 Codex 委托次数上限必须在 {MIN_DAILY_DELEGATION_LIMIT}～{MAX_DAILY_DELEGATION_LIMIT} 之间（停用请使用自主创作总开关）"
        )
    return value


def validate_enabled_flag(value: Any) -> bool:
    if not isinstance(value, bool):
        raise InvalidRequest("自主创作总开关必须是布尔值")
    return value


def _assert_persona_exists(conn: sqlite3.Connection, persona_id: str) -> None:
    row = conn.execute("SELECT id FROM daily_personas WHERE id = ?", (persona_id,)).fetchone()
    if row is None:
        raise NotFound(f"人格不存在：{persona_id}")


def _read_control_row(
    conn: sqlite3.Connection,
    settings: Settings,
    persona_id: str,
) -> dict[str, Any]:
    """Read persisted control row or synthesize defaults WITHOUT writing to DB."""
    row = conn.execute(
        "SELECT * FROM studio_persona_controls WHERE persona_id = ?",
        (persona_id,),
    ).fetchone()
    if row is None:
        return {
            "persona_id": persona_id,
            "enabled": 1,
            "daily_delegation_limit": default_daily_limit(settings),
            "consecutive_failures": 0,
            "failure_rounds_date": None,
            "failure_rounds_today": 0,
            "locked_until": None,
            "disabled_reason": None,
            "disabled_at": None,
            "disabled_detail": "",
            "codex_model": None,
            "codex_reasoning_effort": None,
            "updated_at": None,
        }
    d = dict(row)
    d["daily_delegation_limit"] = max(
        MIN_DAILY_DELEGATION_LIMIT,
        min(MAX_DAILY_DELEGATION_LIMIT, int(d.get("daily_delegation_limit") or default_daily_limit(settings))),
    )
    return d


def ensure_control_row_locked(
    conn: sqlite3.Connection,
    settings: Settings,
    persona_id: str,
    now_iso: str,
) -> dict[str, Any]:
    """Ensure a ``studio_persona_controls`` row exists inside an open write transaction."""
    _assert_persona_exists(conn, persona_id)
    conn.execute(
        "INSERT OR IGNORE INTO studio_persona_controls "
        "(persona_id, enabled, daily_delegation_limit, consecutive_failures, "
        "failure_rounds_date, failure_rounds_today, locked_until, disabled_reason, "
        "disabled_at, disabled_detail, updated_at) "
        "VALUES (?, 1, ?, 0, NULL, 0, NULL, NULL, NULL, '', ?)",
        (persona_id, default_daily_limit(settings), now_iso),
    )
    return _read_control_row(conn, settings, persona_id)


def daily_delegation_used(
    conn: sqlite3.Connection,
    persona_id: str,
    *,
    utc_day: str | None = None,
) -> int:
    """Count accepted persona Codex delegations on ``utc_day`` that still consume quota.

    - ``failed`` releases its original-day reservation.
    - ``interrupted`` with ``error_code = 'cancelled_before_start'`` (queued turn cancelled on
      disable before starting) also releases its reservation.
    - All other accepted statuses (queued, running, completed, user-interrupted, conflict,
      needs_verification) continue to count against the original UTC day.
    """
    day = utc_day or _utc_day()
    row = conn.execute(
        "SELECT COUNT(*) AS cnt FROM studio_turns "
        "WHERE persona_id = ? AND actor = 'persona' AND mode IN ('discuss', 'edit') "
        "AND substr(created_at, 1, 10) = ? "
        "AND status != 'failed' "
        "AND NOT (status = 'interrupted' AND COALESCE(error_code, '') = 'cancelled_before_start')",
        (persona_id, day),
    ).fetchone()
    return int(row["cnt"] if row is not None else 0)


def effective_failure_rounds_today(ctrl: dict[str, Any], utc_day: str) -> int:
    if str(ctrl.get("failure_rounds_date") or "") == utc_day:
        return max(0, int(ctrl.get("failure_rounds_today") or 0))
    return 0


def is_delegation_locked(ctrl: dict[str, Any], moment: datetime) -> tuple[bool, str | None]:
    raw_until = ctrl.get("locked_until")
    until_dt = _parse_utc(raw_until)
    if until_dt is not None and moment.astimezone(timezone.utc) < until_dt:
        return True, _utc_iso(until_dt)
    return False, None


def format_disabled_message(disabled_reason: str | None) -> str:
    if disabled_reason == "auto_failure_guard":
        return (
            "因当日连续失败达到保护门槛，该人格的自主创作已自动关闭。"
            "作品和协作记录已保留，需由用户在工作室手动重新开启，次日不会自动恢复。"
        )
    return (
        "自主创作已由用户暂停。作品和协作记录已保留，暂时无法继续创作或委托。"
        "请等待用户重新开启，无需重复尝试。"
    )


def format_quota_summary(daily_remaining: int, daily_limit: int) -> str:
    return f"当日剩余次数（{daily_remaining}/{daily_limit}）"


def _query_running_tasks(conn: sqlite3.Connection, persona_id: str) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT t.id AS turn_id, t.creation_id, c.title AS creation_title, "
        "t.status, t.mode, t.created_at "
        "FROM studio_turns t "
        "JOIN studio_creations c ON c.id = t.creation_id "
        "WHERE t.persona_id = ? AND t.status IN ('queued', 'running') "
        "ORDER BY t.created_at ASC",
        (persona_id,),
    ).fetchall()
    return [
        {
            "turn_id": str(r["turn_id"]),
            "creation_id": str(r["creation_id"]),
            "creation_title": str(r["creation_title"] or ""),
            "status": str(r["status"]),
            "mode": str(r["mode"]),
            "created_at": str(r["created_at"]),
        }
        for r in rows
    ]


def _count_pending_deliveries(conn: sqlite3.Connection, persona_id: str) -> int:
    """Count distinct unconsumed ``notify_when_finished=true`` events for ``persona_id``.

    Excludes ordinary events, non-notify events, and already-consumed/reconciled events.
    """
    row = conn.execute(
        "SELECT COUNT(DISTINCT id) AS cnt FROM studio_events "
        "WHERE persona_id = ? AND consumed_at IS NULL "
        "AND COALESCE(json_extract(payload_json, '$.notify_when_finished'), 0) = 1",
        (persona_id,),
    ).fetchone()
    return int(row["cnt"] if row is not None else 0)


def build_persona_studio_status(
    conn: sqlite3.Connection,
    settings: Settings,
    persona_id: str,
    *,
    now: datetime | None = None,
    include_host_check: bool = True,
    include_catalog_check: bool = True,
    catalog_snapshot: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Compute full read-only persona studio control & delegation status from ``conn``."""
    _assert_persona_exists(conn, persona_id)
    moment = (now or utcnow()).astimezone(timezone.utc)
    today = _utc_day(moment)
    ctrl = _read_control_row(conn, settings, persona_id)

    enabled = bool(int(ctrl.get("enabled", 1)))
    disabled_reason = ctrl.get("disabled_reason") if not enabled else None
    disabled_at = ctrl.get("disabled_at") if not enabled else None
    disabled_detail = str(ctrl.get("disabled_detail") or "") if not enabled else ""

    daily_limit = int(ctrl["daily_delegation_limit"])
    daily_used = daily_delegation_used(conn, persona_id, utc_day=today)
    daily_remaining = max(0, daily_limit - daily_used)
    reset_at = next_utc_reset_at(moment)

    consecutive_failures = max(0, int(ctrl.get("consecutive_failures") or 0))
    rounds_today = effective_failure_rounds_today(ctrl, today)
    locked, locked_until = is_delegation_locked(ctrl, moment)

    if include_host_check:
        from . import studio_codex
        avail = studio_codex.check_codex_availability(settings)
        host_enabled = bool(avail.get("enabled"))
        host_ready = bool(avail.get("ready"))
        host_issues = list(avail.get("issues") or [])
    else:
        host_enabled = bool(settings.studio_codex_enabled)
        host_ready = host_enabled
        host_issues = []

    running_tasks = _query_running_tasks(conn, persona_id)
    pending_delivery_count = _count_pending_deliveries(conn, persona_id)

    codex_model = ctrl.get("codex_model") or None
    codex_reasoning_effort = ctrl.get("codex_reasoning_effort") or None
    codex_config_verified = False
    if catalog_snapshot is not None:
        from . import studio_codex as _sc_cat
        codex_config_valid, codex_config_issue, codex_config_message = _sc_cat.validate_codex_model_choice(
            settings, codex_model, codex_reasoning_effort, catalog=catalog_snapshot,
        )
        codex_config_verified = True
    elif include_catalog_check:
        from . import studio_codex as _sc_cat
        codex_config_valid, codex_config_issue, codex_config_message = _sc_cat.validate_codex_model_choice(
            settings, codex_model, codex_reasoning_effort,
        )
        codex_config_verified = True
    else:
        if codex_model and codex_reasoning_effort:
            codex_config_valid, codex_config_issue, codex_config_message = True, None, None
            codex_config_verified = False
        else:
            codex_config_valid = False
            codex_config_issue = "missing"
            codex_config_message = "尚未设置该人格的 Codex 执行模型与思考等级，请在工作室选择并保存。"

    can_delegate = True
    block_reason: str | None = None
    block_message: str | None = None

    if not enabled:
        can_delegate = False
        block_reason = (
            "persona_studio_disabled_auto"
            if disabled_reason == "auto_failure_guard"
            else "persona_studio_disabled_user"
        )
        block_message = format_disabled_message(disabled_reason)
    elif not host_enabled:
        can_delegate = False
        block_reason = "codex_disabled"
        block_message = "编程助手委托开关当前未开启，但你仍可自行创作、预览和展示作品。"
    elif not host_ready:
        can_delegate = False
        block_reason = "codex_not_ready"
        brief = host_issues[0][:120] if host_issues else "执行环境未就绪"
        block_message = f"编程助手执行环境尚未就绪（{brief}），暂不可发起新委托，但你仍可自行创作和预览。"
    elif not codex_config_valid:
        can_delegate = False
        block_reason = "codex_config_required"
        block_message = "当前没有可用的用户指定执行配置，请等待用户设置，无需重试。"
    elif locked and locked_until:
        can_delegate = False
        block_reason = "delegation_locked"
        block_message = (
            f"因连续失败触发保护，当前人格的 Codex 委托已锁定至 {locked_until}。"
            f"到期前不可发起新委托，仍可自行创作；{format_quota_summary(daily_remaining, daily_limit)}。"
        )
    elif daily_remaining <= 0:
        can_delegate = False
        block_reason = "daily_limit_reached"
        block_message = (
            f"今日 Codex 委托次数已达上限（{daily_used}/{daily_limit}），"
            f"下次重置时间：{reset_at}。你仍可自行编辑、预览和展示作品。"
        )

    return {
        "persona_id": persona_id,
        "enabled": enabled,
        "disabled_reason": disabled_reason,
        "disabled_at": disabled_at,
        "disabled_detail": disabled_detail,
        "daily_limit": daily_limit,
        "daily_used": daily_used,
        "daily_remaining": daily_remaining,
        "quota_summary": format_quota_summary(daily_remaining, daily_limit),
        "reset_at": reset_at,
        "consecutive_failures": consecutive_failures,
        "failure_rounds_today": rounds_today,
        "locked": locked,
        "locked_until": locked_until,
        "codex_model": codex_model,
        "codex_reasoning_effort": codex_reasoning_effort,
        "codex_config_valid": codex_config_valid,
        "codex_config_verified": codex_config_verified,
        "codex_config_issue": codex_config_issue,
        "codex_config_message": codex_config_message,
        "codex_host_enabled": host_enabled,
        "codex_host_ready": host_ready,
        "codex_host_issues": host_issues,
        "can_delegate": can_delegate,
        "block_reason": block_reason,
        "block_message": block_message,
        "running_task_count": len(running_tasks),
        "running_tasks": running_tasks,
        "pending_delivery_count": pending_delivery_count,
    }


def get_persona_studio_status(
    settings: Settings,
    persona_id: str,
    *,
    now: datetime | None = None,
    include_host_check: bool = True,
    include_catalog_check: bool = True,
    catalog_snapshot: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Read-only entrypoint for UI, API, and tools."""
    conn = connect(settings.db_path)
    try:
        return build_persona_studio_status(
            conn,
            settings,
            persona_id,
            now=now,
            include_host_check=include_host_check,
            include_catalog_check=include_catalog_check,
            catalog_snapshot=catalog_snapshot,
        )
    finally:
        conn.close()


def is_persona_studio_enabled(
    settings: Settings,
    persona_id: str,
    *,
    conn: sqlite3.Connection | None = None,
) -> tuple[bool, str | None]:
    """Fast read-only check returning ``(enabled, disabled_reason)``."""
    own_conn = conn is None
    c = connect(settings.db_path) if own_conn else conn
    try:
        try:
            row = c.execute(
                "SELECT enabled, disabled_reason FROM studio_persona_controls WHERE persona_id = ?",
                (persona_id,),
            ).fetchone()
        except sqlite3.OperationalError as exc:
            if "no such table" in str(exc).lower():
                return True, None
            raise
        if row is None:
            return True, None
        enabled = bool(int(row["enabled"]))
        return enabled, (None if enabled else row["disabled_reason"])
    finally:
        if own_conn:
            c.close()


def assert_persona_studio_enabled(
    settings: Settings,
    persona_id: str,
    *,
    conn: sqlite3.Connection | None = None,
    action: str = "自主创作",
) -> None:
    """Raise ``Conflict`` with persona-readable paused/auto-disabled message when disabled."""
    enabled, reason = is_persona_studio_enabled(settings, persona_id, conn=conn)
    if not enabled:
        raise Conflict(
            format_disabled_message(reason),
            detail={
                "code_hint": "persona_studio_disabled",
                "disabled_reason": reason or "user_paused",
                "persona_id": persona_id,
                "action": action,
            },
        )


def cancel_queued_turns_for_persona_locked(
    conn: sqlite3.Connection,
    persona_id: str,
    now_iso: str,
    *,
    reason_text: str = "人格自主创作已暂停，排队任务在启动前取消",
) -> list[str]:
    """Cancel ONLY ``status = 'queued'`` (not yet started) turns for ``persona_id`` inside an
    open write transaction. Already-running turns are untouched so they finish safely.
    Releases creation delegation_status, session status, and write locks held by cancelled turns.
    """
    queued = conn.execute(
        "SELECT id, session_id, creation_id FROM studio_turns "
        "WHERE persona_id = ? AND status = 'queued'",
        (persona_id,),
    ).fetchall()
    cancelled_ids: list[str] = []
    for row in queued:
        tid = str(row["id"])
        sid = str(row["session_id"])
        cid = str(row["creation_id"])
        cur = conn.execute(
            "UPDATE studio_turns SET status = 'interrupted', error_code = 'cancelled_before_start', "
            "error_message = ?, finished_at = ?, updated_at = ? "
            "WHERE id = ? AND status = 'queued'",
            (reason_text, now_iso, now_iso, tid),
        )
        if cur.rowcount == 1:
            cancelled_ids.append(tid)
            conn.execute(
                "UPDATE studio_creations SET delegation_status = 'idle', "
                "write_lock_owner = CASE WHEN write_lock_owner = ? THEN NULL ELSE write_lock_owner END, "
                "write_lock_expires_at = CASE WHEN write_lock_owner = ? THEN NULL ELSE write_lock_expires_at END, "
                "updated_at = ? "
                "WHERE id = ? AND delegation_status = 'running'",
                (f"codex:{tid}", f"codex:{tid}", now_iso, cid),
            )
            conn.execute(
                "UPDATE studio_sessions SET status = 'ready', updated_at = ? "
                "WHERE id = ? AND status = 'running'",
                (now_iso, sid),
            )
    return cancelled_ids


def update_persona_studio_controls(
    settings: Settings,
    persona_id: str,
    *,
    enabled: Any = _UNSET,
    daily_delegation_limit: Any = _UNSET,
    codex_model: Any = _UNSET,
    codex_reasoning_effort: Any = _UNSET,
    now: datetime | None = None,
) -> dict[str, Any]:
    """User-only update for persona studio master switch, daily delegation limit,
    and/or paired (codex_model, codex_reasoning_effort).

    All three groups are completely independent: saving quota or switch NEVER fills
    or overwrites model/effort; saving model/effort NEVER alters enabled or quota.
    """
    has_model_pair = (codex_model is not _UNSET) or (codex_reasoning_effort is not _UNSET)
    if enabled is _UNSET and daily_delegation_limit is _UNSET and not has_model_pair:
        raise InvalidRequest("至少提供一项要更新的设置")
    parsed_enabled: bool | None = None
    if enabled is not _UNSET:
        parsed_enabled = validate_enabled_flag(enabled)
    parsed_limit: int | None = None
    if daily_delegation_limit is not _UNSET:
        parsed_limit = validate_daily_delegation_limit(daily_delegation_limit)

    parsed_model: str | None = None
    parsed_effort: str | None = None
    validated_catalog_snap: dict[str, Any] | None = None
    if has_model_pair:
        if codex_model is _UNSET or codex_reasoning_effort is _UNSET:
            raise InvalidRequest("必须同时提供 codex_model 与 codex_reasoning_effort")
        if codex_model is None and codex_reasoning_effort is None:
            parsed_model = None
            parsed_effort = None
        else:
            if not isinstance(codex_model, str) or not isinstance(codex_reasoning_effort, str):
                raise InvalidRequest("Codex 执行模型与思考等级必须是字符串")
            m_clean = codex_model.strip()
            e_clean = codex_reasoning_effort.strip()
            if not m_clean and not e_clean:
                parsed_model = None
                parsed_effort = None
            elif not m_clean or not e_clean:
                raise InvalidRequest("必须同时选择 Codex 执行模型与思考等级，不能只保存其中一项")
            else:
                from . import studio_codex as _sc_val
                validated_catalog_snap = _sc_val.get_studio_codex_catalog(settings)
                ok_cfg, _issue, err_msg = _sc_val.validate_codex_model_choice(
                    settings, m_clean, e_clean, catalog=validated_catalog_snap,
                )
                if not ok_cfg:
                    raise InvalidRequest(err_msg or "无效的 Codex 执行模型或思考等级组合")
                parsed_model = m_clean
                parsed_effort = e_clean

    moment = (now or utcnow()).astimezone(timezone.utc)
    now_iso = _utc_iso(moment)
    cancelled_queued: list[str] = []

    conn = connect(settings.db_path)
    try:
        with tx(conn):
            ctrl = ensure_control_row_locked(conn, settings, persona_id, now_iso)
            new_enabled = int(ctrl["enabled"])
            new_limit = int(ctrl["daily_delegation_limit"])
            new_consec = int(ctrl["consecutive_failures"])
            new_reason = ctrl["disabled_reason"]
            new_disabled_at = ctrl["disabled_at"]
            new_detail = str(ctrl["disabled_detail"] or "")
            new_model = ctrl.get("codex_model")
            new_effort = ctrl.get("codex_reasoning_effort")
            if has_model_pair:
                new_model = parsed_model
                new_effort = parsed_effort

            if parsed_limit is not None:
                new_limit = parsed_limit

            reopened_from_auto = False
            if parsed_enabled is not None:
                if parsed_enabled:
                    reopened_from_auto = (new_enabled == 0 and new_reason == "auto_failure_guard")
                    new_enabled = 1
                    new_reason = None
                    new_disabled_at = None
                    new_detail = ""
                    # Explicit reopen starts a fresh consecutive streak, preserving daily quota,
                    # failure_rounds_today, and any unexpired 2-hour locked_until!
                    new_consec = 0
                else:
                    if new_enabled == 1:
                        new_enabled = 0
                        new_reason = "user_paused"
                        new_disabled_at = now_iso
                        new_detail = "由用户手动暂停"
                    cancelled_queued = cancel_queued_turns_for_persona_locked(
                        conn, persona_id, now_iso,
                    )

            conn.execute(
                "UPDATE studio_persona_controls "
                "SET enabled = ?, daily_delegation_limit = ?, consecutive_failures = ?, "
                "disabled_reason = ?, disabled_at = ?, disabled_detail = ?, "
                "codex_model = ?, codex_reasoning_effort = ?, updated_at = ? "
                "WHERE persona_id = ?",
                (
                    new_enabled,
                    new_limit,
                    new_consec,
                    new_reason,
                    new_disabled_at,
                    new_detail,
                    new_model,
                    new_effort,
                    now_iso,
                    persona_id,
                ),
            )
            if reopened_from_auto:
                try:
                    from . import notifications
                    notifications.resolve_studio_auto_disabled(conn, persona_id)
                except Exception:
                    pass
            if parsed_limit is not None:
                used_now = daily_delegation_used(conn, persona_id, utc_day=_utc_day(moment))
                if parsed_limit > used_now:
                    try:
                        from . import notifications
                        if hasattr(notifications, "resolve_studio_quota_exhausted"):
                            notifications.resolve_studio_quota_exhausted(conn, persona_id)
                    except Exception:
                        pass

        # P1-1: Never block pause/resume/quota-save on a slow Codex catalog probe!
        status_out = build_persona_studio_status(
            conn,
            settings,
            persona_id,
            now=moment,
            include_host_check=False,
            include_catalog_check=False,
            catalog_snapshot=validated_catalog_snap,
        )
        status_out["cancelled_queued_turn_ids"] = cancelled_queued
        return status_out
    finally:
        conn.close()


def record_turn_terminal_outcome_locked(
    conn: sqlite3.Connection,
    settings: Settings,
    persona_id: str,
    *,
    outcome_status: str,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Update consecutive failure streak / lock / auto-disable INSIDE the terminal write tx.

    MUST ONLY be called when the conditional ``UPDATE studio_turns SET status = ?
    WHERE id = ? AND status IN ('queued', 'running')`` actually transitioned 1 row.
    """
    moment = (now or utcnow()).astimezone(timezone.utc)
    now_iso = _utc_iso(moment)
    today = _utc_day(moment)
    ctrl = ensure_control_row_locked(conn, settings, persona_id, now_iso)

    if outcome_status == "completed":
        # Clear consecutive failures; NEVER alter failure_rounds_today or re-enable a disabled persona.
        if int(ctrl["consecutive_failures"]) != 0:
            conn.execute(
                "UPDATE studio_persona_controls SET consecutive_failures = 0, updated_at = ? "
                "WHERE persona_id = ?",
                (now_iso, persona_id),
            )
        return {"guard_event": None, "consecutive_failures": 0}

    if outcome_status != "failed":
        # interrupted / conflict / needs_verification neither increment nor reset consecutive failures.
        return {"guard_event": None, "consecutive_failures": int(ctrl["consecutive_failures"])}

    next_consec = int(ctrl["consecutive_failures"]) + 1
    if next_consec < FAILURE_STREAK_THRESHOLD:
        conn.execute(
            "UPDATE studio_persona_controls SET consecutive_failures = ?, updated_at = ? "
            "WHERE persona_id = ?",
            (next_consec, now_iso, persona_id),
        )
        return {"guard_event": None, "consecutive_failures": next_consec}

    # Reached 3 consecutive failures -> complete one failure round!
    rounds = effective_failure_rounds_today(ctrl, today) + 1
    if rounds < SECOND_ROUND_DISABLE_THRESHOLD:
        locked_until = _utc_iso(moment + timedelta(seconds=FIRST_ROUND_LOCK_SECONDS))
        conn.execute(
            "UPDATE studio_persona_controls "
            "SET consecutive_failures = 0, failure_rounds_date = ?, failure_rounds_today = ?, "
            "locked_until = ?, updated_at = ? "
            "WHERE persona_id = ?",
            (today, rounds, locked_until, now_iso, persona_id),
        )
        return {
            "guard_event": "first_round_locked",
            "consecutive_failures": 0,
            "failure_rounds_today": rounds,
            "locked_until": locked_until,
        }

    # Round 2+ on the same UTC day -> ATOMICALLY disable persona's studio master switch!
    detail = "当日连续失败两次达到保护门槛，已自动关闭自主创作"
    conn.execute(
        "UPDATE studio_persona_controls "
        "SET enabled = 0, consecutive_failures = 0, failure_rounds_date = ?, failure_rounds_today = ?, "
        "disabled_reason = 'auto_failure_guard', disabled_at = ?, disabled_detail = ?, updated_at = ? "
        "WHERE persona_id = ?",
        (today, rounds, now_iso, detail, now_iso, persona_id),
    )
    cancelled = cancel_queued_turns_for_persona_locked(
        conn, persona_id, now_iso, reason_text="人格因连续失败自动关闭自主创作，排队任务在启动前取消",
    )
    return {
        "guard_event": "auto_disabled",
        "consecutive_failures": 0,
        "failure_rounds_today": rounds,
        "disabled_at": now_iso,
        "cancelled_queued_turn_ids": cancelled,
    }


def compute_creation_rework_streak(
    conn: sqlite3.Connection,
    creation_id: str,
) -> dict[str, Any]:
    """Compute consecutive distinct versions marked ``rework`` for a creation.

    Rules:
    - Walks reviewed versions in descending version_no order (newest first).
    - ``accepted`` resets the streak (stops counting older versions).
    - ``deferred`` does not increment the streak (skipped).
    - ``rework`` increments once per distinct version (re-clicking rework on the same
      version never double-counts because each version is one row in ``studio_versions``).
    """
    rows = conn.execute(
        "SELECT id, version_no, review_status FROM studio_versions "
        "WHERE creation_id = ? AND review_status IN ('accepted', 'rework', 'deferred') "
        "ORDER BY version_no DESC",
        (creation_id,),
    ).fetchall()
    streak = 0
    rework_version_ids: list[str] = []
    for r in rows:
        st = str(r["review_status"])
        if st == "accepted":
            break
        if st == "rework":
            streak += 1
            rework_version_ids.append(str(r["id"]))
        # deferred: skip without incrementing or resetting
    warning = (
        "该作品已连续返工 3 次，可以先保留当前版本，重新考虑方案，或稍后继续。"
        if streak >= 3
        else None
    )
    return {
        "rework_streak": streak,
        "rework_warning": warning,
        "rework_version_ids": rework_version_ids,
    }
