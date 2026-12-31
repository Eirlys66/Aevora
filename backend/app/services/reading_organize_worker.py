"""列车读书室第四期 B：后台自动整理消费调度器（与人格自主阅读完全解耦）。

- 默认关闭（reading_organize_worker_enabled=False）；
- 原子领取（status='queued' -> 'running'），防止多 Worker 重复执行；
- 中断恢复（超时的 running 任务自动退回 queued）；
- 全局关门、撤权、删书或关闭 auto_organize 时立即跳过，绝不触发强制人格阅读。
"""

from __future__ import annotations

import logging
import threading
from contextlib import closing
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from ..clock import iso_utc, utcnow, utcnow_iso
from ..config import Settings
from ..db import connect, tx
from . import reading_auto_organize, reading_incremental, reading_organize_jobs as jobs, reading_summaries
from .reading_door import get_door_state_conn
from .reading_permissions import owner_reader

WORKER_META_KEY = "reading_organize_worker_enabled"


def get_worker_enabled(settings: Settings) -> bool:
    with closing(connect(settings.db_path)) as conn:
        row = conn.execute("SELECT value FROM meta WHERE key = ?", (WORKER_META_KEY,)).fetchone()
    return bool(row and str(row["value"]).strip() == "1")


def set_worker_enabled(settings: Settings, enabled: bool) -> dict[str, Any]:
    now = utcnow_iso()
    with closing(connect(settings.db_path)) as conn, tx(conn):
        conn.execute(
            "INSERT INTO meta (key, value, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
            (WORKER_META_KEY, "1" if enabled else "0", now),
        )
    return {"enabled": bool(enabled), "updated_at": now}


def recover_stale_organize_jobs(
    settings: Settings,
    *,
    stale_after_seconds: int = jobs.LEASE_SECONDS,
    now: datetime | None = None,
) -> int:
    moment = (now or utcnow()).astimezone(timezone.utc)
    cutoff = iso_utc(moment - timedelta(seconds=max(1, int(stale_after_seconds))))
    with closing(connect(settings.db_path)) as conn:
        # 禁用消费期间也会巡检，空闲时不申请写锁。
        if not conn.execute(
            "SELECT 1 FROM reading_organize_jobs WHERE status='running' AND COALESCE(claimed_at,updated_at)<=? LIMIT 1",
            (cutoff,),
        ).fetchone():
            return 0
        with tx(conn):
            return jobs.recover_tx(conn, cutoff)


def claim_next_organize_job(
    settings: Settings,
    worker_id: str,
    *,
    stale_after_seconds: int = jobs.LEASE_SECONDS,
    now: datetime | None = None,
) -> dict[str, Any] | None:
    recover_stale_organize_jobs(settings, stale_after_seconds=stale_after_seconds, now=now)
    with closing(connect(settings.db_path)) as conn, tx(conn):
        if get_door_state_conn(conn, persist_expiry=False)["is_locked"]:
            return None
        while True:
            cand = conn.execute(
                """
                SELECT j.* FROM reading_organize_jobs j
                JOIN reading_spaces s ON s.id = j.space_id
                JOIN reading_books b ON b.id = j.book_id
                WHERE j.status = 'queued'
                  AND NOT EXISTS (SELECT 1 FROM meta WHERE key='persona_paused:' || s.persona_id)
                  AND s.space_kind = 'coread'
                  AND s.status = 'active'
                  AND s.auto_organize_enabled = 1
                  AND b.deleted_at IS NULL
                  AND j.version_id = b.current_version_id
                  AND j.round_number = s.current_round
                ORDER BY j.created_at ASC, j.chapter_index ASC
                LIMIT 1
                """
            ).fetchone()
            if cand is None:
                return None
            if not reading_auto_organize.has_partner_full_deep_read_tx(conn, dict(cand)):
                conn.execute("DELETE FROM reading_organize_jobs WHERE id = ? AND status = 'queued'", (cand["id"],))
                continue
            return jobs.claim_tx(conn, cand, "worker:" + str(worker_id))


def process_claimed_job(
    settings: Settings,
    job: dict[str, Any],
    *,
    model_fn: Callable[[dict[str, Any], list[dict[str, Any]]], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    job_id = str(job["id"])
    space_id = str(job["space_id"])
    ch_idx = int(job["chapter_index"])
    with closing(connect(settings.db_path)) as conn:
        door_locked = get_door_state_conn(conn, persist_expiry=False)["is_locked"]
        sp = conn.execute(
            "SELECT s.status, s.auto_organize_enabled, s.current_round, b.current_version_id, b.deleted_at "
            "FROM reading_spaces s JOIN reading_books b ON b.id = s.book_id WHERE s.id = ?",
            (space_id,),
        ).fetchone()
    try:
        if (
            door_locked or sp is None or sp["deleted_at"] is not None
            or sp["status"] != "active" or not sp["auto_organize_enabled"]
            or sp["current_version_id"] != job["version_id"]
            or sp["current_round"] != job["round_number"]
        ):
            jobs.finish(settings, job, "queued")
            return {"job_id": job_id, "status": "deferred"}
        try:
            result = reading_summaries.generate_chapter_summary(
                settings, space_id, ch_idx, owner_reader(settings.owner_id),
                organize_job=job, model_fn=model_fn,
            )
        except jobs.LeaseLost:
            raise
        except Exception as exc:
            jobs.finish(settings, job, "failed", error=str(exc)[:300])
            return {"job_id": job_id, "status": "failed", "error": str(exc)[:300]}
        summary_id = result["summary"]["id"]
        if result.get("skipped_manual_override"):
            jobs.finish(settings, job, "skipped_manual", summary_id=summary_id)
            return {"job_id": job_id, "status": "skipped_manual"}
        return {"job_id": job_id, "status": "succeeded", "summary_id": summary_id}
    except jobs.LeaseLost:
        return {"job_id": job_id, "status": "superseded"}


def run_organize_worker_round(
    settings: Settings,
    *,
    worker_id: str = "reading-org-worker",
    max_jobs: int = 3,
    force_opt_in_check: bool = True,
    model_fn: Callable[[dict[str, Any], list[dict[str, Any]]], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    if force_opt_in_check and not get_worker_enabled(settings):
        recover_stale_organize_jobs(settings)
        return {"ran": 0, "skipped_reason": "disabled", "results": []}
    reading_auto_organize.reconcile_enabled_spaces_once(settings)
    results: list[dict[str, Any]] = []
    stopped_reason: str | None = None
    for _ in range(max(1, int(max_jobs))):
        # P4B-07: 每次领取下一章任务前复核后台整理开关；已在途请求允许自然完成
        if force_opt_in_check and not get_worker_enabled(settings):
            stopped_reason = "disabled"
            break
        job = claim_next_organize_job(settings, worker_id)
        if job is None:
            extra = reading_incremental.run_one(settings, model_fn)
            if extra:
                results.append(extra)
            break
        results.append(process_claimed_job(settings, job, model_fn=model_fn))
    out: dict[str, Any] = {"ran": len(results), "results": results}
    if stopped_reason:
        out["stopped_reason"] = stopped_reason
    return out

log = logging.getLogger("aevora.worker.reading_organize")


class ReadingOrganizeLoop:
    """常驻线程：默认关闭，仅在用户开启 reading_organize_worker_enabled 时独立消费整理队列。"""

    def __init__(
        self,
        settings: Settings,
        *,
        interval: float = 60.0,
        model_fn: Callable[[dict[str, Any], list[dict[str, Any]]], dict[str, Any]] | None = None,
    ) -> None:
        self.settings = settings
        self.interval = float(interval)
        self._model_fn = model_fn
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="aevora-reading-organize", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        if self._thread.is_alive():
            self._thread.join(timeout=timeout)

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                run_organize_worker_round(
                    self.settings,
                    worker_id=str(getattr(self.settings, "worker_id", "") or "reading-org-worker"),
                    max_jobs=2,
                    force_opt_in_check=True,
                    model_fn=self._model_fn,
                )
            except Exception:
                log.exception("读书室后台整理轮次异常")
            self._stop.wait(self.interval)
