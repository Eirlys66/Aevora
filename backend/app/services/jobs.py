"""作业（Job）与队列。

首版队列就是这张表：SQLite WAL + ``BEGIN IMMEDIATE`` 事务领取。
数据库是任务状态的唯一权威来源——进程内队列不承担恢复职责。

几条硬规则（设计文档 §7）：
- 幂等键唯一，同一提案不会被重复排入执行；
- Worker 用租约领取，心跳过期进 ``needs_verification`` 而不是悄悄重排；
- **不自动重放可能已产生副作用的步骤**；
- 取消先落库；取消不等于回滚。
"""

from __future__ import annotations

import json
import secrets
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Any

from ..clock import utcnow_iso, iso_utc
from ..config import Settings
from ..db import tx
from ..errors import Conflict
from ..events import EventType, append_event
from ..ids import new_id
from .common import db, load_job, load_task, row_to_dict

ACTIVE_STATUSES = ("queued", "leased", "running")


def _now_dt() -> datetime:
    return datetime.now(timezone.utc).replace(microsecond=0)


def create_job(
    conn: sqlite3.Connection,
    *,
    task_id: str,
    project_id: str | None,
    authorization_id: str,
    proposal_id: str,
    executor: str = "null",
    idempotency_key: str,
    max_attempts: int = 3,
) -> sqlite3.Row:
    """在**已有事务**内创建作业。幂等键冲突时返回既有作业。"""
    existing = conn.execute(
        "SELECT * FROM jobs WHERE idempotency_key = ?", (idempotency_key,)
    ).fetchone()
    if existing is not None:
        return existing

    now = utcnow_iso()
    job_id = new_id("job")
    conn.execute(
        "INSERT INTO jobs (id, task_id, authorization_id, proposal_id, executor, status, idempotency_key, "
        "attempt, max_attempts, recovery_point, cancel_requested, result_summary, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, 'queued', ?, 0, ?, '{}', 0, '', ?, ?)",
        (job_id, task_id, authorization_id, proposal_id, executor, idempotency_key, max_attempts, now, now),
    )
    append_event(
        conn,
        type_=EventType.JOB_ENQUEUED,
        project_id=project_id,
        task_id=task_id,
        payload={"job_id": job_id, "proposal_id": proposal_id, "executor": executor},
        actor="owner",
    )
    return load_job(conn, job_id)


def claim_next_job(settings: Settings, worker_id: str) -> dict[str, Any] | None:
    """领取一个排队中的作业。

    ``BEGIN IMMEDIATE`` 让并发 Worker 在事务开始时就串行化，配合
    ``WHERE status='queued'`` 的更新条件，保证同一作业只被一个 Worker 领到。
    """
    with db(settings) as conn, tx(conn):
        # Start the lease after acquiring the write lock; contention must not
        # consume a freshly claimed lease before it has even been returned.
        now = _now_dt()
        lease_until = iso_utc(now + timedelta(seconds=settings.lease_seconds))
        now_iso = iso_utc(now)
        row = conn.execute(
            "SELECT * FROM jobs WHERE status = 'queued' AND cancel_requested = 0 "
            "AND attempt < max_attempts ORDER BY created_at ASC LIMIT 1"
        ).fetchone()
        if row is None:
            return None

        cur = conn.execute(
            "UPDATE jobs SET status = 'leased', lease_owner = ?, lease_token = ?, lease_until = ?, heartbeat_at = ?, "
            "attempt = attempt + 1, updated_at = ? WHERE id = ? AND status = 'queued'",
            (worker_id, secrets.token_hex(16), lease_until, now_iso, now_iso, row["id"]),
        )
        if (cur.rowcount or 0) != 1:
            return None

        append_event(
            conn,
            type_=EventType.JOB_LEASED,
            task_id=row["task_id"],
            payload={"job_id": row["id"], "worker": worker_id, "attempt": int(row["attempt"]) + 1},
            actor="worker",
        )
        fresh = load_job(conn, row["id"])
        return row_to_dict(fresh)


def require_lease(conn: sqlite3.Connection, job_id: str, lease_token: str,
                  worker_id: str | None = None) -> sqlite3.Row:
    """Must be called inside the same write transaction as the protected write."""
    row = conn.execute(
        "SELECT * FROM jobs WHERE id=? AND lease_token=? AND status IN ('leased','running') "
        "AND julianday(lease_until) >= julianday(?)",
        (job_id, lease_token, utcnow_iso()),
    ).fetchone()
    if row is None or (worker_id is not None and row["lease_owner"] != worker_id):
        raise Conflict("当前 Worker 已失去作业租约，拒绝写回")
    return row


def _merged_point(job: sqlite3.Row, point: dict | None) -> str:
    merged = {**json.loads(job["recovery_point"] or "{}"), **(point or {})}
    encoded = json.dumps(merged, ensure_ascii=False, separators=(",", ":"))
    if len(encoded.encode("utf-8")) > 2 * 1024 * 1024:
        raise Conflict("作业恢复清单超过 2 MiB 上限")
    return encoded


def heartbeat(settings: Settings, job_id: str, worker_id: str, *, lease_token: str) -> dict[str, Any]:
    with db(settings) as conn, tx(conn):
        require_lease(conn, job_id, lease_token, worker_id)
        now = _now_dt()
        lease_until = iso_utc(now + timedelta(seconds=settings.lease_seconds))
        conn.execute(
            "UPDATE jobs SET heartbeat_at=?, lease_until=?, updated_at=? "
            "WHERE id=? AND lease_token=? AND status IN ('leased','running')",
            (utcnow_iso(), lease_until, utcnow_iso(), job_id, lease_token),
        )
        return row_to_dict(load_job(conn, job_id)) or {}


def persist_recovery_point(settings: Settings, job_id: str, worker_id: str,
                           recovery_point: dict[str, Any], *, lease_token: str) -> dict[str, Any]:
    with db(settings) as conn, tx(conn):
        job = require_lease(conn, job_id, lease_token, worker_id)
        conn.execute(
            "UPDATE jobs SET recovery_point=?, updated_at=? "
            "WHERE id=? AND lease_token=? AND status IN ('leased','running')",
            (_merged_point(job, recovery_point), utcnow_iso(), job_id, lease_token),
        )
        return row_to_dict(load_job(conn, job_id)) or {}


def record_process_started(settings: Settings, job_id: str, worker_id: str, *,
                           lease_token: str, payload: dict[str, Any],
                           recovery_point: dict[str, Any]) -> dict[str, Any]:
    with db(settings) as conn, tx(conn):
        job = require_lease(conn, job_id, lease_token, worker_id)
        conn.execute(
            "UPDATE jobs SET status='running', recovery_point=?, updated_at=? "
            "WHERE id=? AND lease_token=? AND status IN ('leased','running')",
            (_merged_point(job, recovery_point), utcnow_iso(), job_id, lease_token),
        )
        append_event(conn, type_=EventType.JOB_PROCESS_STARTED, task_id=job["task_id"],
                     payload={"job_id": job_id, **payload}, actor="worker")
        return row_to_dict(load_job(conn, job_id)) or {}


def append_job_event(
    settings: Settings, job_id: str, type_: str, payload: dict[str, Any]
) -> None:
    with db(settings) as conn, tx(conn):
        job = load_job(conn, job_id)
        append_event(
            conn,
            type_=type_,
            task_id=job["task_id"],
            payload={"job_id": job_id, **payload},
            actor="worker",
        )


def finish_job(settings: Settings, job_id: str, status: str, *, lease_token: str,
               summary: str = "", recovery_point: dict | None = None) -> dict[str, Any]:
    """Worker-only completion. An expired, replaced or closed lease cannot write."""
    if status not in {"succeeded", "failed", "cancelled", "needs_verification", "not_implemented"}:
        raise Conflict(f"非法终态：{status}")
    with db(settings) as conn, tx(conn):
        job = require_lease(conn, job_id, lease_token)
        conn.execute(
            "UPDATE jobs SET status=?, result_summary=?, recovery_point=?, "
            "lease_owner=NULL, lease_until=NULL, updated_at=? "
            "WHERE id=? AND lease_token=? AND status IN ('leased','running')",
            (status, summary, _merged_point(job, recovery_point), utcnow_iso(), job_id, lease_token),
        )
        append_event(conn, type_=EventType.JOB_STATUS_CHANGED, task_id=job["task_id"],
                     payload={"job_id": job_id, "status": status, "summary": summary}, actor="worker")
        return row_to_dict(load_job(conn, job_id)) or {}


def mark_lease_lost(settings: Settings, job_id: str, lease_token: str, summary: str) -> None:
    """System path: may retire an expired lease, but never a newer claim or closed job."""
    with db(settings) as conn, tx(conn):
        job = conn.execute("SELECT * FROM jobs WHERE id=? AND lease_token=? "
                           "AND status IN ('leased','running')", (job_id, lease_token)).fetchone()
        if job is None:
            return
        conn.execute("UPDATE jobs SET status='needs_verification',lease_owner=NULL,lease_until=NULL,"
                     "result_summary=?,updated_at=? WHERE id=? AND lease_token=? "
                     "AND status IN ('leased','running')", (summary, utcnow_iso(), job_id, lease_token))
        append_event(conn, type_=EventType.JOB_STATUS_CHANGED, task_id=job["task_id"],
                     payload={"job_id": job_id, "status": "needs_verification", "reason": summary}, actor="system")


def is_cancel_requested(settings: Settings, job_id: str) -> bool:
    """只读一个标志位。

    取消监视线程按秒级轮询调它，所以刻意做成"一次短查询、不写事件、不开长事务"：
    这行查询的代价必须低到可以忽略，否则监视本身就成了负担。
    """
    with db(settings) as conn:
        row = conn.execute(
            "SELECT cancel_requested FROM jobs WHERE id = ?", (job_id,)
        ).fetchone()
        return bool(row and row["cancel_requested"])


def request_cancel(settings: Settings, task_id: str, job_id: str) -> dict[str, Any]:
    """请求取消：先落库，再（未来的）通知运行时。不等于回滚。"""
    with db(settings) as conn, tx(conn):
        load_task(conn, task_id)
        job = load_job(conn, job_id)
        if job["task_id"] != task_id:
            raise Conflict("作业不属于该任务")
        if job["status"] not in ACTIVE_STATUSES:
            return row_to_dict(job) or {}

        conn.execute(
            "UPDATE jobs SET cancel_requested = 1, updated_at = ? WHERE id = ?",
            (utcnow_iso(), job_id),
        )
        # queued 状态的作业可以直接落终态（还没有任何副作用可言）
        if job["status"] == "queued":
            conn.execute(
                "UPDATE jobs SET status = 'cancelled', updated_at = ? WHERE id = ?",
                (utcnow_iso(), job_id),
            )
        append_event(
            conn,
            type_=EventType.JOB_CANCEL_REQUESTED,
            task_id=task_id,
            payload={"job_id": job_id, "at_status": job["status"]},
            actor="owner",
        )
        return row_to_dict(load_job(conn, job_id)) or {}


def reclaim_expired_leases(settings: Settings) -> list[dict[str, Any]]:
    """租约过期 → ``needs_verification``。

    刻意不重排：首版无法确认执行器是否已产生副作用，
    自动重排等于赌一把，与设计文档 §7「不自动重放」冲突。
    """
    now_iso = utcnow_iso()
    reclaimed: list[dict[str, Any]] = []
    with db(settings) as conn, tx(conn):
        rows = conn.execute(
            "SELECT * FROM jobs WHERE status IN ('leased', 'running') "
            "AND lease_until IS NOT NULL AND lease_until < ?",
            (now_iso,),
        ).fetchall()
        for row in rows:
            conn.execute(
                "UPDATE jobs SET status = 'needs_verification', lease_owner = NULL, lease_until = NULL, "
                "result_summary = '租约过期，副作用待核实', updated_at = ? WHERE id = ?",
                (now_iso, row["id"]),
            )
            append_event(
                conn,
                type_=EventType.JOB_STATUS_CHANGED,
                task_id=row["task_id"],
                payload={
                    "job_id": row["id"],
                    "status": "needs_verification",
                    "reason": "lease_expired",
                    "previous_owner": row["lease_owner"],
                },
                actor="system",
            )
            reclaimed.append(row_to_dict(load_job(conn, row["id"])) or {})
    return reclaimed


def list_jobs(settings: Settings, task_id: str) -> list[dict[str, Any]]:
    with db(settings) as conn:
        load_task(conn, task_id)
        rows = conn.execute(
            "SELECT * FROM jobs WHERE task_id = ? ORDER BY created_at DESC", (task_id,)
        ).fetchall()
        return [row_to_dict(r) or {} for r in rows]
