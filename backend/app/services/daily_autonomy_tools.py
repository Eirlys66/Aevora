"""自主意图内置工具定义与分发（autonomy 分组）。"""

from __future__ import annotations

from typing import Any

from ..config import Settings
from ..errors import InvalidRequest
from . import daily_autonomy_thoughts as thoughts
from . import daily_autonomy_todos as todos
from . import daily_autonomy_wakeups as wakeups

TOOL_NAMES: frozenset[str] = frozenset({
    "create_thought",
    "list_thoughts",
    "get_thought",
    "update_thought",
    "delete_thought",
    "create_todo",
    "list_todos",
    "get_todo",
    "update_todo",
    "confirm_todo_today",
    "complete_todo",
    "abandon_todo",
    "delete_todo",
    "schedule_self_wakeup",
    "list_self_wakeups",
    "cancel_self_wakeup",
})

TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "create_thought",
            "description": "记下一条当前人格的普通念头（不要求证据，由你自行决定是否记录）。同回合重复相同内容不会重复创建。",
            "parameters": {"type": "object", "properties": {
                "content": {"type": "string", "minLength": 1, "maxLength": 2000},
            }, "required": ["content"], "additionalProperties": False},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_thoughts",
            "description": "浏览当前人格的普通念头列表（只读，不刷新活跃度）。默认只返回 active 念头。",
            "parameters": {"type": "object", "properties": {
                "include_archived": {"type": "boolean"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 50},
                "offset": {"type": "integer", "minimum": 0},
            }, "additionalProperties": False},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_thought",
            "description": "按 thought_id 查看一条普通念头详情（只读，不刷新活跃度）。",
            "parameters": {"type": "object", "properties": {
                "thought_id": {"type": "string"},
            }, "required": ["thought_id"], "additionalProperties": False},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "update_thought",
            "description": "修改一条普通念头的内容或状态（active / archived）。",
            "parameters": {"type": "object", "properties": {
                "thought_id": {"type": "string"},
                "content": {"type": "string", "minLength": 1, "maxLength": 2000},
                "status": {"type": "string", "enum": ["active", "archived"]},
            }, "required": ["thought_id"], "additionalProperties": False},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "delete_thought",
            "description": "删除一条不再保留的普通念头。",
            "parameters": {"type": "object", "properties": {
                "thought_id": {"type": "string"},
            }, "required": ["thought_id"], "additionalProperties": False},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "create_todo",
            "description": "创建一条当前人格自己想做的自主待办。同回合重复相同标题与详情不会重复创建。",
            "parameters": {"type": "object", "properties": {
                "title": {"type": "string", "minLength": 1, "maxLength": 120},
                "detail": {"type": "string", "maxLength": 2000},
            }, "required": ["title"], "additionalProperties": False},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_todos",
            "description": "查看当前人格的自主待办列表（只读，不刷新活跃度）。默认只返回 open 待办。",
            "parameters": {"type": "object", "properties": {
                "statuses": {"type": "array", "items": {"type": "string", "enum": ["open", "done", "abandoned"]}},
                "limit": {"type": "integer", "minimum": 1, "maximum": 50},
                "offset": {"type": "integer", "minimum": 0},
            }, "additionalProperties": False},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_todo",
            "description": "按 todo_id 查看一条自主待办详情（只读，不刷新活跃度）。",
            "parameters": {"type": "object", "properties": {
                "todo_id": {"type": "string"},
            }, "required": ["todo_id"], "additionalProperties": False},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "update_todo",
            "description": "修改一条进行中自主待办的标题或详情。",
            "parameters": {"type": "object", "properties": {
                "todo_id": {"type": "string"},
                "title": {"type": "string", "minLength": 1, "maxLength": 120},
                "detail": {"type": "string", "maxLength": 2000},
            }, "required": ["todo_id"], "additionalProperties": False},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "confirm_todo_today",
            "description": "明确表达「今天想做这个」：记录本次意愿确认时间并刷新该待办的活跃状态，但不会直接标记为完成。",
            "parameters": {"type": "object", "properties": {
                "todo_id": {"type": "string"},
            }, "required": ["todo_id"], "additionalProperties": False},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "complete_todo",
            "description": "将一条自主待办标记为已完成（done）。",
            "parameters": {"type": "object", "properties": {
                "todo_id": {"type": "string"},
            }, "required": ["todo_id"], "additionalProperties": False},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "abandon_todo",
            "description": "明确放弃一条自主待办（abandoned），可附带放弃理由。",
            "parameters": {"type": "object", "properties": {
                "todo_id": {"type": "string"},
                "reason": {"type": "string", "maxLength": 500},
            }, "required": ["todo_id"], "additionalProperties": False},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "delete_todo",
            "description": "删除一条自主待办。",
            "parameters": {"type": "object", "properties": {
                "todo_id": {"type": "string"},
            }, "required": ["todo_id"], "additionalProperties": False},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "schedule_self_wakeup",
            "description": (
                "为当前人格预约一次未来的自唤醒。支持三种模式：once（单次，同时最多1条，须等本次叫醒或先取消才能设下一次，"
                "需传 wake_at 或 delay_minutes 二选一）、daily（每天，同时最多2条，传 local_time 如 09:00）、"
                "weekly（每周，同时最多3条，传 weekday 0=周一..6=周日 与 local_time）。改期请先取消再重设。返回含 quota 字段：今日自唤醒与自然唤醒的已用/上限/剩余，据此判断今天还能约几次。"
            ),
            "parameters": {"type": "object", "properties": {
                "repeat_kind": {"type": "string", "enum": ["once", "daily", "weekly"]},
                "reason": {"type": "string", "minLength": 1, "maxLength": 500},
                "wake_at": {"type": "string", "description": "单次唤醒的带时区 ISO 时间，如 2026-12-06T21:00:00+08:00"},
                "delay_minutes": {"type": "integer", "minimum": 1, "maximum": 43200},
                "local_time": {"type": "string", "description": "daily/weekly 使用的 24 小时制本地时间 HH:MM"},
                "weekday": {"type": "integer", "minimum": 0, "maximum": 6, "description": "weekly 使用：0=周一 .. 6=周日"},
                "todo_id": {"type": "string", "description": "可选：关联的一条自主待办 ID"},
            }, "required": ["reason"], "additionalProperties": False},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_self_wakeups",
            "description": "查看当前人格的自唤醒预约列表（只读）。默认只返回待触发的 scheduled 预约。返回含 quota 字段：今日额度使用情况。",
            "parameters": {"type": "object", "properties": {
                "include_inactive": {"type": "boolean"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 50},
                "offset": {"type": "integer", "minimum": 0},
            }, "additionalProperties": False},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "cancel_self_wakeup",
            "description": "取消一条尚未触发的自唤醒预约（改期前也请先调用此工具取消旧预约）。",
            "parameters": {"type": "object", "properties": {
                "wakeup_id": {"type": "string"},
            }, "required": ["wakeup_id"], "additionalProperties": False},
        },
    },
]


def execute_tool(
    settings: Settings,
    persona_id: str,
    name: str,
    args: dict[str, Any],
    *,
    conversation_id: str = "",
    turn_id: str = "",
) -> dict[str, Any]:
    if name == "create_thought":
        return thoughts.create_thought(
            settings, persona_id, content=args.get("content", ""),
            conversation_id=conversation_id, turn_id=turn_id,
        )
    if name == "list_thoughts":
        return thoughts.list_thoughts(
            settings, persona_id,
            include_archived=bool(args.get("include_archived", False)),
            limit=int(args.get("limit", 20)),
            offset=int(args.get("offset", 0)),
        )
    if name == "get_thought":
        return thoughts.get_thought(settings, persona_id, args.get("thought_id", ""))
    if name == "update_thought":
        return thoughts.update_thought(
            settings, persona_id, args.get("thought_id", ""),
            content=args.get("content"), status=args.get("status"),
            conversation_id=conversation_id, turn_id=turn_id,
        )
    if name == "delete_thought":
        return thoughts.delete_thought(
            settings, persona_id, args.get("thought_id", ""),
            conversation_id=conversation_id, turn_id=turn_id,
        )
    if name == "create_todo":
        return todos.create_todo(
            settings, persona_id, title=args.get("title", ""),
            detail=args.get("detail", ""),
            conversation_id=conversation_id, turn_id=turn_id,
        )
    if name == "list_todos":
        return todos.list_todos(
            settings, persona_id, statuses=args.get("statuses"),
            limit=int(args.get("limit", 20)), offset=int(args.get("offset", 0)),
        )
    if name == "get_todo":
        return todos.get_todo(settings, persona_id, args.get("todo_id", ""))
    if name == "update_todo":
        return todos.update_todo(
            settings, persona_id, args.get("todo_id", ""),
            title=args.get("title"), detail=args.get("detail"),
            conversation_id=conversation_id, turn_id=turn_id,
        )
    if name == "confirm_todo_today":
        return todos.confirm_todo_today(
            settings, persona_id, args.get("todo_id", ""),
            conversation_id=conversation_id, turn_id=turn_id,
        )
    if name == "complete_todo":
        return todos.complete_todo(
            settings, persona_id, args.get("todo_id", ""),
            conversation_id=conversation_id, turn_id=turn_id,
        )
    if name == "abandon_todo":
        return todos.abandon_todo(
            settings, persona_id, args.get("todo_id", ""),
            reason=args.get("reason", ""),
            conversation_id=conversation_id, turn_id=turn_id,
        )
    if name == "delete_todo":
        return todos.delete_todo(
            settings, persona_id, args.get("todo_id", ""),
            conversation_id=conversation_id, turn_id=turn_id,
        )
    if name == "schedule_self_wakeup":
        return wakeups.schedule_self_wakeup(
            settings, persona_id,
            reason=args.get("reason", ""),
            repeat_kind=args.get("repeat_kind", "once"),
            wake_at=args.get("wake_at"),
            delay_minutes=args.get("delay_minutes"),
            local_time=args.get("local_time"),
            weekday=args.get("weekday"),
            todo_id=args.get("todo_id"),
            conversation_id=conversation_id, turn_id=turn_id,
        )
    if name == "list_self_wakeups":
        return wakeups.list_self_wakeups(
            settings, persona_id,
            include_inactive=bool(args.get("include_inactive", False)),
            limit=int(args.get("limit", 20)), offset=int(args.get("offset", 0)),
        )
    if name == "cancel_self_wakeup":
        return wakeups.cancel_self_wakeup(
            settings, persona_id, args.get("wakeup_id", ""),
            conversation_id=conversation_id, turn_id=turn_id,
        )
    raise InvalidRequest(f"未知自主意图工具：{name}")
