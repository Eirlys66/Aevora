"""有序选择内部工具处理函数，并保留原事件／错误包装边界。"""
from __future__ import annotations

import json
import logging
from typing import Any

from ..config import Settings
from ..db import connect
from ..errors import InvalidRequest
from . import daily_memory_import_tools, daily_attachment_tools, daily_autonomy_tools, daily_private_letters, daily_studio_tools, daily_tool_experience_tools, reading_tools, daily_web_tools, daily_worldbook
from . import daily_tool_memory_reads, daily_tool_cards, daily_tool_cognition, daily_conversations
from .daily_tool_context import ToolContext

log = logging.getLogger("aevora.daily")


def _handle_web_tool(state: ToolContext, name: str, args: dict[str, Any]) -> dict[str, Any]:
    settings = state.settings

    # 网页检索/抓取：出网请求由独立模块发出，本处只做分发。
    return daily_web_tools.execute(settings, name, args)


def _handle_attachment_tool(state: ToolContext, name: str, args: dict[str, Any]) -> dict[str, Any]:
    settings = state.settings
    persona_id = state.persona_id
    conversation_id = state.conversation_id

    # 附件读取（方案 §9）：独立模块，归属校验与限额在模块内完成。
    # conversation_id 缺省为空串时归属校验必然失败（安全方向）。
    return daily_attachment_tools.execute_read_attachment(
        settings, persona_id, conversation_id, args)


def _handle_autonomy_tool(state: ToolContext, name: str, args: dict[str, Any]) -> dict[str, Any]:
    return daily_autonomy_tools.execute_tool(
        state.settings, state.persona_id, name, args,
        conversation_id=state.conversation_id, turn_id=state.turn_id,
    )


def _handle_studio_tool(state: ToolContext, name: str, args: dict[str, Any]) -> dict[str, Any]:
    return daily_studio_tools.execute_tool(state.settings, state.persona_id, name, args)


def _handle_reading_tool(state: ToolContext, name: str, args: dict[str, Any]) -> dict[str, Any]:
    from . import reading_autonomy_wake
    autonomy_ctx = reading_autonomy_wake.resolve_turn_autonomy_context(state.settings, state.turn_id)
    return reading_tools.execute_tool(
        state.settings, state.persona_id, name, args, autonomy_ctx=autonomy_ctx,
        reading_contexts=state.reading_contexts,
    )


def _handle_tool_experience_tool(state: ToolContext, name: str, args: dict[str, Any]) -> dict[str, Any]:
    return daily_tool_experience_tools.execute_tool(
        state.settings, state.persona_id, name, args, turn_id=state.turn_id,
    )


def _handle_private_letter_tool(state: ToolContext, name: str, args: dict[str, Any]) -> dict[str, Any]:
    settings = state.settings
    persona_id = state.persona_id
    turn_id = state.turn_id
    conversation_id = state.conversation_id

    # 暗房信箱：独立表，不进普通记忆链路。人格、来源会话与回合一律取自
    # 当前执行上下文，模型不能自带身份。
    return daily_private_letters.execute_tool(
        settings, persona_id, name, args,
        conversation_id=conversation_id, turn_id=turn_id)


def _handle_worldbook_tool(state: ToolContext, name: str, args: dict[str, Any]) -> dict[str, Any]:
    settings = state.settings
    persona_id = state.persona_id
    worldbook_snapshot = state.worldbook_snapshot

    snap = worldbook_snapshot
    if snap is None:
        conn = connect(settings.db_path)
        try:
            snap = daily_worldbook.take_snapshot(conn, persona_id)
        finally:
            conn.close()
    if name == "list_worldbook_sections":
        offset = args.get("offset", 0)
        limit = args.get("limit", daily_worldbook.PAGE_DEFAULT_LIMIT)
        if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= daily_worldbook.PAGE_MAX_LIMIT:
            raise InvalidRequest("世界书目录读取范围无效")
        return daily_worldbook.list_snapshot_sections(snap, offset=offset, limit=limit)
    block_id = str(args.get("block_id") or "").strip()
    if not block_id:
        raise InvalidRequest("读取世界书条目必须提供 block_id")
    return daily_worldbook.read_snapshot_section(snap, block_id)


def _select_handler(name: str):
    """依原26分支顺序选择；不在入口执行读取、写入或权限判断。"""
    if name in daily_memory_import_tools.TOOL_NAMES:
        return daily_memory_import_tools.execute
    if name in daily_web_tools.TOOL_NAMES:
        return _handle_web_tool
    if name == "read_attachment":
        return _handle_attachment_tool
    if name in daily_private_letters.TOOL_NAMES:
        return _handle_private_letter_tool
    if name in daily_autonomy_tools.TOOL_NAMES:
        return _handle_autonomy_tool
    if name in daily_studio_tools.TOOL_NAMES:
        return _handle_studio_tool
    if name in reading_tools.TOOL_NAMES:
        return _handle_reading_tool
    if name in daily_tool_experience_tools.TOOL_NAMES:
        return _handle_tool_experience_tool
    if name in {"list_worldbook_sections", "read_worldbook_section"}:
        return _handle_worldbook_tool
    if name == "list_memories":
        return daily_tool_memory_reads._handle_atomic_read
    if name == "list_self_awareness":
        return daily_tool_cognition._handle_self_awareness_tool
    if name == "list_core_memories":
        return daily_tool_cognition._handle_core_memory_tool
    if name == "read_core_memory":
        return daily_tool_cognition._handle_core_memory_tool
    if name == "save_core_memory":
        return daily_tool_cognition._handle_core_memory_tool
    if name == "merge_core_memories":
        return daily_tool_cognition._handle_core_memory_tool
    if name == "delete_core_memory":
        return daily_tool_cognition._handle_core_memory_tool
    if name == "read_self_awareness":
        return daily_tool_cognition._handle_self_awareness_tool
    if name == "read_memory":
        return daily_tool_memory_reads._handle_atomic_read
    if name == "list_memory_emotion_cards":
        return daily_tool_cards._handle_emotion_read
    if name == "list_topic_emotion_cards":
        return daily_tool_cards._handle_emotion_read
    if name == "read_topic_emotion_card":
        return daily_tool_cards._handle_emotion_read
    if name == "list_emotion_card_revisions":
        return daily_tool_cards._handle_emotion_read
    if name == "read_memory_emotion_card":
        return daily_tool_cards._handle_emotion_read
    if name == "list_memory_revisions":
        return daily_tool_memory_reads._handle_atomic_read
    if name == "read_memory_sources":
        return daily_tool_memory_reads._handle_atomic_read
    if name == "list_topic_digests":
        return daily_tool_memory_reads._handle_topic_read
    if name == "read_topic_digest":
        return daily_tool_memory_reads._handle_topic_read
    if name == "list_topic_digest_revisions":
        return daily_tool_memory_reads._handle_topic_read
    if name == "read_topic_digest_sources":
        return daily_tool_memory_reads._handle_topic_read
    if name == "save_emotion_card":
        return daily_tool_cards._handle_emotion_write
    if name == "save_cognition":
        return daily_tool_cognition._handle_self_awareness_tool
    raise InvalidRequest("未注册的记忆工具")


def _execute_memory_tool(
    settings: Settings,
    persona_id: str,
    turn_id: str,
    tool_sequence: int,
    name: str,
    args: dict[str, Any],
    read_grants: set[tuple[str, str, int]],
    emotion_read_budget: dict[str, int],
    self_awareness_read_budget: dict[str, int] | None = None,
    core_memory_read_budget: dict[str, int] | None = None,
    memory_source_read_budget: dict[str, int] | None = None,
    topic_read_grants: set[str] | None = None,
    *,
    conversation_id: str = "",
    worldbook_snapshot: dict[str, Any] | None = None,
    reading_contexts: set[tuple[str, str, str, int]] | None = None,
) -> dict[str, Any]:
    topic_read_grants = set() if topic_read_grants is None else topic_read_grants
    self_awareness_read_budget = self_awareness_read_budget if self_awareness_read_budget is not None else {"used": 0}
    core_memory_read_budget = core_memory_read_budget if core_memory_read_budget is not None else {"used": 0}
    memory_source_read_budget = memory_source_read_budget if memory_source_read_budget is not None else {"used": 0}
    state = ToolContext(
        settings=settings,
        persona_id=persona_id,
        turn_id=turn_id,
        tool_sequence=tool_sequence,
        read_grants=read_grants,
        emotion_read_budget=emotion_read_budget,
        self_awareness_read_budget=self_awareness_read_budget,
        core_memory_read_budget=core_memory_read_budget,
        memory_source_read_budget=memory_source_read_budget,
        topic_read_grants=topic_read_grants,
        conversation_id=conversation_id,
        worldbook_snapshot=worldbook_snapshot,
        reading_contexts=reading_contexts,
    )
    return _select_handler(name)(state, name, args)


def _run_memory_tool(
    settings: Settings,
    persona_id: str,
    conversation_id: str,
    turn_id: str,
    tool_sequence: int,
    call: dict[str, Any],
    read_grants: set[tuple[str, str, int]],
    topic_read_grants: set[str],
    available_reads: set[tuple[str, str, int]],
    emotion_read_budget: dict[str, int],
    self_awareness_read_budget: dict[str, int],
    core_memory_read_budget: dict[str, int],
    memory_source_read_budget: dict[str, int],
    worldbook_snapshot: dict[str, Any] | None = None,
    reading_contexts: set[tuple[str, str, str, int]] | None = None,
) -> str:
    call_id = str(call.get("id") or "")
    function = call.get("function")
    name = str(function.get("name") or "") if isinstance(function, dict) else ""
    raw_args = function.get("arguments", "") if isinstance(function, dict) else ""
    event_payload = {"tool": name[:80], "call_id": call_id[:128]}
    daily_conversations._record_tool_event(settings, conversation_id, turn_id, "daily.memory_tool.started", event_payload)
    try:
        args = json.loads(raw_args) if isinstance(raw_args, str) else None
        if not isinstance(args, dict):
            raise InvalidRequest("工具参数不是有效 JSON 对象")
        result = _execute_memory_tool(
            settings, persona_id, turn_id, tool_sequence, name, args, available_reads,
            emotion_read_budget, self_awareness_read_budget, core_memory_read_budget,
            memory_source_read_budget, topic_read_grants=topic_read_grants,
            conversation_id=conversation_id, worldbook_snapshot=worldbook_snapshot,
            reading_contexts=reading_contexts,
        )
        if name == "read_topic_digest" and isinstance(args.get("topic_id"), str) and args["topic_id"]:
            # 挂靠授权：只有本轮读过摘要的主题才允许被心语卡引用。
            topic_read_grants.add(str(args["topic_id"]))
        if name == "read_memory_sources":
            memory_id, revision_id = str(args.get("memory_id") or ""), str(args.get("revision_id") or "")
            read_grants.update(
                (memory_id, revision_id, message["ref"]) for message in result.get("messages", [])
                if type(message.get("ref")) is int and message["ref"] > 0
            )
        summary = {**event_payload, "ok": True}
        if name == "save_emotion_card":
            summary.update({"card_id": result["card_id"], "source_count": result["source_count"]})
        try:
            daily_conversations._record_tool_event(settings, conversation_id, turn_id, "daily.memory_tool.completed", summary)
        except Exception:
            # A read or card commit may already have succeeded. Do not report a
            # successful side effect as failed solely because its secondary
            # conversation event could not be written.
            log.exception("无法记录记忆工具完成事件；turn_id=%s tool=%s", turn_id, name)
        return json.dumps({"ok": True, "result": result}, ensure_ascii=False, separators=(",", ":"))
    except Exception as exc:
        error_code = getattr(exc, "code", None) or type(exc).__name__
        raw_detail = str(getattr(exc, "message", None) or exc or "").strip()
        first_line = raw_detail.splitlines()[0][:200] if raw_detail else ""
        if not hasattr(exc, "message"):
            log.exception("记忆工具执行异常；turn_id=%s tool=%s error_code=%s", turn_id, name, error_code)
        try:
            fail_payload = {**event_payload, "error_code": str(error_code)[:80]}
            if first_line:
                fail_payload["error_detail"] = first_line
            daily_conversations._record_tool_event(
                settings, conversation_id, turn_id, "daily.memory_tool.failed", fail_payload,
            )
        except Exception:
            log.exception("无法记录记忆工具失败事件；turn_id=%s tool=%s", turn_id, name)
        if hasattr(exc, "message"):
            message = str(exc.message)
        elif isinstance(exc, json.JSONDecodeError):
            message = f"工具参数 JSON 解析失败（{first_line}）" if first_line else "工具参数 JSON 解析失败"
        elif first_line:
            message = f"工具执行失败（{error_code}：{first_line}）"
        else:
            message = f"工具执行失败（{error_code}）"
        return json.dumps({"ok": False, "error": message, "error_code": str(error_code)[:80]}, ensure_ascii=False, separators=(",", ":"))
