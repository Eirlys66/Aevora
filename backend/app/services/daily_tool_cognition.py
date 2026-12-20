"""T3 认知与 T4 核心记忆的内部工具处理。"""
from __future__ import annotations

from typing import Any
import hashlib
from ..errors import InvalidRequest
import json
from ..clock import utcnow_iso
from ..db import connect, tx
from . import daily_cognition_introspect, daily_self_awareness, daily_core_memories, daily_memory_store
from .daily_tool_context import _turn_user_source_id
from .daily_tool_context import ToolContext

MAX_SELF_AWARENESS_CHARS_PER_TURN = 25000

MAX_CORE_MEMORY_CHARS_PER_TURN = 12000


def _handle_self_awareness_tool(state: ToolContext, name: str, args: dict[str, Any]) -> dict[str, Any]:
    settings = state.settings
    persona_id = state.persona_id
    turn_id = state.turn_id
    tool_sequence = state.tool_sequence
    self_awareness_read_budget = state.self_awareness_read_budget

    if name == "list_self_awareness":
        offset = args.get("offset", 0)
        limit = args.get("limit", 5)
        include_inactive = args.get("include_inactive", False)
        if (type(offset) is not int or offset < 0 or type(limit) is not int
                or not 1 <= limit <= 5 or type(include_inactive) is not bool):
            raise InvalidRequest("T3 浏览范围无效；每次最多 5 条")
        return daily_self_awareness.list_self_awareness(
            settings, persona_id, include_inactive=include_inactive,
            offset=offset, limit=limit,
        )

    if name == "read_self_awareness":
        entity_id = str(args.get("self_awareness_id") or "")
        revision_id = str(args.get("revision_id") or "") or None
        source_offset = args.get("source_offset", 0)
        offset = args.get("offset_chars", 0)
        if type(source_offset) is not int or source_offset < 0 or type(offset) is not int or offset < 0:
            raise InvalidRequest("T3 读取范围无效")
        remaining = max(0, MAX_SELF_AWARENESS_CHARS_PER_TURN - self_awareness_read_budget.get("used", 0))
        if remaining == 0:
            raise InvalidRequest("本轮 T3 读取已达到 25000 字符上限")
        # 归属校验：工具入口必须带 persona_id，否则能读到别的人格（曾漏过）。
        item = daily_self_awareness.read_self_awareness(
            settings, entity_id, offset=source_offset, limit=5, revision_id=revision_id,
            persona_id=persona_id,
        )
        markdown = daily_memory_store.markdown_body(item["markdown"], item["title"])
        body = markdown[offset:offset + min(5000, remaining)]
        self_awareness_read_budget["used"] = self_awareness_read_budget.get("used", 0) + len(body)
        return {
            "id": item["id"], "revision_id": item["revision_id"],
            "revision_no": item["revision_no"], "title": item["title"],
            "status": item["status"], "body": body, "offset_chars": offset,
            "body_truncated": offset + len(body) < len(markdown),
            "source_cards": item.get("source_cards", []),
            "source_predecessors": item.get("source_predecessors", []),
            "source_predecessor_has_more": item.get("source_predecessor_has_more", False),
            "source_chat": item.get("source_chat", []),
            "linked": item.get("linked", []),
            "turn_self_awareness_chars_remaining": MAX_SELF_AWARENESS_CHARS_PER_TURN - self_awareness_read_budget["used"],
        }

    if name == "save_cognition":
        # 日常自主形成认知条目（chat 渠道）：对话原文出处由系统自动引用当前
        # 用户消息，模型不用也不能传。tool_sequence 进幂等目标：同一轮多次
        # 创建互不冲突，重试同键复现。
        operation = args.get("operation")
        title, body = args.get("title"), args.get("body")
        if operation not in {"create", "revise"} or not isinstance(title, str) or not isinstance(body, str):
            raise InvalidRequest("认知条目参数无效")
        introspect_run_id = ""
        introspect_atomic_ids: list[str] = []
        source_user_message_id = ""
        conn_turn = connect(settings.db_path)
        try:
            trow = conn_turn.execute(
                "SELECT turn_kind, wake_meta_json FROM daily_turns WHERE id=?",
                (turn_id,),
            ).fetchone()
        finally:
            conn_turn.close()
        if trow is not None and str(trow["turn_kind"]) == "cognition_introspect":
            meta = json.loads(trow["wake_meta_json"] or "{}")
            introspect_run_id = str(meta.get("run_id") or "")
            quotes = meta.get("quotes") if isinstance(meta.get("quotes"), list) else []
            raw_refs = args.get("quote_refs")
            picked = quotes
            if raw_refs is not None:
                valid_nos = {int(q.get("quote_no") or 0) for q in quotes if int(q.get("quote_no") or 0) >= 1}
                if (
                    not isinstance(raw_refs, list)
                    or not raw_refs
                    or any(type(x) is not int or x not in valid_nos for x in raw_refs)
                ):
                    raise InvalidRequest(
                        f"quote_refs 包含无效片段编号，当前仅有 1 至 {len(quotes)} 号片段"
                        if quotes else "当前内省回合没有可引用的原话片段"
                    )
                wanted = set(raw_refs)
                picked = [q for q in quotes if int(q.get("quote_no") or 0) in wanted]
            for q in picked:
                for uid in (q.get("source_user_message_ids") or []):
                    if uid and not source_user_message_id:
                        source_user_message_id = str(uid)
                for aid in (q.get("atomic_memory_ids") or []):
                    if aid and str(aid) not in introspect_atomic_ids:
                        introspect_atomic_ids.append(str(aid))
        if not source_user_message_id:
            source_user_message_id = _turn_user_source_id(settings, persona_id, turn_id)
        entity_ref = str(args.get("self_awareness_id") or "") or "new"
        target = f"{operation}:{entity_ref}:{tool_sequence}"
        idempotency_key = "chatcog_" + hashlib.sha256(f"{turn_id}:{target}".encode()).hexdigest()
        if operation == "create":
            item = daily_self_awareness.create_chat_self_awareness(
                settings, persona_id, title, body, source_user_message_id, idempotency_key,
            )
        else:
            entity_id = str(args.get("self_awareness_id") or "")
            expected_revision_id = str(args.get("expected_revision_id") or "")
            if not entity_id or not expected_revision_id:
                raise InvalidRequest("修订认知条目需要 self_awareness_id 和 expected_revision_id")
            item = daily_self_awareness.revise_chat_self_awareness(
                settings, entity_id, persona_id, title, body, source_user_message_id,
                idempotency_key, expected_revision_id,
            )
        if introspect_atomic_ids or introspect_run_id:
            conn_link = connect(settings.db_path)
            try:
                with tx(conn_link):
                    stamp = utcnow_iso()
                    for aid in introspect_atomic_ids:
                        conn_link.execute(
                            "INSERT OR IGNORE INTO daily_self_awareness_atomic_sources "
                            "(revision_id, self_awareness_id, persona_id, atomic_memory_id, created_at) "
                            "VALUES (?,?,?,?,?)",
                            (item["revision_id"], item["id"], persona_id, aid, stamp),
                        )
                    if introspect_run_id:
                        daily_cognition_introspect.record_t3_outcome(
                            conn_link, introspect_run_id, operation=operation, t3_id=str(item["id"]),
                        )
            finally:
                conn_link.close()
        return {
            "ok": True, "self_awareness_id": item["id"],
            "revision_id": item["revision_id"], "revision_no": item["revision_no"],
            "title": item["title"],
        }

    raise InvalidRequest("未注册的记忆工具")


def _handle_core_memory_tool(state: ToolContext, name: str, args: dict[str, Any]) -> dict[str, Any]:
    settings = state.settings
    persona_id = state.persona_id
    turn_id = state.turn_id
    tool_sequence = state.tool_sequence
    core_memory_read_budget = state.core_memory_read_budget

    if name == "list_core_memories":
        offset, limit = args.get("offset", 0), args.get("limit", 10)
        if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 10:
            raise InvalidRequest("T4 浏览范围无效；每次最多 10 条")
        result = daily_core_memories.list_core_memories(settings, persona_id)
        items = result["core_memories"][offset:offset + limit]
        return {"core_memories": items, "offset": offset, "limit": limit,
                "has_more": offset + len(items) < len(result["core_memories"]),
                "resident_limit": result["resident_limit"],
                "pending_review_count": result["pending_review_count"]}

    if name == "read_core_memory":
        core_id = str(args.get("core_memory_id") or "")
        offset, limit = args.get("offset_chars", 0), args.get("limit_chars", 5000)
        if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 5000:
            raise InvalidRequest("T4 读取范围无效；每次最多 5000 字符")
        remaining = max(0, MAX_CORE_MEMORY_CHARS_PER_TURN - core_memory_read_budget.get("used", 0))
        if remaining == 0:
            raise InvalidRequest("本轮 T4 主动读取已达到 12000 字符上限")
        item = daily_core_memories.read_core_memory(settings, core_id, persona_id)
        markdown = item["markdown"]
        body = markdown[offset:offset + min(limit, remaining)]
        core_memory_read_budget["used"] = core_memory_read_budget.get("used", 0) + len(body)
        return {**{key: item[key] for key in (
            "id", "revision_id", "revision_no", "title", "residency_state", "t3_links",
        )}, "body": body, "offset_chars": offset,
                "body_truncated": offset + len(body) < len(markdown),
                "turn_core_memory_chars_remaining": MAX_CORE_MEMORY_CHARS_PER_TURN - core_memory_read_budget["used"]}

    if name == "save_core_memory":
        title, body, t3_ids = args.get("title"), args.get("body"), args.get("t3_ids", [])
        if not isinstance(title, str) or not isinstance(body, str) or not isinstance(t3_ids, list):
            raise InvalidRequest("T4 参数格式无效")
        return daily_core_memories.create_core_memory(
            settings, persona_id, title, body, t3_ids,
            f"chat_{turn_id}_{tool_sequence}",
        )

    if name == "merge_core_memories":
        target_id, source_ids = args.get("target_id"), args.get("source_ids")
        title, body, expected = args.get("title"), args.get("body"), args.get("expected_revision_id")
        if not all(isinstance(item, str) for item in (target_id, title, body, expected)) or not isinstance(source_ids, list):
            raise InvalidRequest("T4 合并参数无效")
        return daily_core_memories.merge_core_memories(
            settings, target_id, persona_id, source_ids, title, body,
            f"chat_{turn_id}_{tool_sequence}", expected,
        )

    if name == "delete_core_memory":
        core_id = str(args.get("core_memory_id") or "")
        return daily_core_memories.delete_core_memory(settings, core_id, persona_id)

    raise InvalidRequest("未注册的记忆工具")
