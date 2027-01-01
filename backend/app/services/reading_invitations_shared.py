"""列车读书室第四期 C：共读邀请共享辅助、权限判定、聊天挂载与通知汇总。"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import closing
from typing import Any, Callable
from urllib.parse import quote

from ..config import Settings
from ..db import connect
from ..errors import NotFound
from ..ids import new_id

VALID_DIRECTIONS = frozenset({"all", "received", "sent"})
VALID_STATUSES = frozenset({"pending", "later", "accepted", "declined"})
VALID_RESPONSES = frozenset({"accepted", "later", "declined"})


def _year_month_label(iso: str) -> str:
    if len(iso) >= 7 and iso[4] == "-":
        try:
            year = int(iso[0:4])
            month = int(iso[5:7])
            return f"{year}年{month}月"
        except ValueError:
            pass
    return "未知月份"


def _parse_snapshot(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    try:
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except (TypeError, ValueError):
        return {}


def _public_snapshot(raw_snap: dict[str, Any]) -> dict[str, Any]:
    """对外输出时剥离 _ 前缀的内部元数据字段（如发信时空间权限版本号）。"""
    return {k: v for k, v in raw_snap.items() if not str(k).startswith("_")}


def _build_book_snapshot(conn: sqlite3.Connection, book_id: str) -> tuple[sqlite3.Row, dict[str, Any]]:
    book = conn.execute(
        "SELECT id, title, author, format, current_version_id, cover_relpath, deleted_at "
        "FROM reading_books WHERE id = ?",
        (book_id,),
    ).fetchone()
    if book is None or book["deleted_at"] is not None:
        raise NotFound("书籍不存在或已在回收站，无法发送共读邀请")
    ver_num = 1
    chapter_count = 0
    if book["current_version_id"]:
        vrow = conn.execute(
            "SELECT version_number, chapter_count FROM reading_book_versions WHERE id = ?",
            (book["current_version_id"],),
        ).fetchone()
        if vrow:
            ver_num = int(vrow["version_number"] or 1)
            chapter_count = int(vrow["chapter_count"] or 0)
    snapshot = {
        "book_id_ref": str(book["id"]),
        "title": str(book["title"] or ""),
        "author": str(book["author"] or ""),
        "version_number": ver_num,
        "source_format": str(book["format"] or ""),
        "chapter_count": chapter_count,
        "has_cover": bool(book["cover_relpath"]),
    }
    return book, snapshot


def _is_revoked_old_invitation(conn: sqlite3.Connection, row: sqlite3.Row) -> bool:
    """判断邀请是否早于当前撤权状态（撤权前的旧邀请不得自动恢复授权）。"""
    book_id = row["book_id"]
    if not book_id:
        return False
    sp = conn.execute(
        "SELECT status, persona_access_allowed, perm_version FROM reading_spaces WHERE book_id = ? AND persona_id = ?",
        (book_id, row["persona_id"]),
    ).fetchone()
    if sp is None:
        return False
    is_revoked = (sp["status"] != "active") or (not int(sp["persona_access_allowed"] or 0))
    if not is_revoked:
        return False
    if str(row["sender_kind"]) != "user":
        return True
    snap = _parse_snapshot(row["book_snapshot_json"])
    sent_status = str(snap.get("_space_status_at_send") or "")
    sent_ver = snap.get("_space_perm_version_at_send")
    if sent_status != "revoked" or sent_ver is None:
        return True
    try:
        return int(sent_ver) < int(sp["perm_version"] or 0)
    except (TypeError, ValueError):
        return True


def _list_persona_invitable_books(conn: sqlite3.Connection, persona_id: str) -> list[dict[str, str]]:
    """复用既有合法可见来源汇总当前人格可邀请书目（不含未共享私书与已撤权书目）。"""
    revoked_ids = {
        str(r["book_id"])
        for r in conn.execute(
            "SELECT book_id FROM reading_spaces WHERE persona_id = ? "
            "AND (status != 'active' OR persona_access_allowed = 0)",
            (persona_id,),
        ).fetchall()
    }
    found: dict[str, dict[str, str]] = {}

    def _add(book_id: str | None, title: str | None, author: str | None, source: str) -> None:
        if not book_id or book_id in revoked_ids or book_id in found:
            return
        found[book_id] = {
            "book_id": book_id,
            "title": str(title or ""),
            "author": str(author or ""),
            "source": source,
        }

    for r in conn.execute(
        "SELECT b.id, b.title, b.author FROM reading_spaces s "
        "JOIN reading_books b ON b.id = s.book_id "
        "WHERE s.persona_id = ? AND s.status = 'active' AND s.persona_access_allowed = 1 AND b.deleted_at IS NULL "
        "ORDER BY s.updated_at DESC",
        (persona_id,),
    ).fetchall():
        _add(str(r["id"]), r["title"], r["author"], "coread")

    for r in conn.execute(
        "SELECT DISTINCT b.id, b.title, b.author FROM reading_invitations i "
        "JOIN reading_books b ON b.id = i.book_id "
        "WHERE i.persona_id = ? AND i.book_id IS NOT NULL AND b.deleted_at IS NULL",
        (persona_id,),
    ).fetchall():
        _add(str(r["id"]), r["title"], r["author"], "invitation_history")

    for r in conn.execute(
        "SELECT b.id, b.title, b.author FROM reading_recommendations rec "
        "JOIN reading_books b ON b.id = rec.book_id "
        "WHERE rec.to_kind = 'persona' AND rec.to_id = ? AND rec.book_id IS NOT NULL "
        "AND rec.status != 'dismissed' AND b.deleted_at IS NULL "
        "ORDER BY rec.created_at DESC",
        (persona_id,),
    ).fetchall():
        _add(str(r["id"]), r["title"], r["author"], "recommendation")

    return list(found.values())


def _resolve_chat_link(conn: sqlite3.Connection, row: sqlite3.Row) -> tuple[bool, str]:
    conv_id = row["conversation_id"]
    msg_id = row["chat_message_id"]
    msg_role = row["chat_message_role"]
    if not conv_id and msg_id:
        return False, "原聊天会话在当前库中不存在，无法回跳；邀请与往来记录已保留。"
    if not (conv_id and msg_id):
        return False, "该邀请未关联聊天消息。"
    crow = conn.execute("SELECT archived_at FROM daily_conversations WHERE id = ?", (conv_id,)).fetchone()
    if crow is None:
        return False, "原聊天会话已不存在，邀请记录已保留。"
    if crow["archived_at"] is not None:
        return False, "原聊天会话已归档，无法回跳；邀请记录已保留。"
    view = "daily_visible_replies" if msg_role == "assistant" else "daily_visible_inputs"
    exists = conn.execute(f"SELECT 1 FROM {view} WHERE id = ? AND conversation_id = ?", (msg_id, conv_id)).fetchone()
    if exists:
        return True, ""
    return False, "原聊天消息已删除或不可访问，邀请记录已保留。"


def _resolve_accessibility(conn: sqlite3.Connection, row: sqlite3.Row) -> dict[str, Any]:
    book_id = row["book_id"]
    book_state = "deleted"
    book_reason = "该书已永久删除，仅保留往来记录。"
    has_live_cover = False
    cur_ver_id = ""
    cur_ver_num = 1
    if book_id:
        brow = conn.execute(
            "SELECT deleted_at, cover_relpath, current_version_id FROM reading_books WHERE id = ?",
            (book_id,),
        ).fetchone()
        if brow is None:
            book_state = "deleted"
        elif brow["deleted_at"] is not None:
            book_state = "trashed"
            book_reason = "该书已移入回收站，恢复后可继续查看。"
        else:
            book_state = "active"
            book_reason = ""
            has_live_cover = bool(brow["cover_relpath"])
            cur_ver_id = str(brow["current_version_id"] or "")
            if cur_ver_id:
                vr = conn.execute("SELECT version_number FROM reading_book_versions WHERE id = ?", (cur_ver_id,)).fetchone()
                if vr:
                    cur_ver_num = int(vr["version_number"] or 1)

    space_revoked = False
    space_id = row["space_id"]
    sp_row = None
    if space_id:
        sp_row = conn.execute("SELECT status, persona_access_allowed FROM reading_spaces WHERE id = ?", (space_id,)).fetchone()
    elif book_id and book_state == "active":
        sp_row = conn.execute(
            "SELECT status, persona_access_allowed FROM reading_spaces WHERE book_id = ? AND persona_id = ?",
            (book_id, row["persona_id"]),
        ).fetchone()
    if sp_row is not None and (sp_row["status"] != "active" or not int(sp_row["persona_access_allowed"] or 0)):
        space_revoked = True
    elif space_id and sp_row is None:
        space_revoked = True

    old_revoked = _is_revoked_old_invitation(conn, row) if book_state == "active" else False
    if space_revoked and book_state == "active":
        book_reason = (
            "该共读授权已撤销，旧邀请仅保留历史，恢复权限需由用户主动决定。"
            if old_revoked
            else "该共读空间已撤权或失效，无法直接打开阅读。"
        )

    snap = _parse_snapshot(row["book_snapshot_json"])
    invited_ver_num = int(snap.get("version_number") or 1)
    invited_ver_id = str(row["book_version_id"] or "")
    version_changed = bool(book_state == "active" and invited_ver_id and cur_ver_id and invited_ver_id != cur_ver_id)
    version_notice = (
        f"该书已更新至第 {cur_ver_num} 版（发出邀请时为第 {invited_ver_num} 版），打开将进入当前版本。"
        if version_changed
        else ""
    )

    book_accessible = book_state == "active" and not space_revoked
    can_preview_book = book_state == "active" and not space_revoked
    can_accept = book_state == "active" and not old_revoked
    can_open_book = bool(book_accessible and space_id and row["status"] == "accepted")
    chat_link_valid, chat_link_reason = _resolve_chat_link(conn, row)

    return {
        "book_state": book_state,
        "book_accessible": book_accessible,
        "can_accept": can_accept,
        "can_preview_book": can_preview_book,
        "can_open_book": can_open_book,
        "book_unavailable_reason": book_reason,
        "space_revoked": space_revoked,
        "has_live_cover": has_live_cover and can_preview_book,
        "version_changed": version_changed,
        "invited_version_number": invited_ver_num,
        "current_version_number": cur_ver_num if book_state == "active" else invited_ver_num,
        "version_change_notice": version_notice,
        "chat_link_valid": chat_link_valid,
        "chat_link_reason": chat_link_reason,
    }


def _fetch_persona_labels(conn: sqlite3.Connection, persona_ids: set[str]) -> dict[str, str]:
    if not persona_ids:
        return {}
    marks = ",".join("?" for _ in persona_ids)
    rows = conn.execute(f"SELECT id, label FROM daily_personas WHERE id IN ({marks})", list(persona_ids)).fetchall()
    return {str(r["id"]): str(r["label"] or r["id"]) for r in rows}


def _fetch_events_map(conn: sqlite3.Connection, inv_ids: list[str]) -> dict[str, list[dict[str, Any]]]:
    if not inv_ids:
        return {}
    marks = ",".join("?" for _ in inv_ids)
    rows = conn.execute(
        f"SELECT * FROM reading_invitation_events WHERE invitation_id IN ({marks}) ORDER BY created_at ASC, rowid ASC",
        inv_ids,
    ).fetchall()
    out: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        out.setdefault(str(r["invitation_id"]), []).append(dict(r))
    return out


def _hydrate_invitation(
    conn: sqlite3.Connection,
    row: sqlite3.Row,
    *,
    persona_labels: dict[str, str],
    owner_label: str,
    events: list[dict[str, Any]] | None = None,
    include_events: bool = False,
) -> dict[str, Any]:
    acc = _resolve_accessibility(conn, row)
    snap = _public_snapshot(_parse_snapshot(row["book_snapshot_json"]))
    snap["has_cover"] = bool(snap.get("has_cover") and acc["has_live_cover"]) if acc["can_preview_book"] else False
    pid = str(row["persona_id"])
    plabel = persona_labels.get(pid, pid)
    sender_label = owner_label if row["sender_kind"] == "user" else plabel
    recipient_label = owner_label if row["recipient_kind"] == "user" else plabel
    ev_list = events if events is not None else []
    ev_enriched = [
        {**ev, "actor_label": owner_label if ev["actor_kind"] == "user" else plabel}
        for ev in ev_list
    ]
    latest_reply = next((ev for ev in reversed(ev_enriched) if ev["action"] != "sent"), None)
    data: dict[str, Any] = {
        "id": str(row["id"]),
        "book_id": row["book_id"],
        "book_version_id": row["book_version_id"],
        "persona_id": pid,
        "persona_label": plabel,
        "sender_kind": str(row["sender_kind"]),
        "sender_id": str(row["sender_id"]),
        "sender_label": sender_label,
        "recipient_kind": str(row["recipient_kind"]),
        "recipient_id": str(row["recipient_id"]),
        "recipient_label": recipient_label,
        "status": str(row["status"]),
        "invitation_text": str(row["invitation_text"]),
        "book_snapshot": snap,
        "conversation_id": row["conversation_id"],
        "chat_message_id": row["chat_message_id"],
        "chat_message_role": row["chat_message_role"],
        "space_id": row["space_id"],
        "accepted_at": row["accepted_at"],
        "created_at": str(row["created_at"]),
        "updated_at": str(row["updated_at"]),
        "year_month": _year_month_label(str(row["created_at"])),
        "latest_response_note": str(latest_reply["note"]) if latest_reply else "",
        "latest_response_at": str(latest_reply["created_at"]) if latest_reply else "",
        "latest_response_actor_label": str(latest_reply["actor_label"]) if latest_reply else "",
        "event_count": len(ev_enriched),
        **{k: v for k, v in acc.items() if k != "has_live_cover"},
    }
    if include_events:
        data["events"] = ev_enriched
    return data


def _resolve_target_conversation(
    conn: sqlite3.Connection,
    persona_id: str,
    conversation_id: str | None,
    book_title: str,
    now: str,
) -> str:
    if conversation_id:
        crow = conn.execute(
            "SELECT id, archived_at FROM daily_conversations WHERE id = ? AND persona_id = ?",
            (conversation_id, persona_id),
        ).fetchone()
        if crow is None or crow["archived_at"] is not None:
            raise NotFound("目标聊天会话不存在、已归档或不属于该人格")
        return str(crow["id"])
    latest = conn.execute(
        "SELECT id FROM daily_conversations WHERE persona_id = ? AND archived_at IS NULL "
        "ORDER BY updated_at DESC LIMIT 1",
        (persona_id,),
    ).fetchone()
    if latest:
        return str(latest["id"])
    conv_id = new_id("conv")
    conn.execute(
        "INSERT INTO daily_conversations (id, persona_id, title, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
        (conv_id, persona_id, f"共读邀请：《{book_title}》"[:60], now, now),
    )
    return conv_id


def _insert_chat_invitation_message(
    conn: sqlite3.Connection,
    *,
    inv_id: str,
    persona_id: str,
    conversation_id: str | None,
    sender_kind: str,
    book_title: str,
    invitation_text: str,
    now: str,
) -> tuple[str, str, str]:
    conv_id = _resolve_target_conversation(conn, persona_id, conversation_id, book_title, now)
    content = f"【共读邀请】《{book_title}》\n{invitation_text}"
    digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
    seq_row = conn.execute(
        "SELECT COALESCE(MAX(seq), 0) + 1 FROM daily_turns WHERE conversation_id = ?",
        (conv_id,),
    ).fetchone()
    next_seq = int(seq_row[0]) if seq_row else 1
    turn_id = new_id("turn")
    if sender_kind == "user":
        msg_id = new_id("dmsg")
        conn.execute(
            "INSERT INTO daily_turns (id, conversation_id, idempotency_key, request_digest, status, "
            "attempt_count, seq, user_message_id, turn_kind, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, 'completed', 1, ?, ?, 'user', ?, ?)",
            (turn_id, conv_id, f"rinv:{inv_id}", digest, next_seq, msg_id, now, now),
        )
        conn.execute(
            "INSERT INTO daily_source_messages (id, conversation_id, turn_id, content, attachments, origin, created_at) "
            "VALUES (?, ?, ?, ?, '[]', 'reading_invitation', ?)",
            (msg_id, conv_id, turn_id, content, now),
        )
        conn.execute("UPDATE daily_conversations SET updated_at = ? WHERE id = ?", (now, conv_id))
        return conv_id, msg_id, "user"

    src_id = new_id("dsrc")
    msg_id = new_id("dmsg")
    conn.execute(
        "INSERT INTO daily_turns (id, conversation_id, idempotency_key, request_digest, status, "
        "attempt_count, seq, user_message_id, turn_kind, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, 'completed', 1, ?, ?, 'autonomous_wake', ?, ?)",
        (turn_id, conv_id, f"rinv:{inv_id}", digest, next_seq, src_id, now, now),
    )
    conn.execute(
        "INSERT INTO daily_source_messages (id, conversation_id, turn_id, content, attachments, origin, created_at) "
        "VALUES (?, ?, ?, '［共读邀请］', '[]', 'reading_invitation_wake', ?)",
        (src_id, conv_id, turn_id, now),
    )
    conn.execute(
        "INSERT INTO daily_messages (id, conversation_id, turn_id, role, content, source_kind, created_at) "
        "VALUES (?, ?, ?, 'assistant', ?, 'model_output', ?)",
        (msg_id, conv_id, turn_id, content, now),
    )
    conn.execute(
        "UPDATE daily_turns SET assistant_message_id = ?, updated_at = ? WHERE id = ?",
        (msg_id, now, turn_id),
    )
    conn.execute(
        "INSERT INTO daily_hidden_messages (message_id, turn_id, role, fingerprint, deleted_at) "
        "VALUES (?, ?, 'user', ?, ?)",
        (src_id, turn_id, digest, now),
    )
    conn.execute("UPDATE daily_conversations SET updated_at = ? WHERE id = ?", (now, conv_id))
    return conv_id, msg_id, "assistant"


def _ensure_coread_space_tx(conn: sqlite3.Connection, book_id: str, persona_id: str, now: str) -> str:
    """接受有效邀请时原子复用或创建唯一共读空间。

    - 若空间已活跃，原样复用并保留既有进度与配置；
    - 若空间曾被撤权（仅在用户撤权后明确重发新邀请时才会到达此处），
      重置为安全默认模式 accompany / allow_ahead=0 / free_reading_enabled=0，
      绝不恢复撤权前的超前或自由阅读权限。
    """
    existing = conn.execute(
        "SELECT id, space_kind, status, persona_access_allowed FROM reading_spaces WHERE book_id = ? AND persona_id = ?",
        (book_id, persona_id),
    ).fetchone()
    if existing:
        if existing["space_kind"] == "coread" and existing["status"] == "active" and int(existing["persona_access_allowed"] or 0) == 1:
            return str(existing["id"])
        conn.execute(
            "UPDATE reading_spaces SET space_kind = 'coread', status = 'active', persona_access_allowed = 1, "
            "boundary_mode = 'accompany', allow_ahead = 0, free_reading_enabled = 0, "
            "perm_version = perm_version + 1, updated_at = ? WHERE id = ?",
            (now, existing["id"]),
        )
        conn.execute("UPDATE reading_books SET visibility = 'shared', updated_at = ? WHERE id = ?", (now, book_id))
        return str(existing["id"])

    space_id = new_id("rsp")
    conn.execute(
        "INSERT INTO reading_spaces (id, book_id, space_kind, persona_id, status, reading_status, "
        "persona_access_allowed, boundary_mode, allow_ahead, free_reading_enabled, created_at, updated_at) "
        "VALUES (?, ?, 'coread', ?, 'active', 'want_to_read', 1, 'accompany', 0, 0, ?, ?)",
        (space_id, book_id, persona_id, now, now),
    )
    conn.execute("UPDATE reading_books SET visibility = 'shared', updated_at = ? WHERE id = ?", (now, book_id))
    return space_id


def attach_messages(conn: sqlite3.Connection, conversation_id: str, messages: list[dict[str, Any]]) -> None:
    """将聊天消息对应的共读邀请实时状态挂载到消息对象（单一事实来源）。"""
    if not messages:
        return
    msg_ids = [str(m["id"]) for m in messages if m.get("id")]
    if not msg_ids:
        return
    marks = ",".join("?" for _ in msg_ids)
    try:
        rows = conn.execute(
            f"SELECT * FROM reading_invitations WHERE conversation_id = ? AND chat_message_id IN ({marks})",
            [conversation_id, *msg_ids],
        ).fetchall()
    except sqlite3.OperationalError:
        return
    if not rows:
        return
    labels = _fetch_persona_labels(conn, {str(r["persona_id"]) for r in rows})
    ev_map = _fetch_events_map(conn, [str(r["id"]) for r in rows])
    by_msg: dict[str, dict[str, Any]] = {}
    for r in rows:
        by_msg[str(r["chat_message_id"])] = _hydrate_invitation(
            conn, r, persona_labels=labels, owner_label="我", events=ev_map.get(str(r["id"]), [])
        )
    for m in messages:
        inv = by_msg.get(str(m.get("id")))
        if inv is not None:
            m["reading_invitation"] = inv


def pending_invitation_card(r, item_builder: Callable[..., dict[str, Any]]) -> dict[str, Any]:
    """星核选中当前页后才解析邀请快照。"""
    akey = r["attention_key"]
    snap = _public_snapshot(_parse_snapshot(r["book_snapshot_json"]))
    btitle = str(snap.get("title") or "共读书籍")
    plabel = str(r["persona_label"] or "共读伙伴")
    pid = str(r["persona_id"] or "")
    is_invalid = (r["book_id"] is None) or (r["book_deleted_at"] is not None)
    what = "该书已在回收站或已删除，仅保留往来记录。" if is_invalid else f"{plabel} 寄来一封《{btitle}》的共读邀请笺。"
    return item_builder(
        key=akey,
        source_type="reading_invitation",
        status="waiting_confirmation",
        severity="medium",
        persona_id=pid,
        persona_name=plabel,
        conversation_id=None,
        conversation_name=None,
        title=f"《{btitle}》共读邀请待回应",
        where="共读邀请簿",
        what_failed=what,
        preserved="邀请原话已保存在共读邀请簿，标记已读不会清空记录。",
        next_step="打开共读邀请簿回应。",
        user_action_needed=True,
        user_action_label="查看邀请",
        updated_at=str(r["updated_at"] or ""),
        read_at=None,
        target=f"/reading?persona={quote(pid)}&view=invitations&invitation={quote(str(r['id']))}",
        target_label="打开共读邀请簿",
        diagnostics={"invitation_id": str(r["id"])},
    )
