"""独立 Worker 进程。

负责全部现役后台维护循环与定期巡检：
- 星核通知状态补查、空闲 WAL 压缩、模型留痕清理
- 召回索引、FTS 回填、月度认知整理、闲时整理、夜间主题巩固、共享用户近况、自主唤醒与工作室完成通知
- Worker 存活心跳与优雅停机

用法：
    cd /opt/Aevora/backend && .venv/bin/python -m worker.main
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import secrets
import signal
import socket
import threading
import time

from app.config import Settings, get_settings
from app.db import init_db
from app.services import daily_autonomy_scheduler
from app.services import daily_cognition_planner
from app.services import daily_distill_scheduler
from app.services import daily_model_log
from app.services import daily_nightly
from app.services import daily_recall_index
from app.services import daily_user_profile_worker
from app.services import reading_organize_worker
from app.services import sqlite_maintenance
from app.services import worker_heartbeat

log = logging.getLogger("aevora.worker")


class Worker:
    def __init__(
        self,
        settings: Settings,
        *,
        worker_id: str | None = None,
        poll_seconds: float = 2.0,
    ) -> None:
        self.settings = settings
        self.worker_id = worker_id or f"worker-{socket.gethostname()}-{os.getpid()}-{secrets.token_hex(3)}"
        self.poll_seconds = max(0.2, float(poll_seconds))
        self._stop = threading.Event()
        self._last_notifications = 0.0
        self._last_checkpoint = 0.0
        self._last_log_cleanup = 0.0

    def install_signal_handlers(self) -> None:
        def _handle(signum, _frame) -> None:
            log.info("收到信号 %s，准备优雅退出", signum)
            self._stop.set()

        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                signal.signal(sig, _handle)
            except (ValueError, OSError):
                pass

    def stop(self) -> None:
        self._stop.set()

    def run_once(self) -> bool:
        """执行一轮低频维护巡检（通知补查、空闲 WAL checkpoint、模型留痕清理）。"""
        now = time.monotonic()
        did_work = False

        if now - self._last_notifications >= 30.0:
            self._last_notifications = now
            try:
                from app.services.notifications import reconcile
                reconcile(self.settings)
                did_work = True
            except Exception:
                log.warning("通知状态补查失败，稍后再试", exc_info=True)

        if now - self._last_checkpoint >= sqlite_maintenance.CHECKPOINT_INTERVAL_SECONDS:
            self._last_checkpoint = now
            try:
                outcome = sqlite_maintenance.checkpoint_if_idle(self.settings)
                log.debug("Idle WAL checkpoint: %s", outcome)
                if outcome.get("status") == "completed":
                    did_work = True
            except Exception:
                log.warning("空闲 WAL checkpoint 失败，下轮再试", exc_info=True)

        log_interval = max(float(self.settings.model_log_cleanup_seconds), 60.0)
        if now - self._last_log_cleanup >= log_interval:
            self._last_log_cleanup = now
            try:
                outcome = daily_model_log.cleanup(self.settings)
                if outcome.get("removed") or outcome.get("failed"):
                    log.info("模型留痕清理：%s", outcome)
                    did_work = True
            except Exception:
                log.warning("模型留痕清理失败，下轮再试", exc_info=True)

        return did_work

    def run(self) -> None:
        log.info("Worker %s 启动（poll=%.1fs）", self.worker_id, self.poll_seconds)
        while not self._stop.is_set():
            try:
                self.run_once()
            except Exception:
                log.warning("Worker 巡检轮次异常，下轮继续", exc_info=True)
            self._stop.wait(self.poll_seconds)
        log.info("Worker %s 已退出", self.worker_id)


def main() -> None:
    parser = argparse.ArgumentParser(description="Aevora 后台维护 Worker")
    parser.add_argument("--worker-id", default=None)
    parser.add_argument("--poll-seconds", type=float, default=2.0)
    parser.add_argument("--once", action="store_true", help="只跑一轮，便于排查")
    parser.add_argument(
        "--index-once", action="store_true",
        help="只跑一轮召回索引构建（需 AEVORA_RECALL_INDEX=1）",
    )
    parser.add_argument(
        "--recall-fts-backfill", action="store_true",
        help="补齐派生召回索引（FTS 行与缺失的 Cue 向量），幂等；schema 128 升级后跑一次",
    )
    parser.add_argument(
        "--cognition-review-once", action="store_true",
        help="只跑一轮月度认知整理（需 AEVORA_COGNITION_REVIEW=1），到期才真正动数据",
    )
    parser.add_argument(
        "--distill-idle-once", action="store_true",
        help="只跑一轮空闲整理（需 AEVORA_DISTILL_IDLE=1），便于在隔离实例上手工触发",
    )
    parser.add_argument(
        "--nightly-once", action="store_true",
        help="只跑一轮夜间主题巩固调度（遵守日常后台活动开关）",
    )
    parser.add_argument("--log-level", default="INFO")
    args = parser.parse_args()

    logging.basicConfig(
        level=getattr(logging, args.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    settings = get_settings()
    from app.model_profiles import validate_saved_profiles
    validate_saved_profiles(settings)
    settings.ensure_dirs()
    init_db(settings.db_path)

    if args.index_once:
        if not settings.recall_index_enabled:
            log.error("召回索引未启用（AEVORA_RECALL_INDEX=1 才跑）")
            return
        summary = daily_recall_index.run_index_round(settings)
        log.info("召回索引单轮结束：%s", json.dumps(summary, ensure_ascii=False, default=str))
        return

    if args.recall_fts_backfill:
        from app.services import daily_recall_fts

        fts_summary = daily_recall_fts.backfill_fts(settings)
        cue_summary = daily_recall_fts.backfill_cues(settings)
        log.info(
            "召回派生索引回填结束：fts=%s cues=%s",
            json.dumps(fts_summary, ensure_ascii=False, default=str),
            json.dumps(cue_summary, ensure_ascii=False, default=str),
        )
        return

    if args.distill_idle_once:
        if not settings.distill_idle_enabled:
            log.error("空闲整理未启用（AEVORA_DISTILL_IDLE=1 才跑）；本次不发起任何模型调用")
            return
        summary = daily_distill_scheduler.run_idle_round(settings)
        log.info("空闲整理单轮结束：%s", json.dumps(summary, ensure_ascii=False, default=str))
        return

    if args.cognition_review_once:
        if not settings.cognition_review_enabled:
            log.error("月度认知整理未启用（AEVORA_COGNITION_REVIEW=1 才跑）；本次不发起任何模型调用")
            return
        summary = daily_cognition_planner.run_round(settings)
        log.info("认知整理单轮结束：%s", json.dumps(summary, ensure_ascii=False, default=str))
        return

    if args.nightly_once:
        summary = daily_nightly.run_nightly_round(settings, force=True)
        log.info("夜间巩固单轮结束：%s", json.dumps(summary, ensure_ascii=False, default=str))
        return

    worker = Worker(settings, worker_id=args.worker_id, poll_seconds=args.poll_seconds)
    if args.once:
        did = worker.run_once()
        log.info("单轮维护巡检结束：did_work=%s", did)
        return

    index_loop: daily_recall_index.IndexLoop | None = None
    if settings.recall_index_enabled:
        index_loop = daily_recall_index.IndexLoop(settings)
        index_loop.start()
        log.info("召回索引循环已启用（每 %.0f 秒一轮）", index_loop.interval)
    else:
        log.info("召回索引循环未启用；索引任务照常登记，等开关打开后构建")

    cognition_loop = daily_cognition_planner.CognitionReviewLoop(settings)
    cognition_loop.start()
    log.info("月度认知整理调度器已就绪，按日常后台活动开关执行（每 %.0f 秒巡检一次）", cognition_loop.interval)

    idle_loop: daily_distill_scheduler.IdleDistillLoop | None = None
    if settings.distill_idle_enabled:
        idle_loop = daily_distill_scheduler.IdleDistillLoop(settings)
        idle_loop.start()
        log.info("空闲整理循环已启用（每 %.0f 秒看一次是否够格）", idle_loop.interval)
    else:
        log.info("空闲整理未启用；空闲模式的窗口照常聊天，可手动整理")

    nightly_loop = daily_nightly.NightlyConsolidationLoop(settings)
    nightly_loop.start()
    log.info("夜间整理调度器已就绪，按日常后台活动开关执行")

    profile_loop = daily_user_profile_worker.UserProfileLoop(settings)
    profile_loop.start()

    wake_loop = daily_autonomy_scheduler.AutonomousWakeLoop(settings)
    wake_loop.start()
    log.info("唤醒调度器已就绪，自然唤醒读取日常后台活动开关，预约沿用启动配置")

    reading_org_loop = reading_organize_worker.ReadingOrganizeLoop(settings)
    reading_org_loop.start()
    log.info("读书室后台整理循环已就绪，默认关闭（仅在用户开启开关时独立消费整理队列，不唤醒人格）")

    heartbeat = worker_heartbeat.Heartbeat(
        settings,
        loops={
            "recall_index": settings.recall_index_enabled,
            "cognition_review": settings.cognition_review_enabled,
            "distill_idle": settings.distill_idle_enabled,
            "nightly_consolidation": settings.nightly_consolidation_enabled,
            "autonomous_wake": settings.autonomous_wake_enabled,
            "user_profile": False,
            "reading_organize": False,
        },
    )
    heartbeat.start()
    worker.install_signal_handlers()
    try:
        worker.run()
    finally:
        if index_loop is not None:
            index_loop.stop()
        if cognition_loop is not None:
            cognition_loop.stop()
        if idle_loop is not None:
            idle_loop.stop()
        if wake_loop is not None:
            wake_loop.stop()
        if nightly_loop is not None:
            nightly_loop.stop()
        profile_loop.stop()
        reading_org_loop.stop()
        heartbeat.stop()


if __name__ == "__main__":
    main()
