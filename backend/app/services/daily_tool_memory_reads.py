"""原子记忆与主题摘要的内部读取工具。"""
from __future__ import annotations

from typing import Any
from ..errors import InvalidRequest, NotFound
from . import daily_atomic_memories, daily_digest_reads, daily_memory_lookup, daily_model_io
from .daily_tool_context import ToolContext

MAX_MEMORY_SOURCE_CHARS_PER_TURN = 60000


def _handle_atomic_read(state: ToolContext, name: str, args: dict[str, Any]) -> dict[str, Any]:
    settings = state.settings
    persona_id = state.persona_id
    memory_source_read_budget = state.memory_source_read_budget

    if name == "list_memories":
        return daily_memory_lookup.lookup(settings, persona_id, args, daily_model_io._request_model)

    if name == "read_memory":
        memory_id = str(args.get("memory_id") or "")
        if not memory_id.startswith('atom_'):
            raise NotFound('只支持原子记忆 ID')
        revision_id = str(args.get("revision_id") or "") or None
        offset = args.get("offset_chars", 0)
        limit = args.get("limit_chars", 8000)
        if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 8000:
            raise InvalidRequest("记忆正文读取范围无效")
        atom = daily_atomic_memories.read_atomic_memory(
            settings, memory_id, persona_id=persona_id, revision_id=revision_id,
        )
        if atom["status"] != "active" or atom.get("domain_system_key") == "private" or atom["revision_state"] not in {"current", "superseded"}:
            raise NotFound("当前人格下没有这条可读取的有效记忆")
        cards = daily_atomic_memories.list_atomic_memory_emotion_cards(
            settings, persona_id, memory_id, limit=5,
        )
        ev = f"｜{atom['event_date']}" if atom.get("event_date") else ""
        title = f"[{atom['domain_name']}{ev}]"
        body_text = str(atom["content"])
        return {
            "memory_id": memory_id,
            "revision_id": atom["revision_id"],
            "revision_no": atom["revision_no"],
            "revision_state": atom["revision_state"],
            "title": title,
            "emotion_card_count": cards["total"],
            "body": body_text[offset:offset + limit],
            "offset_chars": offset,
            "body_truncated": offset + limit < len(body_text),
            "source_index": [],
            "source_count": len(atom["sources"]),
            "source_lookup": "使用 read_memory_sources，提供 memory_id 和 revision_id；"
                             "传 query 可搜索关联原文及前后文；省略 query/source_refs 可查看关键词分组索引，"
                             "传 source_refs 可读整条或整组原文。编号只在该版本内有效。",
            "latest_emotion_card": None,
        }

    if name == "list_memory_revisions":
        memory_id = str(args.get("memory_id") or "")
        if not memory_id.startswith('atom_'):
            raise NotFound('只支持原子记忆 ID')
        atom = daily_atomic_memories.read_atomic_memory(settings, memory_id, persona_id=persona_id)
        if atom['status'] != 'active' or atom.get('domain_system_key') == 'private':
            raise NotFound('当前人格下没有这条可读取的有效记忆')
        revs = daily_atomic_memories.list_atomic_memory_revisions(settings, persona_id, memory_id)
        return {
            "memory_id": memory_id,
            "revisions": [
                {
                    "id": r["revision_id"],
                    "revision_no": r["revision_no"],
                    "title": r["content"][:40],
                    "state": r["state"],
                    "created_at": r["created_at"],
                }
                for r in revs
            ],
        }

    if name == "read_memory_sources":
        memory_id = str(args.get("memory_id") or "")
        revision_id = str(args.get("revision_id") or "")
        refs = args.get("source_refs")
        remaining = max(0, MAX_MEMORY_SOURCE_CHARS_PER_TURN - memory_source_read_budget.get("used", 0))
        if not memory_id.startswith('atom_'):
            raise NotFound('只支持原子记忆 ID')
        result = daily_atomic_memories.read_atomic_source_messages(
            settings, memory_id, persona_id, revision_id, refs,
            query=args.get("query"), context_sentences=args.get("context_sentences", 2),
            offset=args.get("offset", 0), limit=args.get("limit", 10), max_chars=remaining,
        )
        if "messages" in result:
            body_chars = sum(len(str(message.get("content") or "")) for message in result["messages"])
            remaining = MAX_MEMORY_SOURCE_CHARS_PER_TURN - memory_source_read_budget.get("used", 0)
            if body_chars > remaining:
                raise InvalidRequest(
                    f"本轮原文正文读取还剩 {remaining} 字符；请减少来源，单轮累计上限为 "
                    f"{MAX_MEMORY_SOURCE_CHARS_PER_TURN} 字符"
                )
            memory_source_read_budget["used"] = memory_source_read_budget.get("used", 0) + body_chars
            allowed = ("ref", "role", "created_at", "conversation_id", "content", "attachments",
                       "window", "char_start", "char_end", "message_chars", "body_truncated", "matched_spans")
            result["messages"] = [{key: message[key] for key in allowed if key in message}
                                  for message in result["messages"]]
            result["turn_source_chars_used"] = memory_source_read_budget["used"]
            result["turn_source_chars_remaining"] = MAX_MEMORY_SOURCE_CHARS_PER_TURN - memory_source_read_budget["used"]
        return result

    raise InvalidRequest("未注册的记忆工具")


def _handle_topic_read(state: ToolContext, name: str, args: dict[str, Any]) -> dict[str, Any]:
    settings = state.settings
    persona_id = state.persona_id

    if name == "list_topic_digests":
        offset = args.get("offset", 0)
        limit = args.get("limit", 5)
        if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 5:
            raise InvalidRequest("主题摘要目录读取范围无效")
        query = args.get("query")
        if query is None:
            return daily_digest_reads.list_digest_summaries(
                settings, persona_id, offset=offset, limit=limit)
        if not isinstance(query, str) or not query.strip() or len(query) > 500:
            raise InvalidRequest("主题摘要搜索问题须为 1 至 500 字符；浏览目录时省略 query")
        return daily_digest_reads.search_digest_summaries(
            settings, persona_id, query.strip(), daily_model_io._request_model,
            offset=offset, limit=limit)

    if name == "read_topic_digest":
        topic_id = str(args.get("topic_id") or "")
        digest_revision_id = str(args.get("revision_id") or "")
        offset = args.get("offset_chars", 0)
        limit = args.get("limit_chars", 8000)
        if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 8000:
            raise InvalidRequest("摘要正文读取范围无效")
        return daily_digest_reads.read_digest_revision(
            settings, persona_id, topic_id, digest_revision_id or None,
            offset_chars=offset, limit_chars=limit)

    if name == "list_topic_digest_revisions":
        topic_id = str(args.get("topic_id") or "")
        return daily_digest_reads.list_digest_revisions(settings, persona_id, topic_id)

    if name == "read_topic_digest_sources":
        topic_id = str(args.get("topic_id") or "")
        digest_revision_id = str(args.get("revision_id") or "")
        if not digest_revision_id:
            raise InvalidRequest("读取摘要来源必须指定 revision_id")
        return daily_digest_reads.read_digest_source_groups(
            settings, persona_id, topic_id, digest_revision_id)

    raise InvalidRequest("未注册的记忆工具")
