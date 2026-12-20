"""人格创作工作室内置工具（A2 基础工具组：create_creation / list_creations / get_creation）。

人格身份一律取自当前 ToolContext，模型不能伪造或指定其他人格。
"""
from __future__ import annotations

from typing import Any

from ..config import Settings
from . import studio_controls
from ..errors import InvalidRequest
from . import studio_codex, studio_creations, studio_preview, studio_publish

TOOL_NAMES = frozenset({"create_creation", "list_creations", "get_creation", "preview_creation", "review_creation", "set_creation_visibility", "archive_creation", "ask_codex", "read_codex_chat", "get_codex_status", "interrupt_codex", "share_creation"})

TOOL_DEFINITIONS: tuple[dict[str, Any], ...] = (
    {
        "type": "function",
        "function": {
            "name": "create_creation",
            "description": (
                "在自己的创作工作室新建一个作品项目并分配持久目录 creations/<creation_id>/。"
                "创建不会自动委托编程助手，你可以自己用文件工具写作，也可随时搁置或稍后再做。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "title": {"type": "string", "description": "作品标题（1-120 字）"},
                    "summary": {"type": "string", "description": "简短构思或介绍（可选）"},
                    "kind": {
                        "type": "string",
                        "enum": sorted(studio_creations.VALID_KINDS),
                        "description": "作品类型，默认 web",
                    },
                    "entry_path": {"type": "string", "description": "入口文件相对路径，默认 index.html"},
                },
                "required": ["title"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_creations",
            "description": "分页查看当前人格自己的创作项目列表，返回目录相对路径、状态与版本摘要。",
            "parameters": {
                "type": "object",
                "properties": {
                    "lifecycle_status": {
                        "type": "string",
                        "enum": ["active", "paused", "archived"],
                        "description": "按状态筛选（可选）",
                    },
                    "limit": {"type": "integer", "minimum": 1, "maximum": 50},
                    "offset": {"type": "integer", "minimum": 0},
                },
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_creation",
            "description": "查看自己某个作品的详细信息、相对目录路径、文件清单与最近版本。",
            "parameters": {
                "type": "object",
                "properties": {
                    "creation_id": {"type": "string", "description": "作品 ID"},
                },
                "required": ["creation_id"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "preview_creation",
            "description": (
                "将作品当前目录固定为受保护候选快照（或指定已有 version_id），在隔离浏览器中加载并返回桌面与手机双端截图、"
                "DOM 结构摘要、脚本错误与损坏资源诊断。视觉模型会收到截图，非视觉模型仅收到结构与运行诊断。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "creation_id": {"type": "string", "description": "作品 ID"},
                    "version_id": {"type": "string", "description": "可选：预览已有版本 ID；省略则新建快照"},
                },
                "required": ["creation_id"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "review_creation",
            "description": "对指定版本做出验收决定（accepted / rework / deferred）并记录验收说明；验收不会自动展示。",
            "parameters": {
                "type": "object",
                "properties": {
                    "creation_id": {"type": "string"},
                    "version_id": {"type": "string"},
                    "decision": {"type": "string", "enum": ["accepted", "rework", "deferred"]},
                    "note": {"type": "string"},
                },
                "required": ["creation_id", "version_id", "decision"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "set_creation_visibility",
            "description": "在私有作品馆展示已验收且检查通过的版本（publish）、撤下（unpublish）或回退到历史已验收版本（rollback）。展示动作本身不代发聊天消息。",
            "parameters": {
                "type": "object",
                "properties": {
                    "creation_id": {"type": "string"},
                    "action": {"type": "string", "enum": ["publish", "unpublish", "rollback"]},
                    "version_id": {"type": "string"},
                    "reason": {"type": "string"},
                },
                "required": ["creation_id", "action"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "archive_creation",
            "description": "归档（archived，保留文件与对话并撤下展示）、搁置（paused）或恢复（active，不自动重新展示）作品。",
            "parameters": {
                "type": "object",
                "properties": {
                    "creation_id": {"type": "string"},
                    "lifecycle_status": {"type": "string", "enum": ["active", "paused", "archived"]},
                },
                "required": ["creation_id", "lifecycle_status"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "ask_codex",
            "description": "在当前作品的独立长期 Codex 对话窗口中发起讨论（discuss，严格只读）或局部/完整修改（edit，隔离副本回写），立即返回回合 ID 与受理状态。",
            "parameters": {
                "type": "object",
                "properties": {
                    "creation_id": {"type": "string"},
                    "mode": {"type": "string", "enum": ["discuss", "edit"]},
                    "message": {"type": "string"},
                    "request_id": {"type": "string"},
                    "acceptance_criteria": {"type": "array", "items": {"type": "string"}},
                    "notify_when_finished": {"type": "boolean"},
                },
                "required": ["creation_id", "mode", "message"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_codex_chat",
            "description": "分页或按关键词回看当前作品的长期 Codex 对话历史、线程接续记录与事件流。",
            "parameters": {
                "type": "object",
                "properties": {
                    "creation_id": {"type": "string"},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 100},
                    "offset": {"type": "integer", "minimum": 0},
                    "query": {"type": "string"},
                    "after_seq": {"type": "integer", "minimum": 0},
                },
                "required": ["creation_id"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_codex_status",
            "description": "查询当前作品 Codex 会话状态、线程代次、最近回合与今日委托额度。",
            "parameters": {
                "type": "object",
                "properties": {"creation_id": {"type": "string"}},
                "required": ["creation_id"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "interrupt_codex",
            "description": "中断当前作品正在执行的单次 Codex 委托，保留已有历史与上一可用版本。",
            "parameters": {
                "type": "object",
                "properties": {"creation_id": {"type": "string"}},
                "required": ["creation_id"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "share_creation",
            "description": "获取自己已展示作品的日常聊天分享卡片标记 [[studio-card:<id>]]；你可以主动决定是否将其写入回复，撤下后卡片会自动显示不可用。",
            "parameters": {
                "type": "object",
                "properties": {"creation_id": {"type": "string"}},
                "required": ["creation_id"],
                "additionalProperties": False,
            },
        },
    },
)


_PERSONA_WRITE_STUDIO_TOOLS = frozenset({
    "create_creation",
    "preview_creation",
    "review_creation",
    "set_creation_visibility",
    "archive_creation",
    "ask_codex",
    "share_creation",
})


_FORBIDDEN_MODEL_OVERRIDE_KEYS = frozenset({
    "model",
    "codex_model",
    "reasoning_effort",
    "codex_reasoning_effort",
    "effort",
    "thinking_effort",
    "thinking_level",
})


def execute_tool(settings: Settings, persona_id: str, name: str, args: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(args, dict):
        raise InvalidRequest("工具参数必须是对象")
    forbidden_keys = sorted(_FORBIDDEN_MODEL_OVERRIDE_KEYS.intersection(args.keys()))
    if forbidden_keys:
        raise InvalidRequest(
            f"模型与思考等级只能由用户在工作室设置，人格不可指定或覆盖（非法字段：{', '.join(forbidden_keys)}）"
        )
    if name in _PERSONA_WRITE_STUDIO_TOOLS:
        studio_controls.assert_persona_studio_enabled(settings, persona_id, action=name)
    if name == "create_creation":
        created = studio_creations.create_creation(
            settings,
            persona_id,
            title=str(args.get("title") or ""),
            summary=str(args.get("summary") or ""),
            kind=str(args.get("kind") or "web"),
            entry_path=str(args.get("entry_path") or "index.html"),
        )
        return {
            "creation": created,
            "next_steps": [
                f"可直接用文件工具在 {created['workspace_rel_path']}/ 中编写 {created['entry_path']}、src/、assets/ 或 PROJECT.md。",
                "创作没有硬性指标，你可以随时搁置、继续，或等后续需要时再预览与决定是否展示。",
            ],
        }
    if name == "list_creations":
        return studio_creations.list_creations(
            settings,
            persona_id=persona_id,
            lifecycle_status=args.get("lifecycle_status"),
            limit=int(args.get("limit", 20)),
            offset=int(args.get("offset", 0)),
        )
    if name == "get_creation":
        cid = str(args.get("creation_id") or "").strip()
        detail = studio_creations.get_creation(settings, cid, persona_id=persona_id)
        files = studio_creations.list_creation_files(settings, cid, persona_id=persona_id)
        detail["files"] = files["files"]
        detail["content_sha256"] = files["content_sha256"]
        return detail
    if name == "preview_creation":
        cid = str(args.get("creation_id") or "").strip()
        vid = str(args.get("version_id") or "").strip() or None
        return studio_preview.preview_creation(
            settings, cid, persona_id=persona_id, version_id=vid, include_image_paths=True
        )
    if name == "review_creation":
        return studio_publish.review_creation(
            settings, str(args.get("creation_id") or "").strip(),
            str(args.get("version_id") or "").strip(), str(args.get("decision") or "").strip(),
            persona_id=persona_id, note=str(args.get("note") or ""),
        )
    if name == "set_creation_visibility":
        return studio_publish.set_creation_visibility(
            settings, str(args.get("creation_id") or "").strip(),
            str(args.get("action") or "").strip(), persona_id=persona_id,
            version_id=str(args.get("version_id") or "").strip() or None,
            actor="persona", reason=str(args.get("reason") or ""),
        )
    if name == "archive_creation":
        return studio_creations.set_lifecycle_status(
            settings, str(args.get("creation_id") or "").strip(),
            str(args.get("lifecycle_status") or "").strip(), persona_id=persona_id,
        )
    if name == "ask_codex":
        return studio_codex.ask_codex(
            settings, str(args.get("creation_id") or "").strip(),
            persona_id=persona_id, message=str(args.get("message") or ""),
            mode=str(args.get("mode") or "discuss"),
            request_id=str(args.get("request_id") or "").strip() or None,
            acceptance_criteria=args.get("acceptance_criteria") or [],
            notify_when_finished=bool(args.get("notify_when_finished", False)),
            background=True,
        )
    if name == "read_codex_chat":
        return studio_codex.read_codex_chat(
            settings, str(args.get("creation_id") or "").strip(),
            persona_id=persona_id, limit=int(args.get("limit", 30)),
            offset=int(args.get("offset", 0)), query=str(args.get("query") or ""),
            after_seq=int(args.get("after_seq", 0)),
        )
    if name == "get_codex_status":
        cid = str(args.get("creation_id") or "").strip()
        if not cid:
            return studio_controls.get_persona_studio_status(settings, persona_id)
        return studio_codex.get_codex_status(settings, cid, persona_id=persona_id)
    if name == "interrupt_codex":
        return studio_codex.interrupt_codex(settings, str(args.get("creation_id") or "").strip(), persona_id=persona_id, actor="persona")
    if name == "share_creation":
        cid = str(args.get("creation_id") or "").strip()
        detail = studio_creations.get_creation(settings, cid, persona_id=persona_id)
        if detail["lifecycle_status"] != "active" or not detail["published_version_id"]:
            from ..errors import Conflict
            raise Conflict("该作品尚未在作品馆展示，请先验收并展示后再分享卡片")
        return {
            "creation_id": cid,
            "title": detail["title"],
            "card_token": f"[[studio-card:{cid}]]",
            "hint": "将该标记直接放入你的回复正文中，即可在日常聊天渲染可打开的作品卡片。",
        }
    raise InvalidRequest(f"未知工作室工具：{name}")
