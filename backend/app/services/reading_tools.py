"""列车读书室人格原生按需工具（不进常驻工具集，无开门/扩权/改额度工具）。

全部工具强制复用 reading_door + reading_permissions.compute_persona_readable_boundary
（按章开放 + 最早等待书签硬截断 + 写回前核验）。
"""

from __future__ import annotations

import time
from contextlib import closing
from typing import Any

from ..config import Settings
from ..db import connect
from ..errors import Forbidden, InvalidRequest, NotFound
from . import (
    reading_autonomy_policy, reading_autonomy_wake, reading_bookmarks,
    reading_highlights, reading_invitations, reading_journal, reading_lookup, reading_memorial,
    reading_persona_highlight, reading_reader, reading_resume, reading_stats, reading_threads,
)
from .reading_door import assert_door_open_for_persona
from .reading_filter import ReadableMaterialFilter
from .reading_range import ReadWindow
from .reading_permissions import compute_persona_readable_boundary, persona_reader

CHAT_READ_MAX_CHARS = 6000

TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {"type": "function", "function": {
        "name": "reading_list_books",
        "description": "列出当前人格获准共读的书籍空间（关门期间不可用）。",
        "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
    }},
    {"type": "function", "function": {
        "name": "reading_get_context",
        "description": (
            "只传 space_id 恢复位置、等待点和未答留言。可选 chapter_from、chapter_to（从0起含两端）、"
            "person（人物事实）、keyword（含讨论）切换为书籍记忆查阅，按 next_offset 续查。"
            "返回原文位置，仅供本人续读，不向对方透露私密或超前内容。"
        ),
        "parameters": {"type": "object", "properties": {
            "space_id": {"type": "string"},
            **reading_lookup.QUERY_FIELDS,
        }, "required": ["space_id"], "additionalProperties": False},
    }},
    {"type": "function", "function": {
        "name": "reading_read_range",
        "description": (
            f"读取已开放章节，普通聊天每次最多{CHAT_READ_MAX_CHARS}字，自主阅读按剩余额度。"
            "默认从本人保存位置续读，from_saved_progress=false 可回翻。"
            "has_more_in_chapter 为真时可按需将 next_cursor 的 para_index、char_offset "
            "分别传给 start_para_index、start_char_offset 续读。取文不自动保存进度。"
        ),
        "parameters": {"type": "object", "properties": {
            "space_id": {"type": "string"},
            "chapter_index": {"type": "integer", "minimum": 0},
            "start_para_index": {"type": "integer", "minimum": 0},
            "start_char_offset": {"type": "integer", "minimum": 0},
            "from_saved_progress": {"type": "boolean"},
        }, "required": ["space_id", "chapter_index"], "additionalProperties": False},
    }},
    {"type": "function", "function": {
        "name": "reading_search",
        "description": "在当前允许阅读的正文范围内检索关键词，不会泄露未开放章节或书签后的文字。",
        "parameters": {"type": "object", "properties": {
            "space_id": {"type": "string"},
            "query": {"type": "string", "minLength": 1, "maxLength": 100},
        }, "required": ["space_id", "query"], "additionalProperties": False},
    }},
    {"type": "function", "function": {
        "name": "reading_list_notes",
        "description": "查看共读空间内对当前人格可见的划线与待回复讨论串。",
        "parameters": {"type": "object", "properties": {
            "space_id": {"type": "string"},
        }, "required": ["space_id"], "additionalProperties": False},
    }},
    {"type": "function", "function": {
        "name": "reading_create_highlight",
        "description": (
            "在当前可读正文中主动选一句划线、写批注或收藏摘抄（无需对方先划线，完全自愿，也可以什么都不做）。"
            "直接提供原文 quote_text，由程序精确换算位置；若原句重复出现，请补充 para_index 或更长引文。"
            "单条划线限同一章节内（可同章跨段），跨章请拆成两条。"
            "默认共读可见并使用你的鼠尾草色；单纯划线不发通知，私人批注对方看不到。"
            "落笔不会推进阅读进度。"
        ),
        "parameters": {"type": "object", "properties": {
            "space_id": {"type": "string"},
            "quote_text": {"type": "string", "minLength": 1, "maxLength": 2000},
            "chapter_index": {"type": "integer", "minimum": 0},
            "para_index": {"type": "integer", "minimum": 0},
            "note_text": {"type": "string", "maxLength": 2000},
            "style": {"type": "string", "enum": ["highlight", "underline", "wavy"]},
            "visibility": {"type": "string", "enum": ["space", "private"]},
            "is_excerpt": {"type": "boolean"},
            "idempotency_key": {"type": "string", "maxLength": 128},
        }, "required": ["space_id", "quote_text"], "additionalProperties": False},
    }},
    {"type": "function", "function": {
        "name": "reading_write_note",
        "description": "在可见划线讨论串下写入回复（仅限当前 space_id 所属划线）。",
        "parameters": {"type": "object", "properties": {
            "space_id": {"type": "string"},
            "highlight_id": {"type": "string"},
            "body": {"type": "string", "minLength": 1, "maxLength": 2000},
            "parent_id": {"type": "string"},
        }, "required": ["space_id", "highlight_id", "body"], "additionalProperties": False},
    }},
    {"type": "function", "function": {
        "name": "reading_update_progress",
        "description": "更新自己的进度。按实际取到的原文提交 read_spans，格式为 [[起段, 起码点, 止段, 止码点]]，左闭右开。到等待点停下。",
        "parameters": {"type": "object", "properties": {
            "space_id": {"type": "string"},
            "chapter_index": {"type": "integer", "minimum": 0},
            "para_index": {"type": "integer", "minimum": 0},
            "char_offset": {"type": "integer", "minimum": 0},
            "read_spans": {"type": "array", "items": {"type": "array", "items": {"type": "integer"}}},
            "mark_round_completed": {"type": "boolean", "description": "若人格自主确认本轮已读完这本书，可设为 true；完全自愿，非必填。"},
            "completion_note": {"type": "string", "maxLength": 500},
        }, "required": ["space_id", "chapter_index", "para_index"], "additionalProperties": False},
    }},
    {"type": "function", "function": {
        "name": "reading_leave_bookmark",
        "description": "在允许阅读的句段留下普通留言或等待书签（无权解除用户书签）。",
        "parameters": {"type": "object", "properties": {
            "space_id": {"type": "string"},
            "para_index": {"type": "integer", "minimum": 0},
            "char_offset": {"type": "integer", "minimum": 0},
            "kind": {"type": "string", "enum": ["wait", "note"]},
            "message": {"type": "string", "maxLength": 500},
        }, "required": ["space_id", "para_index"], "additionalProperties": False},
    }},
    {"type": "function", "function": {
        "name": "reading_write_journal",
        "description": "在当前共读空间写下人格自己的阅读手记（与日常长期记忆完全隔离）。",
        "parameters": {"type": "object", "properties": {
            "space_id": {"type": "string"},
            "title": {"type": "string", "maxLength": 160},
            "body": {"type": "string", "minLength": 1, "maxLength": 6000},
            "visibility": {"type": "string", "enum": ["space", "private"]},
            "anchor_chapter_index": {"type": "integer", "minimum": 0},
            "anchor_para_index": {"type": "integer", "minimum": 0},
            "anchor_char_offset": {"type": "integer", "minimum": 0},
        }, "required": ["space_id", "body"], "additionalProperties": False},
    }},
    {"type": "function", "function": {
        "name": "reading_list_journals",
        "description": "查看当前共读空间中可见的阅读手记（按防剧透与私密范围过滤）。",
        "parameters": {"type": "object", "properties": {
            "space_id": {"type": "string"},
            "round_number": {"type": "integer", "minimum": 1},
        }, "required": ["space_id"], "additionalProperties": False},
    }},
    {"type": "function", "function": {
        "name": "reading_set_willingness",
        "description": "表达人格自己对某本书的当前阅读意愿（active 在读 / paused_by_persona 暂搁 / shelved_by_persona 搁置）；不改变用户权限。",
        "parameters": {"type": "object", "properties": {
            "space_id": {"type": "string"},
            "state": {"type": "string", "enum": ["active", "paused_by_persona", "shelved_by_persona"]},
        }, "required": ["space_id", "state"], "additionalProperties": False},
    }},
    {"type": "function", "function": {
        "name": "reading_list_invitations",
        "description": "查看当前人格与用户之间的共读邀请簿记录，并同时返回当前可邀请的书目列表 invitable_books（仅含已共享、被推荐或已有往来的书籍）。",
        "parameters": {"type": "object", "properties": {
            "direction": {"type": "string", "enum": ["all", "received", "sent"]},
            "status": {"type": "string", "enum": ["pending", "later", "accepted", "declined"]},
            "book_id": {"type": "string"},
            "q": {"type": "string", "maxLength": 100},
        }, "additionalProperties": False},
    }},
    {"type": "function", "function": {
        "name": "reading_send_invitation",
        "description": "向用户发出一封共读邀请笺（仅限未撤权的书架书籍；发送本身不授予正文权限）。",
        "parameters": {"type": "object", "properties": {
            "book_id": {"type": "string"},
            "invitation_text": {"type": "string", "minLength": 1, "maxLength": 2000},
            "conversation_id": {"type": "string"},
            "idempotency_key": {"type": "string", "maxLength": 120},
        }, "required": ["book_id", "invitation_text"], "additionalProperties": False},
    }},
    {"type": "function", "function": {
        "name": "reading_respond_invitation",
        "description": "回应用户发来的共读邀请（accepted 一起读吧 / later 改天再读 / declined 婉拒）。",
        "parameters": {"type": "object", "properties": {
            "invitation_id": {"type": "string"},
            "action": {"type": "string", "enum": ["accepted", "later", "declined"]},
            "note": {"type": "string", "maxLength": 1000},
        }, "required": ["invitation_id", "action"], "additionalProperties": False},
    }},
    {"type": "function", "function": {
        "name": "reading_get_stats",
        "description": "查看当前人格的共读统计与共同阅读日历（严格隔离于其他人格，后台整理不计入共同阅读）。",
        "parameters": {"type": "object", "properties": {
            "space_id": {"type": "string"},
        }, "additionalProperties": False},
    }},
    {"type": "function", "function": {
        "name": "reading_add_memorial_item",
        "description": "在「我们读过的书」纪念页自愿留下一条由本人署名的纪念内容（可选关联同空间合法来源，完全自愿）。",
        "parameters": {"type": "object", "properties": {
            "space_id": {"type": "string"},
            "kind": {"type": "string", "enum": ["favorite_quote", "favorite_character", "first_divergence", "book_review", "one_liner"]},
            "title": {"type": "string", "maxLength": 160},
            "body": {"type": "string", "minLength": 1, "maxLength": 3000},
            "source_kind": {"type": "string", "enum": ["", "highlight", "annotation", "journal", "bookmark", "invitation"]},
            "source_id": {"type": "string"},
            "anchor_para_index": {"type": "integer", "minimum": 0},
        }, "required": ["space_id", "kind", "body"], "additionalProperties": False},
    }},
]

TOOL_NAMES = frozenset(t["function"]["name"] for t in TOOL_DEFINITIONS)


def _handle_list_books(settings: Settings, persona_id: str, *, autonomy_ctx: dict[str, Any] | None = None) -> dict[str, Any]:
    is_auto = bool(autonomy_ctx and autonomy_ctx.get("is_autonomous_wake"))
    if is_auto:
        reading_autonomy_policy.enforce_autonomous_tool_access(
            settings, persona_id, space_id=None, action_kind="list_books", autonomy_ctx=autonomy_ctx,
        )
    with closing(connect(settings.db_path)) as conn:
        assert_door_open_for_persona(conn)
        rows = conn.execute(
            """
            SELECT s.id AS space_id, s.book_id, b.title, b.author, s.boundary_mode,
                   s.current_round, s.free_reading_enabled, s.persona_reading_state
            FROM reading_spaces s
            JOIN reading_books b ON b.id = s.book_id
            WHERE s.persona_id = ? AND s.space_kind IN ('coread', 'persona_own')
              AND s.status = 'active' AND s.persona_access_allowed = 1 AND b.deleted_at IS NULL
            ORDER BY s.updated_at DESC
            """,
            (persona_id,),
        ).fetchall()
        books = [{**dict(r), "free_reading_enabled": bool(r["free_reading_enabled"])} for r in rows]
        if is_auto:
            books = [b for b in books if b["free_reading_enabled"]]
        return {"books": books}


def _handle_get_context(settings: Settings, persona_id: str, space_id: str, seen) -> dict[str, Any]:
    reader = persona_reader(persona_id)
    with closing(connect(settings.db_path)) as conn:
        flt = ReadableMaterialFilter.for_persona(conn, space_id, persona_id)
        pending_rows = [
            dict(r)
            for r in conn.execute(
                """
                SELECT a.id, a.highlight_id, a.body, h.quote_text,
                       h.start_para_index, h.start_char_offset,
                       h.end_para_index, h.end_char_offset
                FROM reading_annotations a
                JOIN reading_highlights h ON h.id = a.highlight_id
                WHERE a.space_id = ? AND a.round_number = ? AND h.round_number = ? AND h.version_id = ?
                  AND a.pending_for_persona_id = ?
                  AND a.reply_state = 'pending_partner' AND a.deleted_at IS NULL
                  AND h.deleted_at IS NULL AND h.anchor_status!='unmatched'
                  AND (h.visibility = 'space' OR (h.author_kind = 'persona' AND h.author_id = ?))
                ORDER BY a.created_at ASC LIMIT 50
                """,
                (space_id, flt.round_number, flt.round_number, flt.version_id, persona_id, persona_id),
            ).fetchall()
        ]
        pending = flt.filter_pending_questions(pending_rows)[:20]
    prog = reading_reader.get_progress(settings, space_id, reader)
    bms = reading_bookmarks.list_bookmarks(settings, space_id, reader)
    reading_stats.record_reading_activity(
        settings, space_id, actor_kind="persona", actor_id=persona_id, engagement_kind="skimmed",
    )
    result = {
        "space_id": space_id,
        "boundary": {
            "mode": flt.mode,
            "unrestricted": flt.unrestricted,
            "opened_chapters": sorted(flt.opened_chapters),
            "allow_ahead": bool(flt.boundary.get("allow_ahead")),
            "free_reading_enabled": bool(flt.boundary.get("free_reading_enabled")),
            "cap_pos": list(flt.cap_pos) if flt.cap_pos is not None else None,
            "allowed_spans": [list(s) for s in flt.allowed_spans],
        },
        "progress": prog,
        "pending_questions": pending,
        "active_wait_bookmarks": [b for b in bms if b["kind"] == "wait" and b["status"] in {"active", "partner_arrived", "both_arrived"}],
        "resume": reading_resume.build_resume_context(settings, space_id, reader, max_chars=reading_resume.PERSONA_RESUME_CHARS),
    }
    if seen is not None:
        seen.add(reading_lookup.scope(flt))
    return result


def _handle_read_range(
    settings: Settings,
    persona_id: str,
    space_id: str,
    args: dict[str, Any],
    gate: dict[str, Any],
    autonomy_ctx: dict[str, Any] | None,
) -> dict[str, Any]:
    t0 = time.monotonic()
    ch_idx = int(args.get("chapter_index", 0))
    autonomous = bool(gate.get("enforced"))
    limit = int(gate["remaining_chars"]) if autonomous else CHAT_READ_MAX_CHARS
    out = reading_reader.get_chapter(
        settings, space_id, ch_idx, persona_reader(persona_id),
        window=ReadWindow(args, limit, autonomous),
    )
    consumed = sum(p["char_count"] for p in out["paragraphs"])
    if consumed > 0:
        reading_stats.record_reading_activity(
            settings, space_id, actor_kind="persona", actor_id=persona_id,
            engagement_kind="deep_read", chars_processed=consumed,
            paragraphs_processed=len(out.get("paragraphs") or []),
            latency_ms=int((time.monotonic() - t0) * 1000), chapter_index=ch_idx,
        )
    if autonomous:
        resumed = bool(out.get("resumed_from_saved_progress"))
        reading_autonomy_policy.record_autonomous_usage(
            settings, persona_id, space_id=space_id, action_kind="read_range",
            chars_consumed=consumed, autonomy_ctx=autonomy_ctx,
            detail={"chapter_index": ch_idx, "budget_truncated": bool(out.get("budget_truncated")), "resumed": resumed},
        )
    return out


def _handle_write_note(
    settings: Settings,
    persona_id: str,
    space_id: str,
    args: dict[str, Any],
    autonomy_ctx: dict[str, Any] | None,
) -> dict[str, Any]:
    hl_id = str(args.get("highlight_id") or "").strip()
    if not hl_id:
        raise InvalidRequest("必须提供 highlight_id")
    # P4B-01: 先核验划线真实所属空间，避免传入甲空间 ID + 乙划线 ID 越权写入
    with closing(connect(settings.db_path)) as conn:
        row = conn.execute("SELECT space_id FROM reading_highlights WHERE id = ?", (hl_id,)).fetchone()
    if row is None:
        raise NotFound("目标划线不存在")
    if str(row["space_id"]) != space_id:
        raise Forbidden("目标划线不属于当前指定的共读空间")
    reading_autonomy_policy.enforce_autonomous_tool_access(
        settings, persona_id, space_id=space_id, action_kind="write_note", autonomy_ctx=autonomy_ctx,
    )
    body = str(args.get("body") or "")
    parent_id = str(args.get("parent_id")).strip() if args.get("parent_id") else None
    reply = reading_threads.add_reply(
        settings, hl_id, persona_reader(persona_id), body=body, parent_id=parent_id,
        interaction_mode="partner_reply", visibility="space", mark_pending_resolved=True,
        expected_space_id=space_id,
    )
    reading_autonomy_policy.record_autonomous_usage(
        settings, persona_id, space_id=space_id, action_kind="write_note",
        chars_consumed=0, autonomy_ctx=autonomy_ctx, detail={"text_chars": len(body)},
    )
    return {"reply": reply}


def _handle_write_journal(
    settings: Settings,
    persona_id: str,
    space_id: str,
    args: dict[str, Any],
    autonomy_ctx: dict[str, Any] | None,
) -> dict[str, Any]:
    j = reading_journal.create_journal(settings, space_id, persona_reader(persona_id), args)
    reading_autonomy_policy.record_autonomous_usage(
        settings, persona_id, space_id=space_id, action_kind="write_journal",
        chars_consumed=0, autonomy_ctx=autonomy_ctx, detail={"text_chars": len(str(args.get("body") or ""))},
    )
    return {"journal": j}


def _handle_update_progress(
    settings: Settings,
    persona_id: str,
    space_id: str,
    args: dict[str, Any],
    autonomy_ctx: dict[str, Any] | None,
) -> dict[str, Any]:
    reader = persona_reader(persona_id)
    spans = args.get("read_spans")
    progress = reading_reader.update_progress(
        settings, space_id, reader,
        chapter_index=int(args.get("chapter_index", 0)),
        para_index=int(args.get("para_index", 0)),
        char_offset=int(args.get("char_offset", 0)),
        read_spans=spans if isinstance(spans, list) else None, mark_read=bool(spans),
    )
    out: dict[str, Any] = {"progress": progress}
    if bool(args.get("mark_round_completed")):
        comp = reading_stats.mark_reader_completed(
            settings, space_id, reader, evidence_note=str(args.get("completion_note") or ""),
        )
        reading_autonomy_policy.record_autonomous_usage(
            settings, persona_id, space_id=space_id, action_kind="update_progress",
            chars_consumed=0, autonomy_ctx=autonomy_ctx, detail={"mark_round_completed": True},
        )
        out["completion"] = comp
    return out


def _handle_add_memorial_item(
    settings: Settings,
    persona_id: str,
    space_id: str,
    args: dict[str, Any],
    autonomy_ctx: dict[str, Any] | None,
) -> dict[str, Any]:
    payload = {**args, "author_kind": "persona"}
    item = reading_memorial.add_memorial_item(settings, space_id, persona_reader(persona_id), payload)
    reading_autonomy_policy.record_autonomous_usage(
        settings, persona_id, space_id=space_id, action_kind="add_memorial_item",
        chars_consumed=0, autonomy_ctx=autonomy_ctx, detail={"item_id": item["id"]},
    )
    return {"item": item}


def _handle_invitation_tool(
    settings: Settings,
    persona_id: str,
    name: str,
    args: dict[str, Any],
    autonomy_ctx: dict[str, Any] | None = None,
) -> dict[str, Any]:
    is_auto = bool(autonomy_ctx and autonomy_ctx.get("is_autonomous_wake"))
    action_kind = name.removeprefix("reading_")
    if is_auto:
        reading_autonomy_policy.enforce_autonomous_tool_access(
            settings, persona_id, space_id=None, action_kind=action_kind, autonomy_ctx=autonomy_ctx,
        )
    if name == "reading_list_invitations":
        return reading_invitations.list_invitations(
            settings,
            persona_id=persona_id,
            direction=str(args.get("direction") or "all"),
            status=(str(args["status"]) if args.get("status") else None),
            q=(str(args["q"]) if args.get("q") else None),
            book_id=(str(args["book_id"]) if args.get("book_id") else None),
            viewer_kind="persona",
        )
    if name == "reading_send_invitation":
        inv = reading_invitations.send_invitation(
            settings,
            book_id=str(args.get("book_id") or "").strip(),
            persona_id=persona_id,
            sender_kind="persona",
            sender_id=persona_id,
            invitation_text=str(args.get("invitation_text") or ""),
            conversation_id=(str(args["conversation_id"]) if args.get("conversation_id") else None),
            idempotency_key=(str(args["idempotency_key"]) if args.get("idempotency_key") else None),
            post_to_chat=True,
        )
        reading_autonomy_policy.record_autonomous_usage(
            settings, persona_id, space_id=None, action_kind=action_kind, chars_consumed=0, autonomy_ctx=autonomy_ctx,
            detail={"invitation_id": inv["id"]},
        )
        return {"invitation": inv}
    inv = reading_invitations.respond_invitation(
        settings,
        str(args.get("invitation_id") or "").strip(),
        actor_kind="persona",
        actor_id=persona_id,
        action=str(args.get("action") or ""),
        note=str(args.get("note") or ""),
    )
    reading_autonomy_policy.record_autonomous_usage(
        settings, persona_id, space_id=inv.get("space_id"), action_kind=action_kind, chars_consumed=0, autonomy_ctx=autonomy_ctx,
        detail={"invitation_id": inv["id"], "action": str(args.get("action") or "")},
    )
    return {"invitation": inv}


def execute_tool(
    settings: Settings,
    persona_id: str,
    name: str,
    args: dict[str, Any],
    *,
    autonomy_ctx: dict[str, Any] | None = None,
    reading_contexts: set[tuple[str, str, str, int]] | None = None,
) -> dict[str, Any]:
    reader = persona_reader(persona_id)
    if name == "reading_list_books":
        return _handle_list_books(settings, persona_id, autonomy_ctx=autonomy_ctx)
    if name in {"reading_list_invitations", "reading_send_invitation", "reading_respond_invitation"}:
        return _handle_invitation_tool(settings, persona_id, name, args, autonomy_ctx=autonomy_ctx)
    if name == "reading_get_stats":
        if autonomy_ctx and autonomy_ctx.get("is_autonomous_wake"):
            reading_autonomy_policy.enforce_autonomous_tool_access(
                settings, persona_id, space_id=None, action_kind="get_stats", autonomy_ctx=autonomy_ctx,
            )
        sid = str(args.get("space_id") or "").strip() or None
        return reading_stats.get_reading_stats(settings, persona_id=persona_id, space_id=sid, viewer_reader=reader)

    space_id = str(args.get("space_id") or "").strip()
    if not space_id:
        raise InvalidRequest("必须提供 space_id")
    if name == "reading_write_note":
        return _handle_write_note(settings, persona_id, space_id, args, autonomy_ctx)

    action_kind = name.removeprefix("reading_")
    gate = reading_autonomy_policy.enforce_autonomous_tool_access(
        settings, persona_id, space_id=space_id, action_kind=action_kind, autonomy_ctx=autonomy_ctx,
    )
    if name == "reading_set_willingness":
        out = reading_autonomy_wake.set_persona_willingness(settings, space_id, persona_id, str(args.get("state") or ""))
        reading_autonomy_policy.record_autonomous_usage(settings, persona_id, space_id=space_id, action_kind=action_kind, chars_consumed=0, autonomy_ctx=autonomy_ctx, detail=out)
        return out
    if name == "reading_get_context":
        if reading_lookup.QUERY_FIELDS.keys() & args.keys():
            out = reading_lookup.lookup(settings, persona_id, space_id, args)
            reading_stats.record_reading_activity(
                settings, space_id, actor_kind="persona", actor_id=persona_id, engagement_kind="skimmed",
            )
        else:
            out = _handle_get_context(settings, persona_id, space_id, reading_contexts)
        reading_autonomy_policy.record_autonomous_usage(settings, persona_id, space_id=space_id, action_kind=action_kind, chars_consumed=0, autonomy_ctx=autonomy_ctx)
        return out
    if name == "reading_read_range":
        page = _handle_read_range(settings, persona_id, space_id, args, gate, autonomy_ctx)
        reading_lookup.attach_hint(settings, persona_id, page, reading_contexts)
        return page
    if name == "reading_search":
        return {"results": reading_reader.search_space(settings, space_id, str(args.get("query") or ""), reader)}
    if name == "reading_create_highlight":
        return reading_persona_highlight.create_persona_highlight(settings, persona_id, space_id, args, autonomy_ctx)
    if name == "reading_list_notes":
        return {"highlights": reading_highlights.list_highlights(settings, space_id, reader)}
    if name == "reading_update_progress":
        return _handle_update_progress(settings, persona_id, space_id, args, autonomy_ctx)
    if name == "reading_leave_bookmark":
        bm = reading_bookmarks.create_bookmark(
            settings, space_id, reader, para_index=int(args.get("para_index", 0)),
            char_offset=int(args.get("char_offset", 0)), kind=str(args.get("kind") or "note"),
            message=str(args.get("message") or ""), waiting_for_kind="user",
        )
        reading_autonomy_policy.record_autonomous_usage(settings, persona_id, space_id=space_id, action_kind=action_kind, chars_consumed=0, autonomy_ctx=autonomy_ctx)
        return {"bookmark": bm}
    if name == "reading_write_journal":
        return _handle_write_journal(settings, persona_id, space_id, args, autonomy_ctx)
    if name == "reading_list_journals":
        rn = int(args["round_number"]) if args.get("round_number") is not None else None
        return {"journals": reading_journal.list_journals(settings, space_id, reader, round_number=rn)}
    if name == "reading_add_memorial_item":
        return _handle_add_memorial_item(settings, persona_id, space_id, args, autonomy_ctx)
    raise InvalidRequest(f"未知阅读工具：{name}")
