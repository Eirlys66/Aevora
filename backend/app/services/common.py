"""服务层公用的连接与读取助手。"""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from typing import Any, Iterator

from ..config import Settings
from ..db import connect
from ..errors import NotFound


@contextmanager
def db(settings: Settings) -> Iterator[sqlite3.Connection]:
    conn = connect(settings.db_path)
    try:
        yield conn
    finally:
        conn.close()


def row_to_dict(row: sqlite3.Row | None) -> dict[str, Any] | None:
    return None if row is None else {k: row[k] for k in row.keys()}


def require_row(row: sqlite3.Row | None, label: str, ident: str) -> sqlite3.Row:
    if row is None:
        raise NotFound(f"{label} 不存在：{ident}")
    return row


def load_project(conn: sqlite3.Connection, project_id: str) -> sqlite3.Row:
    return require_row(
        conn.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone(),
        "项目",
        project_id,
    )


def load_task(conn: sqlite3.Connection, task_id: str) -> sqlite3.Row:
    return require_row(
        conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone(),
        "任务",
        task_id,
    )


def load_proposal(conn: sqlite3.Connection, proposal_id: str) -> sqlite3.Row:
    return require_row(
        conn.execute("SELECT * FROM proposals WHERE id = ?", (proposal_id,)).fetchone(),
        "提案",
        proposal_id,
    )


def load_job(conn: sqlite3.Connection, job_id: str) -> sqlite3.Row:
    return require_row(
        conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone(),
        "作业",
        job_id,
    )
