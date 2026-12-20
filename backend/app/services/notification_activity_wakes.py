"""Read-only autonomous wake summaries and on-demand turn process timelines.

Queries strictly by turn_id / wake claim without requiring assistant_message_id,
so silent, failed, interrupted, and waiting-confirmation wakes remain inspectable.
"""
from __future__ import annotations

from collections import Counter
from contextlib import closing
from datetime import datetime
import json
from typing import Any
from urllib.parse import quote, urlencode

from ..errors import NotFound
from .notifications import _readonly


def _parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _duration_ms(started_at: str | None, finished_at: str | None) -> int | None:
    start, end = _parse_iso(started_at), _parse_iso(finished_at)
    if not start or not end:
        return None
    delta = int((end - start).total_seconds() * 1000)
    return delta if delta >= 0 else None


def _safe_json(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except (TypeError, ValueError):
        return {}


def _tool_counts_for_turn(conn, turn_id: str | None) -> dict[str, int]:
    counts = {
        "total": 0,
        "succeeded": 0,
        "failed": 0,
        "unknown": 0,
        "denied": 0,
        "running": 0,
        "pending": 0,
    }
    if not turn_id:
        return counts
    rows = conn.execute(
        "SELECT status, COUNT(*) AS cnt FROM daily_tool_executions WHERE turn_id=? GROUP BY status",
        (turn_id,),
    ).fetchall()
    for r in rows:
        st = r["status"]
        cnt = int(r["cnt"] or 0)
        counts["total"] += cnt
        if st in counts:
            counts[st] = cnt
    return counts


def _autonomy_changes_for_turn(conn, turn_id: str | None) -> dict[str, Any]:
    result = {
        "thoughts_created": 0,
        "todos_created": 0,
        "todos_completed": 0,
        "todos_abandoned": 0,
        "wakeups_created": 0,
        "wakeups_cancelled": 0,
        "total": 0,
    }
    if not turn_id:
        return result
    thoughts = conn.execute(
        "SELECT COUNT(*) AS cnt FROM daily_thoughts WHERE source_turn_id=?",
        (turn_id,),
    ).fetchone()
    result["thoughts_created"] = int(thoughts["cnt"] or 0) if thoughts else 0

    todos = conn.execute(
        "SELECT status, COUNT(*) AS cnt FROM daily_todos WHERE source_turn_id=? GROUP BY status",
        (turn_id,),
    ).fetchall()
    for r in todos:
        cnt = int(r["cnt"] or 0)
        result["todos_created"] += cnt
        if r["status"] in ("done", "completed"):
            result["todos_completed"] += cnt
        elif r["status"] == "abandoned":
            result["todos_abandoned"] += cnt

    # Also count todos confirmed/completed in this turn even if created earlier.
    confirmed = conn.execute(
        "SELECT COUNT(*) AS cnt FROM daily_todos WHERE last_confirmed_turn_id=? AND (source_turn_id IS NULL OR source_turn_id!=?)",
        (turn_id, turn_id),
    ).fetchone()
    extra_confirmed = int(confirmed["cnt"] or 0) if confirmed else 0
    if extra_confirmed:
        result["todos_confirmed"] = extra_confirmed

    wakeups = conn.execute(
        "SELECT status, COUNT(*) AS cnt FROM daily_self_wakeups WHERE source_turn_id=? GROUP BY status",
        (turn_id,),
    ).fetchall()
    for r in wakeups:
        cnt = int(r["cnt"] or 0)
        result["wakeups_created"] += cnt
        if r["status"] == "cancelled":
            result["wakeups_cancelled"] += cnt

    result["total"] = (
        result["thoughts_created"]
        + result["todos_created"]
        + extra_confirmed
        + result["wakeups_created"]
    )
    return result


def summarize_wake(conn, row: dict[str, Any]) -> dict[str, Any]:
    """Build unified activity stats for one autonomous wake claim."""
    cid = row["conversation_id"]
    idem_key = row["source_id"]
    claim = conn.execute(
        "SELECT * FROM daily_autonomous_wake_claims WHERE conversation_id=? AND idempotency_key=?",
        (cid, idem_key),
    ).fetchone()
    if not claim:
        return {
            "state": "failed",
            "unified_status": "failed",
            "trigger_kind": "natural",
            "trigger_label": "自然唤醒",
            "reason": "",
            "tool_counts": _tool_counts_for_turn(conn, None),
            "autonomy": _autonomy_changes_for_turn(conn, None),
            "has_reply": False,
            "silent": True,
            "no_other_action": True,
            "needs_attention": False,
            "issues": [],
        }

    turn_id = claim["turn_id"]
    turn = (
        conn.execute("SELECT * FROM daily_turns WHERE id=?", (turn_id,)).fetchone()
        if turn_id
        else None
    )
    wake_meta = _safe_json(turn["wake_meta_json"] if turn else None)
    reason = (claim["reason"] or wake_meta.get("reason") or "").strip()
    if not reason and claim["wakeup_id"]:
        wk = conn.execute(
            "SELECT reason FROM daily_self_wakeups WHERE id=?", (claim["wakeup_id"],)
        ).fetchone()
        if wk and wk["reason"]:
            reason = str(wk["reason"]).strip()

    from .daily_autonomy_wake import is_studio_notification_wake
    trigger_kind = claim["source"] or "natural"
    if is_studio_notification_wake(trigger_kind, reason, claim["wakeup_id"]):
        trigger_label = "工作室完成通知"
    elif trigger_kind == "scheduled":
        trigger_label = "预约唤醒"
    else:
        trigger_label = "自然唤醒"

    tool_counts = _tool_counts_for_turn(conn, turn_id)
    autonomy = _autonomy_changes_for_turn(conn, turn_id)

    pending_approvals = 0
    if turn_id:
        pa = conn.execute(
            "SELECT COUNT(*) AS cnt FROM daily_tool_approvals WHERE turn_id=? AND status='pending'",
            (turn_id,),
        ).fetchone()
        pending_approvals = int(pa["cnt"] or 0) if pa else 0

    latest_attempt = (
        conn.execute(
            "SELECT id, attempt_no, status, error_code, created_at, finished_at "
            "FROM daily_turn_attempts WHERE turn_id=? ORDER BY attempt_no DESC LIMIT 1",
            (turn_id,),
        ).fetchone()
        if turn_id
        else None
    )

    waiting_seg = False
    if turn_id:
        ws = conn.execute(
            "SELECT 1 FROM daily_chat_display_segments WHERE turn_id=? AND status='waiting_confirmation' LIMIT 1",
            (turn_id,),
        ).fetchone()
        waiting_seg = ws is not None

    has_reply = bool(turn and turn["assistant_message_id"])
    attempt_status = latest_attempt["status"] if latest_attempt else None
    turn_status = turn["status"] if turn else None
    error_code = (turn["error_code"] if turn else None) or (
        latest_attempt["error_code"] if latest_attempt else None
    )

    # Determine unified 9-state status strictly from durable facts.
    if pending_approvals > 0 or waiting_seg:
        unified_status = "waiting_confirmation"
    elif claim["status"] == "claimed" and turn_status in (None, "pending"):
        unified_status = "processing"
    elif (
        tool_counts["unknown"] > 0
        or attempt_status == "interrupted"
        or error_code in {"interrupted", "cancelled", "stream_interrupted"}
    ):
        unified_status = "interrupted"
    elif claim["status"] == "failed" or turn_status == "failed":
        unified_status = "failed"
    elif (claim["status"] == "completed" or turn_status == "completed") and (
        tool_counts["failed"] > 0 or tool_counts["denied"] > 0
    ):
        unified_status = "partial"
    elif claim["status"] == "completed" or turn_status == "completed":
        unified_status = "completed"
    else:
        unified_status = "pending"

    no_other_action = (
        tool_counts["total"] == 0 and autonomy["total"] == 0 and not has_reply
    )
    needs_attention = unified_status in {
        "waiting_confirmation",
        "failed",
        "interrupted",
    } or tool_counts["unknown"] > 0

    started_at = turn["created_at"] if turn else claim["created_at"]
    finished_at = (
        (latest_attempt["finished_at"] if latest_attempt and latest_attempt["finished_at"] else None)
        or (turn["updated_at"] if turn and turn_status in {"completed", "failed"} else None)
        or (claim["updated_at"] if claim["status"] in {"completed", "failed"} else None)
    )
    duration_ms = _duration_ms(started_at, finished_at)

    persona_id = row["persona_id"]
    reply_target = None
    if has_reply:
        reply_target = (
            "/daily/"
            + quote(persona_id, safe="")
            + "?"
            + urlencode({"conversation": cid, "message": turn["assistant_message_id"]})
        )
    conversation_target = (
        "/daily/" + quote(persona_id, safe="") + "?" + urlencode({"conversation": cid})
    )

    # Human-readable summary lines (no extra model calls).
    summary_parts: list[str] = []
    if tool_counts["total"] > 0:
        t_bits = []
        if tool_counts["succeeded"]:
            t_bits.append(f"{tool_counts['succeeded']} 次成功")
        if tool_counts["failed"]:
            t_bits.append(f"{tool_counts['failed']} 次失败")
        if tool_counts["unknown"]:
            t_bits.append(f"{tool_counts['unknown']} 次结果待核实")
        if tool_counts["denied"]:
            t_bits.append(f"{tool_counts['denied']} 次被拒绝")
        if tool_counts["running"] or tool_counts["pending"]:
            t_bits.append(f"{tool_counts['running'] + tool_counts['pending']} 次进行中")
        summary_parts.append("工具：" + "，".join(t_bits))

    auto_bits = []
    if autonomy["todos_completed"]:
        auto_bits.append(f"完成 {autonomy['todos_completed']} 项待办")
    if autonomy["todos_created"] - autonomy["todos_completed"] - autonomy["todos_abandoned"] > 0:
        auto_bits.append(
            f"新增 {autonomy['todos_created'] - autonomy['todos_completed'] - autonomy['todos_abandoned']} 项待办"
        )
    if autonomy["thoughts_created"]:
        auto_bits.append(f"记录 {autonomy['thoughts_created']} 条念头")
    if autonomy["wakeups_created"]:
        auto_bits.append(f"预约 {autonomy['wakeups_created']} 次唤醒")
    if auto_bits:
        summary_parts.append("；".join(auto_bits))

    if has_reply:
        summary_parts.append("已发送聊天回复")
    elif no_other_action and unified_status == "completed":
        summary_parts.append("本次未记录其他行动，也没有发送聊天消息")
    else:
        summary_parts.append("本次没有发送聊天消息")

    return {
        "state": unified_status,
        "unified_status": unified_status,
        "trigger_kind": trigger_kind,
        "trigger_label": trigger_label,
        "reason": reason,
        "wakeup_id": claim["wakeup_id"],
        "turn_id": turn_id,
        "attempt_id": latest_attempt["id"] if latest_attempt else None,
        "attempt_count": int(turn["attempt_count"] or 1) if turn else 0,
        "error_code": error_code,
        "started_at": started_at,
        "finished_at": finished_at,
        "duration_ms": duration_ms,
        "tool_counts": tool_counts,
        "pending_approvals": pending_approvals,
        "autonomy": autonomy,
        "has_reply": has_reply,
        "assistant_message_id": turn["assistant_message_id"] if turn else None,
        "silent": not has_reply,
        "no_other_action": no_other_action,
        "needs_attention": needs_attention,
        "summary": " · ".join(summary_parts),
        "reply_target": reply_target,
        "conversation_target": conversation_target,
        "issues": [],
    }


def get_turn_process(
    settings,
    *,
    persona_id: str,
    conversation_id: str,
    turn_id: str | None = None,
    claim_key: str | None = None,
) -> dict[str, Any]:
    """Read on-demand process timeline for a wake/turn strictly scoped to persona + conversation."""
    with closing(_readonly(settings)) as conn:
        conv = conn.execute(
            "SELECT id, persona_id, title FROM daily_conversations WHERE id=? AND persona_id=? AND archived_at IS NULL",
            (conversation_id, persona_id),
        ).fetchone()
        if not conv:
            raise NotFound("对应会话不存在或不属于当前人格")

        claim = None
        if claim_key:
            claim = conn.execute(
                "SELECT * FROM daily_autonomous_wake_claims WHERE conversation_id=? AND idempotency_key=? AND persona_id=?",
                (conversation_id, claim_key, persona_id),
            ).fetchone()
            if not claim:
                raise NotFound("该次唤醒记录不存在")
            turn_id = turn_id or claim["turn_id"]

        turn = (
            conn.execute(
                "SELECT * FROM daily_turns WHERE id=? AND conversation_id=?",
                (turn_id, conversation_id),
            ).fetchone()
            if turn_id
            else None
        )
        if not claim and not turn:
            raise NotFound("该回合记录不存在")

        attempts = (
            [
                dict(r)
                for r in conn.execute(
                    "SELECT id, attempt_no, status, error_code, created_at, finished_at "
                    "FROM daily_turn_attempts WHERE turn_id=? ORDER BY attempt_no ASC",
                    (turn["id"],),
                ).fetchall()
            ]
            if turn
            else []
        )

        # Build tool execution timeline joined with display segments for SavedToolDialog reuse.
        tools: list[dict[str, Any]] = []
        if turn:
            seg_rows = conn.execute(
                "SELECT id, attempt_id, ordinal, call_id, tool_name, status, arguments_preview, result_preview, updated_at "
                "FROM daily_chat_display_segments "
                "WHERE conversation_id=? AND turn_id=? AND kind='tool' ORDER BY ordinal ASC",
                (conversation_id, turn["id"]),
            ).fetchall()
            seg_by_call: dict[tuple[str, str], dict[str, Any]] = {}
            for s in seg_rows:
                if s["call_id"]:
                    seg_by_call[(s["attempt_id"], s["call_id"])] = dict(s)

            exec_rows = conn.execute(
                "SELECT id, attempt_id, model_call_id, tool_name, args_json, status, result_excerpt, "
                "truncated, error_code, error_message, started_at, finished_at, created_at "
                "FROM daily_tool_executions WHERE turn_id=? ORDER BY created_at ASC, rowid ASC",
                (turn["id"],),
            ).fetchall()
            for ex in exec_rows:
                seg = (
                    seg_by_call.get((ex["attempt_id"], ex["model_call_id"]))
                    if ex["attempt_id"] and ex["model_call_id"]
                    else None
                )
                result_preview = (
                    (seg["result_preview"] if seg and seg.get("result_preview") else None)
                    or (ex["result_excerpt"] or "")
                    or (ex["error_message"] or "")
                )
                if len(result_preview) > 180:
                    result_preview = result_preview[:180] + "…"
                tools.append(
                    {
                        "id": ex["id"],
                        "tool_name": ex["tool_name"],
                        "status": ex["status"],
                        "started_at": ex["started_at"] or ex["created_at"],
                        "finished_at": ex["finished_at"],
                        "duration_ms": _duration_ms(
                            ex["started_at"] or ex["created_at"], ex["finished_at"]
                        ),
                        "arguments_preview": (
                            seg["arguments_preview"]
                            if seg and seg.get("arguments_preview")
                            else (ex["args_json"] or "")[:140]
                        ),
                        "result_preview": result_preview,
                        "error_code": ex["error_code"],
                        # Fields to open existing SavedToolDialog cleanly:
                        "conversation_id": conversation_id,
                        "turn_id": turn["id"],
                        "attempt_id": ex["attempt_id"],
                        "segment_id": seg["id"] if seg else None,
                        # Fallback detail payload when no display segment exists (e.g. legacy):
                        "fallback_arguments": ex["args_json"] if not seg else None,
                        "fallback_result": (ex["result_excerpt"] or ex["error_message"] or "")
                        if not seg
                        else None,
                    }
                )

        approvals = (
            [
                {
                    "id": r["id"],
                    "tool_id": r["tool_id"],
                    "status": r["status"],
                    "display": _safe_json(r["display_json"]),
                    "requested_at": r["requested_at"],
                    "decided_at": r["decided_at"],
                }
                for r in conn.execute(
                    "SELECT id, tool_id, status, display_json, requested_at, decided_at "
                    "FROM daily_tool_approvals WHERE turn_id=? ORDER BY requested_at ASC",
                    (turn["id"],),
                ).fetchall()
            ]
            if turn
            else []
        )

        thoughts = (
            [
                {"id": r["id"], "content": r["content"][:160], "status": r["status"], "created_at": r["created_at"]}
                for r in conn.execute(
                    "SELECT id, content, status, created_at FROM daily_thoughts WHERE source_turn_id=? ORDER BY created_at ASC",
                    (turn["id"],),
                ).fetchall()
            ]
            if turn
            else []
        )
        todos = (
            [
                {"id": r["id"], "title": r["title"], "status": r["status"], "updated_at": r["updated_at"]}
                for r in conn.execute(
                    "SELECT id, title, status, updated_at FROM daily_todos "
                    "WHERE source_turn_id=? OR last_confirmed_turn_id=? ORDER BY updated_at ASC",
                    (turn["id"], turn["id"]),
                ).fetchall()
            ]
            if turn
            else []
        )
        wakeups = (
            [
                {"id": r["id"], "reason": r["reason"], "status": r["status"], "next_wake_at": r["next_wake_at"]}
                for r in conn.execute(
                    "SELECT id, reason, status, next_wake_at FROM daily_self_wakeups WHERE source_turn_id=? ORDER BY created_at ASC",
                    (turn["id"],),
                ).fetchall()
            ]
            if turn
            else []
        )

        return {
            "persona_id": persona_id,
            "conversation_id": conversation_id,
            "conversation_name": conv["title"],
            "claim": (
                {
                    "source": claim["source"],
                    "reason": claim["reason"],
                    "status": claim["status"],
                    "created_at": claim["created_at"],
                    "updated_at": claim["updated_at"],
                }
                if claim
                else None
            ),
            "turn": (
                {
                    "id": turn["id"],
                    "status": turn["status"],
                    "turn_kind": turn["turn_kind"],
                    "attempt_count": turn["attempt_count"],
                    "error_code": turn["error_code"],
                    "has_reply": bool(turn["assistant_message_id"]),
                    "assistant_message_id": turn["assistant_message_id"],
                    "created_at": turn["created_at"],
                    "updated_at": turn["updated_at"],
                }
                if turn
                else None
            ),
            "attempts": attempts,
            "tools": tools,
            "approvals": approvals,
            "autonomy_changes": {
                "thoughts": thoughts,
                "todos": todos,
                "wakeups": wakeups,
            },
        }
