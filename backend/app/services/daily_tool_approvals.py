"""工具操作确认：让"需要用户点头"变成可查、可复用、可过期的记录。

为什么不复用 `daily_tool_grants`：授权回答的是"这个人格是否允许用这个工具"，
一次授权长期有效；确认回答的是"这一次、这个范围的操作是否可以执行"。两者
生命周期和粒度都不同——把确认塞进授权会让"点过一次"变成"永久放行"。

三个约束：

1. **范围可校验**：确认绑定 `scope_json` 的 sha256。参数变了就是新范围，
   旧确认不适用（不能靠自然语言"你刚才同意过"扩权）。
2. **次数有限**：`uses_allowed` / `uses_used`。没有它，"同意一次"会变成
   "无限次"。
3. **可过期**：`expires_at` + `expire_stale`。放置一年的确认不该还能用。

本模块只做记录与判定，不决定"什么操作需要确认"——那是调用方的策略。
"""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone
from typing import Any

from ..errors import Conflict, InvalidRequest, NotFound
from ..ids import new_id

DEFAULT_TTL_SECONDS = 3600
_MAX_SCOPE_BYTES = 4_000


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _parse(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.strptime(str(value), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def scope_digest(scope: Any) -> str:
    """范围的稳定身份：键排序后序列化再取 sha256。

    键不排序的话 `{"a":1,"b":2}` 和 `{"b":2,"a":1}` 会被当成两个范围，
    用户点过的那次确认就"找不到"了。
    """
    text = json.dumps(scope or {}, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    if len(text.encode("utf-8")) > _MAX_SCOPE_BYTES:
        raise InvalidRequest("确认范围过大，无法记录")
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def request(
    conn, *, persona_id: str, tool_id: str | None, scope: Any,
    conversation_id: str | None = None, turn_id: str | None = None,
    uses_allowed: int | None = None, ttl_seconds: int = DEFAULT_TTL_SECONDS,
    now: datetime | None = None,
    display: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """登记一次待确认。同一 turn + 同一范围重复请求时复用未决记录。"""
    if uses_allowed is not None and (type(uses_allowed) is not int or uses_allowed <= 0):
        raise InvalidRequest("允许次数必须是正整数")
    if ttl_seconds <= 0:
        raise InvalidRequest("有效期必须为正")
    moment = now or _now()
    digest = scope_digest(scope)
    if turn_id:
        existing = conn.execute(
            "SELECT * FROM daily_tool_approvals WHERE turn_id=? AND status='pending'"
            " AND scope_sha256=? AND (expires_at IS NULL OR expires_at>?) ORDER BY requested_at DESC LIMIT 1",
            (turn_id, digest, _iso(moment)),
        ).fetchone()
        if existing is not None:
            return dict(existing)
    approval_id = new_id("ap")
    conn.execute(
        "INSERT INTO daily_tool_approvals (id, persona_id, conversation_id, turn_id, tool_id,"
        " scope_json, scope_sha256, uses_allowed, uses_used, status, requested_at,"
        " decided_at, decided_by, expires_at) VALUES (?,?,?,?,?,?,?,?,0,'pending',?,NULL,NULL,?)",
        (approval_id, persona_id, conversation_id, turn_id, tool_id,
         json.dumps(scope or {}, ensure_ascii=False, sort_keys=True),
         digest, uses_allowed, _iso(moment),
         _iso(moment + timedelta(seconds=ttl_seconds))),
    )
    row = conn.execute(
        "SELECT * FROM daily_tool_approvals WHERE id=?", (approval_id,)).fetchone()
    if display is not None:
        conn.execute("UPDATE daily_tool_approvals SET display_json=? WHERE id=?",
                     (json.dumps(display, ensure_ascii=False, sort_keys=True), approval_id))
        row = conn.execute("SELECT * FROM daily_tool_approvals WHERE id=?", (approval_id,)).fetchone()
    return dict(row)


def decide(
    conn, approval_id: str, *, approved: bool, decided_by: str = "user",
    now: datetime | None = None,
) -> dict[str, Any]:
    """用户裁决。已决的不能再改——避免"先拒后批"绕过审计。"""
    moment = now or _now()
    row = conn.execute(
        "SELECT * FROM daily_tool_approvals WHERE id=?", (approval_id,)).fetchone()
    if row is None:
        raise NotFound("确认请求不存在")
    if str(row["status"]) != "pending":
        raise Conflict("这条确认已经处理过了")
    expires = _parse(row["expires_at"])
    if expires is not None and expires <= moment:
        conn.execute(
            "UPDATE daily_tool_approvals SET status='expired', decided_at=?, decided_by=?"
            " WHERE id=?", (_iso(moment), decided_by, approval_id))
        raise Conflict("这条确认已过期，请重新发起")
    conn.execute(
        "UPDATE daily_tool_approvals SET status=?, decided_at=?, decided_by=?"
        " WHERE id=? AND status='pending'",
        ("approved" if approved else "rejected", _iso(moment), decided_by, approval_id),
    )
    row = conn.execute(
        "SELECT * FROM daily_tool_approvals WHERE id=?", (approval_id,)).fetchone()
    return dict(row)


def find_valid(
    conn, *, persona_id: str, tool_id: str | None, scope: Any,
    now: datetime | None = None,
    conversation_id: str | None = None, turn_id: str | None = None,
) -> dict[str, Any] | None:
    """找一条仍然有效的批准（未过期、还有次数）。找到不代表已消耗。"""
    moment = now or _now()
    digest = scope_digest(scope)
    if tool_id is None:
        rows = conn.execute(
            "SELECT * FROM daily_tool_approvals WHERE persona_id=? AND status='approved'"
            " AND scope_sha256=? AND tool_id IS NULL ORDER BY decided_at DESC",
            (persona_id, digest),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM daily_tool_approvals WHERE persona_id=? AND status='approved'"
            " AND scope_sha256=? AND tool_id=? ORDER BY decided_at DESC",
            (persona_id, digest, tool_id),
        ).fetchall()
    for row in rows:
        if conversation_id is not None and row['conversation_id'] != conversation_id:
            continue
        if turn_id is not None and row['turn_id'] != turn_id:
            continue
        expires = _parse(row["expires_at"])
        if expires is not None and expires <= moment:
            continue
        allowed = row["uses_allowed"]
        if allowed is not None and int(row["uses_used"]) >= int(allowed):
            continue
        return dict(row)
    return None


def consume(conn, approval_id: str, *, now: datetime | None = None) -> None:
    """消耗一次。次数用尽即标 expired，不再回落到待确认。"""
    moment = now or _now()
    row = conn.execute(
        "SELECT * FROM daily_tool_approvals WHERE id=?", (approval_id,)).fetchone()
    if row is None:
        raise NotFound("确认请求不存在")
    used = int(row["uses_used"]) + 1
    allowed = row["uses_allowed"]
    exhausted = allowed is not None and used >= int(allowed)
    conn.execute(
        "UPDATE daily_tool_approvals SET uses_used=?, status=? WHERE id=?",
        (used, "expired" if exhausted else "approved", approval_id),
    )


def pending_for_turn(conn, turn_id: str) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM daily_tool_approvals WHERE turn_id=? AND status='pending'"
        " ORDER BY requested_at", (turn_id,),
    ).fetchall()
    return [dict(row) for row in rows]


def describe(row: dict[str, Any]) -> dict[str, Any]:
    """给前端的形状：不含 scope 原文（可能含业务参数），只给摘要与次数。"""
    return {
        "id": row["id"],
        "tool_id": row["tool_id"],
        "status": row["status"],
        "scope_sha256": row["scope_sha256"],
        "uses_allowed": row["uses_allowed"],
        "uses_used": int(row["uses_used"]),
        "requested_at": row["requested_at"],
        "expires_at": row["expires_at"],
    }


def expire_stale(conn, *, now: datetime | None = None) -> int:
    """把过期的待确认标成 expired；返回处理条数。"""
    moment = now or _now()
    cursor = conn.execute(
        "UPDATE daily_tool_approvals SET status='expired', decided_at=?, decided_by='system'"
        " WHERE status='pending' AND expires_at IS NOT NULL AND expires_at <= ?",
        (_iso(moment), _iso(moment)),
    )
    return int(cursor.rowcount or 0)
