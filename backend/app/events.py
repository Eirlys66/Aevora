"""有序事件：只追加，按单调序号游标补读。

为什么用 SQLite 的 AUTOINCREMENT 而不是 MAX(seq)+1：
- MAX(seq)+1 在并发下会重号；
- AUTOINCREMENT 由 sqlite_sequence 维护，保证单调且**不复用**已删除的序号，
  这正是"客户端断开后按 Last-Event-ID 补读"所要求的语义。
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any, Iterable

from .clock import utcnow_iso


class EventType:
    """首版事件类型白名单。新增类型必须同步更新前端类型定义与文档。"""

    PROJECT_CREATED = "project.created"
    PROJECT_UPDATED = "project.updated"

    TASK_CREATED = "task.created"
    TASK_PHASE_CHANGED = "task.phase_changed"

    MESSAGE_CREATED = "message.created"

    PROPOSAL_CREATED = "proposal.created"
    PROPOSAL_CONFIRMED = "proposal.confirmed"
    PROPOSAL_SUPERSEDED = "proposal.superseded"

    AUTHORIZATION_GRANTED = "authorization.granted"
    AUTHORIZATION_INVALIDATED = "authorization.invalidated"
    DEFAULT_CONSENT_DAILY_ACK = "authorization.default_consent_daily_ack"

    JOB_ENQUEUED = "job.enqueued"
    JOB_LEASED = "job.leased"
    JOB_STATUS_CHANGED = "job.status_changed"
    JOB_CANCEL_REQUESTED = "job.cancel_requested"
    JOB_PROCESS_STARTED = "job.process.started"
    JOB_PROCESS_OUTPUT = "job.process.output"
    JOB_PROCESS_FINISHED = "job.process.finished"
    JOB_RECOVERY_REPORT = "job.recovery_report"
    JOB_HEARTBEAT_LOST = "job.heartbeat_lost"
    JOB_ARTIFACT_REGISTERED = "job.artifact_registered"
    JOB_ARTIFACT_SKIPPED = "job.artifact_skipped"

    # 核实通道（v5）。分开两个类型而不是复用 job.status_changed：
    # 前者只是"状态变了"，这里还要说清"是谁、凭什么、改判了第几次"。
    # 一次核实只产生**一条**事件：首条是 recorded，改判是 revised，两者都带 from_status。
    JOB_VERIFICATION_RECORDED = "job.verification_recorded"
    JOB_VERIFICATION_REVISED = "job.verification_revised"

    ARTIFACT_CREATED = "artifact.created"

    @classmethod
    def all(cls) -> Iterable[str]:
        return (v for k, v in vars(cls).items() if k.isupper() and isinstance(v, str))


def append_event(
    conn: sqlite3.Connection,
    *,
    type_: str,
    payload: dict[str, Any] | None = None,
    project_id: str | None = None,
    task_id: str | None = None,
    actor: str = "system",
) -> int:
    """在**当前事务**内追加一条事件，返回其 seq。

    调用方必须已开启事务——事件与业务状态要在同一事务里提交，否则会出现
    "状态变了但事件没记"或反之。
    """
    cur = conn.execute(
        "INSERT INTO events (project_id, task_id, type, payload, actor, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (
            project_id,
            task_id,
            type_,
            json.dumps(payload or {}, ensure_ascii=False, sort_keys=True),
            actor,
            utcnow_iso(),
        ),
    )
    return int(cur.lastrowid)


def read_events(
    conn: sqlite3.Connection,
    *,
    after_seq: int = 0,
    limit: int = 100,
    task_id: str | None = None,
    project_id: str | None = None,
) -> list[dict[str, Any]]:
    """按游标读取事件（seq > after_seq）。"""
    limit = max(1, min(int(limit), 500))
    sql = "SELECT seq, project_id, task_id, type, payload, actor, created_at FROM events WHERE seq > ?"
    params: list[Any] = [int(after_seq)]
    if task_id:
        sql += " AND task_id = ?"
        params.append(task_id)
    if project_id:
        sql += " AND project_id = ?"
        params.append(project_id)
    sql += " ORDER BY seq ASC LIMIT ?"
    params.append(limit)

    rows = conn.execute(sql, params).fetchall()
    return [
        {
            "seq": int(row["seq"]),
            "project_id": row["project_id"],
            "task_id": row["task_id"],
            "type": row["type"],
            "payload": json.loads(row["payload"]),
            "actor": row["actor"],
            "created_at": row["created_at"],
        }
        for row in rows
    ]


def latest_seq(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT COALESCE(MAX(seq), 0) AS s FROM events").fetchone()
    return int(row["s"])
