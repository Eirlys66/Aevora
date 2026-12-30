"""自主唤醒回合上下文装配、原子额度领取、预约归属校验与回合触发。"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import sqlite3
from typing import Any

from . import daily_persona_activity as activity_gate
from ..clock import utcnow, utcnow_iso
from ..config import Settings
from ..db import connect, tx
from ..errors import Conflict, InvalidRequest, NotFound
from .daily_tool_loop import shell_requires_approval
from ..ids import new_id
from . import (
    daily_autonomy_config as cfg_mod,
    daily_autonomy_thoughts as thoughts_mod,
    daily_autonomy_todos as todos_mod,
    daily_autonomy_wakeups as wakeups_mod,
    daily_chat_stream,
)

NO_ACTION_MARKER = "[NO_ACTION]"
WAKE_SOURCES = frozenset({"natural", "scheduled"})


def _iso_utc(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_utc(value: str | None) -> datetime | None:
    if not value:
        return None
    text = str(value).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def is_studio_notification_wake(source: str, reason: str = "", wakeup_id: str | None = None) -> bool:
    """True when this wake was triggered by a Studio completion notification (reusing scheduled quota)."""
    return (
        str(source or "") == "scheduled"
        and not str(wakeup_id or "").strip()
        and str(reason or "").strip().startswith("工作室完成通知")
    )


def format_wake_notice(source: str, reason: str = "", *, wakeup_id: str | None = None) -> str:
    clean_reason = str(reason or "").strip()
    if is_studio_notification_wake(source, clean_reason, wakeup_id):
        return f"系统因工作室完成通知「{clean_reason}」唤醒"
    if source == "scheduled" and clean_reason:
        return f"系统因自唤醒预约「{clean_reason}」唤醒"
    if clean_reason:
        return f"系统因「{clean_reason}」唤醒"
    return "系统自然唤醒（获得一次自主活动机会）"


def is_no_action_reply(reply: str | None) -> bool:
    text = str(reply or "").strip()
    return not text or text == NO_ACTION_MARKER


def select_target_conversation(conn: sqlite3.Connection, persona_id: str) -> str | None:
    row = conn.execute(
        "SELECT id FROM daily_conversations WHERE persona_id=? AND archived_at IS NULL "
        "ORDER BY updated_at DESC, id DESC LIMIT 1",
        (persona_id,),
    ).fetchone()
    return None if row is None else str(row["id"])


def has_pending_turn(conn: sqlite3.Connection, conversation_id: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM daily_turns WHERE conversation_id=? AND status='pending' LIMIT 1",
        (conversation_id,),
    ).fetchone()
    return row is not None


def _state_row(conn: sqlite3.Connection, persona_id: str) -> dict[str, Any]:
    row = conn.execute(
        "SELECT * FROM daily_autonomous_state WHERE persona_id=?",
        (persona_id,),
    ).fetchone()
    if row is None:
        return {
            "persona_id": persona_id,
            "last_wake_at": None,
            "cooldown_until": None,
            "daily_wake_date": None,
            "daily_scheduled_count": 0,
            "daily_natural_count": 0,
            "last_wake_source": None,
            "last_wake_reason": None,
            "last_wake_turn_id": None,
            "last_natural_check_at": None,
        }
    return dict(row)


def check_eligibility(
    conn: sqlite3.Connection,
    settings: Settings,
    persona_id: str,
    *,
    now: datetime,
    source: str,
    conversation_id: str | None = None,
    check_natural_interval: bool = True,
) -> tuple[bool, str]:
    """检查人格此刻是否允许自主唤醒。"""
    cfg = cfg_mod.read_config(conn, settings, persona_id)
    if cfg_mod.is_quiet_hours(cfg, now):
        return False, "quiet_hours"

    target_cid = conversation_id or select_target_conversation(conn, persona_id)
    if not target_cid:
        return False, "no_conversation"
    if has_pending_turn(conn, target_cid):
        return False, "conversation_busy"

    state = _state_row(conn, persona_id)
    today = cfg_mod.local_date_str(cfg, now)
    same_day = state.get("daily_wake_date") == today
    if source == "scheduled":
        scheduled_used = int(state["daily_scheduled_count"] or 0) if same_day else 0
        if scheduled_used >= int(cfg["scheduled_wake_limit"]):
            return False, "scheduled_limit_reached"
    else:
        natural_used = int(state["daily_natural_count"] or 0) if same_day else 0
        if natural_used >= int(cfg["natural_wake_limit"]):
            return False, "natural_limit_reached"

    if source == "natural":
        # A settings change applies on the next check, including a running cooldown.
        last_wake = _parse_utc(state.get("last_wake_at"))
        cooldown_until = (last_wake + timedelta(minutes=cfg["cooldown_minutes"])
                          if last_wake else _parse_utc(state.get("cooldown_until")))
        if cooldown_until is not None and now < cooldown_until:
            return False, "cooldown"
        if check_natural_interval:
            last_check = _parse_utc(state.get("last_natural_check_at"))
            check_gap = timedelta(minutes=int(cfg["natural_check_interval_minutes"]))
            if last_check is not None and now - last_check < check_gap:
                return False, "natural_check_interval"

    return True, "ok"


def claim_due_wakeup(conn: sqlite3.Connection, persona_id: str, now: datetime) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT * FROM daily_self_wakeups "
        "WHERE persona_id=? AND status='scheduled' AND next_wake_at<=? "
        "ORDER BY next_wake_at ASC, id ASC LIMIT 1",
        (persona_id, _iso_utc(now)),
    ).fetchone()
    return None if row is None else dict(row)


def _claim_scheduled_wakeup(
    conn: sqlite3.Connection,
    persona_id: str,
    wakeup_id: str,
    *,
    now: datetime,
) -> tuple[str, dict[str, Any]]:
    """校验预约归属与状态并原子占用本次 occurrence，返回 (expected_wake_at, prev_snapshot)。"""
    row = conn.execute(
        "SELECT * FROM daily_self_wakeups WHERE id=? AND persona_id=?",
        (wakeup_id, persona_id),
    ).fetchone()
    if row is None:
        raise NotFound("自唤醒预约不存在或不属于当前人格")
    if row["status"] != "scheduled":
        raise Conflict("该自唤醒预约已触发或已取消")
    expected_wake_at = str(row["next_wake_at"])
    prev_snapshot = {
        "repeat_kind": row["repeat_kind"],
        "status": row["status"],
        "next_wake_at": expected_wake_at,
        "trigger_count": int(row["trigger_count"] or 0),
        "last_triggered_at": row["last_triggered_at"],
        "last_triggered_turn_id": row["last_triggered_turn_id"],
    }
    stamp = _iso_utc(now)
    if row["repeat_kind"] == "once":
        cur = conn.execute(
            "UPDATE daily_self_wakeups SET status='triggered', trigger_count=trigger_count+1, "
            "last_triggered_at=?, updated_at=? "
            "WHERE id=? AND persona_id=? AND status='scheduled' AND next_wake_at=?",
            (stamp, stamp, wakeup_id, persona_id, expected_wake_at),
        )
    else:
        next_dt = wakeups_mod.compute_next_wake_at(
            row["repeat_kind"],
            now=now,
            tz_name=row["timezone"],
            local_time=row["local_time"],
            weekday=row["weekday"],
        )
        cur = conn.execute(
            "UPDATE daily_self_wakeups SET next_wake_at=?, trigger_count=trigger_count+1, "
            "last_triggered_at=?, updated_at=? "
            "WHERE id=? AND persona_id=? AND status='scheduled' AND next_wake_at=?",
            (_iso_utc(next_dt), stamp, stamp, wakeup_id, persona_id, expected_wake_at),
        )
    if cur.rowcount != 1:
        raise Conflict("自唤醒预约状态已变化，无法重复触发")
    return expected_wake_at, prev_snapshot


def record_wake_dispatched(
    conn: sqlite3.Connection,
    settings: Settings,
    persona_id: str,
    *,
    now: datetime,
    source: str,
    reason: str,
    turn_id: str,
) -> None:
    cfg = cfg_mod.read_config(conn, settings, persona_id)
    today = cfg_mod.local_date_str(cfg, now)
    state = _state_row(conn, persona_id)
    same_day = state.get("daily_wake_date") == today
    scheduled_count = int(state["daily_scheduled_count"] or 0) if same_day else 0
    natural_count = int(state["daily_natural_count"] or 0) if same_day else 0
    if source == "scheduled":
        scheduled_count += 1
    else:
        natural_count += 1
    stamp = _iso_utc(now)
    cooldown_until = _iso_utc(now + timedelta(minutes=int(cfg["cooldown_minutes"])))
    conn.execute(
        "INSERT INTO daily_autonomous_state "
        "(persona_id, last_wake_at, cooldown_until, daily_wake_date, daily_scheduled_count, daily_natural_count, "
        "last_wake_source, last_wake_reason, last_wake_turn_id, last_natural_check_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(persona_id) DO UPDATE SET "
        "last_wake_at=excluded.last_wake_at, cooldown_until=excluded.cooldown_until, "
        "daily_wake_date=excluded.daily_wake_date, daily_scheduled_count=excluded.daily_scheduled_count, "
        "daily_natural_count=excluded.daily_natural_count, "
        "last_wake_source=excluded.last_wake_source, last_wake_reason=excluded.last_wake_reason, "
        "last_wake_turn_id=excluded.last_wake_turn_id, updated_at=excluded.updated_at",
        (persona_id, stamp, cooldown_until, today, scheduled_count, natural_count, source, reason, turn_id or None, state.get("last_natural_check_at"), stamp),
    )


def record_natural_check(conn: sqlite3.Connection, persona_id: str, now: datetime) -> None:
    stamp = _iso_utc(now)
    conn.execute(
        "INSERT INTO daily_autonomous_state (persona_id, last_natural_check_at, updated_at) "
        "VALUES (?, ?, ?) "
        "ON CONFLICT(persona_id) DO UPDATE SET last_natural_check_at=excluded.last_natural_check_at, updated_at=excluded.updated_at",
        (persona_id, stamp, stamp),
    )


def build_wake_prompt_context(
    settings: Settings,
    persona_id: str,
    *,
    source: str,
    reason: str = "",
    wakeup_id: str | None = None,
    studio_event_ids: list[str] | None = None,
    studio_delivery_out: dict[str, Any] | None = None,
) -> str:
    """组装自主唤醒上下文：只提供真实来源、原因与当前自主意图摘要，不编造理由。"""
    lines = ["【自主唤醒状态】"]
    clean_reason_text = reason.strip()
    if is_studio_notification_wake(source, clean_reason_text, wakeup_id):
        lines.append("唤醒来源：工作室完成通知（复用预约唤醒额度与护栏）。")
        lines.append(f"通知摘要：{clean_reason_text}。")
    elif source == "scheduled":
        lines.append(f"唤醒来源：你此前预约的自唤醒（ID: {wakeup_id or '未知'}）。")
        lines.append(f"唤醒原因：{clean_reason_text if clean_reason_text else '未填写具体原因'}。")
    else:
        lines.append("唤醒来源：自然唤醒（无特定事件或预约，只是获得一次自主活动机会；请勿编造唤醒理由）。")

    conn_q = connect(settings.db_path)
    try:
        cfg_ctx = cfg_mod.read_config(conn_q, settings, persona_id)
        quota = cfg_mod.wake_quota(conn_q, settings, persona_id)
    finally:
        conn_q.close()
    lines.append(
        f"今日唤醒额度：自唤醒已用 {quota['scheduled_used']}/{quota['scheduled_limit']}（余 {quota['scheduled_remaining']}），"
        f"自然唤醒已用 {quota['natural_used']}/{quota['natural_limit']}（余 {quota['natural_remaining']}）。"
    )

    today_local = cfg_mod.local_date_str(cfg_ctx, utcnow())
    open_todos = todos_mod.list_todos(settings, persona_id, statuses=["open"], limit=10)["items"]
    if open_todos:
        lines.append("当前进行中的自主待办：")
        for item in open_todos[:6]:
            confirmed_dt = _parse_utc(item.get("today_confirmed_at"))
            is_today = confirmed_dt is not None and cfg_mod.local_date_str(cfg_ctx, confirmed_dt) == today_local
            tag = "（今天想做）" if is_today else ""
            lines.append(f"- [{item['id']}] {item['title']}{tag}")
    active_thoughts = thoughts_mod.list_thoughts(settings, persona_id, limit=5)["items"]
    if active_thoughts:
        lines.append("最近记录的普通念头：")
        for item in active_thoughts[:5]:
            snippet = item["content"].replace("\n", " ")[:80]
            lines.append(f"- [{item['id']}] {snippet}")

    try:
        from . import studio_events
        rendered_evs: list[dict[str, Any]] = []
        studio_ctx = studio_events.build_studio_wake_context(
            settings,
            persona_id,
            event_ids=studio_event_ids,
            rendered_events_out=rendered_evs,
        )
        if studio_ctx:
            lines.append(studio_ctx)
            if studio_delivery_out is not None:
                studio_delivery_out["delivered_studio_event_ids"] = [
                    ev["id"] for ev in rendered_evs
                    if not bool(ev["payload"].get("notify_when_finished"))
                ]
                studio_delivery_out["studio_context_ok"] = True
        elif studio_delivery_out is not None:
            studio_delivery_out["delivered_studio_event_ids"] = []
            studio_delivery_out["studio_context_ok"] = True
    except Exception as exc:
        if studio_delivery_out is not None:
            studio_delivery_out["delivered_studio_event_ids"] = []
            studio_delivery_out["studio_context_ok"] = False
            studio_delivery_out["studio_context_error"] = type(exc).__name__

    try:
        from . import reading_autonomy_wake
        reading_ctx = reading_autonomy_wake.build_reading_wake_context(settings, persona_id)
        if reading_ctx:
            lines.append(reading_ctx)
    except Exception:
        pass

    lines.append(
        "说明：这是自主唤醒回合，用户当前不在场。你可以自由使用只读/记忆/自主意图工具（autonomy 分组），"
        "也可以给用户留言；如果决定此刻什么都不做、也不发言，请只输出 [NO_ACTION]。"
        "run_shell 与工作区文件工具在隔离工作区内默认可直接执行"
        + ("（当前已开启 run_shell 审批，需要当场确认的命令在本回合无法执行）" if shell_requires_approval(settings) else "")
        + "；其他需要用户当场确认的外部工具在自主回合会被拒绝，可先记为待办。"
    )
    return "\n".join(lines)


async def trigger_wake(
    settings: Settings,
    conversation_id: str,
    *,
    source: str = "natural",
    reason: str = "",
    wakeup_id: str | None = None,
    idempotency_key: str | None = None,
    enforce_limits: bool = True,
    now: datetime | None = None,
    studio_event_ids: list[str] | None = None,
    studio_notify_event_ids: list[str] | None = None,
) -> dict[str, Any]:
    """在短写事务内原子完成幂等复用／预约归属校验／人格额度领取，事务外执行模型回合。"""
    from contextlib import ExitStack
    with ExitStack() as stack:
        return await _trigger_registered(
            settings, conversation_id, stack, source=source, reason=reason, wakeup_id=wakeup_id,
            idempotency_key=idempotency_key, enforce_limits=enforce_limits, now=now,
            studio_event_ids=studio_event_ids, studio_notify_event_ids=studio_notify_event_ids,
        )


async def _trigger_registered(settings, conversation_id, stack, *, source, reason, wakeup_id,
                              idempotency_key, enforce_limits, now, studio_event_ids, studio_notify_event_ids):
    clean_source = str(source or "natural").strip()
    if clean_source not in WAKE_SOURCES:
        raise InvalidRequest("唤醒来源只能是 natural 或 scheduled")
    clean_reason = str(reason or "").strip()
    clean_wakeup_id = str(wakeup_id or "").strip() or None
    moment = now.astimezone(timezone.utc) if now is not None else utcnow()
    key = str(idempotency_key or "").strip() or f"wake:{new_id('wk')}"
    notice_text = format_wake_notice(clean_source, clean_reason, wakeup_id=clean_wakeup_id)

    is_replay = False
    existing_status: str | None = None
    prev_state: dict[str, Any] | None = None
    prev_wakeup: dict[str, Any] | None = None
    claimed_stamp: str | None = None
    claimed_today: str | None = None
    claimed_rowid: int | None = None
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conv = conn.execute(
                "SELECT id, persona_id, archived_at FROM daily_conversations WHERE id=?",
                (conversation_id,),
            ).fetchone()
            if conv is None or conv["archived_at"]:
                raise NotFound("会话不存在或已归档")
            persona_id = str(conv["persona_id"])
            activity_gate.register_tx(stack, conn, settings, persona_id, "wake")

            if is_studio_notification_wake(clean_source, clean_reason, clean_wakeup_id):
                from . import studio_controls
                s_en, s_reason = studio_controls.is_persona_studio_enabled(settings, persona_id, conn=conn)
                if not s_en:
                    raise Conflict(
                        studio_controls.format_disabled_message(s_reason),
                        detail={"code_hint": "persona_studio_disabled", "disabled_reason": s_reason or "user_paused"},
                    )

            existing = conn.execute(
                "SELECT * FROM daily_autonomous_wake_claims WHERE conversation_id=? AND idempotency_key=?",
                (conversation_id, key),
            ).fetchone()
            if existing is not None:
                if (
                    existing["persona_id"] != persona_id
                    or existing["source"] != clean_source
                    or (existing["reason"] or "") != clean_reason
                    or (existing["wakeup_id"] or None) != clean_wakeup_id
                ):
                    raise Conflict("相同请求标识不能更换唤醒来源、原因或预约")
                is_replay = True
                existing_status = str(existing["status"])
            else:
                if enforce_limits:
                    ok, why = check_eligibility(
                        conn, settings, persona_id, now=moment, source=clean_source, conversation_id=conversation_id,
                        check_natural_interval=False,
                    )
                    if not ok:
                        raise Conflict(f"当前不满足自主唤醒条件：{why}")

                prev_state = _state_row(conn, persona_id)
                expected_wake_at: str | None = None
                if clean_wakeup_id is not None:
                    expected_wake_at, prev_wakeup = _claim_scheduled_wakeup(
                        conn, persona_id, clean_wakeup_id, now=moment,
                    )

                stamp = _iso_utc(moment)
                claimed_stamp = stamp
                claimed_today = cfg_mod.local_date_str(cfg_mod.read_config(conn, settings, persona_id), moment)
                cur_claim = conn.execute(
                    "INSERT INTO daily_autonomous_wake_claims "
                    "(conversation_id, idempotency_key, persona_id, source, reason, wakeup_id, expected_wake_at, status, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, 'claimed', ?, ?)",
                    (conversation_id, key, persona_id, clean_source, clean_reason, clean_wakeup_id, expected_wake_at, stamp, stamp),
                )
                claimed_rowid = int(cur_claim.lastrowid or 0)
                record_wake_dispatched(
                    conn, settings, persona_id,
                    now=moment, source=clean_source, reason=clean_reason, turn_id="",
                )
    finally:
        conn.close()

    wake_meta = {
        "source": clean_source,
        "reason": clean_reason,
        "wakeup_id": clean_wakeup_id,
        "notice": notice_text,
        "studio_event_ids": list(studio_event_ids) if studio_event_ids is not None else None,
        "studio_notify_event_ids": list(studio_notify_event_ids) if studio_notify_event_ids is not None else None,
    }
    try:
        result = await daily_chat_stream.submit(
            settings,
            conversation_id,
            notice_text,
            key,
            streaming=False,
            wait=True,
            skip_distillation_check=True,
            wake_meta=wake_meta,
        )
    except Exception:
        # 注意：不捕获 asyncio.CancelledError（属于 BaseException）。
        # daily_chat_stream.submit 使用 asyncio.shield，调用方取消等待不会中止后台已受理线程，
        # 因此取消等待时绝不能退回已领取的额度或预约。
        if not is_replay:
            conn_err = connect(settings.db_path)
            try:
                with tx(conn_err):
                    turn_row = conn_err.execute(
                        "SELECT id FROM daily_turns WHERE conversation_id=? AND idempotency_key=?",
                        (conversation_id, key),
                    ).fetchone()
                    stamp = utcnow_iso()
                    if turn_row is None:
                        # 提交在建回合之前失败（0 次模型调用、无副作用）：释放本次领取、额度与预约，
                        # 但若期间已有更新的唤醒写入了冷却状态，绝不拿旧快照覆盖较新的冷却。
                        conn_err.execute(
                            "DELETE FROM daily_autonomous_wake_claims WHERE conversation_id=? AND idempotency_key=? AND status='claimed'",
                            (conversation_id, key),
                        )
                        if prev_state is not None:
                            cfg_err = cfg_mod.read_config(conn_err, settings, persona_id)
                            cur_state = _state_row(conn_err, persona_id)
                            same_day = cur_state.get("daily_wake_date") == claimed_today
                            quota_col = "daily_scheduled_count" if clean_source == "scheduled" else "daily_natural_count"
                            cur_used = int(cur_state.get(quota_col) or 0)
                            restored_count = max(0, cur_used - 1) if same_day else cur_used
                            latest_claim = conn_err.execute(
                                "SELECT created_at, source, reason, turn_id FROM daily_autonomous_wake_claims "
                                "WHERE persona_id=? ORDER BY rowid DESC LIMIT 1",
                                (persona_id,),
                            ).fetchone()
                            if latest_claim is not None:
                                latest_dt = _parse_utc(latest_claim["created_at"])
                                latest_cd = (
                                    _iso_utc(latest_dt + timedelta(minutes=int(cfg_err["cooldown_minutes"])))
                                    if latest_dt is not None else None
                                )
                                conn_err.execute(
                                    "UPDATE daily_autonomous_state SET "
                                    f"{quota_col}=?, last_wake_at=?, cooldown_until=?, last_wake_source=?, "
                                    "last_wake_reason=?, last_wake_turn_id=?, updated_at=? WHERE persona_id=?",
                                    (
                                        restored_count,
                                        latest_claim["created_at"],
                                        latest_cd,
                                        latest_claim["source"],
                                        latest_claim["reason"],
                                        latest_claim["turn_id"],
                                        stamp,
                                        persona_id,
                                    ),
                                )
                            else:
                                conn_err.execute(
                                    "UPDATE daily_autonomous_state SET "
                                    f"{quota_col}=?, last_wake_at=NULL, cooldown_until=NULL, last_wake_source=NULL, "
                                    "last_wake_reason=NULL, last_wake_turn_id=NULL, updated_at=? WHERE persona_id=?",
                                    (restored_count, stamp, persona_id),
                                )
                        if clean_wakeup_id and prev_wakeup is not None:
                            expected_claimed_status = "triggered" if prev_wakeup["repeat_kind"] == "once" else "scheduled"
                            conn_err.execute(
                                "UPDATE daily_self_wakeups SET "
                                "status=?, next_wake_at=?, trigger_count=?, last_triggered_at=?, last_triggered_turn_id=?, updated_at=? "
                                "WHERE id=? AND persona_id=? AND status=? AND last_triggered_at=? AND trigger_count=?",
                                (
                                    prev_wakeup["status"],
                                    prev_wakeup["next_wake_at"],
                                    prev_wakeup["trigger_count"],
                                    prev_wakeup["last_triggered_at"],
                                    prev_wakeup["last_triggered_turn_id"],
                                    stamp,
                                    clean_wakeup_id,
                                    persona_id,
                                    expected_claimed_status,
                                    claimed_stamp,
                                    prev_wakeup["trigger_count"] + 1,
                                ),
                            )
                    else:
                        conn_err.execute(
                            "UPDATE daily_autonomous_wake_claims SET status='failed', turn_id=?, updated_at=? "
                            "WHERE conversation_id=? AND idempotency_key=? AND status='claimed'",
                            (str(turn_row["id"]), stamp, conversation_id, key),
                        )
            finally:
                conn_err.close()
        raise

    if not is_replay or existing_status != "completed":
        turn_id = str((result.get("turn") or {}).get("id") or "")
        conn2 = connect(settings.db_path)
        try:
            with tx(conn2):
                stamp = utcnow_iso()
                conn2.execute(
                    "UPDATE daily_autonomous_wake_claims SET status='completed', turn_id=?, updated_at=? "
                    "WHERE conversation_id=? AND idempotency_key=?",
                    (turn_id or None, stamp, conversation_id, key),
                )
                if turn_id:
                    conn2.execute(
                        "UPDATE daily_autonomous_state SET last_wake_turn_id=?, updated_at=? WHERE persona_id=?",
                        (turn_id, stamp, persona_id),
                    )
                    if clean_wakeup_id:
                        conn2.execute(
                            "UPDATE daily_self_wakeups SET last_triggered_turn_id=?, updated_at=? "
                            "WHERE id=? AND persona_id=?",
                            (turn_id, stamp, clean_wakeup_id, persona_id),
                        )
        finally:
            conn2.close()
    if isinstance(result, dict):
        tid_for_meta = str(
            (result.get("turn") or {}).get("id")
            or result.get("turn_id")
            or result.get("id")
            or ""
        )
        confirmed_ids: list[str] | None = None
        c_meta = connect(settings.db_path)
        try:
            row_m = None
            if tid_for_meta:
                row_m = c_meta.execute(
                    "SELECT wake_meta_json FROM daily_turns WHERE id=?",
                    (tid_for_meta,),
                ).fetchone()
            if row_m is None:
                row_m = c_meta.execute(
                    "SELECT wake_meta_json FROM daily_turns WHERE conversation_id=? AND idempotency_key=? ORDER BY seq DESC LIMIT 1",
                    (conversation_id, key),
                ).fetchone()
            if row_m and row_m["wake_meta_json"]:
                parsed_m = json.loads(row_m["wake_meta_json"])
                if isinstance(parsed_m, dict):
                    if "delivered_studio_event_ids" in parsed_m:
                        raw_deliv = parsed_m.get("delivered_studio_event_ids")
                        confirmed_ids = [str(x) for x in raw_deliv if str(x).strip()] if isinstance(raw_deliv, list) else []
                    elif parsed_m.get("studio_context_ok") is False:
                        confirmed_ids = []
        except Exception:
            confirmed_ids = None
        finally:
            c_meta.close()
        result["confirmed_studio_event_ids"] = confirmed_ids
    return result
