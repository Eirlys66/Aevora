"""列车读书室第四期 C：双向共读邀请卡片与独立邀请簿服务。

设计原则：
- 用户与人格双方均可主动发起共读邀请，同一本书允许多次独立往来、互不覆盖；
- 人格主动发邀请仅限已共享书目、推荐书目或已有邀请往来的书籍，禁止仅凭 book_id 探查私书；
- 接受邀请时复核当前授权，撤权前的旧邀请不得自动恢复权限；
- 邀请簿先在 SQL 层完成搜索与筛选，再执行分页。
"""

from __future__ import annotations

import json
from contextlib import closing
from typing import Any

from ..clock import utcnow_iso
from ..config import Settings
from ..db import connect, tx
from ..errors import Conflict, Forbidden, InvalidRequest, NotFound
from ..ids import new_id
from .reading_door import assert_door_open_for_persona
from .reading_invitations_shared import (
    VALID_DIRECTIONS,
    VALID_RESPONSES,
    VALID_STATUSES,
    _build_book_snapshot,
    _ensure_coread_space_tx,
    _fetch_events_map,
    _fetch_persona_labels,
    _hydrate_invitation,
    _insert_chat_invitation_message,
    _is_revoked_old_invitation,
    _list_persona_invitable_books,
    attach_messages,
)

__all__ = [
    "preview_invitation",
    "send_invitation",
    "respond_invitation",
    "list_invitations",
    "get_invitation_detail",
    "get_book_invitation_history",
    "attach_messages",
]


def _escape_like(term: str) -> str:
    return term.replace("!", "!!").replace("%", "!%").replace("_", "!_")


def preview_invitation(settings: Settings, *, book_id: str, persona_id: str) -> dict[str, Any]:
    """只读预览允许分享的书目信息与可选会话；不授予任何阅读权限。"""
    with closing(connect(settings.db_path)) as conn:
        persona = conn.execute("SELECT id, label FROM daily_personas WHERE id = ?", (persona_id,)).fetchone()
        if persona is None:
            raise NotFound("未找到目标人格")
        _, snapshot = _build_book_snapshot(conn, book_id)
        existing = conn.execute(
            "SELECT id, status FROM reading_spaces WHERE book_id = ? AND persona_id = ? AND space_kind='coread'",
            (book_id, persona_id),
        ).fetchone()
        prev_cnt = conn.execute(
            "SELECT COUNT(*) FROM reading_invitations WHERE book_id = ? AND persona_id = ?",
            (book_id, persona_id),
        ).fetchone()[0]
        convs = [
            dict(r)
            for r in conn.execute(
                "SELECT id, title, updated_at FROM daily_conversations "
                "WHERE persona_id = ? AND archived_at IS NULL ORDER BY updated_at DESC LIMIT 20",
                (persona_id,),
            ).fetchall()
        ]
        return {
            "persona_id": str(persona["id"]),
            "persona_label": str(persona["label"] or persona["id"]),
            "book_snapshot": snapshot,
            "existing_space_id": str(existing["id"]) if existing and existing["status"] == "active" else None,
            "previous_count": int(prev_cnt or 0),
            "conversations": convs,
            "grants_reading_access": False,
        }


def _check_persona_can_invite_book(conn: Any, book_id: str, persona_id: str) -> None:
    revoked = conn.execute(
        "SELECT 1 FROM reading_spaces WHERE book_id = ? AND persona_id = ? "
        "AND (status != 'active' OR persona_access_allowed = 0)",
        (book_id, persona_id),
    ).fetchone()
    if revoked is not None:
        raise Forbidden("该书共读权限已被撤销，无法主动发出共读邀请")
    allowed = {b["book_id"] for b in _list_persona_invitable_books(conn, persona_id)}
    if book_id not in allowed:
        raise Forbidden("仅可基于已共享书目、推荐书目或已有邀请往来的书籍发起邀请")


def send_invitation(
    settings: Settings,
    *,
    book_id: str,
    persona_id: str,
    sender_kind: str,
    sender_id: str,
    invitation_text: str,
    conversation_id: str | None = None,
    idempotency_key: str | None = None,
    post_to_chat: bool = True,
) -> dict[str, Any]:
    if sender_kind not in {"user", "persona"}:
        raise InvalidRequest("发起方类型不合法")
    text = (invitation_text or "").strip()
    if not text or len(text) > 2000:
        raise InvalidRequest("邀请语不能为空，且不超过 2000 字")
    idem = (idempotency_key or "").strip()[:120] or None
    recipient_kind = "persona" if sender_kind == "user" else "user"
    recipient_id = persona_id if sender_kind == "user" else settings.owner_id
    now = utcnow_iso()
    owner_label = settings.owner_display_name or "我"

    with closing(connect(settings.db_path)) as conn, tx(conn):
        if sender_kind == "persona":
            assert_door_open_for_persona(conn)
        persona = conn.execute("SELECT id, label FROM daily_personas WHERE id = ?", (persona_id,)).fetchone()
        if persona is None:
            raise NotFound("未找到对应人格")
        if sender_kind == "persona":
            _check_persona_can_invite_book(conn, book_id, persona_id)
        if idem:
            dup = conn.execute(
                "SELECT * FROM reading_invitations WHERE sender_kind = ? AND persona_id = ? AND idempotency_key = ?",
                (sender_kind, persona_id, idem),
            ).fetchone()
            if dup is not None:
                evs = _fetch_events_map(conn, [str(dup["id"])]).get(str(dup["id"]), [])
                labels = {str(persona["id"]): str(persona["label"] or persona["id"])}
                out = _hydrate_invitation(conn, dup, persona_labels=labels, owner_label=owner_label, events=evs, include_events=True)
                out["idempotent_replay"] = True
                return out

        book, snapshot = _build_book_snapshot(conn, book_id)
        sp_meta = conn.execute(
            "SELECT status, perm_version FROM reading_spaces WHERE book_id = ? AND persona_id = ?",
            (book_id, persona_id),
        ).fetchone()
        if sp_meta is not None:
            snapshot["_space_status_at_send"] = str(sp_meta["status"] or "")
            snapshot["_space_perm_version_at_send"] = int(sp_meta["perm_version"] or 0)

        inv_id = new_id("rinv")
        conv_id: str | None = None
        msg_id: str | None = None
        msg_role: str | None = None
        if post_to_chat:
            conv_id, msg_id, msg_role = _insert_chat_invitation_message(
                conn,
                inv_id=inv_id,
                persona_id=persona_id,
                conversation_id=conversation_id,
                sender_kind=sender_kind,
                book_title=str(book["title"] or ""),
                invitation_text=text,
                now=now,
            )
        conn.execute(
            "INSERT INTO reading_invitations "
            "(id, book_id, book_version_id, persona_id, sender_kind, sender_id, recipient_kind, recipient_id, "
            " status, invitation_text, book_snapshot_json, conversation_id, chat_message_id, chat_message_role, "
            " space_id, idempotency_key, accepted_at, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?, ?, ?, NULL, ?, NULL, ?, ?)",
            (
                inv_id, book_id, book["current_version_id"], persona_id, sender_kind, sender_id,
                recipient_kind, recipient_id, text, json.dumps(snapshot, ensure_ascii=False),
                conv_id, msg_id, msg_role, idem, now, now,
            ),
        )
        conn.execute(
            "INSERT INTO reading_invitation_events (id, invitation_id, actor_kind, actor_id, action, note, created_at) "
            "VALUES (?, ?, ?, ?, 'sent', ?, ?)",
            (new_id("rie"), inv_id, sender_kind, sender_id, text[:1000], now),
        )
        row = conn.execute("SELECT * FROM reading_invitations WHERE id = ?", (inv_id,)).fetchone()
        evs = _fetch_events_map(conn, [inv_id]).get(inv_id, [])
        labels = {str(persona["id"]): str(persona["label"] or persona["id"])}
        out = _hydrate_invitation(conn, row, persona_labels=labels, owner_label=owner_label, events=evs, include_events=True)
        out["idempotent_replay"] = False
        return out


def respond_invitation(
    settings: Settings,
    invitation_id: str,
    *,
    actor_kind: str,
    actor_id: str,
    action: str,
    note: str = "",
) -> dict[str, Any]:
    if action not in VALID_RESPONSES:
        raise InvalidRequest("回应动作仅支持 accepted / later / declined")
    clean_note = (note or "").strip()[:1000]
    now = utcnow_iso()
    owner_label = settings.owner_display_name or "我"

    with closing(connect(settings.db_path)) as conn, tx(conn):
        if actor_kind == "persona":
            assert_door_open_for_persona(conn)
        row = conn.execute("SELECT * FROM reading_invitations WHERE id = ?", (invitation_id,)).fetchone()
        if row is None:
            raise NotFound("未找到对应的共读邀请")
        if actor_kind != str(row["recipient_kind"]):
            raise Forbidden("只有受邀方可以回应该共读邀请")
        if actor_kind == "persona" and actor_id != str(row["persona_id"]):
            raise Forbidden("无权回应该人格的共读邀请")
        if actor_kind == "user" and actor_id != settings.owner_id:
            raise Forbidden("无权回应他人邀请")

        cur_status = str(row["status"])
        already_accepted = False
        space_id = row["space_id"]
        if cur_status == "accepted":
            if action == "accepted":
                already_accepted = True
            else:
                raise Conflict("该邀请已接受，无法改为暂缓或婉拒")
        elif cur_status == "declined":
            raise Conflict("该邀请已婉拒，如需再读请重新发起新邀请")
        else:
            accepted_at = row["accepted_at"]
            if action == "accepted":
                if not row["book_id"]:
                    raise Conflict("该书已永久删除，无法接受此邀请")
                brow = conn.execute("SELECT deleted_at FROM reading_books WHERE id = ?", (row["book_id"],)).fetchone()
                if brow is None or brow["deleted_at"] is not None:
                    raise Conflict("该书已移入回收站或已删除，请恢复后再接受邀请")
                if _is_revoked_old_invitation(conn, row):
                    raise Forbidden("该书共读授权已被撤销，旧邀请仅保留历史，无法恢复权限；如需重新共读请由用户重新授权或发出新邀请")
                space_id = _ensure_coread_space_tx(conn, str(row["book_id"]), str(row["persona_id"]), now)
                accepted_at = now
            conn.execute(
                "UPDATE reading_invitations SET status = ?, space_id = ?, accepted_at = ?, updated_at = ? WHERE id = ?",
                (action, space_id, accepted_at, now, invitation_id),
            )
            conn.execute(
                "INSERT INTO reading_invitation_events (id, invitation_id, actor_kind, actor_id, action, note, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (new_id("rie"), invitation_id, actor_kind, actor_id, action, clean_note, now),
            )

        updated = conn.execute("SELECT * FROM reading_invitations WHERE id = ?", (invitation_id,)).fetchone()
        labels = _fetch_persona_labels(conn, {str(updated["persona_id"])})
        evs = _fetch_events_map(conn, [invitation_id]).get(invitation_id, [])
        out = _hydrate_invitation(conn, updated, persona_labels=labels, owner_label=owner_label, events=evs, include_events=True)
        out["already_accepted"] = already_accepted
        return out


def list_invitations(
    settings: Settings,
    *,
    persona_id: str,
    direction: str = "all",
    status: str | None = None,
    q: str | None = None,
    book_id: str | None = None,
    viewer_kind: str = "user",
    limit: int = 100,
    offset: int = 0,
) -> dict[str, Any]:
    if not persona_id:
        raise InvalidRequest("必须指定 persona_id")
    if direction not in VALID_DIRECTIONS:
        raise InvalidRequest("direction 仅支持 all / received / sent")
    if status and status not in VALID_STATUSES:
        raise InvalidRequest("status 不合法")
    eff_limit = max(1, min(int(limit), 300))
    eff_offset = max(0, int(offset))

    clauses = ["persona_id = ?"]
    params: list[Any] = [persona_id]
    if direction == "received":
        clauses.append("recipient_kind = ?")
        params.append(viewer_kind)
    elif direction == "sent":
        clauses.append("sender_kind = ?")
        params.append(viewer_kind)
    if status:
        clauses.append("status = ?")
        params.append(status)
    if book_id:
        clauses.append("book_id = ?")
        params.append(book_id)
    kw = (q or "").strip().lower()
    if kw:
        pat = f"%{_escape_like(kw)}%"
        clauses.append(
            "(LOWER(invitation_text) LIKE ? ESCAPE '!' "
            "OR LOWER(COALESCE(json_extract(book_snapshot_json, '$.title'), '')) LIKE ? ESCAPE '!' "
            "OR LOWER(COALESCE(json_extract(book_snapshot_json, '$.author'), '')) LIKE ? ESCAPE '!')"
        )
        params.extend([pat, pat, pat])
    where = "WHERE " + " AND ".join(clauses)
    owner_label = settings.owner_display_name or "我"

    with closing(connect(settings.db_path)) as conn:
        if viewer_kind == "persona":
            assert_door_open_for_persona(conn)
        total_matched = int(
            conn.execute(f"SELECT COUNT(*) FROM reading_invitations {where}", params).fetchone()[0] or 0
        )
        rows = conn.execute(
            f"SELECT * FROM reading_invitations {where} ORDER BY created_at DESC, rowid DESC LIMIT ? OFFSET ?",
            [*params, eff_limit, eff_offset],
        ).fetchall()
        labels = _fetch_persona_labels(conn, {str(r["persona_id"]) for r in rows})
        ev_map = _fetch_events_map(conn, [str(r["id"]) for r in rows])
        items = [
            _hydrate_invitation(conn, r, persona_labels=labels, owner_label=owner_label, events=ev_map.get(str(r["id"]), []))
            for r in rows
        ]
        count_rows = conn.execute(
            "SELECT status, COUNT(*) AS cnt FROM reading_invitations WHERE persona_id = ? GROUP BY status",
            (persona_id,),
        ).fetchall()
        counts = {"all": 0, "pending": 0, "later": 0, "accepted": 0, "declined": 0}
        for cr in count_rows:
            st = str(cr["status"])
            c = int(cr["cnt"] or 0)
            if st in counts:
                counts[st] = c
            counts["all"] += c
        result: dict[str, Any] = {
            "invitations": items,
            "counts": counts,
            "total_matched": total_matched,
            "has_more": (eff_offset + len(items)) < total_matched,
        }
        if viewer_kind == "persona":
            result["invitable_books"] = _list_persona_invitable_books(conn, persona_id)
        return result


def get_invitation_detail(
    settings: Settings,
    invitation_id: str,
    *,
    persona_id: str | None = None,
    viewer_kind: str = "user",
) -> dict[str, Any]:
    owner_label = settings.owner_display_name or "我"
    with closing(connect(settings.db_path)) as conn:
        if viewer_kind == "persona":
            assert_door_open_for_persona(conn)
        row = conn.execute("SELECT * FROM reading_invitations WHERE id = ?", (invitation_id,)).fetchone()
        if row is None:
            raise NotFound("未找到对应的共读邀请")
        if persona_id and str(row["persona_id"]) != persona_id:
            raise Forbidden("无权查看其他人格的共读邀请")
        pid = str(row["persona_id"])
        labels = _fetch_persona_labels(conn, {pid})
        ev_map = _fetch_events_map(conn, [invitation_id])
        inv = _hydrate_invitation(conn, row, persona_labels=labels, owner_label=owner_label, events=ev_map.get(invitation_id, []), include_events=True)

        snap_ref = str(inv["book_snapshot"].get("book_id_ref") or "")
        if row["book_id"]:
            hist_rows = conn.execute(
                "SELECT * FROM reading_invitations WHERE persona_id = ? AND book_id = ? ORDER BY created_at ASC, rowid ASC",
                (pid, row["book_id"]),
            ).fetchall()
        elif snap_ref:
            hist_rows = conn.execute(
                "SELECT * FROM reading_invitations WHERE persona_id = ? AND book_id IS NULL "
                "AND json_extract(book_snapshot_json, '$.book_id_ref') = ? ORDER BY created_at ASC, rowid ASC",
                (pid, snap_ref),
            ).fetchall()
        else:
            hist_rows = [row]
        h_ev_map = _fetch_events_map(conn, [str(r["id"]) for r in hist_rows])
        book_history = [
            _hydrate_invitation(conn, r, persona_labels=labels, owner_label=owner_label, events=h_ev_map.get(str(r["id"]), []))
            for r in hist_rows
        ]
        book_completed = False
        if row["space_id"]:
            from .reading_stats import has_historical_joint_completion_conn
            book_completed = has_historical_joint_completion_conn(conn, str(row["space_id"]))
        return {
            "invitation": inv,
            "book_history": book_history,
            "book_completed": book_completed,
        }


def get_book_invitation_history(
    settings: Settings,
    book_id: str,
    *,
    persona_id: str,
    viewer_kind: str = "user",
) -> dict[str, Any]:
    owner_label = settings.owner_display_name or "我"
    with closing(connect(settings.db_path)) as conn:
        if viewer_kind == "persona":
            assert_door_open_for_persona(conn)
        rows = conn.execute(
            "SELECT * FROM reading_invitations WHERE persona_id = ? AND book_id = ? ORDER BY created_at ASC, rowid ASC",
            (persona_id, book_id),
        ).fetchall()
        labels = _fetch_persona_labels(conn, {persona_id})
        ev_map = _fetch_events_map(conn, [str(r["id"]) for r in rows])
        items = [
            _hydrate_invitation(conn, r, persona_labels=labels, owner_label=owner_label, events=ev_map.get(str(r["id"]), []))
            for r in rows
        ]
        return {"book_id": book_id, "persona_id": persona_id, "invitations": items}
