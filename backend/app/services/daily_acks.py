"""每日确认（全局 · 按自然日）。

设计变更（2026-10-21）
----------------------
原先「今天是否已确认」记在 ``authorizations.last_daily_prompt_on`` 上。授权是
**任务级**对象，于是同一个自然日里，A 任务弹一次、B 任务又弹一次——一天被问好几遍，
既打扰人，又会让用户为了少点几下而养成无脑点确认的习惯，反而削弱授权本身的意义。

现在改为**系统级**状态：``daily_acks`` 表以自然日为主键，整个 Aevora 每天只确认一次。
与任务、项目、具体授权都无关；哪条授权触发了这次确认，只作为审计信息记下。

不变的部分：
1. 判定仍在服务端（前端弹窗只是外壳）；
2. 不带凭据 → 409 且消息**不落库**（取消即真的没发）；
3. 每个新授权的范围仍由 proposal_id / project_root / capabilities 绑定，与每日确认无关。
"""

from __future__ import annotations

import sqlite3
from typing import Any

from ..clock import local_today, utcnow_iso
from ..config import Settings
from ..events import EventType, append_event
from .common import db


def today(settings: Settings) -> str:
    """所有者时区下的今天（YYYY-MM-DD）。"""
    return local_today(settings.owner_timezone).isoformat()


def get_for_day(conn: sqlite3.Connection, day: str) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM daily_acks WHERE day = ?", (day,)).fetchone()


def is_confirmed(conn: sqlite3.Connection, settings: Settings) -> bool:
    return get_for_day(conn, today(settings)) is not None


def record(
    conn: sqlite3.Connection,
    settings: Settings,
    *,
    day: str,
    task_id: str | None,
    project_id: str | None,
    authorization_id: str | None,
    actor: str,
) -> bool:
    """在**已有事务**内记一次当日确认，返回本次是否真正写入。

    用 ``INSERT OR IGNORE`` + 主键 ``day`` 实现去重：并发请求同时带凭据时，
    只有第一个写入，其余是 no-op，不会把同一天记成两次，也不会重复追加事件。
    """
    cur = conn.execute(
        "INSERT OR IGNORE INTO daily_acks "
        "(day, authorization_id, task_id, project_id, source, confirmed_by, confirmed_at) "
        "VALUES (?, ?, ?, ?, 'ui_dialog', ?, ?)",
        (day, authorization_id, task_id, project_id, actor, utcnow_iso()),
    )
    inserted = int(cur.rowcount or 0) > 0

    if inserted:
        append_event(
            conn,
            type_=EventType.DEFAULT_CONSENT_DAILY_ACK,
            project_id=project_id,
            task_id=task_id,
            payload={
                "day": day,
                "authorization_id": authorization_id,
                # 明确写进事件：这是系统级确认，不是某个任务的授权
                "scope": "global",
            },
            actor=actor,
        )
    return inserted


def status(conn: sqlite3.Connection, settings: Settings) -> dict[str, Any]:
    """供任务详情/前端展示的全局状态。"""
    day = today(settings)
    row = get_for_day(conn, day)
    return {
        "scope": "global",
        "day": day,
        "confirmed": row is not None,
        "confirmed_at": row["confirmed_at"] if row is not None else None,
        "task_id": row["task_id"] if row is not None else None,
    }


def public_status(settings: Settings) -> dict[str, Any]:
    with db(settings) as conn:
        return status(conn, settings)
