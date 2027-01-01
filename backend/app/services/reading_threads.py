"""列车读书室同页多轮讨论串与三种互动方式。

- 留给他看（leave_for_partner）：写入待读队列，零模型调用；
- 问问他（ask_partner_now）：仅基于允许阅读的裁剪原文+原句+讨论串+防剧透提示调用人格主模型，
  写回前再次核验门锁/权限/边界（关门/撤权/删书则丢弃在途回复、不落库、不通知）；
- 带到聊天里（send_to_chat）：先预览引用与目标人格，用户确认后记录关联并写入会话消息。
"""

from __future__ import annotations

import sqlite3
from contextlib import closing
from typing import Any, Callable

from . import daily_persona_activity as activity_gate
from .. import model_profiles
from ..clock import utcnow_iso
from ..config import Settings
from ..db import connect, tx
from ..errors import Conflict, Forbidden, InvalidRequest, NotFound
from ..ids import new_id
from . import daily_model_io, daily_personas
from .reading_door import capture_write_guard, verify_write_guard
from .reading_filter import ReadableMaterialFilter
from .reading_highlights import chapter_ranges_conn, is_highlight_visible_to_user
from .reading_notifications import upsert_reading_notification
from .reading_organizer import mark_annotation_digest_stale
from .reading_permissions import (
    ReaderIdentity,
    assert_space_access,
    compute_persona_readable_boundary,
    list_opened_chapters_conn,
    persona_reader,
)


def _visible_annotation_sql(reader: ReaderIdentity, alias: str = "a") -> tuple[str, list[Any]]:
    pref = f"{alias}." if alias else ""
    return (
        f"({pref}deleted_at IS NULL AND ({pref}visibility = 'space' OR ({pref}author_kind = ? AND {pref}author_id = ?)))",
        [reader.kind, reader.reader_id],
    )


def _load_highlight_checked(conn: sqlite3.Connection, highlight_id: str, reader: ReaderIdentity) -> tuple[dict[str, Any], dict[str, Any]]:
    row = conn.execute("SELECT * FROM reading_highlights WHERE id = ? AND deleted_at IS NULL", (highlight_id,)).fetchone()
    if row is None:
        raise NotFound("未找到对应的划线")
    hl = dict(row)
    if hl["visibility"] == "private" and not (hl["author_kind"] == reader.kind and hl["author_id"] == reader.reader_id):
        raise Forbidden("这是对方的私密划线，无法查看")
    space = assert_space_access(conn, str(hl["space_id"]), reader)
    if reader.kind == "persona":
        flt = ReadableMaterialFilter.for_persona(conn, str(hl["space_id"]), reader.reader_id)
        flt.assert_highlight_readable(hl)
        hl = flt.sanitize_highlight(hl)
    elif (
        reader.kind == "user"
        and space.get("space_kind") == "coread"
        and str(hl["author_kind"]) == "persona"
        and str(hl.get("version_id") or "") == str(space.get("current_version_id") or "")
        and int(hl.get("round_number") or 0) == int(space["current_round"])
    ):
        cur_ver = str(space["current_version_id"])
        cur_round = int(space["current_round"])
        opened = set(list_opened_chapters_conn(conn, str(hl["space_id"]), cur_ver, cur_round))
        ch_ranges = chapter_ranges_conn(conn, cur_ver)
        if not is_highlight_visible_to_user(opened, cur_ver, cur_round, ch_ranges, hl):
            raise Forbidden("该批注位于你尚未打开的章节，打开对应章节后即可查看")
    return hl, space


def _shared_highlight(conn: sqlite3.Connection, highlight_id: str, reader: ReaderIdentity) -> tuple[dict[str, Any], dict[str, Any]]:
    hl, space = _load_highlight_checked(conn, highlight_id, reader)
    if hl["visibility"] != "space":
        raise Forbidden("私密划线不能用于讨论或转发到聊天，请在划线上编辑自己的批注")
    return hl, space


def list_thread(settings: Settings, highlight_id: str, reader: ReaderIdentity) -> dict[str, Any]:
    with closing(connect(settings.db_path)) as conn:
        hl, space = _load_highlight_checked(conn, highlight_id, reader)
        vis_sql, vis_params = _visible_annotation_sql(reader, "a")
        rows = conn.execute(
            f"""
            SELECT a.* FROM reading_annotations a
            WHERE a.highlight_id = ? AND {vis_sql}
            ORDER BY a.created_at ASC, a.rowid ASC
            """,
            [highlight_id, *vis_params],
        ).fetchall()
        replies = [dict(r) for r in rows]
        pending_count = sum(1 for r in replies if r["reply_state"] == "pending_partner")
        replied_count = sum(1 for r in replies if r["author_kind"] == "persona")
        return {
            "highlight": {**hl, "is_excerpt": bool(hl.get("is_excerpt"))},
            "space": space,
            "replies": replies,
            "thread_state": "replied" if replied_count > 0 and pending_count == 0 else ("pending_partner" if pending_count > 0 else "open"),
        }


def _check_reply_target(
    conn: sqlite3.Connection, hl: dict[str, Any], reader: ReaderIdentity,
    parent_id: str | None, key: str | None, mode: str, body: str, visibility: str,
) -> dict[str, Any] | None:
    if parent_id is not None:
        visible, params = _visible_annotation_sql(reader)
        parent = conn.execute(
            f"SELECT id FROM reading_annotations a WHERE id = ? AND highlight_id = ? AND {visible}",
            [parent_id, hl["id"], *params],
        ).fetchone()
        if parent is None:
            raise NotFound("当前讨论中未找到父回复")
    if not key:
        return None
    row = conn.execute(
        "SELECT * FROM reading_annotations WHERE space_id = ? AND idempotency_key = ?",
        (hl["space_id"], key),
    ).fetchone()
    if row is None:
        return None
    expected = {
        "highlight_id": hl["id"], "author_kind": reader.kind, "author_id": reader.reader_id,
        "parent_id": parent_id, "interaction_mode": mode, "body": body, "visibility": visibility,
        "deleted_at": None,
    }
    if any(row[field] != value for field, value in expected.items()):
        raise Conflict("该请求标识已用于其他回复")
    return dict(row)


def _resolve_pending_replies_tx(
    conn: sqlite3.Connection, *, hl: dict[str, Any], space: dict[str, Any],
    reader_id: str, parent_id: str | None, now: str,
) -> None:
    """明确指定 parent_id 时仅结清对应待回复留言；未指定时兼容结清本划线本轮待回复。"""
    params: list[Any] = [now, hl["id"], hl["space_id"], int(space["current_round"]), reader_id]
    target_sql = ""
    if parent_id is not None:
        target_sql = " AND id = ?"
        params.append(parent_id)
    conn.execute(
        "UPDATE reading_annotations SET reply_state = 'replied', updated_at = ? "
        "WHERE highlight_id = ? AND space_id = ? AND round_number = ? "
        "AND pending_for_persona_id = ? AND reply_state = 'pending_partner' AND deleted_at IS NULL"
        f"{target_sql}",
        params,
    )


def add_reply(
    settings: Settings,
    highlight_id: str,
    reader: ReaderIdentity,
    *,
    body: str,
    parent_id: str | None = None,
    interaction_mode: str = "note",
    visibility: str = "space",
    idempotency_key: str | None = None,
    mark_pending_resolved: bool = False,
    expected_space_id: str | None = None,
) -> dict[str, Any]:
    idempotency_key = idempotency_key or None
    clean_body = (body or "").strip()[:3000]
    if not clean_body:
        raise InvalidRequest("回复内容不能为空")
    if interaction_mode not in {"note", "leave_for_partner", "ask_now", "partner_reply"}:
        raise InvalidRequest("互动模式不合法")
    if visibility not in {"private", "space"}:
        raise InvalidRequest("可见范围不合法")
    now = utcnow_iso()
    with closing(connect(settings.db_path)) as conn, tx(conn):
        hl, space = _shared_highlight(conn, highlight_id, reader)
        if expected_space_id is not None and str(hl["space_id"]) != str(expected_space_id):
            raise Forbidden("目标划线不属于当前指定的共读空间")
        dup = _check_reply_target(conn, hl, reader, parent_id, idempotency_key, interaction_mode, clean_body, visibility)
        if dup:
            return dup
        pending_for = None
        reply_state = "none"
        if interaction_mode == "leave_for_partner":
            if not space.get("persona_id"):
                raise InvalidRequest("当前是独读空间，请先邀请人格共读后再留给他看")
            if visibility != "space":
                raise InvalidRequest("留给他看的内容必须对共读空间可见")
            pending_for = str(space["persona_id"])
            reply_state = "pending_partner"
        elif reader.kind == "persona":
            if visibility == "space":
                share_flt = ReadableMaterialFilter.for_persona(conn, str(hl["space_id"]), reader.reader_id, for_user_sharing=True)
                share_flt.assert_highlight_readable(hl)
            reply_state = "replied"
            if mark_pending_resolved:
                _resolve_pending_replies_tx(
                    conn, hl=hl, space=space, reader_id=reader.reader_id, parent_id=parent_id, now=now,
                )
        ann_id = new_id("rann")
        conn.execute(
            """
            INSERT INTO reading_annotations
                (id, highlight_id, space_id, book_id, round_number, parent_id,
                 author_kind, author_id, body, interaction_mode, visibility,
                 reply_state, pending_for_persona_id, idempotency_key, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                ann_id, highlight_id, hl["space_id"], hl["book_id"], int(space["current_round"]),
                parent_id, reader.kind, reader.reader_id, clean_body,
                interaction_mode, visibility, reply_state, pending_for, idempotency_key, now, now,
            ),
        )
        # 仅对可见的对方新回复写入星核合并通知（留给他看零通知干扰用户）
        if reader.kind == "persona" and visibility == "space":
            upsert_reading_notification(
                conn,
                space_id=str(hl["space_id"]),
                book_id=str(hl["book_id"]),
                persona_id=reader.reader_id,
                thread_key=f"hl:{highlight_id}",
                kind="reply",
                highlight_id=highlight_id,
                actor_label="共读伙伴",
                snippet="在讨论串中写下了新回复",
            )
        if visibility == "space":
            mark_annotation_digest_stale(conn, str(hl["space_id"]), chapter_index=int(hl["chapter_index"]))
        row = conn.execute("SELECT * FROM reading_annotations WHERE id = ?", (ann_id,)).fetchone()
        return dict(row)


def _build_ask_messages(
    conn: sqlite3.Connection,
    hl: dict[str, Any],
    space: dict[str, Any],
    persona_id: str,
    question: str,
) -> tuple[list[dict[str, Any]], ReadableMaterialFilter]:
    flt = ReadableMaterialFilter.for_persona(conn, str(hl["space_id"]), persona_id, for_user_sharing=True)
    flt.assert_highlight_readable(hl)
    ver_id = space.get("current_version_id")
    nearby_lines: list[str] = []
    if ver_id:
        p_center = int(hl["start_para_index"])
        rows = conn.execute(
            "SELECT para_index, text FROM reading_paragraphs WHERE version_id = ? AND para_index >= ? AND para_index <= ? ORDER BY para_index ASC",
            (ver_id, max(0, p_center - 2), p_center + 2),
        ).fetchall()
        for r in rows:
            clipped, _, _, _ = flt.clip_paragraph(int(r["para_index"]), str(r["text"] or ""))
            if clipped:
                nearby_lines.append(f"[段{r['para_index']}] {clipped}")

    vis_sql, vis_params = _visible_annotation_sql(persona_reader(persona_id), "a")
    thread_rows = conn.execute(
        f"SELECT author_kind, body FROM reading_annotations a WHERE a.highlight_id = ? AND {vis_sql} ORDER BY a.created_at ASC LIMIT 20",
        [hl["id"], *vis_params],
    ).fetchall()
    thread_lines: list[str] = []
    opening_note = str(hl.get("note_text") or "").strip()
    if opening_note:
        thread_lines.append(f"{'对方' if hl['author_kind']=='user' else '你'}（划线批注）：{opening_note}")
    thread_lines.extend(f"{'对方' if r['author_kind']=='user' else '你'}：{r['body']}" for r in thread_rows)
    thread_text = "\n".join(thread_lines)

    persona_row = conn.execute("SELECT label, ai_persona FROM daily_personas WHERE id = ?", (persona_id,)).fetchone()
    p_name = str(persona_row["label"]) if persona_row else "共读伙伴"
    p_desc = str(persona_row["ai_persona"] or "")[:800] if persona_row else ""

    sys_prompt = (
        f"你是{p_name}，正在列车读书室与用户共读《{space['title']}》。\n"
        f"{p_desc}\n"
        "共读聊天规则：只基于下方提供的已开放章节正文与讨论串回应，围绕用户眼前的文字自然聊天，不要主动提前揭露本章后面的转折或未开放章节的剧情。回答简短真诚，适合写在书页旁。"
    )
    user_prompt = (
        f"【选中原句】\n{hl['quote_text']}\n\n"
        f"【附近允许阅读的原文】\n{chr(10).join(nearby_lines) if nearby_lines else '（当前仅可见选中原句）'}\n\n"
        + (f"【已有讨论】\n{thread_text}\n\n" if thread_text else "")
        + f"【用户现在的提问】\n{question}"
    )
    return [{"role": "system", "content": sys_prompt}, {"role": "user", "content": user_prompt}], flt


def _check_question(
    conn: sqlite3.Connection, hl: dict[str, Any], reader: ReaderIdentity,
    parent_id: str | None, key: str | None, question: str,
) -> dict[str, Any] | None:
    prior = _check_reply_target(conn, hl, reader, parent_id, key, "ask_now", question, "space")
    if not key:
        return None
    reply = conn.execute(
        "SELECT * FROM reading_annotations WHERE space_id = ? AND idempotency_key = ?",
        (hl["space_id"], f"{key}:reply"),
    ).fetchone()
    if not prior and not reply:
        return None
    if (not prior or not reply or reply["parent_id"] != prior["id"] or reply["highlight_id"] != hl["id"]
            or reply["deleted_at"] or reply["visibility"] != "space" or reply["author_kind"] != "persona"):
        raise Conflict("该请求标识没有匹配的完整问答")
    return {"question": prior, "reply": dict(reply)}


@activity_gate.guarded("reading", "highlight_id")
def ask_partner_now(
    settings: Settings,
    highlight_id: str,
    reader: ReaderIdentity,
    *,
    question: str,
    parent_id: str | None = None,
    idempotency_key: str | None = None,
    model_fn: Callable[[dict[str, Any], list[dict[str, Any]]], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    idempotency_key = idempotency_key or None
    clean_q = (question or "").strip()[:2000]
    if not clean_q:
        raise InvalidRequest("提问内容不能为空")

    # 1. 事务外读取上下文并捕获竞态写回守卫
    with closing(connect(settings.db_path)) as conn:
        hl, space = _shared_highlight(conn, highlight_id, reader)
        persona_id = str(space.get("persona_id") or "")
        if not persona_id or space.get("space_kind") != "coread":
            raise InvalidRequest("请先邀请人格建立共读空间，再使用「问问他」")
        messages, flt = _build_ask_messages(conn, hl, space, persona_id, clean_q)
        hl_span = (
            int(hl["start_para_index"]),
            int(hl["start_char_offset"]),
            int(hl["end_para_index"]),
            int(hl["end_char_offset"]),
        )
        guard = capture_write_guard(
            conn,
            str(hl["space_id"]),
            persona_id,
            boundary=flt,
            highlight_span=hl_span,
        )
        replay = _check_question(conn, hl, reader, parent_id, idempotency_key, clean_q)
        if replay:
            return replay

        role = daily_personas.get_persona_chat_model_role_conn(conn, persona_id)

    # 2. 事务外调用模型（失败直接抛错，前端保留草稿）
    if model_fn is None:
        profile = model_profiles.get_chat_profile(settings, role)
        if not profile:
            raise InvalidRequest(f"尚未配置模型角色 {role}，请先在模型设置中配置")
        resp = daily_model_io._request_model(profile, messages)
    else:
        resp = model_fn({"role": role}, messages)

    answer = str((resp or {}).get("content") or "").strip()
    if not answer:
        raise InvalidRequest("对方暂时没有写出回复，你的草稿已保留")

    # 3. 写回前在写事务内双重核验门锁、权限、回收站与边界
    now = utcnow_iso()
    with closing(connect(settings.db_path)) as conn, tx(conn):
        verify_write_guard(conn, guard)
        _shared_highlight(conn, highlight_id, reader)
        replay = _check_question(conn, hl, reader, parent_id, idempotency_key, clean_q)
        if replay:
            return replay

        q_id = new_id("rann")
        r_id = new_id("rann")
        conn.execute(
            """
            INSERT INTO reading_annotations
                (id, highlight_id, space_id, book_id, round_number, parent_id,
                 author_kind, author_id, body, interaction_mode, visibility,
                 reply_state, pending_for_persona_id, idempotency_key, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, 'user', ?, ?, 'ask_now', 'space', 'replied', NULL, ?, ?, ?)
            """,
            (q_id, highlight_id, hl["space_id"], hl["book_id"], int(space["current_round"]), parent_id, reader.reader_id, clean_q, idempotency_key, now, now),
        )
        conn.execute(
            """
            INSERT INTO reading_annotations
                (id, highlight_id, space_id, book_id, round_number, parent_id,
                 author_kind, author_id, body, interaction_mode, visibility,
                 reply_state, pending_for_persona_id, idempotency_key, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, 'persona', ?, ?, 'partner_reply', 'space', 'replied', NULL, ?, ?, ?)
            """,
            (
                r_id, highlight_id, hl["space_id"], hl["book_id"], int(space["current_round"]), q_id,
                persona_id, answer[:3000], f"{idempotency_key}:reply" if idempotency_key else None, now, now,
            ),
        )
        upsert_reading_notification(
            conn,
            space_id=str(hl["space_id"]),
            book_id=str(hl["book_id"]),
            persona_id=persona_id,
            thread_key=f"hl:{highlight_id}",
            kind="reply",
            highlight_id=highlight_id,
            actor_label="共读伙伴",
            snippet="回复了你的即时提问",
        )
        mark_annotation_digest_stale(conn, str(hl["space_id"]), chapter_index=int(hl["chapter_index"]))
        q_row = conn.execute("SELECT * FROM reading_annotations WHERE id = ?", (q_id,)).fetchone()
        r_row = conn.execute("SELECT * FROM reading_annotations WHERE id = ?", (r_id,)).fetchone()
        return {"question": dict(q_row), "reply": dict(r_row)}


def preview_send_to_chat(settings: Settings, highlight_id: str, reader: ReaderIdentity, note: str = "") -> dict[str, Any]:
    with closing(connect(settings.db_path)) as conn:
        hl, space = _shared_highlight(conn, highlight_id, reader)
        persona_id = str(space.get("persona_id") or "")
        convs = []
        if persona_id:
            convs = [
                dict(r)
                for r in conn.execute(
                    "SELECT id, title, updated_at FROM daily_conversations WHERE persona_id = ? AND archived_at IS NULL ORDER BY updated_at DESC LIMIT 20",
                    (persona_id,),
                ).fetchall()
            ]
        link = f"#/reading?space={hl['space_id']}&book={hl['book_id']}&para={hl['start_para_index']}&highlight={hl['id']}"
        quote_block = (
            f"【共读摘录｜虚构阅读语境】《{space['title']}》\n"
            f"> {hl['quote_text']}\n"
            + (f"\n{note.strip()}\n" if note.strip() else "")
            + f"\n[回到书中原句]({link})"
        )
        return {
            "highlight_id": highlight_id,
            "space_id": hl["space_id"],
            "book_id": hl["book_id"],
            "book_title": space["title"],
            "persona_id": persona_id or None,
            "return_link": link,
            "preview_text": quote_block,
            "conversations": convs,
        }


def confirm_send_to_chat(
    settings: Settings,
    highlight_id: str,
    reader: ReaderIdentity,
    *,
    persona_id: str,
    conversation_id: str | None = None,
    note: str = "",
) -> dict[str, Any]:
    if not persona_id:
        raise InvalidRequest("请选择目标人格")
    preview = preview_send_to_chat(settings, highlight_id, reader, note=note)
    now = utcnow_iso()
    with closing(connect(settings.db_path)) as conn, tx(conn):
        hl, space = _shared_highlight(conn, highlight_id, reader)
        if space.get("persona_id") != persona_id:
            raise Forbidden("只能转发给当前共读空间的伙伴")
        # 校验目标会话归属；若未提供则新建一个共读讨论会话
        conv_id = conversation_id
        if conv_id:
            crow = conn.execute(
                "SELECT id FROM daily_conversations WHERE id = ? AND persona_id = ?",
                (conv_id, persona_id),
            ).fetchone()
            if crow is None:
                raise NotFound("目标会话不存在或不属于该人格")
        else:
            conv_id = new_id("conv")
            conn.execute(
                "INSERT INTO daily_conversations (id, persona_id, title, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
                (conv_id, persona_id, f"共读：《{space['title']}》"[:60], now, now),
            )
        turn_id = new_id("turn")
        msg_id = new_id("dmsg")
        next_seq_row = conn.execute("SELECT COALESCE(MAX(seq), 0) + 1 FROM daily_turns WHERE conversation_id = ?", (conv_id,)).fetchone()
        next_seq = int(next_seq_row[0]) if next_seq_row else 1
        conn.execute(
            """
            INSERT INTO daily_turns
                (id, conversation_id, idempotency_key, request_digest, status, attempt_count,
                 seq, user_message_id, turn_kind, created_at, updated_at)
            VALUES (?, ?, ?, ?, 'completed', 1, ?, ?, 'user', ?, ?)
            """,
            (turn_id, conv_id, f"reading:{msg_id}", __import__("hashlib").sha256(preview["preview_text"].encode("utf-8")).hexdigest(), next_seq, msg_id, now, now),
        )
        conn.execute(
            """
            INSERT INTO daily_source_messages
                (id, conversation_id, turn_id, content, attachments, origin, created_at)
            VALUES (?, ?, ?, ?, '[]', 'chat_input', ?)
            """,
            (msg_id, conv_id, turn_id, preview["preview_text"], now),
        )
        conn.execute("UPDATE daily_conversations SET updated_at = ? WHERE id = ?", (now, conv_id))
        link_id = new_id("rclk")
        conn.execute(
            """
            INSERT INTO reading_chat_links
                (id, space_id, book_id, highlight_id, persona_id, conversation_id,
                 message_id, chapter_index, para_index, char_offset, quote_text, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                link_id, hl["space_id"], hl["book_id"], highlight_id, persona_id,
                conv_id, msg_id, int(hl["chapter_index"]), int(hl["start_para_index"]),
                int(hl["start_char_offset"]), str(hl["quote_text"])[:600], now,
            ),
        )
    return {
        "sent": True,
        "link_id": link_id,
        "conversation_id": conv_id,
        "message_id": msg_id,
        "chat_route": f"#/daily/{persona_id}?conversation={conv_id}&message={msg_id}",
        "return_link": preview["return_link"],
    }
