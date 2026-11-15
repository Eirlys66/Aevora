"""独立 Worker 进程。

与 API 进程完全分离：只连数据库、只领作业、只调执行器。
首版执行器是 NullExecutor，所以它一定会把作业标成 ``not_implemented`` ——
这不是 bug，是首版的正确行为。

用法：
    cd /opt/aevora/backend && .venv/bin/python -m worker.main
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import signal
import secrets
import socket
import threading
import time
from pathlib import Path
from typing import Any

from app.config import Settings, get_settings
from app.db import init_db
from app.errors import Conflict
from app.executor import ExecutionRequest, ExecutorUnavailable, get_executor
from app.capabilities import validate_capabilities
from app.ids import canonical_digest
from app.events import EventType
from app.services.artifacts import register_job_output
from app.services import daily_materials
from app.services import daily_recall_index
from app.services import daily_cognition_planner
from app.services import daily_distill_scheduler
from app.services import (daily_topic_coverage, daily_topic_digests,
                          daily_topic_synthesis)
from app.services import sqlite_maintenance
from app.services import worker_heartbeat
from app.services import jobs as jobs_svc
from app.services.common import db, load_proposal

log = logging.getLogger("aevora.worker")


def _project_manifest(root: Path, *, limit: int = 5000, byte_limit: int = 1500000) -> list[str]:
    """Bounded, symlink-free snapshot used only to identify changed output paths."""
    rows: list[str] = []
    used = 0
    for current, dirs, files in os.walk(root, followlinks=False):
        dirs[:] = [d for d in dirs if not (Path(current) / d).is_symlink()]
        for name in files:
            path = Path(current) / name
            try:
                st = path.lstat()
            except OSError:
                continue
            if path.is_symlink() or not path.is_file():
                continue
            row = json.dumps(
                [path.relative_to(root).as_posix(), f"{st.st_dev}:{st.st_ino}:{st.st_size}:{st.st_mtime_ns}"],
                ensure_ascii=False, separators=(",", ":"),
            )
            used += len(row.encode("utf-8")) + 4
            if used > byte_limit:
                raise RuntimeError("项目文件清单超过 1.5 MB，拒绝启动以避免不完整的产物基线")
            rows.append(row)
            if len(rows) > limit:
                raise RuntimeError("项目文件超过 5000 个，拒绝启动以避免不完整的产物基线")
    return rows


def _changed_project_files(root: Path, before: set[str]) -> list[Path]:
    changed: list[Path] = []
    for item in _project_manifest(root):
        rel, _fingerprint = json.loads(item)
        if item not in before:
            # An existing path with a new fingerprint is an output too.
            changed.append(root / rel)
    return changed


def build_request(settings: Settings, job: dict[str, Any]) -> ExecutionRequest:
    """从数据库里的提案构造执行请求。

    注意：这里只读提案，不读聊天记录——授权范围永远来自结构化提案，
    不来自对话文本。
    """
    with db(settings) as conn:
        proposal = load_proposal(conn, job["proposal_id"])
        task = conn.execute("SELECT * FROM tasks WHERE id = ?", (job["task_id"],)).fetchone()
        if task is None:
            raise Conflict("作业任务不存在，拒绝执行")
        project = conn.execute("SELECT * FROM projects WHERE id = ?", (task["project_id"],)).fetchone()
        auth = conn.execute("SELECT * FROM authorizations WHERE id = ?", (job["authorization_id"],)).fetchone()
        if project is None or auth is None:
            raise Conflict("作业缺少项目或授权记录，拒绝执行")

        argv = json.loads(proposal["command_argv"] or "[]")
        caps = json.loads(proposal["capabilities"] or "[]")
        expected_digest = canonical_digest({
            "task_id": proposal["task_id"], "version": int(proposal["version"]),
            "goal": proposal["goal"], "scope": proposal["scope"], "command_argv": argv,
            "capabilities": sorted(caps), "done_criteria": proposal["done_criteria"],
            "risk_notes": proposal["risk_notes"], "project_root": proposal["project_root"],
        })
        try:
            validate_capabilities(caps)
        except Exception as exc:
            raise Conflict(f"提案能力无效，拒绝执行：{exc}") from exc
        if (proposal["status"] != "confirmed"
                or proposal["task_id"] != task["id"]
                or project["status"] != "active"
                or task["current_proposal_id"] != proposal["id"]
                or proposal["digest"] != expected_digest
                or proposal["project_root"] != project["work_root"]
                or auth["proposal_id"] != proposal["id"]
                or auth["task_id"] != task["id"]
                or auth["kind"] != "proposal_confirm"
                or auth["proposal_digest"] != proposal["digest"]
                or int(auth["proposal_version"]) != int(proposal["version"])
                or auth["project_root"] != project["work_root"]
                or auth["invalidated_at"] is not None
                or sorted(caps) != sorted(json.loads(auth["capabilities"] or "[]"))):
            raise Conflict("提案、授权或目录不一致，拒绝运行")
        if job["executor"] == "sandbox" and (
                not settings.sandbox_executor_enabled or "run_project_command" not in caps
                or not isinstance(argv,list) or not argv):
            raise Conflict("沙盒执行开关、命令或能力不一致，拒绝运行")

    return ExecutionRequest(
        job_id=job["id"],
        task_id=job["task_id"],
        project_id=project["id"],
        worker_id=job["lease_owner"],
        lease_token=job["lease_token"],
        project_root=proposal["project_root"],
        goal=proposal["goal"],
        scope=proposal["scope"],
        argv=argv,
        capabilities=caps,
        done_criteria=proposal["done_criteria"],
        recovery_point=json.loads(job.get("recovery_point") or "{}"),
    )


def record_recovery_report(settings: Settings, job_id: str, lease_token: str) -> None:
    with db(settings) as conn:
        row = conn.execute("SELECT executor,recovery_point FROM jobs WHERE id=? AND lease_token=?",
                           (job_id, lease_token)).fetchone()
    if row is None or row["executor"] != "sandbox":
        return
    try:
        report = get_executor("sandbox", settings).recover(job_id, json.loads(row["recovery_point"] or "{}"))
    except Exception as exc:
        report = {"action": "manual_verification_required", "rerun": False, "error": str(exc)}
    jobs_svc.append_job_event(settings, job_id, EventType.JOB_RECOVERY_REPORT,
                              {**report, "lease_token": lease_token})


class Heartbeat:
    """执行期间续租。

    为什么必须有：``run_once`` 是「领取 → 执行（阻塞）→ 收尾」，执行期间不碰数据库。
    单 Worker 时侥幸无事，因为没人跟它抢；一旦两个 Worker 同时在跑，租约到期后
    另一个 Worker 的 reclaim 会把这个**还在执行**的作业判成 ``needs_verification``，
    而这边执行器还在写文件——状态和事实就此分叉，而且看起来像是"作业丢了"。

    线程与 SQLite：``jobs_svc.heartbeat`` 每次内部 ``with db()`` 自建自关连接，
    所以这里**不传 Connection、不缓存连接**。跨线程复用 sqlite3 连接是错的：
    默认 ``check_same_thread=True`` 会直接报错，就算关掉也躲不过事务串味。
    """

    def __init__(
        self,
        settings: Settings,
        job_id: str,
        worker_id: str,
        lease_seconds: float,
        *,
        lease_token: str,
        max_failures: int = 3,
        on_lost=None,
    ) -> None:
        self.settings = settings
        self.job_id = job_id
        self.worker_id = worker_id
        self.lease_token = lease_token
        # 每 lease/3 续一次：留出两次重试的余量，不至于一次抖动就丢租约
        self.lease_seconds = float(lease_seconds)
        self.interval = max(min(self.lease_seconds / 3.0, 10.0), 0.01)
        self._last_success = time.monotonic()
        self._lost_lock = threading.Lock()
        self._watchdog: threading.Thread | None = None
        self.max_failures = max_failures
        self.on_lost = on_lost
        self.lost_reason: str | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self._thread = threading.Thread(
            target=self._loop, name=f"heartbeat-{self.job_id}", daemon=True
        )
        self._thread.start()
        self._watchdog = threading.Thread(target=self._watch_deadline, daemon=True,
                                          name=f"lease-deadline-{self.job_id}")
        self._watchdog.start()

    def _watch_deadline(self) -> None:
        while not self._stop.wait(min(self.interval, 0.1)):
            if time.monotonic() - self._last_success >= self.lease_seconds:
                self._give_up(RuntimeError("距上次成功心跳已超过租约时长"))
                return

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=max(self.interval, 1.0))
        if self._watchdog is not None:
            self._watchdog.join(timeout=1.0)

    def _loop(self) -> None:
        backoff = 1.0
        failures = 0
        while not self._stop.wait(self.interval):
            try:
                jobs_svc.heartbeat(self.settings, self.job_id, self.worker_id, lease_token=self.lease_token)
                if self._stop.is_set():
                    return
                self._last_success = time.monotonic()
                failures = 0
                backoff = 1.0
            except Exception as exc:  # noqa: BLE001
                failures += 1
                log.warning("作业 %s 心跳失败（第 %d 次）：%s", self.job_id, failures, exc)
                if isinstance(exc, Conflict) or failures >= self.max_failures or time.monotonic() - self._last_success >= self.lease_seconds:
                    self._give_up(exc)
                    return
                # 退避，但单次不超过 interval——别把重试排到下一次正常心跳之后
                self._stop.wait(min(backoff, self.interval))
                backoff = min(backoff * 2, self.interval * 2)

    def _give_up(self, exc: Exception) -> None:
        with self._lost_lock:
            if self.lost_reason is not None:
                return
            self.lost_reason = str(exc)
            self._stop.set()
        log.error("作业 %s 心跳连续失败 %d 次，租约已不可信", self.job_id, self.max_failures)
        if self.on_lost is not None:
            try:
                self.on_lost()
            except Exception:  # noqa: BLE001
                log.exception("作业 %s 心跳丢失后取消执行器失败", self.job_id)
        try:
            jobs_svc.append_job_event(
                self.settings, self.job_id, EventType.JOB_HEARTBEAT_LOST,
                {"reason": str(exc), "action": "cancel_requested_needs_verification"},
            )
        except Exception:  # noqa: BLE001
            log.exception("心跳丢失事件写入失败")
        try:
            record_recovery_report(self.settings, self.job_id, self.lease_token)
        except Exception:
            log.exception("心跳丢失后的恢复报告写入失败")
        try:
            jobs_svc.mark_lease_lost(
                self.settings, self.job_id, self.lease_token,
                f"心跳连续失败或超时，租约已不可信：{exc}",
            )
        except Exception:  # noqa: BLE001
            # 作业可能已被回收/核实/取消，这里再抛没有意义，只留日志
            log.exception("心跳丢失后标记 needs_verification 失败（作业可能已结案）")


class CancelWatch:
    """轮询 ``cancel_requested``，命中就把取消转给执行器。

    为什么是轮询而不是通知：取消请求落在**API 进程**的数据库里，Worker 在另一个进程，
    两者之间只有 SQLite。首版没有消息总线，轮询是最不需要假装的东西。

    只转发一次：取消是"请求"，不是状态机；重复调用 ``executor.cancel`` 
    对执行器没有任何额外意义，反而会淹没日志。
    """

    def __init__(
        self,
        settings: Settings,
        job_id: str,
        on_cancel,
        *,
        interval: float = 1.0,
    ) -> None:
        self.settings = settings
        self.job_id = job_id
        self.on_cancel = on_cancel
        self.interval = max(float(interval), 0.1)
        self.forwarded = False
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self._thread = threading.Thread(
            target=self._loop, name=f"cancel-watch-{self.job_id}", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=max(self.interval * 2, 1.0))

    def _loop(self) -> None:
        while not self._stop.wait(self.interval):
            try:
                wanted = jobs_svc.is_cancel_requested(self.settings, self.job_id)
            except Exception as exc:  # noqa: BLE001
                log.warning("作业 %s 取消标志查询失败：%s", self.job_id, exc)
                continue
            if not wanted:
                continue
            log.info("作业 %s 收到取消请求，转发给执行器", self.job_id)
            try:
                self.on_cancel()
                self.forwarded = True
            except Exception:  # noqa: BLE001
                log.exception("作业 %s 取消转发失败", self.job_id)
            return


class Worker:
    def __init__(
        self,
        settings: Settings,
        *,
        worker_id: str | None = None,
        poll_seconds: float = 2.0,
        reclaim_interval: float = 30.0,
        cancel_poll_seconds: float = 1.0,
    ) -> None:
        self.settings = settings
        self.worker_id = worker_id or f"{settings.worker_id}@{socket.gethostname()}:{os.getpid()}:{secrets.token_hex(8)}"
        self.poll_seconds = poll_seconds
        self.reclaim_interval = reclaim_interval
        self.cancel_poll_seconds = cancel_poll_seconds
        self._stop = threading.Event()
        self._last_reclaim = 0.0
        self._last_checkpoint = 0.0
        self._last_notifications = 0.0

    # ── 生命周期 ──────────────────────────────────────────────
    def install_signal_handlers(self) -> None:
        def _handle(signum: int, _frame) -> None:  # noqa: ANN001
            log.info("收到信号 %s，准备退出（不中断进行中的作业边界）", signum)
            self._stop.set()

        signal.signal(signal.SIGTERM, _handle)
        signal.signal(signal.SIGINT, _handle)

    def run(self) -> None:
        log.info("Worker %s 启动，执行器注册表=%s", self.worker_id, get_executor("null").name)
        while not self._stop.is_set():
            try:
                did_work = self.run_once()
            except Exception:  # pragma: no cover - 兜底，不让循环死掉
                log.exception("Worker 单轮异常")
                did_work = False
            if not did_work:
                self._stop.wait(self.poll_seconds)
        log.info("Worker %s 已退出", self.worker_id)

    # ── 单轮 ──────────────────────────────────────────────────
    def run_once(self) -> bool:
        now = time.monotonic()
        if now - self._last_notifications >= 30:
            self._last_notifications = now
            try:
                from app.services.notifications import reconcile
                reconcile(self.settings)
            except Exception:
                log.warning("通知状态补查失败，稍后再试", exc_info=True)
        if now - self._last_reclaim >= self.reclaim_interval:
            self._last_reclaim = now
            reclaimed = jobs_svc.reclaim_expired_leases(self.settings)
            if reclaimed:
                log.warning("回收 %d 个租约过期作业 → needs_verification", len(reclaimed))
                for expired in reclaimed:
                    if expired.get("executor") != "sandbox":
                        continue
                    try:
                        point = json.loads(expired.get("recovery_point") or "{}")
                        report = get_executor("sandbox", self.settings).recover(expired["id"], point)
                        jobs_svc.append_job_event(
                            self.settings, expired["id"], EventType.JOB_RECOVERY_REPORT, report
                        )
                    except Exception as exc:  # noqa: BLE001
                        log.exception("作业 %s 恢复报告失败", expired["id"])
                        jobs_svc.append_job_event(
                            self.settings, expired["id"], EventType.JOB_RECOVERY_REPORT,
                            {"job_id": expired["id"], "action": "manual_verification_required",
                             "rerun": False, "error": str(exc)},
                        )

        job = jobs_svc.claim_next_job(self.settings, self.worker_id)
        if job is None:
            if now - self._last_checkpoint >= sqlite_maintenance.CHECKPOINT_INTERVAL_SECONDS:
                self._last_checkpoint = now
                try:
                    outcome = sqlite_maintenance.checkpoint_if_idle(self.settings)
                    log.debug("Idle WAL checkpoint: %s", outcome)
                except Exception:
                    log.warning("空闲 WAL checkpoint 失败，下轮再试", exc_info=True)
            return False

        log.info("领取作业 %s（任务 %s，第 %s 次尝试）", job["id"], job["task_id"], job["attempt"])
        self.execute(job)
        return True

    def _recovery_report(self, job: dict[str, Any]) -> None:
        record_recovery_report(self.settings, job["id"], job["lease_token"])

    def execute(self, job: dict[str, Any]) -> None:
        state: dict[str, Any] = {}
        def lost() -> None:
            if "handle" in state:
                state["executor"].cancel(state["handle"])
        beat = Heartbeat(self.settings, job["id"], self.worker_id, self.settings.lease_seconds,
                         lease_token=job["lease_token"], on_lost=lost)
        beat.start()
        try:
            self._execute(job, beat, state)
        except Conflict as exc:
            log.warning("作业 %s 写回被租约守卫拒绝：%s", job["id"], exc)
            self._recovery_report(job)
        finally:
            beat.stop()

    def _execute(self, job: dict[str, Any], beat: Heartbeat, state: dict[str, Any]) -> None:
        def _finish(settings, job_id, status, **kwargs):
            beat.stop()
            if beat.lost_reason:
                jobs_svc.mark_lease_lost(settings, job_id, job["lease_token"],
                                         f"租约已不可信：{beat.lost_reason}")
                return {}
            return jobs_svc.finish_job(settings, job_id, status, **kwargs)

        try:
            executor = get_executor(job["executor"], self.settings)
        except ExecutorUnavailable as exc:
            log.error("执行器不可用：%s", exc)
            _finish(
                self.settings,
                job["id"],
                "not_implemented",
                summary=str(exc), lease_token=job["lease_token"],
            )
            return

        try:
            request = build_request(self.settings, job)
            if job["executor"] == "sandbox":
                manifest = _project_manifest(Path(request.project_root))
                request.recovery_point = {
                    **request.recovery_point, "stage": "prepared", "manifest": manifest,
                    "project_root": request.project_root, "rerun": False,
                }
                jobs_svc.persist_recovery_point(
                    self.settings, job["id"], self.worker_id, request.recovery_point,
                    lease_token=job["lease_token"]
                )
            if beat.lost_reason:
                raise Conflict("启动前已失去租约")
            state["executor"] = executor
            handle = executor.start(request)
            state["handle"] = handle
            if beat.lost_reason:
                executor.cancel(handle)
                raise Conflict("启动期间失去租约")
        except ExecutorUnavailable as exc:
            log.warning("作业 %s 未执行：%s", job["id"], exc)
            _finish(
                self.settings,
                job["id"],
                "needs_verification" if job["executor"] == "sandbox" else "not_implemented",
                summary=str(exc),
                lease_token=job["lease_token"],
                recovery_point={**getattr(exc, "recovery_point", {}), "stage": "start", "executed": None if job["executor"] == "sandbox" else False},
            )
            self._recovery_report(job)
            return
        except Exception as exc:  # noqa: BLE001
            log.exception("作业 %s 启动失败", job["id"])
            _finish(
                self.settings,
                job["id"],
                "needs_verification" if job["executor"] == "sandbox" else "failed",
                summary=f"启动失败：{exc}",
                lease_token=job["lease_token"],
                recovery_point={**getattr(exc, "recovery_point", {}), "stage": "start", "executed": None if job["executor"] == "sandbox" else False},
            )
            self._recovery_report(job)
            return

        log.info("作业 %s 已启动，handle=%s", job["id"], handle)

        watch = CancelWatch(
            self.settings, job["id"], lambda: executor.cancel(handle),
            interval=self.cancel_poll_seconds,
        )

        def _finalize(status: str, *, summary: str, recovery_point: dict | None = None) -> dict[str, Any]:
            # 先停两个线程再收尾。顺序不能反：finish_job 会把 lease_owner 置 NULL，
            # 之后心跳的下一次调用必然 Conflict，连续几次就被判成"心跳丢失"，
            # 于是一个正常收尾的作业会被自己的心跳改写成待核实。
            watch.stop()
            beat.stop()
            try:
                return _finish(
                    self.settings, job["id"], status,
                    summary=summary, recovery_point=recovery_point, lease_token=job["lease_token"],
                )
            except Conflict as exc:
                # 心跳丢失或核实/取消路径已经先一步结案。这不是错误，是"别人先说了"。
                log.warning("作业 %s 收尾被拒：%s", job["id"], exc)
                return {}

        watch.start()
        try:
            result: dict[str, Any] = {}
            for event in executor.stream_events(handle):
                log.debug("作业事件 %s: %s", job["id"], event.type)
                if event.type == "output":
                    jobs_svc.append_job_event(
                        self.settings, job["id"], EventType.JOB_PROCESS_OUTPUT, event.payload
                    )
                elif event.type == "result":
                    result = event.payload
                    jobs_svc.append_job_event(
                        self.settings, job["id"], EventType.JOB_PROCESS_FINISHED, event.payload
                    )
            # 只登记运行前后发生变化的项目文件；目录扫描不跟随符号链接。
            before = set((request.recovery_point or {}).get("manifest", []))
            changed_outputs = _changed_project_files(Path(request.project_root), before)
            registered_bytes = 0
            skipped_paths: list[str] = []
            for index, output in enumerate(changed_outputs):
                relative = output.relative_to(Path(request.project_root)).as_posix()
                try:
                    size = output.stat(follow_symlinks=False).st_size
                except OSError as exc:
                    skipped_paths.append(f"{relative}: {exc}")
                    continue
                if index >= 100 or registered_bytes + size > self.settings.sandbox_artifact_limit_bytes:
                    skipped_paths.append(relative)
                    continue
                try:
                    artifact = register_job_output(
                        self.settings, request.project_id, job["task_id"], job["id"], output,
                        lease_token=job["lease_token"]
                    )
                    registered_bytes += int(artifact["size_bytes"])
                    jobs_svc.append_job_event(
                        self.settings, job["id"], EventType.JOB_ARTIFACT_REGISTERED,
                        {"artifact_id": artifact["id"], "filename": artifact["filename"],
                         "source_rel_path": relative, "size_bytes": artifact["size_bytes"],
                         "sha256": artifact["sha256"]},
                    )
                except Exception as exc:  # noqa: BLE001
                    jobs_svc.append_job_event(
                        self.settings, job["id"], EventType.JOB_ARTIFACT_SKIPPED,
                        {"path": relative, "reason": str(exc)},
                    )
            if skipped_paths:
                jobs_svc.append_job_event(
                    self.settings, job["id"], EventType.JOB_ARTIFACT_SKIPPED,
                    {"reason": "自动归档总量上限或 100 个文件上限", "count": len(skipped_paths),
                     "max_bytes": self.settings.sandbox_artifact_limit_bytes,
                     "sample_paths": skipped_paths[:20]},
                )
            result_status = "needs_verification"
            if result and result.get("accepted") is False and not result.get("identity", {}).get("pid"):
                result_status = "failed"
            _finalize(
                result_status,
                summary=("命令已结束；" + json.dumps(result, ensure_ascii=False, separators=(",", ":"))
                         + "。执行结果需人工核实"),
                recovery_point={"stage": "finished", "executed": True, "result": result},
            )
        except ExecutorUnavailable as exc:
            self._recovery_report(job)
            _finalize(
                "needs_verification",
                summary=f"执行器无法给出可信终态；副作用待核实：{exc}",
                recovery_point={"stage": "stream", "executed": True},
            )
        except Exception as exc:  # noqa: BLE001
            log.exception("作业 %s 执行中异常", job["id"])
            self._recovery_report(job)
            _finalize(
                "needs_verification",
                summary=f"执行中异常，副作用待核实：{exc}",
                recovery_point={"stage": "stream", "executed": True},
            )


def main() -> None:
    parser = argparse.ArgumentParser(description="Aevora Worker（首版为占位执行器）")
    parser.add_argument("--worker-id", default=None)
    parser.add_argument("--poll-seconds", type=float, default=2.0)
    parser.add_argument("--once", action="store_true", help="只跑一轮，便于排查")
    parser.add_argument(
        "--judge-once", action="store_true",
        help="只跑一轮材料判定（需 AEVORA_MATERIAL_JUDGE=1），便于在隔离实例上手工触发",
    )
    parser.add_argument(
        "--digest-once", action="store_true",
        help="只跑一轮主题综合与到期（需 AEVORA_TOPIC_DIGEST=1），便于在隔离实例上手工触发",
    )
    parser.add_argument(
        "--update-once", action="store_true",
        help="只跑一轮更新领取与覆盖检查（需 AEVORA_TOPIC_UPDATE=1），便于在隔离实例上手工触发",
    )
    parser.add_argument(
        "--update-synthesis-once", action="store_true",
        help="只跑一轮更新综合与提交（需 AEVORA_TOPIC_UPDATE=1），"
             "接 coverage_ready 往下走",
    )
    parser.add_argument(
        "--index-once", action="store_true",
        help="只跑一轮召回索引构建（需 AEVORA_RECALL_INDEX=1）",
    )
    parser.add_argument(
        "--cognition-review-once", action="store_true",
        help="只跑一轮月度认知整理（需 AEVORA_COGNITION_REVIEW=1），到期才真正动数据",
    )
    parser.add_argument(
        "--distill-idle-once", action="store_true",
        help="只跑一轮空闲整理（需 AEVORA_DISTILL_IDLE=1），便于在隔离实例上手工触发",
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

    if args.judge_once:
        if not settings.material_judge_enabled:
            log.error("材料判定未启用（AEVORA_MATERIAL_JUDGE=1 才跑）；本次不发起任何模型调用")
            return
        summary = daily_materials.run_judge_round(settings)
        log.info("材料判定单轮结束：%s", json.dumps(summary, ensure_ascii=False, default=str))
        return

    if args.digest_once:
        if not settings.topic_digest_enabled:
            log.error("主题综合未启用（AEVORA_TOPIC_DIGEST=1 才跑）；本次不发起任何模型调用")
            return
        summary = daily_topic_digests.run_digest_round(settings)
        log.info("主题综合单轮结束：%s", json.dumps(summary, ensure_ascii=False, default=str))
        return

    if args.update_once:
        if not settings.topic_update_enabled:
            log.error("增量更新未启用（AEVORA_TOPIC_UPDATE=1 才跑）；本次不发起任何模型调用")
            return
        summary = daily_topic_coverage.run_update_round(settings)
        log.info("更新覆盖单轮结束：%s", json.dumps(summary, ensure_ascii=False, default=str))
        return

    if args.update_synthesis_once:
        if not settings.topic_update_enabled:
            log.error("增量更新未启用（AEVORA_TOPIC_UPDATE=1 才跑）；本次不发起任何模型调用")
            return
        summary = daily_topic_synthesis.run_update_synthesis_round(settings)
        log.info("更新综合单轮结束：%s", json.dumps(summary, ensure_ascii=False, default=str))
        return

    if args.index_once:
        if not settings.recall_index_enabled:
            log.error("召回索引未启用（AEVORA_RECALL_INDEX=1 才跑）")
            return
        summary = daily_recall_index.run_index_round(settings)
        log.info("召回索引单轮结束：%s", json.dumps(summary, ensure_ascii=False, default=str))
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

    worker = Worker(settings, worker_id=args.worker_id, poll_seconds=args.poll_seconds)
    if args.once:
        worker._last_reclaim = 0.0  # noqa: SLF001
        did = worker.run_once()
        log.info("单轮结束，是否处理了作业：%s", did)
        return

    # 材料判定是独立线程：它是网络调用，可能几秒到几十秒，塞进作业轮询
    # 会让作业调度跟着卡住。默认关闭，只在显式启用的实例上起。
    judge_loop: daily_materials.MaterialJudgeLoop | None = None
    if settings.material_judge_enabled:
        judge_loop = daily_materials.MaterialJudgeLoop(settings)
        judge_loop.start()
        log.info("材料判定循环已启用（每 %.0f 秒一轮）", judge_loop.interval)
    else:
        log.info("材料判定循环未启用；登记与只读面板照常工作")

    # 主题综合同样单独一条线程：它要调大模型写长文本，比判定更慢。
    digest_loop: daily_topic_digests.DigestLoop | None = None
    if settings.topic_digest_enabled:
        digest_loop = daily_topic_digests.DigestLoop(settings)
        digest_loop.start()
        log.info("主题综合循环已启用（每 %.0f 秒一轮）", digest_loop.interval)
    else:
        log.info("主题综合循环未启用；材料与面板照常工作")

    # 增量更新（领取 + 覆盖检查）再单独一条线程：它调的是小模型，但份数多，
    # 与判定/综合混在一个循环里会互相拖。默认关闭。
    update_loop: daily_topic_coverage.UpdateLoop | None = None
    if settings.topic_update_enabled:
        update_loop = daily_topic_coverage.UpdateLoop(settings)
        update_loop.start()
        log.info("增量更新循环已启用（每 %.0f 秒一轮）", update_loop.interval)
    else:
        log.info("增量更新循环未启用；更新轮照常登记材料，但不会自动调模型")

    # 更新综合（大模型写正文 + 提交）单独一条线程：与覆盖用的不是同一个模型，
    # 一次调用也更慢；混在一个循环里会让"覆盖跑得快、综合跑得慢"互相拖。
    synthesis_loop: daily_topic_synthesis.SynthesisLoop | None = None
    if settings.topic_update_enabled:
        synthesis_loop = daily_topic_synthesis.SynthesisLoop(settings)
        synthesis_loop.start()
        log.info("更新综合循环已启用（每 %.0f 秒一轮）", synthesis_loop.interval)
    else:
        log.info("更新综合循环未启用；覆盖结果会留在 coverage_ready 等它")

    # 召回索引构建（本地拆段 + embedding）：与模型综合循环分开，互不拖累。
    index_loop: daily_recall_index.IndexLoop | None = None
    if settings.recall_index_enabled:
        index_loop = daily_recall_index.IndexLoop(settings)
        index_loop.start()
        log.info("召回索引循环已启用（每 %.0f 秒一轮）", index_loop.interval)
    else:
        log.info("召回索引循环未启用；索引任务照常登记，等开关打开后构建")

    # 月度认知整理：每月 1 号到期才动，平时每小时空看一眼。单独一条线程，
    # 因为它要多次调大模型（一次规划 + 每个合并/升格补正文），比其它循环都慢。
    cognition_loop: daily_cognition_planner.CognitionReviewLoop | None = None
    if settings.cognition_review_enabled:
        cognition_loop = daily_cognition_planner.CognitionReviewLoop(settings)
        cognition_loop.start()
        log.info("月度认知整理循环已启用（每 %.0f 秒看一次是否到期）", cognition_loop.interval)
    else:
        log.info("月度认知整理未启用；认知条目照常创建，不做批量整理")

    # 空闲整理：给空闲模式的窗口计时。和别的循环分开——它不读任务队列，
    # 只看"这个窗口够不够格"，而且一次要调大模型写长文本。
    idle_loop: daily_distill_scheduler.IdleDistillLoop | None = None
    if settings.distill_idle_enabled:
        idle_loop = daily_distill_scheduler.IdleDistillLoop(settings)
        idle_loop.start()
        log.info("空闲整理循环已启用（每 %.0f 秒看一次是否够格）", idle_loop.interval)
    else:
        log.info("空闲整理未启用；空闲模式的窗口照常聊天，可手动整理")

    # 心跳只由 worker 写：API 进程写了它，关掉 worker 后页面还会看到
    # "运行中"，等于又说了句假话。
    heartbeat = worker_heartbeat.Heartbeat(
        settings,
        loops={
            "material_judge": settings.material_judge_enabled,
            "topic_digest": settings.topic_digest_enabled,
            "topic_update": settings.topic_update_enabled,
            "topic_update_synthesis": settings.topic_update_enabled,
            "recall_index": settings.recall_index_enabled,
            "cognition_review": settings.cognition_review_enabled,
            "distill_idle": settings.distill_idle_enabled,
        },
    )
    heartbeat.start()
    worker.install_signal_handlers()
    try:
        worker.run()
    finally:
        if judge_loop is not None:
            judge_loop.stop()
        if digest_loop is not None:
            digest_loop.stop()
        if update_loop is not None:
            update_loop.stop()
        if synthesis_loop is not None:
            synthesis_loop.stop()
        if index_loop is not None:
            index_loop.stop()
        if cognition_loop is not None:
            cognition_loop.stop()
        if idle_loop is not None:
            idle_loop.stop()
        heartbeat.stop()


if __name__ == "__main__":
    main()
