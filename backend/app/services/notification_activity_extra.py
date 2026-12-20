"""Read-only activity summarizers for cognition reviews, shared user profile, and private letters.

Private letters expose envelope status only — never letter body text.
Shared user profile activities are always global (persona_id=None, persona_name='全局').
"""
from __future__ import annotations

import json
from typing import Any
from urllib.parse import quote, urlencode

from ..clock import utcnow_iso


def _safe_json(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        val = json.loads(raw)
        return val if isinstance(val, dict) else {}
    except (TypeError, ValueError):
        return {}


def summarize_cognition(conn, row: dict[str, Any]) -> dict[str, Any]:
    run = conn.execute(
        "SELECT id, persona_id, month, batch_no, status, summary, started_at, finished_at, created_at "
        "FROM daily_cognition_review_runs WHERE id=?",
        (row["source_id"],),
    ).fetchone()
    if not run:
        return {"state": "failed", "unified_status": "failed", "summary": "认知整理记录不可用", "issues": []}

    items = conn.execute(
        "SELECT action, applied_at FROM daily_cognition_review_items WHERE run_id=? AND persona_id=?",
        (run["id"], run["persona_id"]),
    ).fetchall()
    reviewed = len(items)
    applied = sum(1 for it in items if it["applied_at"])
    status_map = {
        "running": "processing",
        "planned": "processing",
        "applied": "processing",
        "done": "completed",
        "aborted": "failed",
    }
    unified = status_map.get(run["status"], "processing")
    summary_text = f"{run['month']} 月度认知整理 · 审查 {reviewed} 项，实际更新 {applied} 项"
    if unified == "failed":
        summary_text = f"{run['month']} 月度认知整理中断或未完成（已审查 {reviewed} 项，已应用 {applied} 项）"
    return {
        "state": unified,
        "unified_status": unified,
        "month": run["month"],
        "batch_no": run["batch_no"],
        "reviewed_count": reviewed,
        "updated_count": applied,
        "started_at": run["started_at"],
        "finished_at": run["finished_at"],
        "summary": summary_text,
        "needs_attention": unified == "failed",
        "issues": [],
    }


def summarize_user_profile(conn, row: dict[str, Any]) -> dict[str, Any]:
    job = conn.execute(
        "SELECT seq, job_key, kind, status, attempts, result_json, error, created_at, updated_at "
        "FROM daily_user_profile_jobs WHERE job_key=?",
        (row["source_id"],),
    ).fetchone()
    if not job:
        return {"state": "failed", "unified_status": "failed", "is_noop": False, "summary": "近况维护记录不可用", "issues": []}

    res = _safe_json(job["result_json"])
    kind_labels = {"message": "消息近况维护", "digest": "批次近况校对", "initialize": "近况初始化"}
    kind_label = kind_labels.get(job["kind"], "共享近况维护")

    status_map = {
        "queued": "pending",
        "waiting": "retrying",
        "running": "processing",
        "done": "completed",
        "failed": "failed",
        "skipped": "skipped",
    }
    unified = status_map.get(job["status"], "pending")

    changed = res.get("changed")
    change_count = res.get("change_count")
    if isinstance(change_count, int):
        has_changes = change_count > 0
    elif isinstance(changed, bool):
        has_changes = changed
    elif isinstance(res.get("operations"), list):
        has_changes = len(res["operations"]) > 0
    else:
        # Unknown legacy payload: treat initialize as meaningful, message with empty result as noop.
        has_changes = job["kind"] == "initialize" or bool(res.get("updated"))

    is_noop = unified == "completed" and not has_changes and job["kind"] == "message"
    if unified == "completed":
        if has_changes:
            cnt_txt = f"更新 {change_count} 项" if isinstance(change_count, int) else "已更新近况"
            summary = f"{kind_label} · {cnt_txt}"
        else:
            summary = f"{kind_label} · 无需变更"
    elif unified == "failed":
        summary = f"{kind_label}失败（已尝试 {job['attempts']} 次）"
    elif unified == "retrying":
        summary = f"{kind_label}等待重试（已尝试 {job['attempts']} 次）"
    elif unified == "skipped":
        summary = f"{kind_label}已跳过"
    else:
        summary = f"{kind_label}处理中"

    return {
        "state": unified,
        "unified_status": unified,
        "job_kind": job["kind"],
        "trigger_label": kind_label,
        "attempts": int(job["attempts"] or 0),
        "has_changes": has_changes,
        "change_count": change_count if isinstance(change_count, int) else None,
        "is_noop": is_noop,
        "started_at": job["created_at"],
        "finished_at": job["updated_at"] if unified in {"completed", "failed", "skipped"} else None,
        "summary": summary,
        "needs_attention": unified == "failed",
        "issues": [],
    }


def summarize_letter(conn, row: dict[str, Any]) -> dict[str, Any]:
    """Envelope-only private letter activity; never exposes body content."""
    letter = conn.execute(
        "SELECT id, persona_id, conversation_id, title, unlock_at, opened_at, status, created_at, updated_at "
        "FROM daily_private_letters WHERE id=?",
        (row["source_id"],),
    ).fetchone()
    if not letter:
        return {"state": "completed", "unified_status": "completed", "summary": "信箱动态", "issues": []}

    now = utcnow_iso()
    unlock_at = letter["unlock_at"]
    opened_at = letter["opened_at"]
    if opened_at:
        envelope = "已拆封"
        summary = "一封暗房来信已拆封"
    elif unlock_at and unlock_at > now:
        envelope = "待解锁"
        summary = "新增一封信，到达解锁时间后可拆封"
    else:
        envelope = "有信可拆"
        summary = "暗房信箱有新信可拆"

    return {
        "state": "completed",
        "unified_status": "completed",
        "envelope_status": envelope,
        "unlock_at": unlock_at,
        "opened_at": opened_at,
        "started_at": letter["created_at"],
        "finished_at": letter["created_at"],
        "summary": summary,
        "needs_attention": False,
        "issues": [],
    }
