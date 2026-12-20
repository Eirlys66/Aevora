"""日常会话管理、消息／事件读取与共享返回投影。"""
from __future__ import annotations

import json
from typing import Any

from ..clock import utcnow_iso
from ..config import Settings
from ..db import connect, tx
from ..errors import Conflict, InvalidRequest, NotFound
from ..ids import new_id
from . import daily_distillation, daily_memory_audit
from .daily_message_history import with_assets as _with_assets

# 省略与显式清空共用唯一哨兵；路由必须引用本对象。
_UNSET: Any = object()


def _event(conn, conversation_id: str, turn_id: str | None, type_: str, payload: dict[str, Any]) -> None:
    conn.execute(
        "INSERT INTO daily_events (conversation_id, turn_id, type, payload, created_at) VALUES (?,?,?,?,?)",
        (conversation_id, turn_id, type_, json.dumps(payload, ensure_ascii=False, sort_keys=True), utcnow_iso()),
    )
    from .notifications import conversation_event
    conversation_event(conn, conversation_id, type_, payload)


def update_conversation_settings(
    settings: Settings,
    conversation_id: str,
    *,
    retain_count: Any = _UNSET,
    mode: Any = _UNSET,
    idle_minutes: Any = _UNSET,
    idle_min_messages: Any = _UNSET,
) -> dict[str, Any]:
    """按会话保存整理模式与参数。未显式传入的字段一律不动。

    ``retain_count`` 继续只表示**现有模式**的保留设置（10–500，v119 起上限由
    100 抬到 500，见 ``daily_distillation.MAX_RETAIN_COUNT``）。切换到空闲/
    手动模式不覆盖它，切回来时原数字还在；那两种模式的"有效保留 0"是执行
    参数，不是配置。

    切入空闲模式或修改其参数会**重新计时**；当时正在回复则先清锚点，等这一轮
    回复结束再起算——否则一保存设置就会立刻开始整理。
    失败暂停位不在这里清：改参数不该替用户撤销一个"等你决定"的状态。
    """
    if retain_count is not _UNSET and retain_count is not None and not (
        daily_distillation.MIN_RETAIN_COUNT <= retain_count <= daily_distillation.MAX_RETAIN_COUNT
    ):
        raise InvalidRequest(
            "保留消息数必须在 "
            f"{daily_distillation.MIN_RETAIN_COUNT} 到 {daily_distillation.MAX_RETAIN_COUNT} 之间"
        )
    if mode is not _UNSET and mode not in daily_distillation.MODES:
        raise InvalidRequest("整理模式只能是 retain / idle / manual")
    if idle_minutes is not _UNSET and idle_minutes is not None and not (
        daily_distillation.MIN_IDLE_MINUTES <= int(idle_minutes) <= daily_distillation.MAX_IDLE_MINUTES
    ):
        raise InvalidRequest(
            f"空闲时长必须在 {daily_distillation.MIN_IDLE_MINUTES} 到 "
            f"{daily_distillation.MAX_IDLE_MINUTES} 分钟之间"
        )
    if idle_min_messages is not _UNSET and idle_min_messages is not None and not (
        daily_distillation.MIN_IDLE_MESSAGES <= int(idle_min_messages)
        <= daily_distillation.MAX_IDLE_MESSAGES
    ):
        raise InvalidRequest(
            f"未整理消息下限必须在 {daily_distillation.MIN_IDLE_MESSAGES} 到 "
            f"{daily_distillation.MAX_IDLE_MESSAGES} 条之间"
        )

    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conversation = conn.execute(
                "SELECT * FROM daily_conversations WHERE id=? AND archived_at IS NULL",
                (conversation_id,),
            ).fetchone()
            if conversation is None:
                raise NotFound("会话不存在或已归档")

            assignments: list[str] = []
            values: list[Any] = []
            if retain_count is not _UNSET:
                assignments.append("retain_count=?")
                values.append(retain_count)
            if mode is not _UNSET:
                assignments.append("distill_mode=?")
                values.append(mode)
            if idle_minutes is not _UNSET:
                assignments.append("distill_idle_minutes=?")
                values.append(idle_minutes)
            if idle_min_messages is not _UNSET:
                assignments.append("distill_idle_min_messages=?")
                values.append(idle_min_messages)

            current_mode = daily_distillation.resolve_mode(conversation)
            next_mode = current_mode if mode is _UNSET else mode
            restart_idle = (
                next_mode == daily_distillation.MODE_IDLE
                and (
                    (mode is not _UNSET and current_mode != daily_distillation.MODE_IDLE)
                    or idle_minutes is not _UNSET
                    or idle_min_messages is not _UNSET
                )
            )
            if restart_idle:
                replying = conn.execute(
                    "SELECT 1 FROM daily_turns WHERE conversation_id=? AND status='pending'",
                    (conversation_id,),
                ).fetchone()
                assignments.append("distill_idle_anchor_at=?")
                values.append(None if replying is not None else utcnow_iso())
            elif next_mode != daily_distillation.MODE_IDLE:
                # 离开空闲模式：锚点无意义，清掉免得切回来时拿着一个陈旧时刻。
                assignments.append("distill_idle_anchor_at=NULL")

            assignments.append("updated_at=?")
            values.append(utcnow_iso())
            values.append(conversation_id)
            conn.execute(
                f"UPDATE daily_conversations SET {', '.join(assignments)} WHERE id=?", tuple(values)
            )
        return conversation_detail(settings, conversation_id)
    finally:
        conn.close()


def create_conversation(
    settings: Settings,
    persona_id: str,
    title: str,
    *,
    mode: str = daily_distillation.MODE_RETAIN,
    idle_minutes: int | None = None,
    idle_min_messages: int | None = None,
) -> dict[str, Any]:
    """新建会话。新窗口要选整理模式；缺省 retain = 现有模式。

    空闲模式下锚点先留空：此刻一条消息都没有，没有"连续空闲"可言；
    等第一轮回复结束再起算。
    """
    if mode not in daily_distillation.MODES:
        raise InvalidRequest("整理模式只能是 retain / idle / manual")
    if idle_minutes is not None and not (
        daily_distillation.MIN_IDLE_MINUTES <= int(idle_minutes)
        <= daily_distillation.MAX_IDLE_MINUTES
    ):
        raise InvalidRequest(
            f"空闲时长必须在 {daily_distillation.MIN_IDLE_MINUTES} 到 "
            f"{daily_distillation.MAX_IDLE_MINUTES} 分钟之间"
        )
    if idle_min_messages is not None and not (
        daily_distillation.MIN_IDLE_MESSAGES <= int(idle_min_messages)
        <= daily_distillation.MAX_IDLE_MESSAGES
    ):
        raise InvalidRequest(
            f"未整理消息下限必须在 {daily_distillation.MIN_IDLE_MESSAGES} 到 "
            f"{daily_distillation.MAX_IDLE_MESSAGES} 条之间"
        )
    now, ident = utcnow_iso(), new_id("conversation")
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            persona = conn.execute("SELECT id FROM daily_personas WHERE id=? AND status='active'", (persona_id,)).fetchone()
            if persona is None:
                raise NotFound("人格不存在或已归档")
            conn.execute(
                "INSERT INTO daily_conversations "
                "(id,persona_id,title,distill_mode,distill_idle_minutes,"
                "distill_idle_min_messages,created_at,updated_at) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (ident, persona_id, title.strip(), mode, idle_minutes, idle_min_messages, now, now),
            )
            _event(conn, ident, None, "daily.conversation.created", {"persona_id": persona_id})
        return conversation_detail(settings, ident)
    finally:
        conn.close()


def list_conversations(settings: Settings, persona_id: str) -> list[dict[str, Any]]:
    conn = connect(settings.db_path)
    try:
        if conn.execute("SELECT 1 FROM daily_personas WHERE id=?", (persona_id,)).fetchone() is None:
            raise NotFound("人格不存在")
        rows = conn.execute(
            "SELECT * FROM daily_conversations WHERE persona_id=? AND archived_at IS NULL ORDER BY updated_at DESC, id DESC",
            (persona_id,),
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


def conversation_detail(settings: Settings, conversation_id: str) -> dict[str, Any]:
    conn = connect(settings.db_path)
    try:
        row = conn.execute("SELECT * FROM daily_conversations WHERE id=?", (conversation_id,)).fetchone()
        if row is None:
            raise NotFound("会话不存在")
        return dict(row)
    finally:
        conn.close()


def rename_conversation(settings: Settings, conversation_id: str, title: str) -> dict[str, Any]:
    """Change the visible title without touching source IDs or distillation settings."""
    title = title.strip()
    if not title or len(title) > 200:
        raise InvalidRequest("会话名称须为 1 至 200 个字符")
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            changed = conn.execute(
                "UPDATE daily_conversations SET title=?,updated_at=? WHERE id=? AND archived_at IS NULL",
                (title, utcnow_iso(), conversation_id),
            )
            if changed.rowcount != 1:
                raise NotFound("会话不存在或已归档")
        return conversation_detail(settings, conversation_id)
    finally:
        conn.close()


def archive_conversation_window(settings: Settings, conversation_id: str, plan_digest: str) -> dict[str, Any]:
    """Hide a chat window while preserving backend messages, memories and source evidence."""
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            row = conn.execute(
                "SELECT id,archived_at FROM daily_conversations WHERE id=?", (conversation_id,)
            ).fetchone()
            if row is None:
                raise NotFound("会话不存在")
            if row["archived_at"] is not None:
                return {"conversation_id": conversation_id, "archived": True, "already_archived": True,
                        "backend_records_retained": True}
            report = daily_memory_audit.deletion_impact(settings, "conversation", conversation_id)
            if not plan_digest or plan_digest != report["plan_digest"]:
                raise Conflict("会话内容已变化，请重新检查后再删除窗口",
                               detail={"current_plan_digest": report["plan_digest"]})
            pending = int(conn.execute(
                "SELECT COUNT(*) FROM daily_turns WHERE conversation_id=? AND status='pending'",
                (conversation_id,),
            ).fetchone()[0])
            if pending:
                raise Conflict("当前会话仍有对话请求处理中，稍后再删除窗口")
            now = utcnow_iso()
            conn.execute(
                "UPDATE daily_conversations SET archived_at=?,updated_at=? WHERE id=? AND archived_at IS NULL",
                (now, now, conversation_id),
            )
            _event(conn, conversation_id, None, "daily.conversation.window_archived", {
                "backend_records_retained": True,
                "source_message_count": report["user_message_count"],
                "assistant_message_count": report["assistant_message_count"],
            })
        return {"conversation_id": conversation_id, "archived": True,
                "backend_records_retained": True}
    finally:
        conn.close()


def list_messages(settings: Settings, conversation_id: str, limit: int = 500) -> list[dict[str, Any]]:
    from .daily_message_history import list_page
    return list_page(settings, conversation_id, limit)["messages"]


def context_notice(settings: Settings, conversation_id: str) -> dict[str, Any]:
    """One bounded projection; never transfer the conversation's diagnostic history."""
    conn = connect(settings.db_path)
    try:
        conn.execute("BEGIN")
        if conn.execute("SELECT 1 FROM daily_conversations WHERE id=?", (conversation_id,)).fetchone() is None:
            raise NotFound("会话不存在")
        # Reading the latest of either type also clears a notice after distillation.
        row = conn.execute(
            "SELECT seq,type,created_at FROM daily_events WHERE conversation_id=? "
            "AND type IN ('daily.context.notice','daily.distillation.succeeded') "
            "ORDER BY seq DESC LIMIT 1", (conversation_id,),
        ).fetchone()
        return {"notice": dict(row) if row and row["type"] == "daily.context.notice" else None}
    finally:
        conn.close()


def list_events(settings: Settings, conversation_id: str, after: int = 0, limit: int = 200) -> dict[str, Any]:
    conn = connect(settings.db_path)
    try:
        if conn.execute("SELECT 1 FROM daily_conversations WHERE id=?", (conversation_id,)).fetchone() is None:
            raise NotFound("会话不存在")
        rows = conn.execute(
            "SELECT seq,conversation_id,turn_id,type,payload,created_at FROM daily_events "
            "WHERE conversation_id=? AND seq>? ORDER BY seq LIMIT ?",
            (conversation_id, max(0, after), max(1, min(limit, 500))),
        ).fetchall()
        events = [{**dict(row), "payload": json.loads(row["payload"])} for row in rows]
        return {"events": events, "next_cursor": events[-1]["seq"] if events else after,
                "has_more": len(events) == max(1, min(limit, 500))}
    finally:
        conn.close()


def _record_tool_event(
    settings: Settings, conversation_id: str, turn_id: str, type_: str, payload: dict[str, Any],
) -> None:
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            _event(conn, conversation_id, turn_id, type_, payload)
    finally:
        conn.close()
