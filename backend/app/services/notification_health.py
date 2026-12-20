"""Read-only runtime health view for Starcore Tab 3 ('运行状态').

Distinguishes three independent dimensions per background module:
  1. Setting state (enabled / disabled)
  2. Runtime state (fresh worker heartbeat / stale / stopped)
  3. Task progress (current task, stage, last progress, stalled warning)
"""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
from typing import Any

from ..clock import utcnow_iso
from .notifications import _readonly
from .daily_background_settings import scheduler_status as background_settings
from . import worker_heartbeat

STALL_THRESHOLD_SECONDS = 1800  # 30 minutes without progress update -> 待确认


def _age_seconds(iso: str | None) -> int | None:
    if not iso:
        return None
    try:
        dt = datetime.fromisoformat(iso.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        delta = int((datetime.now(timezone.utc) - dt).total_seconds())
        return max(0, delta)
    except ValueError:
        return None


def _is_stalled(active: bool, last_progress_at: str | None) -> bool:
    if not active:
        return False
    age = _age_seconds(last_progress_at)
    return age is not None and age >= STALL_THRESHOLD_SECONDS


def runtime_health(settings) -> dict[str, Any]:
    """Return read-only worker heartbeat + per-module health and task progress."""
    hb = worker_heartbeat.read(settings)
    worker_running = bool(hb.get("running"))
    loops = hb.get("loops") or {}
    now = utcnow_iso()

    with closing(_readonly(settings)) as conn:
        bg = background_settings(conn, settings)
        prof_doc = conn.execute(
            "SELECT enabled, revision, updated_at FROM daily_user_profile_document LIMIT 1"
        ).fetchone()
        profile_enabled = bool(prof_doc["enabled"]) if prof_doc else False

        modules: list[dict[str, Any]] = []

        # 1. Autonomous wake & scheduled wakeups
        wake_active = conn.execute(
            "SELECT c.idempotency_key, c.source, c.reason, c.updated_at, p.label AS persona_name "
            "FROM daily_autonomous_wake_claims c JOIN daily_personas p ON p.id=c.persona_id "
            "WHERE c.status='claimed' AND p.status='active' ORDER BY c.updated_at DESC LIMIT 1"
        ).fetchone()
        wake_last_ok = conn.execute(
            "SELECT MAX(updated_at) AS at FROM daily_autonomous_wake_claims WHERE status='completed'"
        ).fetchone()
        wake_last_fail = conn.execute(
            "SELECT MAX(updated_at) AS at FROM daily_autonomous_wake_claims WHERE status='failed'"
        ).fetchone()
        wake_pending_sched = conn.execute(
            "SELECT COUNT(*) AS cnt, MIN(next_wake_at) AS next_at FROM daily_self_wakeups WHERE status='scheduled'"
        ).fetchone()
        wake_setting = bg["wake_active"]
        wake_loop_on = bool(loops.get("autonomous_wake", False))
        wake_progress_at = wake_active["updated_at"] if wake_active else (wake_last_ok["at"] if wake_last_ok else None)
        modules.append({
            "key": "autonomous_wake",
            "name": "自主唤醒与预约调度",
            "setting_enabled": wake_setting,
            "setting_label": "已开启" if wake_setting else "已关闭",
            "worker_running": worker_running,
            "loop_active": worker_running and wake_loop_on,
            "runtime_label": "后台在线" if (worker_running and wake_loop_on) else ("已停用" if worker_running and not wake_loop_on else "后台离线"),
            "current_task": (
                f"{wake_active['persona_name']} · {'预约唤醒' if wake_active['source']=='scheduled' else '自然唤醒'}"
                + (f"（{wake_active['reason']}）" if wake_active["reason"] else "")
                if wake_active
                else None
            ),
            "current_stage": "正在执行唤醒回合" if wake_active else "空闲待命",
            "last_progress_at": wake_progress_at,
            "stalled": _is_stalled(wake_active is not None, wake_progress_at),
            "pending_count": int(wake_pending_sched["cnt"] or 0) if wake_pending_sched else 0,
            "pending_hint": f"下一预约：{wake_pending_sched['next_at']}" if wake_pending_sched and wake_pending_sched["next_at"] else None,
            "failed_count": 0,
            "recent_success_at": wake_last_ok["at"] if wake_last_ok else None,
            "recent_failure_at": wake_last_fail["at"] if wake_last_fail else None,
        })

        # 2. Nightly consolidation
        nightly_active = conn.execute(
            "SELECT r.id, r.status, r.run_date, r.updated_at, r.fail_count, p.label AS persona_name "
            "FROM daily_nightly_runs r JOIN daily_personas p ON p.id=r.persona_id "
            "WHERE r.status IN ('planning','executing') AND p.status='active' "
            "ORDER BY r.updated_at DESC LIMIT 1"
        ).fetchone()
        nightly_done_cnt = nightly_rem_cnt = 0
        nightly_stage = "空闲待命"
        if nightly_active:
            p_rows = conn.execute(
                "SELECT status, COUNT(*) AS cnt FROM daily_nightly_plan_items WHERE run_id=? GROUP BY status",
                (nightly_active["id"],),
            ).fetchall()
            counts = {r["status"]: int(r["cnt"] or 0) for r in p_rows}
            nightly_done_cnt = counts.get("succeeded", 0) + counts.get("no_change", 0)
            nightly_rem_cnt = counts.get("planned", 0) + counts.get("running", 0) + counts.get("artifact_ready", 0)
            if nightly_active["status"] == "planning":
                nightly_stage = "规划本轮整理项"
            else:
                nightly_stage = f"本轮已完成 {nightly_done_cnt} 项，剩余 {nightly_rem_cnt} 项"
        nightly_ok = conn.execute("SELECT MAX(updated_at) AS at FROM daily_nightly_runs WHERE status IN ('completed','skipped')").fetchone()
        nightly_fail = conn.execute("SELECT MAX(updated_at) AS at FROM daily_nightly_runs WHERE status='failed'").fetchone()
        nightly_setting = bool(bg["nightly_consolidation_enabled"])
        nightly_loop_on = bool(loops.get("nightly_consolidation", False))
        nightly_progress_at = nightly_active["updated_at"] if nightly_active else (nightly_ok["at"] if nightly_ok else None)
        modules.append({
            "key": "nightly_consolidation",
            "name": "夜间主题整理",
            "setting_enabled": nightly_setting,
            "setting_label": "已开启" if nightly_setting else "已关闭",
            "worker_running": worker_running,
            "loop_active": worker_running and nightly_loop_on,
            "runtime_label": "后台在线" if (worker_running and nightly_loop_on) else ("已停用" if worker_running and not nightly_loop_on else "后台离线"),
            "current_task": f"{nightly_active['persona_name']} · {nightly_active['run_date']} 夜间整理" if nightly_active else None,
            "current_stage": nightly_stage,
            "last_progress_at": nightly_progress_at,
            "stalled": _is_stalled(nightly_active is not None, nightly_progress_at),
            "pending_count": nightly_rem_cnt,
            "pending_hint": None,
            "failed_count": int(nightly_active["fail_count"] or 0) if nightly_active else 0,
            "recent_success_at": nightly_ok["at"] if nightly_ok else None,
            "recent_failure_at": nightly_fail["at"] if nightly_fail else None,
        })

        # 3. Atomic memory distillation
        atomic_active = conn.execute(
            "SELECT d.id, d.status, d.updated_at, p.label AS persona_name "
            "FROM daily_distillations d JOIN daily_personas p ON p.id=d.persona_id "
            "WHERE d.status IN ('running','staged') AND p.status='active' "
            "ORDER BY d.updated_at DESC LIMIT 1"
        ).fetchone()
        atomic_ok = conn.execute("SELECT MAX(updated_at) AS at FROM daily_distillations WHERE status='succeeded'").fetchone()
        atomic_fail = conn.execute("SELECT MAX(updated_at) AS at FROM daily_distillations WHERE status='failed'").fetchone()
        paused_convs = conn.execute(
            "SELECT COUNT(*) AS cnt FROM daily_conversations WHERE distill_auto_paused=1 AND archived_at IS NULL"
        ).fetchone()
        atomic_progress_at = atomic_active["updated_at"] if atomic_active else (atomic_ok["at"] if atomic_ok else None)
        modules.append({
            "key": "atomic_distillation",
            "name": "原子记忆整理",
            "setting_enabled": True,
            "setting_label": "已开启",
            "worker_running": worker_running,
            "loop_active": worker_running,
            "runtime_label": "后台在线" if worker_running else "后台离线",
            "current_task": f"{atomic_active['persona_name']} · 原子整理批次" if atomic_active else None,
            "current_stage": (
                "暂存待发布" if atomic_active and atomic_active["status"] == "staged"
                else "正在整理对话" if atomic_active
                else "空闲待命"
            ),
            "last_progress_at": atomic_progress_at,
            "stalled": _is_stalled(atomic_active is not None, atomic_progress_at),
            "pending_count": 0,
            "pending_hint": f"{paused_convs['cnt']} 个会话已暂停自动整理" if paused_convs and int(paused_convs["cnt"] or 0) > 0 else None,
            "failed_count": int(paused_convs["cnt"] or 0) if paused_convs else 0,
            "recent_success_at": atomic_ok["at"] if atomic_ok else None,
            "recent_failure_at": atomic_fail["at"] if atomic_fail else None,
        })

        # 4. Recall index maintenance
        idx_stats = conn.execute(
            "SELECT "
            "SUM(CASE WHEN status='running' THEN 1 ELSE 0 END) AS running_cnt, "
            "SUM(CASE WHEN status IN ('pending','retry') THEN 1 ELSE 0 END) AS pending_cnt, "
            "SUM(CASE WHEN status='failed' THEN 1 ELSE 0 END) AS failed_cnt, "
            "MAX(CASE WHEN status='running' THEN updated_at END) AS running_at, "
            "MAX(CASE WHEN status='succeeded' THEN finished_at END) AS last_ok, "
            "MAX(CASE WHEN status='failed' THEN updated_at END) AS last_fail "
            "FROM daily_recall_index_jobs"
        ).fetchone()
        idx_running = int(idx_stats["running_cnt"] or 0) if idx_stats else 0
        idx_pending = int(idx_stats["pending_cnt"] or 0) if idx_stats else 0
        idx_failed = int(idx_stats["failed_cnt"] or 0) if idx_stats else 0
        idx_progress_at = (idx_stats["running_at"] if idx_running else idx_stats["last_ok"]) if idx_stats else None
        modules.append({
            "key": "recall_index",
            "name": "记忆召回索引",
            "setting_enabled": True,
            "setting_label": "已开启",
            "worker_running": worker_running,
            "loop_active": worker_running and bool(loops.get("recall_index", worker_running)),
            "runtime_label": "后台在线" if worker_running else "后台离线",
            "current_task": f"正在更新 {idx_running} 项索引" if idx_running else None,
            "current_stage": (
                f"处理中 {idx_running} 项，排队 {idx_pending} 项" if idx_running or idx_pending
                else "索引已同步"
            ),
            "last_progress_at": idx_progress_at,
            "stalled": _is_stalled(idx_running > 0, idx_progress_at),
            "pending_count": idx_pending,
            "pending_hint": None,
            "failed_count": idx_failed,
            "recent_success_at": idx_stats["last_ok"] if idx_stats else None,
            "recent_failure_at": idx_stats["last_fail"] if idx_stats else None,
        })

        # 5. Shared user profile maintenance (global, current epoch only for active/failed counts)
        prof_epoch_row = conn.execute("SELECT epoch FROM daily_user_profile_document WHERE id=1").fetchone()
        prof_epoch = int(prof_epoch_row["epoch"]) if prof_epoch_row else 1
        prof_stats = conn.execute(
            "SELECT "
            "SUM(CASE WHEN status='running' AND epoch=? THEN 1 ELSE 0 END) AS running_cnt, "
            "SUM(CASE WHEN status IN ('queued','waiting') AND epoch=? THEN 1 ELSE 0 END) AS pending_cnt, "
            "SUM(CASE WHEN status='failed' AND epoch=? THEN 1 ELSE 0 END) AS failed_cnt, "
            "MAX(CASE WHEN status='running' AND epoch=? THEN updated_at END) AS running_at, "
            "MAX(CASE WHEN status='done' THEN updated_at END) AS last_ok, "
            "MAX(CASE WHEN status='failed' AND epoch=? THEN updated_at END) AS last_fail "
            "FROM daily_user_profile_jobs",
            (prof_epoch, prof_epoch, prof_epoch, prof_epoch, prof_epoch),
        ).fetchone()
        p_running = int(prof_stats["running_cnt"] or 0) if prof_stats else 0
        p_pending = int(prof_stats["pending_cnt"] or 0) if prof_stats else 0
        p_failed = int(prof_stats["failed_cnt"] or 0) if prof_stats else 0
        p_loop_on = bool(loops.get("user_profile", False))
        p_progress_at = (prof_stats["running_at"] if p_running else prof_stats["last_ok"]) if prof_stats else None
        modules.append({
            "key": "user_profile",
            "name": "共享用户近况维护",
            "setting_enabled": profile_enabled,
            "setting_label": "已开启" if profile_enabled else "已关闭",
            "worker_running": worker_running,
            "loop_active": worker_running and p_loop_on,
            "runtime_label": "后台在线" if (worker_running and p_loop_on) else ("已停用" if worker_running and not p_loop_on else "后台离线"),
            "current_task": f"正在处理 {p_running} 项近况更新" if p_running else None,
            "current_stage": (
                f"处理中 {p_running} 项，排队 {p_pending} 项" if p_running or p_pending
                else "空闲待命"
            ),
            "last_progress_at": p_progress_at,
            "stalled": _is_stalled(p_running > 0, p_progress_at),
            "pending_count": p_pending,
            "pending_hint": None,
            "failed_count": p_failed,
            "recent_success_at": prof_stats["last_ok"] if prof_stats else None,
            "recent_failure_at": prof_stats["last_fail"] if prof_stats else None,
        })

        # 6. Monthly cognition review
        cog_active = conn.execute(
            "SELECT r.month, r.status, r.started_at, p.label AS persona_name "
            "FROM daily_cognition_review_runs r JOIN daily_personas p ON p.id=r.persona_id "
            "WHERE r.status IN ('running','planned','applied') AND p.status='active' "
            "ORDER BY r.started_at DESC LIMIT 1"
        ).fetchone()
        cog_ok = conn.execute("SELECT MAX(finished_at) AS at FROM daily_cognition_review_runs WHERE status='done'").fetchone()
        cog_fail = conn.execute("SELECT MAX(finished_at) AS at FROM daily_cognition_review_runs WHERE status='aborted'").fetchone()
        cog_progress_at = cog_active["started_at"] if cog_active else (cog_ok["at"] if cog_ok else None)
        cog_loop_on = bool(loops.get("cognition_review", True))
        modules.append({
            "key": "cognition_review",
            "name": "月度认知整理",
            "setting_enabled": cog_loop_on,
            "setting_label": "已开启" if cog_loop_on else "已关闭",
            "worker_running": worker_running,
            "loop_active": worker_running and cog_loop_on,
            "runtime_label": "后台在线" if (worker_running and cog_loop_on) else ("已停用" if worker_running else "后台离线"),
            "current_task": f"{cog_active['persona_name']} · {cog_active['month']} 认知复盘" if cog_active else None,
            "current_stage": (
                {"running": "正在审查", "planned": "已规划待应用", "applied": "收尾中"}.get(cog_active["status"], "处理中")
                if cog_active
                else "空闲待命"
            ),
            "last_progress_at": cog_progress_at,
            "stalled": _is_stalled(cog_active is not None, cog_progress_at),
            "pending_count": 0,
            "pending_hint": None,
            "failed_count": 0,
            "recent_success_at": cog_ok["at"] if cog_ok else None,
            "recent_failure_at": cog_fail["at"] if cog_fail else None,
        })

    return {
        "checked_at": now,
        "worker": {
            "running": worker_running,
            "status_label": "后台在线" if worker_running else ("心跳过期" if hb.get("updated_at") else "未检测到心跳"),
            "updated_at": hb.get("updated_at"),
            "age_seconds": hb.get("age_seconds"),
            "pid": hb.get("pid"),
            "loops": loops,
        },
        "modules": modules,
    }
