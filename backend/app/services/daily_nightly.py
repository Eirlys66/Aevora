"""夜间主题巩固（Phase 2 / v127）：凌晨 05:00 主对话模型自主整理。

彻底取代旧版实时小模型分拣、14 天候选池、stalled 状态机与四条旧主题后台循环。

职责边界（本模块只做调度与状态机，不直接发模型请求或写主题正文）：
- **第 1 步（规划）** 与 **第 2 步（执行）** 的模型调用与产物写盘，分别由
  ``_plan_step1`` / ``_execute_step2`` 承担（P2-C / P2-D 阶段填充）。
- 本模块负责：**先恢复未终结历史任务**（最高优先级）、05:00 切日补跑、
  熬夜顺延、零新增跳过、跨夜域公平轮转、以及常驻循环。

触发与恢复硬顺序（规格书 5.1）：
1. 每轮先扫描并恢复历史未终结的夜间运行与计划单（含昨夜遗留 ``planned``、
   ``artifact_ready``、租约过期的 ``running``），不因今日零新增被跳过；
2. 历史未终结任务处理完毕，才进入当日新规划判断；
3. 新规划护栏：本地时区 05:00 切日补跑、最近 15 分钟有新消息则顺延、零新增跳过。
"""

from __future__ import annotations

import json
import logging
import threading
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from . import daily_persona_activity as activity_gate
from ..clock import utcnow_iso
from ..config import Settings
from ..db import connect
from ..ids import new_id
from . import daily_background_settings

log = logging.getLogger(__name__)

# 本地时区凌晨切日时刻（小时）。规格书固定 05:00。
NIGHTLY_HOUR = 5
# 熬夜防撞车：最近 N 分钟内有新对话消息则顺延（秒）。
RECENT_MESSAGE_WINDOW_SECONDS = 15 * 60
# 熬夜顺延等待：20~30 分钟。
DEBOUNCE_MIN_SECONDS = 20 * 60
DEBOUNCE_MAX_SECONDS = 30 * 60
# 过期 running 接管重试上限：首次 1 + 重试 2 = 3。
MAX_TOTAL_ATTEMPTS = 3
# 熔断：同一 run 连续自动恢复失败 MAX_RESUME_FAILURES 次 → 标记 failed（终态），
# 不再自动续跑，等人工重试入口；恢复成功则清零。
MAX_RESUME_FAILURES = 3
# 计划单默认单域取数上限（条）。
INSPECT_DEFAULT_LIMIT = 80


def _now_local(settings: Settings) -> datetime:
    tz_name = getattr(settings, "owner_timezone", "UTC") or "UTC"
    try:
        zone = ZoneInfo(tz_name)
    except Exception:  # noqa: BLE001 — 时区名非法回落 UTC
        zone = ZoneInfo("UTC")
    return datetime.now(zone)


def _nightly_date(settings: Settings) -> str:
    """本地时区 05:00 切日的运行日期（YYYY-MM-DD）。

    05:00 之前属于前一日，05:00 及之后属于当日。
    """
    now = _now_local(settings)
    if now.hour < NIGHTLY_HOUR:
        now = now - timedelta(days=1)
    return now.strftime("%Y-%m-%d")


def _persona_ids(settings: Settings, persona_id: str | None) -> list[str]:
    if persona_id:
        return [persona_id]
    conn = connect(settings.db_path)
    try:
        return [str(r[0]) for r in conn.execute(
            "SELECT id FROM daily_personas ORDER BY created_at, id"
        ).fetchall()]
    finally:
        conn.close()


def _active_non_private_domains(conn, persona_id: str) -> list[dict[str, Any]]:
    """该人格下所有活跃非 private 域（内置 6 + 用户自建），按稳定顺序。"""
    rows = conn.execute(
        "SELECT id, system_key, name, normalized_name FROM daily_domains "
        "WHERE persona_id=? AND status='active' AND (system_key IS NULL OR system_key != 'private') "
        "ORDER BY (system_key IS NULL), system_key, name, id",
        (persona_id,),
    ).fetchall()
    return [dict(r) for r in rows]


# ── 恢复未终结历史任务（规格书 5.1.1，最高优先级）─────────────────


def _recover_unfinished(settings: Settings, persona_id: str) -> dict[str, Any]:
    """扫描并恢复该人格未终结的夜间运行与计划单，并真正续跑。

    恢复顺序（规格书 5.1.1）：
    1. 重试用尽（attempts >= 3）→ 标记 failed（人工恢复/重试入口）；
    2. 其余未终结（planned / running / artifact_ready）→ 保留，续跑；
    3. 对每个未终结 run（planning/executing，含当日）真正续跑：
       planning → 续跑规划 + 执行；executing → 续跑执行。不因"当日"或
       "历史"跳过尚未完成的规划。

    ``skip_planning`` 为 True 时只续跑执行（供调用方在已确认规划完成时用）。
    """
    conn = connect(settings.db_path)
    try:
        now = utcnow_iso()
        summary: dict[str, Any] = {"recovered_runs": 0, "recovered_items": 0,
                                   "retried": 0, "failed_out": 0, "executed_runs": [], "attempted_runs": []}

        # 未终结运行：planning / executing（含当日与历史遗留）。
        unfinished_runs = conn.execute(
            "SELECT id, status, fail_count FROM daily_nightly_runs "
            "WHERE persona_id=? AND status IN ('planning','executing') "
            "ORDER BY run_date, id",
            (persona_id,),
        ).fetchall()
        summary["recovered_runs"] = len(unfinished_runs)

        # 重试用尽的计划单 → 标记 failed。
        # 注意：artifact_ready 的产物已成功暂存，即使 attempts 达上限也应保留并继续
        # 发布（重新生成已无意义，只会浪费模型调用、改变内容）；仅对 planned/running
        # 这类"尚未产生可发布产物"的状态按重试用尽终结。
        conn.execute(
            "UPDATE daily_nightly_plan_items SET status='failed', "
            "error_code='retries_exhausted', updated_at=? "
            "WHERE persona_id=? AND status IN ('planned','running') "
            "AND attempts >= ?",
            (now, persona_id, MAX_TOTAL_ATTEMPTS),
        )
        summary["failed_out"] = int(conn.execute(
            "SELECT COUNT(*) FROM daily_nightly_plan_items "
            "WHERE persona_id=? AND status='failed' AND error_code='retries_exhausted'",
            (persona_id,),
        ).fetchone()[0])

        # 可重试的未终结计划单（attempts < 3）。
        retryable = conn.execute(
            "SELECT COUNT(*) FROM daily_nightly_plan_items i "
            "JOIN daily_nightly_runs r ON r.id = i.run_id "
            "WHERE i.persona_id=? AND i.status IN ('planned','running','artifact_ready') "
            "AND i.attempts < ?",
            (persona_id, MAX_TOTAL_ATTEMPTS),
        ).fetchone()[0]
        summary["recovered_items"] = int(retryable)
        conn.commit()

        # 真正续跑：对每个未终结的运行，按状态续跑规划/执行。
        for run in unfinished_runs:
            run_id = str(run["id"])
            status = str(run["status"])
            summary["attempted_runs"].append(run_id)
            try:
                _resume_run(settings, persona_id, run_id, status)
                summary["executed_runs"].append(run_id)
                summary["retried"] += 1
                # 恢复成功 → 失败计数清零。
                conn.execute(
                    "UPDATE daily_nightly_runs SET fail_count=0, updated_at=? WHERE id=?",
                    (utcnow_iso(), run_id),
                )
                conn.commit()
            except Exception as exc:  # noqa: BLE001
                _record_resume_failure(conn, persona_id, run_id, run, exc, summary)

        return summary
    finally:
        conn.close()


def _resume_run(settings: Settings, persona_id: str, run_id: str, status: str) -> None:
    """按 run 当前状态续跑：planning → 规划+执行；executing → 执行；随后结算。"""
    if status == "planning":
        token = _run_lease_token(settings, run_id, persona_id)
        _plan_step1(settings, persona_id, run_id, token)
    _execute_step2(settings, persona_id, run_id)
    _settle_run(settings, persona_id, run_id)


def _record_resume_failure(conn, persona_id: str, run_id: str, run: Any,
                           exc: Exception, summary: dict[str, Any]) -> None:
    """自动恢复失败时的熔断计数（规格书 5.1.1 的恢复上限补充）。

    同一 run 连续 MAX_RESUME_FAILURES(3) 次恢复失败 → run 标记 failed（终态），
    不再自动续跑，避免死循环空转烧 token；计数随 run 持久化（fail_count 列），
    恢复成功清零。计划单状态不动，留给人工重试入口。
    """
    fail_count = int(run["fail_count"] or 0) + 1
    now = utcnow_iso()
    if fail_count >= MAX_RESUME_FAILURES:
        conn.execute(
            "UPDATE daily_nightly_runs SET status='failed', fail_count=?, "
            "finished_at=?, updated_at=? "
            "WHERE id=? AND persona_id=? AND status IN ('planning','executing')",
            (fail_count, now, now, run_id, persona_id),
        )
        conn.commit()
        summary["breaker_failed"] = summary.get("breaker_failed", 0) + 1
        log.warning(
            "恢复运行 %s 连续失败 %d 次，触发熔断，标记 failed（最后错误：%s: %.200s）",
            run_id, fail_count, type(exc).__name__, exc,
        )
    else:
        conn.execute(
            "UPDATE daily_nightly_runs SET fail_count=?, updated_at=? WHERE id=?",
            (fail_count, now, run_id),
        )
        conn.commit()
        log.exception(
            "恢复运行 %s 失败（连续第 %d/%d 次）", run_id, fail_count, MAX_RESUME_FAILURES,
        )


# ── 当日新规划触发护栏（规格书 5.1.2）─────────────────────────────


def _has_recent_messages(conn, persona_id: str, window_seconds: int) -> bool:
    """最近 window_seconds 秒内是否有该人格的新对话消息（按用户来源消息）。

    时间格式统一：库内时间戳是 UTC ISO（``2026-11-22T01:00:00Z``，``T`` 分隔、带 ``Z``），
    而 SQLite ``datetime('now')`` 返回空格分隔、无 ``Z`` 的本地表达。两者直接字符串比较会把
    当天很早的消息误判为"最近"。这里用统一格式的绝对 UTC 时间戳做比较。
    """
    cutoff = _utc_cutoff(window_seconds)
    row = conn.execute(
        "SELECT 1 FROM daily_visible_inputs s "
        "JOIN daily_turns t ON t.id = s.turn_id "
        "JOIN daily_conversations c ON c.id = t.conversation_id "
        "WHERE c.persona_id=? AND s.created_at > ? LIMIT 1",
        (persona_id, cutoff),
    ).fetchone()
    return row is not None


def _utc_cutoff(window_seconds: int) -> str:
    """返回距今 window_seconds 前的 UTC ISO 时间戳（与库内存储格式一致）。"""
    from datetime import timezone as _tz
    return (datetime.now(_tz.utc) - timedelta(seconds=window_seconds)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )


MIN_INITIAL_DOMAIN_ATOMICS = 6


def _pending_count(conn, persona_id: str) -> int:
    """该人格活跃非 private 域中尚未进入有效计划的 pending 原子记忆数。"""
    row = conn.execute(
        "SELECT COUNT(*) FROM daily_atomic_memories m "
        "JOIN daily_domains d ON d.id = m.domain_id "
        "WHERE m.persona_id=? AND m.status='active' AND m.triage_status='pending' "
        "AND d.status='active' AND (d.system_key IS NULL OR d.system_key != 'private')",
        (persona_id,),
    ).fetchone()
    return int(row[0])


def _eligible_pending_count(conn, persona_id: str) -> int:
    """达到触发条件的 pending 数：已有未锁定主题的域随时触发，其余域需至少累计 6 条原子记忆。"""
    total = 0
    for d in _active_non_private_domains(conn, persona_id):
        did = str(d["id"])
        pending = int(conn.execute(
            "SELECT COUNT(*) FROM daily_atomic_memories "
            "WHERE persona_id=? AND domain_id=? AND status='active' AND triage_status='pending'",
            (persona_id, did),
        ).fetchone()[0])
        if pending == 0:
            continue
        topics = int(conn.execute(
            "SELECT COUNT(*) FROM daily_topics "
            "WHERE persona_id=? AND domain_id=? AND status='active' AND nightly_locked=0",
            (persona_id, did),
        ).fetchone()[0])
        if topics > 0:
            total += pending
            continue
        domain_atomics = int(conn.execute(
            "SELECT COUNT(*) FROM daily_atomic_memories "
            "WHERE persona_id=? AND domain_id=? AND status='active'",
            (persona_id, did),
        ).fetchone()[0])
        if domain_atomics >= MIN_INITIAL_DOMAIN_ATOMICS:
            total += pending
    return total


def _decide_new_run(settings: Settings, conn, persona_id: str) -> dict[str, Any]:
    """判断当日是否应新建规划。返回决策字典。

    护栏顺序：
    1. 尚未到本地 05:00 切日 → 不新建（除非有未终结历史任务，由调用方先恢复）；
    2. 最近 15 分钟有新消息 → 顺延；
    3. 零新增（无 pending）→ skipped，零模型调用；
    4. 已存在当日 run → 复用（幂等）。
    """
    now_iso = utcnow_iso()
    run_date = _nightly_date(settings)
    existing = conn.execute(
        "SELECT id, status FROM daily_nightly_runs WHERE persona_id=? AND run_date=?",
        (persona_id, run_date),
    ).fetchone()
    if existing is not None:
        return {"action": "existing", "run_id": existing["id"], "status": existing["status"]}

    # 熬夜防撞车：最近 15 分钟有消息则顺延。
    if _has_recent_messages(conn, persona_id, RECENT_MESSAGE_WINDOW_SECONDS):
        return {"action": "deferred", "reason": "recent_messages", "run_date": run_date}

    raw_pending = _pending_count(conn, persona_id)
    if raw_pending == 0 or _eligible_pending_count(conn, persona_id) == 0:
        # 零新增或所有无主题域均未达到 6 条初始化门槛 → 标记 skipped（零模型调用）。
        run_id = new_id("nightrun")
        skip_note = "zero_pending" if raw_pending == 0 else "below_initial_threshold"
        conn.execute(
            "INSERT INTO daily_nightly_runs "
            "(id,persona_id,run_date,status,reviewed_domains_json,note,created_at,updated_at) "
            "VALUES (?,?,?,'skipped','[]',?,?,?)",
            (run_id, persona_id, run_date, skip_note, now_iso, now_iso),
        )
        conn.commit()
        return {"action": "skipped", "run_id": run_id, "reason": skip_note}

    # 新建当日运行（planning 态，租约与执行由 P2-C/P2-D 接管）。
    run_id = new_id("nightrun")
    token = new_id("nlse")
    conn.execute(
        "INSERT INTO daily_nightly_runs "
        "(id,persona_id,run_date,status,lease_token,reviewed_domains_json,created_at,updated_at) "
        "VALUES (?,?,?,'planning',?,'[]',?,?)",
        (run_id, persona_id, run_date, token, now_iso, now_iso),
    )
    conn.commit()
    return {"action": "planning", "run_id": run_id, "run_date": run_date}


# ── 规划 / 执行（P2-C / P2-D 阶段填充）────────────────────────────


def _plan_step1(settings: Settings, persona_id: str, run_id: str, token: str) -> dict[str, Any]:
    """第 1 步：主对话模型自主翻抽屉制定计划（3 工具受限循环）。"""
    from . import daily_nightly_planning
    return daily_nightly_planning.plan_step1(settings, persona_id, run_id, token)


def _execute_step2(settings: Settings, persona_id: str, run_id: str) -> dict[str, Any]:
    """第 2 步：单主题合并执行与三段式发布。"""
    from . import daily_nightly_execution
    return daily_nightly_execution.execute_step2(settings, persona_id, run_id)


# ── 一整轮 ─────────────────────────────────────────────────────────


def run_nightly_round(
    settings: Settings, persona_id: str | None = None, *, force: bool = False,
) -> dict[str, Any]:
    """跑一轮夜间巩固：先恢复未终结任务，再决定是否新规划，并真正执行。

    完整链路（规格书 5.1）：
    1. 恢复未终结历史任务（最高优先级，含真正续跑执行）；
    2. 当日新规划判断（切日 / 顺延 / 零新增跳过 / 复用）；
    3. 若需新规划 → 跑第 1 步规划 → 第 2 步执行 → 结算 run 状态。

    ``force`` 用于手工触发调试（跳过切日护栏，仍遵守零新增/顺延检查）。
    """
    if not daily_background_settings.get(settings)["nightly_consolidation_enabled"]:
        return {"enabled": False, "reason": "夜间整理已关闭"}

    rounds: list[dict[str, Any]] = []
    for pid in _persona_ids(settings, persona_id):
        with activity_gate.activity(settings, pid, "night") as allowed:
            if not allowed:
                continue
            conn = connect(settings.db_path)
            try:
                recovered = _recover_unfinished(settings, pid)
                decision = _decide_new_run(settings, conn, pid)
            finally:
                conn.close()

            # 当日新规划（或强制）才进入 规划→执行 链路；已存在未终结运行则续跑。
            executed: dict[str, Any] | None = None
            action = decision.get("action")
            run_id = decision.get("run_id")
            should_execute = (action == "planning" or (force and action is None)
                              or (action == "existing" and decision.get("status") in ("planning", "executing")))
            if should_execute and run_id and run_id not in recovered["attempted_runs"]:
                recovered["attempted_runs"].append(run_id)
                try:
                    if action == "planning" or (force and action is None):
                        token = _run_lease_token(settings, run_id, pid)
                        _plan_step1(settings, pid, run_id, token)
                        executed = _execute_step2(settings, pid, run_id)
                        _settle_run(settings, pid, run_id)
                    else:
                        _resume_run(settings, pid, run_id, decision["status"])
                        executed = {"run_id": run_id, "resumed": True}
                except Exception as exc:  # noqa: BLE001
                    conn = connect(settings.db_path)
                    try:
                        run = conn.execute(
                            "SELECT fail_count FROM daily_nightly_runs WHERE id=? AND persona_id=?",
                            (run_id, pid),
                        ).fetchone()
                        if run is None:
                            raise
                        _record_resume_failure(conn, pid, run_id, run, exc, recovered)
                    finally:
                        conn.close()
            rounds.append({"persona_id": pid, "recovered": recovered,
                           "decision": decision, "executed": executed})

    # 每日任务全部处理完再检查存量。零新增、已跑过的日轮次也可触发，不改变原轮次状态。
    if not force:
        from . import daily_topic_review
        for item in rounds:
            with activity_gate.activity(settings, item["persona_id"], "night") as allowed:
                if not allowed:
                    continue
                try:
                    review = daily_topic_review.run_due(settings, item["persona_id"], _now_local(settings))
                    if review:
                        item["topic_review"] = review
                except Exception as exc:
                    log.warning("topic_review_unavailable error=%s", type(exc).__name__)
    introspect_summary: dict[str, Any] = {"enabled": False, "deferred": [], "runs": []}
    try:
        from . import daily_cognition_introspect
        bg = daily_background_settings.get(settings)
        if bg.get("cognition_introspect_enabled", False):
            # Worker 进程不持有聊天单进程锁，内省回合统一经本机 API 委托给 aevora-api 执行。
            worker_dispatch = daily_cognition_introspect.dispatch_turn_via_api
            # 先补发因用户聊天顺延的回合，再对本轮完成或跳过夜间巩固的人格做新记忆初筛。
            deferred = daily_cognition_introspect.dispatch_deferred_runs(
                settings, run_introspect_turn=worker_dispatch,
            )
            intro_runs = []
            for item in rounds:
                dec = item.get("decision") or {}
                if item.get("executed") is not None or dec.get("status") in ("completed", "skipped"):
                    intro_runs.append(
                        daily_cognition_introspect.screen_and_introspect_persona(
                            settings,
                            str(item["persona_id"]),
                            trigger_source="nightly",
                            run_introspect_turn=worker_dispatch,
                        )
                    )
            introspect_summary = {"enabled": True, "deferred": deferred, "runs": intro_runs}
    except Exception:  # noqa: BLE001
        log.exception("夜间巩固后置认知内省触发异常（不影响夜间巩固结果）")
    return {"enabled": True, "personas": len(rounds), "rounds": rounds, "cognition_introspect": introspect_summary}


def _run_lease_token(settings: Settings, run_id: str, persona_id: str) -> str:
    """读取（或补发）run 的租约令牌，供规划阶段持有。"""
    conn = connect(settings.db_path)
    try:
        row = conn.execute(
            "SELECT lease_token FROM daily_nightly_runs WHERE id=? AND persona_id=?",
            (run_id, persona_id),
        ).fetchone()
        if row is not None and row["lease_token"]:
            return str(row["lease_token"])
        token = new_id("nlse")
        conn.execute(
            "UPDATE daily_nightly_runs SET lease_token=?, updated_at=? WHERE id=?",
            (token, utcnow_iso(), run_id),
        )
        conn.commit()
        return token
    finally:
        conn.close()


def _settle_run(settings: Settings, persona_id: str, run_id: str) -> None:
    """结算 run 状态。

    全部计划单终结 → completed / failed；仍有可恢复（planned/running/
    artifact_ready）的计划单 → 保持 executing，不提前终结"尚可恢复"的运行。
    无任何计划单 → completed（规划为空属正常收口）。
    """
    conn = connect(settings.db_path)
    try:
        now = utcnow_iso()
        rows = conn.execute(
            "SELECT status FROM daily_nightly_plan_items WHERE run_id=?",
            (run_id,),
        ).fetchall()
        terminal = {"succeeded", "no_change", "failed", "merged", "invalidated"}
        if not rows:
            state = "completed"
        elif all(r["status"] in terminal for r in rows):
            state = "failed" if any(r["status"] == "failed" for r in rows) else "completed"
        else:
            # 尚有 planned/running/artifact_ready 等可恢复计划单 → 保留 executing。
            state = "executing"
        conn.execute(
            "UPDATE daily_nightly_runs SET status=?, "
            "finished_at=CASE WHEN ? IN ('completed','failed') THEN ? ELSE finished_at END, "
            "updated_at=? WHERE id=?",
            (state, state, now, now, run_id),
        )
        conn.commit()
    finally:
        conn.close()


class NightlyConsolidationLoop:
    """夜间主题巩固的常驻线程。到期判断在 ``_decide_new_run``，这里只负责别睡死。"""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.interval = max(float(settings.nightly_consolidation_interval_seconds), 60.0)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.last_summary: dict[str, Any] | None = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._loop, name="nightly-consolidation", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=max(self.interval, 5.0))

    def _loop(self) -> None:
        while not self._stop.wait(self.interval):
            try:
                self.last_summary = run_nightly_round(self.settings)
                if self.last_summary.get("rounds"):
                    log.info("夜间巩固轮次：%s", self.last_summary)
            except Exception:  # noqa: BLE001
                log.exception("夜间巩固轮次失败")
