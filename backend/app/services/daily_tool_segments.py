"""工具执行段：把"跑到一半停下来"变成可查询的持久状态。

为什么要有这一层：`daily_turns` 只有 pending/completed/failed 三态，
`daily_turn_attempts` 只有 running/succeeded/failed。一轮回合里如果工具预算
耗尽、或者需要用户确认才能继续，回合既不是"完成"，也不能算"失败"——硬塞进
既有状态会让四个下游（发送、恢复、蒸馏、状态页）各自猜错。

所以暂停下沉到 `daily_tool_segments`：**turn 保持 pending、attempt 保持
running**，真实执行状态由 segment 判定。这一个决定换来两条好处：

1. 既有状态机一字不改，回滚只需不写 segment 表；
2. "暂停"和"卡死"在数据层可区分，恢复逻辑不必靠 `updated_at` 超时猜。

段的生命周期（首版）：

    running ──(调用/轮数/时长超限)──> paused(budget)
       │
       ├──(需要确认)──> paused(approval)
       ├──(上下文装不下)──> paused(context_capacity)
       ├──(结果不确定)──> paused(unknown_effect)
       ├──(外部中断)──> paused(interrupted)
       └──> completed / failed / stopped

"继续"= 开新段（`segment_no + 1`），旧段标 stopped。**不清零计数**：方案
§7.3 明确"时间和次数暂停可继续领新段"，而容量暂停不能靠清零解决——所以
`context_capacity` 不允许直接继续，必须先消化上下文。

租约只做防御：首版同一 attempt 只有一个执行者，`owner_token` 不匹配就报错，
不做超时接管（批 4 的执行器会长时间占用，那时才需要接管语义）。
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any

from ..errors import Conflict, InvalidRequest, NotFound
from ..ids import new_id

log = logging.getLogger("aevora.tool_segments")

#: 每段业务调用上限（内外部统一计数，方案 §7.2）。
SEGMENT_CALLS = 300
#: 每段模型工具循环上限（搜索/加载也计入）。
SEGMENT_ROUNDS = 100
#: 每段时长（秒），含模型等待；空闲/手动模式耗尽后自动领下一段。
SEGMENT_SECONDS = 1800
#: 租约时长（秒）。首版不做过期接管，只用来识别"这不是同一个执行者"。
SEGMENT_LEASE_SECONDS = 120

PAUSE_REASONS = ("budget", "approval", "context_capacity", "unknown_effect", "interrupted")

#: 允许"领新段继续"的暂停原因：时间和次数可以续，容量与未知副作用不行。
RESUMABLE_REASONS = ("budget", "approval", "interrupted")


class SegmentPaused(Exception):
    """本段已暂停：调用方应停止执行、把状态写进回复，而不是当失败重试。"""

    def __init__(self, reason: str, message: str, *, segment_id: str = "",
                 detail: dict[str, Any] | None = None) -> None:
        self.reason = reason
        self.segment_id = segment_id
        self.detail = detail or {}
        super().__init__(message)


def _now_dt() -> datetime:
    return datetime.now(timezone.utc)


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.strptime(str(value), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def open_segment(
    conn, *, turn_id: str, attempt_id: str, owner_token: str,
    now: datetime | None = None,
) -> dict[str, Any]:
    """开一段。已存在未收尾的段时直接复用它（同 attempt 内不重复开）。"""
    existing = active_segment(conn, attempt_id)
    if existing is not None:
        if str(existing["owner_token"]) != owner_token:
            raise Conflict("这一轮的工具执行已被另一个执行者接管")
        return dict(existing)
    moment = now or _now_dt()
    row = conn.execute(
        "SELECT COALESCE(MAX(segment_no),0)+1 FROM daily_tool_segments WHERE attempt_id=?",
        (attempt_id,),
    ).fetchone()
    segment_no = int(row[0])
    if segment_no == 1:
        # 新回合首段：顺带清一次历史痕迹。best-effort，清理失败不挡开段。
        try:
            conversation = conn.execute(
                "SELECT conversation_id FROM daily_turns WHERE id=?", (turn_id,)).fetchone()
            if conversation is not None:
                cleanup(conn, str(conversation["conversation_id"]), now=moment)
        except Exception:  # noqa: BLE001
            log.warning("工具执行痕迹清理失败；不影响开段", exc_info=True)
    segment_id = new_id("seg")
    deadline = _iso(moment + timedelta(seconds=SEGMENT_SECONDS))
    lease = _iso(moment + timedelta(seconds=SEGMENT_LEASE_SECONDS))
    conn.execute(
        "INSERT INTO daily_tool_segments (id, turn_id, attempt_id, segment_no, status,"
        " pause_reason, calls_used, rounds_used, deadline_at, cancel_requested,"
        " owner_token, lease_expires_at, created_at, updated_at)"
        " VALUES (?,?,?,?,'running',NULL,0,0,?,0,?,?,?,?)",
        (segment_id, turn_id, attempt_id, segment_no, deadline, owner_token, lease,
         _iso(moment), _iso(moment)),
    )
    return {
        "id": segment_id, "turn_id": turn_id, "attempt_id": attempt_id,
        "segment_no": segment_no, "status": "running", "pause_reason": None,
        "calls_used": 0, "rounds_used": 0, "deadline_at": deadline,
        "cancel_requested": 0, "owner_token": owner_token, "lease_expires_at": lease,
    }


def active_segment(conn, attempt_id: str) -> dict[str, Any] | None:
    """该 attempt 最近一个未收尾的段（running 或 paused）。"""
    row = conn.execute(
        "SELECT * FROM daily_tool_segments WHERE attempt_id=?"
        " AND status IN ('running','paused') ORDER BY segment_no DESC LIMIT 1",
        (attempt_id,),
    ).fetchone()
    return dict(row) if row is not None else None


def latest_segment(conn, turn_id: str) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT * FROM daily_tool_segments WHERE turn_id=?"
        " ORDER BY segment_no DESC LIMIT 1", (turn_id,),
    ).fetchone()
    return dict(row) if row is not None else None


def turn_is_paused(conn, turn_id: str) -> bool:
    """回合是否停在"已暂停、等继续"的语义上（不是卡死，也不是失败）。"""
    row = conn.execute(
        "SELECT 1 FROM daily_tool_segments WHERE turn_id=? AND status='paused' LIMIT 1",
        (turn_id,),
    ).fetchone()
    return row is not None


def paused_reason(conn, turn_id: str) -> str | None:
    row = conn.execute(
        "SELECT pause_reason FROM daily_tool_segments WHERE turn_id=? AND status='paused'"
        " ORDER BY segment_no DESC LIMIT 1", (turn_id,),
    ).fetchone()
    return str(row["pause_reason"]) if row is not None and row["pause_reason"] else None


def _charge_row(conn, segment: dict[str, Any], *, owner_token: str) -> dict[str, Any]:
    row = conn.execute(
        "SELECT * FROM daily_tool_segments WHERE id=?", (segment["id"],),
    ).fetchone()
    if row is None:
        raise NotFound("工具执行段不存在")
    if str(row["owner_token"]) != owner_token:
        raise Conflict("这一轮的工具执行已被另一个执行者接管")
    return dict(row)


def charge(
    conn, segment: dict[str, Any], *, owner_token: str,
    calls: int = 0, rounds: int = 0, now: datetime | None = None,
) -> dict[str, Any]:
    """记一次消耗并判定是否该暂停。返回更新后的段（含 `pause_reason`）。

    调用方拿到非空 ``pause_reason`` 后必须停止本段执行：预算不是"软提醒"，
    继续跑就等于没有上限。
    """
    if calls < 0 or rounds < 0:
        raise InvalidRequest("消耗计数不能为负")
    moment = now or _now_dt()
    row = _charge_row(conn, segment, owner_token=owner_token)
    if str(row["status"]) != "running":
        raise SegmentPaused(
            str(row["pause_reason"] or "interrupted"),
            "本段已不在运行状态",
            segment_id=str(row["id"]),
            detail={"status": row["status"]},
        )
    calls_used = int(row["calls_used"]) + calls
    rounds_used = int(row["rounds_used"]) + rounds
    reason = None
    if calls_used > SEGMENT_CALLS or rounds_used > SEGMENT_ROUNDS:
        reason = "budget"
    else:
        deadline = _parse(row["deadline_at"])
        if deadline is not None and moment > deadline:
            reason = "budget"
    stopped = conn.execute("SELECT 1 FROM daily_events WHERE turn_id=? AND type='daily.turn.stop_requested' LIMIT 1", (row["turn_id"],)).fetchone()
    if int(row["cancel_requested"]) or stopped:
        reason = "interrupted"
    # An operation rejected at the boundary did not execute. Charge it only
    # after admission, so automatic rollover cannot count the same call twice.
    if reason is not None:
        calls_used, rounds_used = int(row["calls_used"]), int(row["rounds_used"])
    conn.execute(
        "UPDATE daily_tool_segments SET calls_used=?, rounds_used=?,"
        " lease_expires_at=?, updated_at=? WHERE id=?",
        (calls_used, rounds_used,
         _iso(moment + timedelta(seconds=SEGMENT_LEASE_SECONDS)),
         _iso(moment), row["id"]),
    )
    updated = dict(row)
    updated.update({"calls_used": calls_used, "rounds_used": rounds_used,
                    "pause_reason": reason})
    return updated


def pause(
    conn, segment_id: str, reason: str, *, owner_token: str,
    now: datetime | None = None,
) -> None:
    if reason not in PAUSE_REASONS:
        raise InvalidRequest(f"未知的暂停原因：{reason}")
    moment = now or _now_dt()
    conn.execute(
        "UPDATE daily_tool_segments SET status='paused', pause_reason=?,"
        " lease_expires_at=NULL, updated_at=? WHERE id=? AND owner_token=?"
        " AND status='running'",
        (reason, _iso(moment), segment_id, owner_token),
    )


def close(
    conn, segment_id: str, status: str, *, owner_token: str,
    now: datetime | None = None,
) -> None:
    """收尾一段：completed（正常跑完）/ failed / stopped（被新段取代）。"""
    if status not in ("completed", "failed", "stopped"):
        raise InvalidRequest(f"未知的段收尾状态：{status}")
    moment = now or _now_dt()
    conn.execute(
        "UPDATE daily_tool_segments SET status=?, pause_reason=NULL, lease_expires_at=NULL,"
        " updated_at=? WHERE id=? AND owner_token=?",
        (status, _iso(moment), segment_id, owner_token),
    )


def resume(
    conn, *, turn_id: str, attempt_id: str, owner_token: str,
    now: datetime | None = None,
) -> dict[str, Any] | None:
    """领新段继续。不可续的原因返回 None（调用方应保持暂停）。"""
    paused = active_segment(conn, attempt_id)
    if paused is not None:
        reason = str(paused["pause_reason"] or "")
        if str(paused["status"]) == "paused" and reason not in RESUMABLE_REASONS:
            return None
        if str(paused["status"]) == "running":
            return paused
        close(conn, str(paused["id"]), "stopped",
              owner_token=str(paused["owner_token"]), now=now)
    return open_segment(conn, turn_id=turn_id, attempt_id=attempt_id,
                        owner_token=owner_token, now=now)


def describe(conn, turn_id: str) -> dict[str, Any]:
    """状态页用：这一段跑到哪、为什么停、还能不能继续。"""
    segment = latest_segment(conn, turn_id)
    if segment is None:
        return {"has_segment": False}
    return describe_row(segment)


def describe_row(segment: dict[str, Any]) -> dict[str, Any]:
    reason = segment["pause_reason"]
    return {
        "has_segment": True,
        "segment_id": segment["id"],
        "turn_id": segment["turn_id"],
        "segment_no": int(segment["segment_no"]),
        "status": segment["status"],
        "pause_reason": reason,
        "resumable": bool(segment["status"] == "paused" and reason in RESUMABLE_REASONS),
        "calls_used": int(segment["calls_used"]),
        "rounds_used": int(segment["rounds_used"]),
        "calls_limit": SEGMENT_CALLS,
        "rounds_limit": SEGMENT_ROUNDS,
        "deadline_at": segment["deadline_at"],
        "cancel_requested": bool(segment["cancel_requested"]),
    }


def conversation_status(conn, conversation_id: str) -> dict[str, Any]:
    """会话的工具执行概览：优先返回还停在 running/paused 的段。

    只按 created_at 取最近一段会漏事：最后一段正常收尾（completed）时，
    上一段可能仍是 paused 且可继续——状态页会显示"已完成"，把没做完的
    那一段藏起来。所以先找未结束的段，找不到才退回最近一段历史。
    """
    row = conn.execute(
        "SELECT s.* FROM daily_tool_segments s"
        " JOIN daily_turns t ON t.id = s.turn_id"
        " WHERE t.conversation_id=? AND s.status IN ('running','paused')"
        " ORDER BY s.created_at DESC, s.segment_no DESC LIMIT 1",
        (conversation_id,),
    ).fetchone()
    if row is None:
        row = conn.execute(
            "SELECT s.* FROM daily_tool_segments s"
            " JOIN daily_turns t ON t.id = s.turn_id"
            " WHERE t.conversation_id=?"
            " ORDER BY s.created_at DESC, s.segment_no DESC LIMIT 1",
            (conversation_id,),
        ).fetchone()
    if row is None:
        return {"has_segment": False, "pending_approvals": []}
    segment = dict(row)
    pending = conn.execute(
        "SELECT * FROM daily_tool_approvals WHERE turn_id=? AND status='pending'"
        " ORDER BY requested_at", (segment["turn_id"],),
    ).fetchall()
    result = describe_row(segment)
    turn = conn.execute(
        "SELECT status FROM daily_turns WHERE id=?", (segment["turn_id"],)).fetchone()
    result["turn_status"] = str(turn["status"]) if turn is not None else ""
    # 段还停在暂停、回合却已收尾：这是批 3 的既定取舍（暂停按正常回合收尾）。
    # 状态页要能回答"现在点继续会发生什么"，所以在这里直说，不留给前端猜。
    if result["status"] == "paused" and result["turn_status"] != "pending":
        result["resume_hint"] = (
            "该段可继续：会新开一段接着做，已完成的外部调用不会重放。"
            if result["resumable"] else
            "该段不能直接继续：上下文容量不足，先整理再发新消息。"
        )
    result["pending_approvals"] = [
        {"id": item["id"], "tool_id": item["tool_id"], "requested_at": item["requested_at"],
         "expires_at": item["expires_at"], "scope_sha256": item["scope_sha256"]}
        for item in pending
    ]
    return result


#: 执行痕迹保留天数：超过这个天数、且已落到保留段数之外的段才会被清。
TOOL_HISTORY_RETENTION_DAYS = 14
#: 每会话保留的最近段数（含 running/paused，它们永不被清）。
TOOL_HISTORY_KEEP_SEGMENTS = 200


def cleanup(
    conn, conversation_id: str, *, keep_days: int = TOOL_HISTORY_RETENTION_DAYS,
    keep_segments: int = TOOL_HISTORY_KEEP_SEGMENTS, now: datetime | None = None,
) -> dict[str, int]:
    """惰性清理本会话的工具执行痕迹；新回合首段开段时顺带调用一次。

    删什么：既超过 ``keep_days`` 天、又不在最近 ``keep_segments`` 段之内的
    **已结束**执行段，以及这些段的执行账、本会话已决/过期的确认记录。
    不删什么：running / paused 段（还可能继续）、pending 确认（用户还没决）、
    仍在保留窗口内的段。

    为什么要清：每次外部工具调用都会在 ``daily_tool_segments``（进度计数）、
    ``daily_tool_executions``（执行账）、``daily_tool_approvals``（确认状态）
    各留记录。不清理会随会话无限增长，状态页查询也会越来越慢。

    调用方必须把它当 best-effort：失败只记日志，绝不影响开段。
    """
    moment = now or _now_dt()
    cutoff = _iso(moment - timedelta(days=max(1, int(keep_days))))
    keep = max(1, int(keep_segments))
    rows = conn.execute(
        "SELECT s.id, s.status, s.created_at FROM daily_tool_segments s"
        " JOIN daily_turns t ON t.id = s.turn_id"
        " WHERE t.conversation_id=?"
        " ORDER BY s.created_at DESC, s.segment_no DESC",
        (conversation_id,),
    ).fetchall()
    doomed = [
        str(row["id"]) for index, row in enumerate(rows)
        if index >= keep
        and str(row["status"]) not in ("running", "paused")
        and str(row["created_at"]) < cutoff
    ]
    executions = 0
    for start in range(0, len(doomed), 200):
        chunk = doomed[start:start + 200]
        marks = ",".join("?" for _ in chunk)
        # 执行账先删：它对外键指向段，反过来删会被 RESTRICT 拦下。
        executions += conn.execute(
            f"DELETE FROM daily_tool_executions WHERE segment_id IN ({marks})", chunk,
        ).rowcount or 0
        conn.execute(f"DELETE FROM daily_tool_segments WHERE id IN ({marks})", chunk)
    approvals = conn.execute(
        "DELETE FROM daily_tool_approvals WHERE conversation_id=?"
        " AND status IN ('approved','rejected','expired') AND requested_at<?",
        (conversation_id, cutoff),
    ).rowcount or 0
    return {"segments": len(doomed), "executions": executions, "approvals": approvals}


def request_stop(conn, conversation_id: str) -> dict[str, Any]:
    rows = conn.execute("SELECT id FROM daily_turns WHERE conversation_id=? AND status='pending'",
                        (conversation_id,)).fetchall()
    for row in rows:
        conn.execute("UPDATE daily_tool_segments SET cancel_requested=1 WHERE turn_id=? AND status='running'", (row["id"],))
        conn.execute(
            "INSERT INTO daily_events (conversation_id,turn_id,type,payload,created_at) VALUES (?,?,?,'{}',?)",
            (conversation_id, row["id"], "daily.turn.stop_requested", _iso(_now_dt())),
        )
    return {"stop_requested": bool(rows)}


def pause_message(reason: str, detail: dict[str, Any] | None = None) -> str:
    """说给用户听的一句话：发生了什么、能怎么办。"""
    detail = detail or {}
    if reason == "budget":
        return ("这一步的工具调用到了本段上限，先停在这里。已完成的结果都保留、不会重做；"
                "你回复一句「继续」，我会重新起一段往下做。"
                "半路被打断的那一次调用不会自动接上，需要重新发起。")
    if reason == "approval":
        name = detail.get("tool") or "这个操作"
        return f"{name} 需要你确认后才能执行，我先停下了。确认或拒绝之后我再继续。"
    if reason == "context_capacity":
        return ("工具返回的内容把上下文占满了，继续下去会超出模型容量。"
                "可以让我先整理一轮再继续，或换个更小的范围重试。")
    if reason == "unknown_effect":
        return ("上一步操作的结果不确定（可能是超时或连接中断）。"
                "为避免重复执行，我先停下；请先确认远端状态，再决定是否继续。")
    return ("这一轮被中断了，已完成的部分都保留着。"
            "你回复一句「继续」，我会重新起一段接着做；被打断的那次调用需要重新发起。")
