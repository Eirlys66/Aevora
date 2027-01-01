"""Small stable native tool set; deferred builtins use the existing dispatchers.

Descriptions are returned as ordinary tool results, not inserted into the system
prefix or the native tools array. Discovery never grants authority or executes an
operation. The caller must validate and dispatch the selected real tool normally.
"""
from __future__ import annotations

from typing import Any, Iterable

from ..errors import InvalidRequest

LOAD_TOOL = "load_internal_tools"
CALL_TOOL = "call_internal_tool"
RESIDENT_NAMES = frozenset({
    "list_memories", "read_memory", "list_topic_digests", "read_topic_digest",
    "list_self_awareness", "read_self_awareness", "list_core_memories",
    "read_core_memory", "save_core_memory", "save_emotion_card", "save_cognition",
    "read_attachment",
})
GROUPS = {
    "memory_imports": ("只读外部记忆导入空间与新建锁定主题摘要", frozenset({
        "list_import_files", "read_import_file", "create_imported_topic_digest",
    })),
    "sources": ("搜索／读取记忆原文，追溯主题摘要来源与历史版本", frozenset({
        "list_memory_revisions", "read_memory_sources",
        "list_topic_digest_revisions", "read_topic_digest_sources",
    })),
    "emotion_cards": ("查询心语卡及其历史版本", frozenset({
        "list_memory_emotion_cards", "list_topic_emotion_cards",
        "read_topic_emotion_card", "list_emotion_card_revisions",
        "read_memory_emotion_card",
    })),
    "memory_management": ("修订主题摘要、心语卡、自我认知与核心记忆；查询／合并／删除核心记忆", frozenset({
        "merge_core_memories", "delete_core_memory", "revise_memory",
    })),
    "worldbook": ("查看世界书目录、主动读取非常驻分节", frozenset({
        "list_worldbook_sections", "read_worldbook_section",
    })),
    "web": ("网页搜索与公开介绍读取（按配置提供）；也可按兴趣自由联网寻书、查书评与出版信息", frozenset({"search_web", "fetch_url"})),
    "private_letters": ("暗房信箱：给用户写私密信、查看目录、读取正文、改解锁时间", frozenset({
        "write_private_letter", "update_private_letter_lock",
        "list_private_letters", "read_private_letter",
    })),
    "files": ("会话环境内读写／搜索文件、查看图片和运行命令", frozenset({
        "read_file", "write_file", "edit_file", "list_dir", "glob", "grep",
        "view_image", "run_shell",
    })),
    "host": ("只读查询本机负载、磁盘、进程名与白名单服务状态／脱敏日志", frozenset({
        "inspect_host_status",
    })),
    "autonomy": ("管理当前人格自己的普通念头、自主待办（含今天想做意愿确认）与自唤醒预约", frozenset({
        "create_thought", "list_thoughts", "get_thought", "update_thought", "delete_thought",
        "create_todo", "list_todos", "get_todo", "update_todo",
        "confirm_todo_today", "complete_todo", "abandon_todo", "delete_todo",
        "schedule_self_wakeup", "list_self_wakeups", "cancel_self_wakeup",
    })),
    "studio": ("自己的创作工作室。你可以把想法做成能打开、观看、使用或互动的网页、小游戏和工具，亲自制作或请编程助手协助，预览效果并决定是否展示。", frozenset({
        "create_creation", "list_creations", "get_creation", "preview_creation",
        "review_creation", "set_creation_visibility", "archive_creation",
        "ask_codex", "read_codex_chat", "get_codex_status", "interrupt_codex", "share_creation",
    })),
    "reading": ("列车读书室和沿途书店。可配合 search_web/fetch_url 自由联网寻书，再按兴趣在已接入开放书源搜书带回或留心愿书单（含查看已带回心愿）、相互荐书、查看已授权共读书籍、恢复阅读前情、在防剧透边界内读正文和检索、主动划线与批注、查看与回复批注、更新本人进度及留书签", frozenset({
        "reading_bookshop", "reading_search_books", "reading_bring_book", "reading_leave_wish", "reading_recommend_book",
        "reading_list_books", "reading_get_context", "reading_read_range", "reading_search",
        "reading_create_highlight", "reading_list_notes", "reading_write_note", "reading_update_progress", "reading_leave_bookmark",
        "reading_write_journal", "reading_list_journals", "reading_set_willingness",
        "reading_list_invitations", "reading_send_invitation", "reading_respond_invitation",
        "reading_get_stats", "reading_add_memorial_item",
    })),
    "tool_experience": ("管理自己的外部工具使用经验，包括记录经过实际验证的操作技巧、查询大致用法、修订错误经验和停用过时经验", frozenset({
        "save_tool_experience", "list_tool_experiences",
        "revise_tool_experience", "retire_tool_experience",
    })),
}
RESERVED_NAMES = RESIDENT_NAMES | frozenset({LOAD_TOOL, CALL_TOOL}) | frozenset(
    name for _, names in GROUPS.values() for name in names)


def catalog(memory_tools: Iterable[dict], *, web_tools=(), executor_tools=()) -> dict[str, dict]:
    """Only include implementations available under the current configuration."""
    return {tool["function"]["name"]: tool
            for tools in (memory_tools, web_tools, executor_tools) for tool in tools}


def resident_tools(available: dict[str, dict]) -> list[dict]:
    groups = [key for key, (_, names) in GROUPS.items() if names & available.keys()]
    def _group_desc(key: str) -> str:
        if key == "studio" and "ask_codex" not in available:
            return "自己的创作工作室。你可以把想法做成能打开、观看、使用或互动的网页、小游戏和工具，亲自制作、预览效果、查看历史记录并决定是否展示（当前编程助手委托未启用或执行环境未就绪，暂不可发起新委托）。"
        return GROUPS[key][0]
    directory = "；".join(f"{key}={_group_desc(key)}" for key in groups)
    return [tool for name, tool in available.items() if name in RESIDENT_NAMES] + [
        {"type": "function", "function": {
            "name": LOAD_TOOL,
            "description": (
                "按需查看一组内置工具的完整用途和参数，不执行操作。可用分组：" + directory +
                "。随后用 call_internal_tool 调用；已知参数可直接调用，无需每回合重复加载。"
                "外部工具包不走此入口。"),
            "parameters": {"type": "object", "properties": {
                "group": {"type": "string", "enum": groups},
            }, "required": ["group"], "additionalProperties": False},
        }},
        {"type": "function", "function": {
            "name": CALL_TOOL,
            "description": (
                "调用一个内置工具，tool_name 为真实内置名称，arguments 按其参数声明填写。"
                "不了解参数先 load_internal_tools；不需要每回合重新加载。"
                "沿用该工具原有归属、来源、预算和操作确认规则，不能调用外部包或未启用的能力。"),
            "parameters": {"type": "object", "properties": {
                "tool_name": {"type": "string"},
                "arguments": {"type": "object", "additionalProperties": True},
            }, "required": ["tool_name", "arguments"], "additionalProperties": False},
        }},
    ]


def describe(available: dict[str, dict], group: str) -> dict[str, Any]:
    definition = GROUPS.get(group)
    if definition is None:
        raise InvalidRequest("未知内置工具分组，请按 load_internal_tools 的分组目录选择")
    label, names = definition
    tools = [tool for name, tool in available.items() if name in names]
    if not tools:
        raise InvalidRequest("这组内置能力尚未启用或配置，请使用当前可用的分组")
    if group == "files":
        label = (
            "文件与命令工具。相对路径以当前人格的持久工作区为根"
            "（默认 /srv/aevora-env/<persona_id>/workspace）；工作区可读写，同人格跨会话保留。\n"
            "以下源码与文档目录为只读入口，可用 read_file、list_dir、glob、grep 直接访问：\n"
            "/opt/Aevora/docs\n"
            "/opt/Aevora/backend/app\n"
            "/opt/Aevora/backend/worker\n"
            "/opt/Aevora/backend/codex_bridge\n"
            "/opt/Aevora/backend/tests\n"
            "/opt/Aevora/frontend/src\n"
            "/opt/Aevora/frontend/public\n"
            "/opt/Aevora/frontend/tests\n"
            "/opt/Aevora/scripts\n"
            "/opt/Aevora/deploy\n"
            "/opt/Aevora/sandbox\n"
            "/opt/Aevora/tools\n"
            "另可用 read_file 读取 /opt/Aevora/README.md 和 /opt/Aevora/AGENTS.md；"
            "/opt/Aevora-test 下的对应目录与这两个文件也为只读入口。\n"
            "路径区分大小写：Aevora 首字母 A 大写。不要从 /opt 或 /opt/Aevora 根目录开始列目录，"
            "请直接使用上述具体路径。\n"
            "write_file、edit_file 仅能写入工作区，不能修改源码或附件只读视图。"
            "run_shell 在隔离工作区内执行，默认免确认；若开启 run_shell 审批配置，则每次需要用户单次确认。不能修改只读源码。"
        )
    return {"group": group, "description": label, "tools": tools,
            "message": "已提供完整参数说明。使用 call_internal_tool 调用；后续可沿用这些说明，无需重复加载。"}


def unwrap(available: dict[str, dict], arguments: dict) -> dict:
    name = arguments.get("tool_name")
    tool = available.get(name) if isinstance(name, str) else None
    if tool is None:
        raise InvalidRequest("该内置工具不存在或能力未启用；外部工具请使用其具名函数或 call_package_tool")
    return tool
