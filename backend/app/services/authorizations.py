"""授权记录。

核心不变量（对应设计文档 §3 / §7 / §8「授权交互」）：
1. 权限**不从聊天文本推断**——只认这张表里的结构化记录；
2. 每条授权都绑定 proposal_id + proposal_version + proposal_digest + project_root + capabilities；
3. 提案换版、目录变更、能力变更 → 旧授权一律置 invalidated_reason；
4. 「默认同意」是 authorization 的一种 kind，不是布尔开关，也不是全局设置。
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from ..config import Settings
from ..db import tx
from ..events import EventType, append_event
from ..clock import utcnow_iso
from .common import db, load_task, row_to_dict


def serialize(row: sqlite3.Row | None) -> dict[str, Any] | None:
    if row is None:
        return None
    data = row_to_dict(row) or {}
    data["capabilities"] = json.loads(data.get("capabilities") or "[]")
    data["is_active"] = data.get("invalidated_at") is None
    return data


def active_default_consent(conn: sqlite3.Connection, task_id: str) -> sqlite3.Row | None:
    """取该任务当前生效的默认同意。最多应有一条（新的会先失效旧的）。"""
    return conn.execute(
        "SELECT * FROM authorizations "
        "WHERE task_id = ? AND kind = 'default_consent' AND invalidated_at IS NULL "
        "ORDER BY confirmed_at DESC LIMIT 1",
        (task_id,),
    ).fetchone()


def active_proposal_confirm(conn: sqlite3.Connection, task_id: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM authorizations "
        "WHERE task_id = ? AND kind = 'proposal_confirm' AND invalidated_at IS NULL "
        "ORDER BY confirmed_at DESC LIMIT 1",
        (task_id,),
    ).fetchone()


def invalidate_all(conn: sqlite3.Connection, task_id: str, reason: str) -> int:
    """失效该任务下所有仍有效的授权，返回受影响行数。"""
    cur = conn.execute(
        "UPDATE authorizations SET invalidated_at = ?, invalidated_reason = ? "
        "WHERE task_id = ? AND invalidated_at IS NULL",
        (utcnow_iso(), reason, task_id),
    )
    return int(cur.rowcount or 0)


def list_for_task(settings: Settings, task_id: str) -> list[dict[str, Any]]:
    with db(settings) as conn:
        load_task(conn, task_id)
        rows = conn.execute(
            "SELECT * FROM authorizations WHERE task_id = ? ORDER BY confirmed_at DESC",
            (task_id,),
        ).fetchall()
        return [serialize(r) for r in rows]  # type: ignore[misc]


def invalidate_manually(settings: Settings, authorization_id: str, reason: str = "manual_revoke") -> dict[str, Any]:
    """手动撤销一条授权（例如用户点了「取消默认同意」）。"""
    with db(settings) as conn, tx(conn):
        row = conn.execute("SELECT * FROM authorizations WHERE id = ?", (authorization_id,)).fetchone()
        if row is None:
            from ..errors import NotFound

            raise NotFound(f"授权不存在：{authorization_id}")
        if row["invalidated_at"] is None:
            conn.execute(
                "UPDATE authorizations SET invalidated_at = ?, invalidated_reason = ? WHERE id = ?",
                (utcnow_iso(), reason, authorization_id),
            )
            append_event(
                conn,
                type_=EventType.AUTHORIZATION_INVALIDATED,
                project_id=None,
                task_id=row["task_id"],
                payload={"authorization_id": authorization_id, "reason": reason},
                actor="owner",
            )
        fresh = conn.execute("SELECT * FROM authorizations WHERE id = ?", (authorization_id,)).fetchone()
        return serialize(fresh)  # type: ignore[return-value]
