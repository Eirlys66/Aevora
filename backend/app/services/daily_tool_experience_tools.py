"""Persona-autonomous builtin tools for managing personal external tool experiences (Phase C).

Exposed under ``daily_builtin_tools.GROUPS['tool_experience']`` via ``load_internal_tools``
and ``call_internal_tool`` so resident native tools stay compact and cache-stable.
"""
from __future__ import annotations

from typing import Any

from ..config import Settings
from ..errors import InvalidRequest
from . import daily_tool_experience_store as exp_store

TOOL_NAMES = frozenset({
    "save_tool_experience",
    "list_tool_experiences",
    "revise_tool_experience",
    "retire_tool_experience",
})

TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "save_tool_experience",
            "description": (
                "保存当前人格自己的外部工具使用经验（个人经验立即生效，仅自己可用，不会自动共享给其他人格）。"
                "仅记录经过验证或明确纠正的简短可复用技巧；不得包含凭据、密钥或原始大段工具返回。"
                "可选 suggest_share=true 向用户提议共享，仍需用户审核后才对其他人格可见。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "package_id": {"type": "string", "minLength": 1},
                    "tool_name": {"type": "string", "minLength": 1},
                    "body": {"type": "string", "minLength": 1, "maxLength": 600},
                    "evidence_call_id": {"type": "string", "minLength": 1},
                    "user_correction": {"type": "boolean"},
                    "suggest_share": {"type": "boolean"},
                    "idempotency_key": {"type": "string", "minLength": 1, "maxLength": 128},
                },
                "required": ["package_id", "body"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "list_tool_experiences",
            "description": (
                "查询当前人格可用的外部工具使用经验（个人经验 + 当前人格有权使用的共享经验）。"
                "支持按工具包、工具名、关键词、范围、状态筛选和分页读取。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "package_id": {"type": "string", "minLength": 1},
                    "tool_name": {"type": "string", "minLength": 1},
                    "query": {"type": "string", "minLength": 1, "maxLength": 200},
                    "scope": {"type": "string", "enum": ["personal", "shared", "all"]},
                    "status": {"type": "string", "enum": ["active", "retired", "stale", "inactive", "all"]},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 30},
                    "cursor": {"type": "integer", "minimum": 0},
                },
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "revise_tool_experience",
            "description": (
                "修订当前人格自己的一条个人工具经验，需传 expected_revision 防并发覆盖。"
                "不能修订其他人格的经验，也不能修订已发布的共享经验。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "experience_id": {"type": "string", "minLength": 1},
                    "expected_revision": {"type": "integer", "minimum": 1},
                    "body": {"type": "string", "minLength": 1, "maxLength": 600},
                },
                "required": ["experience_id", "expected_revision", "body"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "retire_tool_experience",
            "description": (
                "逻辑停用当前人格自己的一条过时个人工具经验（不物理删除）。"
                "不能停用其他人格的经验或已发布的共享经验。"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "experience_id": {"type": "string", "minLength": 1},
                    "expected_revision": {"type": "integer", "minimum": 1},
                    "reason": {"type": "string", "maxLength": 300},
                },
                "required": ["experience_id"],
                "additionalProperties": False,
            },
        },
    },
]


def execute_tool(
    settings: Settings,
    persona_id: str,
    name: str,
    args: dict[str, Any],
    *,
    turn_id: str = "",
) -> dict[str, Any]:
    if not isinstance(args, dict):
        raise InvalidRequest("工具经验参数必须是 JSON 对象")

    if name == "save_tool_experience":
        package_id = str(args.get("package_id") or "").strip()
        if not package_id:
            raise InvalidRequest("保存经验必须提供 package_id")
        body = str(args.get("body") or "")
        tool_name = str(args.get("tool_name") or "").strip() or None
        evidence_call_id = str(args.get("evidence_call_id") or "").strip() or None
        user_correction = bool(args.get("user_correction", False))
        suggest_share = bool(args.get("suggest_share", False))
        idempotency_key = str(args.get("idempotency_key") or "").strip() or None
        saved = exp_store.save_experience(
            settings,
            package_id,
            body,
            scope="personal",
            persona_id=persona_id,
            tool_key=tool_name,
            author_kind="ai",
            turn_id=turn_id or None,
            evidence_call_id=evidence_call_id,
            user_correction=user_correction,
            idempotency_key=idempotency_key,
            suggest_share=suggest_share,
            require_persona_auth=True,
        )
        return exp_store.model_experience_view(saved, viewer_persona_id=persona_id)

    if name == "list_tool_experiences":
        package_id = str(args.get("package_id") or "").strip() or None
        tool_name = str(args.get("tool_name") or "").strip() or None
        query = str(args.get("query") or "").strip() or None
        scope = str(args.get("scope") or "all").strip()
        if scope == "all":
            scope = None
        status_filter = str(args.get("status") or "active").strip()
        limit = args.get("limit", 10)
        cursor = args.get("cursor", 0)
        res = exp_store.query_experiences(
            settings,
            package_id=package_id,
            tool_name=tool_name,
            scope=scope,
            status_filter=status_filter,
            query=query,
            limit=limit,
            cursor=cursor,
            for_persona_id=persona_id,
        )
        return {
            "items": [
                exp_store.model_experience_view(it, viewer_persona_id=persona_id)
                for it in res["items"]
            ],
            "total": res["total"],
            "cursor": res["cursor"],
            "next_cursor": res["next_cursor"],
            "has_more": res["has_more"],
        }

    if name == "revise_tool_experience":
        experience_id = str(args.get("experience_id") or "").strip()
        if not experience_id:
            raise InvalidRequest("修订经验必须提供 experience_id")
        expected_revision = args.get("expected_revision")
        body = str(args.get("body") or "")
        revised = exp_store.revise_experience(
            settings,
            experience_id,
            body,
            expected_revision,
            actor_kind="ai",
            persona_id=persona_id,
        )
        return exp_store.model_experience_view(revised, viewer_persona_id=persona_id)

    if name == "retire_tool_experience":
        experience_id = str(args.get("experience_id") or "").strip()
        if not experience_id:
            raise InvalidRequest("停用经验必须提供 experience_id")
        expected_revision = args.get("expected_revision")
        reason = str(args.get("reason") or "")
        retired = exp_store.retire_experience(
            settings,
            experience_id,
            expected_revision=expected_revision,
            reason=reason,
            actor_kind="ai",
            persona_id=persona_id,
        )
        return exp_store.model_experience_view(retired, viewer_persona_id=persona_id)

    raise InvalidRequest(f"未知的工具经验操作：{name}")
