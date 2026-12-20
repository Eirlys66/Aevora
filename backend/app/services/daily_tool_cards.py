"""心语卡读取、来源解析与幂等写入工具。"""
from __future__ import annotations

from typing import Any
import hashlib
from ..config import Settings
from ..db import connect
from ..errors import Conflict, InvalidRequest, NotFound
from . import daily_atomic_memories, daily_emotion_cards, daily_memory_store
from .daily_tool_context import _turn_user_source_id
from .daily_tool_context import ToolContext

MAX_EMOTION_CARD_CHARS_PER_TURN = 12000


def _memory_source_index(sources: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {"ref": int(source["ordinal"]) + 1, "role": source["kind"], "created_at": source["created_at"]}
        for source in sources
    ]


def _existing_emotion_tool_write(
    settings: Settings, persona_id: str, idempotency_key: str,
) -> dict[str, Any] | None:
    conn = connect(settings.db_path)
    try:
        row = conn.execute(
            "SELECT card_id,id,state FROM daily_emotion_card_revisions "
            "WHERE persona_id=? AND idempotency_key=?",
            (persona_id, idempotency_key),
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        return None
    if row["state"] == "pending":
        raise Conflict("心语卡片仍有待恢复版本；保留现场并稍后重试")
    if row["state"] not in {"current", "superseded"}:
        raise Conflict("心语卡片版本状态异常；保留现场并先检查")
    return daily_emotion_cards.read_revision(settings, "card", str(row["card_id"]), str(row["id"]))


def _handle_emotion_read(state: ToolContext, name: str, args: dict[str, Any]) -> dict[str, Any]:
    settings = state.settings
    persona_id = state.persona_id
    emotion_read_budget = state.emotion_read_budget

    if name == "list_memory_emotion_cards":
        return daily_emotion_cards.list_memory_emotion_cards(
            settings, str(args.get('memory_id') or ''), persona_id,
            offset=args.get('offset', 0), limit=args.get('limit', 5))

    if name == "list_topic_emotion_cards":
        topic_id = str(args.get("topic_id") or "")
        offset = args.get("offset", 0)
        limit = args.get("limit", 5)
        if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 5:
            raise InvalidRequest("心语卡浏览范围无效；每次最多 5 张")
        return daily_emotion_cards.list_topic_emotion_cards(
            settings, topic_id, persona_id, offset=offset, limit=limit,
        )

    if name == "read_topic_emotion_card":
        topic_id = str(args.get("topic_id") or "")
        card_id = str(args.get("card_id") or "")
        revision_id = str(args.get("revision_id") or "") or None
        offset = args.get("offset_chars", 0)
        limit = args.get("limit_chars", 2500)
        if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 2500:
            raise InvalidRequest("心语卡正文读取范围无效；每次最多 2500 字符")
        remaining = max(0, MAX_EMOTION_CARD_CHARS_PER_TURN - emotion_read_budget.get("used", 0))
        if remaining == 0:
            raise InvalidRequest("本轮心语卡正文读取已达到 12000 字符上限")
        card = daily_emotion_cards.read_topic_emotion_card_revision(
            settings, topic_id, persona_id, card_id, revision_id,
        )
        markdown = daily_memory_store.markdown_body(card["markdown"], card["title"])
        body = markdown[offset:offset + min(limit, remaining)]
        emotion_read_budget["used"] = emotion_read_budget.get("used", 0) + len(body)
        return {
            "topic_id": topic_id, "card_id": card_id,
            "revision_id": card["revision_id"], "revision_no": card["revision_no"],
            "title": card["title"], "created_at": card["created_at"],
            "body": body, "offset_chars": offset,
            "body_truncated": offset + len(body) < len(markdown),
            "turn_card_chars_remaining": MAX_EMOTION_CARD_CHARS_PER_TURN - emotion_read_budget["used"],
            "source_index": _memory_source_index(card["sources"]) if offset == 0 else [],
        }

    if name == "list_emotion_card_revisions":
        memory_id = str(args.get("memory_id") or "")
        card_id = str(args.get("card_id") or "")
        offset = args.get("offset", 0)
        limit = args.get("limit", 5)
        return daily_emotion_cards.list_emotion_card_revisions(
            settings, memory_id, persona_id, card_id, offset=offset, limit=limit,
        )

    if name == "read_memory_emotion_card":
        memory_id = str(args.get("memory_id") or "")
        card_id = str(args.get("card_id") or "")
        revision_id = str(args.get("revision_id") or "") or None
        offset = args.get("offset_chars", 0)
        limit = args.get("limit_chars", 2500)
        if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 2500:
            raise InvalidRequest("心语卡正文读取范围无效；每次最多 2500 字符")
        remaining = max(0, MAX_EMOTION_CARD_CHARS_PER_TURN - emotion_read_budget.get("used", 0))
        if remaining == 0:
            raise InvalidRequest("本轮心语卡正文读取已达到 12000 字符上限")
        card = daily_emotion_cards.read_memory_emotion_card_revision(
            settings, memory_id, persona_id, card_id, revision_id,
        )
        markdown = daily_memory_store.markdown_body(card["markdown"], card["title"])
        body = markdown[offset:offset + min(limit, remaining)]
        emotion_read_budget["used"] = emotion_read_budget.get("used", 0) + len(body)
        return {
            "memory_id": memory_id, "card_id": card_id,
            "revision_id": card["revision_id"], "revision_no": card["revision_no"],
            "title": card["title"], "created_at": card["created_at"],
            "body": body, "offset_chars": offset,
            "body_truncated": offset + len(body) < len(markdown),
            "turn_card_chars_remaining": MAX_EMOTION_CARD_CHARS_PER_TURN - emotion_read_budget["used"],
            "source_index": _memory_source_index(card["sources"]) if offset == 0 else [],
        }

    raise InvalidRequest("未注册的记忆工具")


def _resolve_emotion_sources(
    state: ToolContext, args: dict[str, Any], operation, groups, topic_id: str,
) -> tuple[str | None, list[dict[str, str]], str]:
    settings = state.settings
    persona_id = state.persona_id
    turn_id = state.turn_id
    read_grants = state.read_grants
    topic_read_grants = state.topic_read_grants

    atomic_memory_id: str | None = None
    source_refs: list[dict[str, str]] = []
    seen_sources: set[tuple[str, str]] = set()
    if groups is not None and groups != []:
        if topic_id:
            raise InvalidRequest("一张心语卡只能选择一个挂靠对象：原子记忆或主题摘要")
        if not isinstance(groups, list) or len(groups) != 1:
            raise InvalidRequest("一张心语卡最多只能关联一条记忆")
        for group in groups:
            if not isinstance(group, dict):
                raise InvalidRequest("心语来源格式无效")
            memory_id = str(group.get("memory_id") or "")
            selected_refs = group.get("source_refs")
            if not isinstance(selected_refs, list) or not selected_refs:
                raise InvalidRequest("每组心语来源必须选择原文编号")
            revision_id = str(group.get("revision_id") or "")
            if any((memory_id, revision_id, ref) not in read_grants for ref in selected_refs):
                raise InvalidRequest("心语卡片只能引用本轮已经读取的原始消息")
            if memory_id.startswith("atom_"):
                atom = daily_atomic_memories.read_atomic_memory(
                    settings, memory_id, persona_id=persona_id,
                )
                if atom["status"] != "active" or atom.get("domain_system_key") == "private" or atom["revision_state"] not in {"current", "superseded"}:
                    raise NotFound("当前人格下没有这条有效的原子记忆")
                atomic_memory_id = memory_id
                resolved = daily_atomic_memories.read_atomic_source_messages(
                    settings, memory_id, persona_id, revision_id, selected_refs,
                )
            else:
                raise NotFound('只支持原子记忆 ID')
            for message in resolved["messages"]:
                source = (message["role"], message["source_id"])
                if source not in seen_sources:
                    seen_sources.add(source)
                    source_refs.append({"kind": source[0], "id": source[1]})
    elif topic_id:
        # 挂主题摘要：本轮须读过该摘要（授权由 read_topic_digest 登记）；
        # 评论的原文出处 = 本轮用户消息。
        if topic_id not in topic_read_grants:
            raise InvalidRequest("挂靠主题摘要前，先在本轮读取该主题摘要")
        source_refs.append({"kind": "user", "id": _turn_user_source_id(settings, persona_id, turn_id)})
    elif operation == "revise":
        card_id = str(args.get("card_id") or "")
        current = daily_emotion_cards.read_emotion_card(settings, card_id)
        if current["persona_id"] != persona_id:
            raise NotFound("当前人格下没有这张心语卡")
        conn = connect(settings.db_path)
        try:
            target = daily_emotion_cards.attachment(conn, persona_id, card_id)
        finally:
            conn.close()
        if target['topic_id']:
            topic_id = target['topic_id']
            if topic_id not in topic_read_grants:
                raise InvalidRequest('修订主题挂靠卡前，先在本轮读取该主题摘要')
            source_refs.append({'kind': 'user', 'id': _turn_user_source_id(settings, persona_id, turn_id)})
        else:
            raise InvalidRequest('修订原子挂靠卡前，先读取其原文并传入 memory_sources')
    else:
        raise InvalidRequest("创建心语卡必须挂靠 原子记忆（memory_sources）或主题摘要（topic_id）")
    if not source_refs:
        raise InvalidRequest("心语卡片没有可关联的原始消息")
    # A stable per-turn target makes retrying a tool side effect idempotent.
    return atomic_memory_id, source_refs, topic_id


def _handle_emotion_write(state: ToolContext, name: str, args: dict[str, Any]) -> dict[str, Any]:
    settings = state.settings
    persona_id = state.persona_id
    turn_id = state.turn_id

    operation = args.get("operation")
    title, body = args.get("title"), args.get("body")
    groups = args.get("memory_sources")
    topic_id = str(args.get("topic_id") or "")
    card_type = str(args.get("card_type") or "expression")
    if operation not in {"create", "revise"} or not isinstance(title, str) or not isinstance(body, str):
        raise InvalidRequest("心语卡片参数无效")
    if card_type not in {"expression", "reflection"}:
        raise InvalidRequest("心语卡类型必须是 expression 或 reflection")
    atomic_memory_id, source_refs, topic_id = _resolve_emotion_sources(state, args, operation, groups, topic_id)
    target = f"{operation}:{args.get('card_id') or topic_id or atomic_memory_id}"
    idempotency_key = "chatfeel_" + hashlib.sha256(f"{turn_id}:{target}".encode()).hexdigest()
    existing = _existing_emotion_tool_write(settings, persona_id, idempotency_key)
    if existing is not None:
        return {
            "ok": True, "already_saved": True, "card_id": existing["id"],
            "revision_id": existing["revision_id"], "title": existing["title"],
            "memory_ids": [atomic_memory_id] if atomic_memory_id else [], "atomic_memory_id": atomic_memory_id, "topic_id": topic_id or None,
            "status": "attached",
            "source_count": len(existing["sources"]),
        }
    if operation == "create":
        card = daily_emotion_cards.create_emotion_card(
            settings, persona_id, title, body, source_refs, idempotency_key,
            link_source="live_dialogue",
            card_type=card_type, topic_id=topic_id or None,
            atomic_memory_id=atomic_memory_id,
        )
    else:
        card_id = str(args.get("card_id") or "")
        expected_revision_id = str(args.get("expected_revision_id") or "")
        if not card_id or not expected_revision_id:
            raise InvalidRequest("修订心语卡片需要 card_id 和 expected_revision_id")
        current = daily_emotion_cards.read_emotion_card(settings, card_id)
        if current["persona_id"] != persona_id or current["revision_id"] != expected_revision_id:
            raise Conflict("心语卡片版本已变化；请重新读取后再补充")
        card = daily_emotion_cards.revise_emotion_card(
            settings, card_id, persona_id, title, body, source_refs,
            idempotency_key, expected_revision_id, atomic_memory_id=atomic_memory_id, topic_id=topic_id or None,
        )
    return {
        "ok": True, "card_id": card["id"], "revision_id": card["revision_id"],
        "title": card["title"], "memory_ids": [atomic_memory_id] if atomic_memory_id else [], "atomic_memory_id": atomic_memory_id,
        "topic_id": topic_id or None, "card_type": card_type,
        "status": "attached",
        "source_count": len(source_refs),
    }
