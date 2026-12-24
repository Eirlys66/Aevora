"""世界书服务：核心人格读取解耦、自定义提示词块 CRUD、排序与回合快照。"""

from __future__ import annotations

import hashlib
import json
import sqlite3
from typing import Any

from ..clock import utcnow_iso
from ..config import Settings
from ..db import connect, tx
from ..errors import Conflict, InvalidRequest, NotFound
from ..ids import new_id

VALID_MODES = ("active", "on_demand", "disabled")
MAX_LABEL_CHARS = 120
MAX_AI_PERSONA_CHARS = 12000
MAX_USER_PERSONA_CHARS = 6000
MAX_BLOCK_TITLE_CHARS = 80
MAX_BLOCK_CONTENT_CHARS = 5000
TOOL_READ_MAX_CHARS = 5000
PAGE_DEFAULT_LIMIT = 20
PAGE_MAX_LIMIT = 50


def _conn_from(settings_or_conn: Settings | sqlite3.Connection) -> tuple[sqlite3.Connection, bool]:
    if isinstance(settings_or_conn, sqlite3.Connection):
        return settings_or_conn, False
    return connect(settings_or_conn.db_path), True


def _require_active_persona(conn: sqlite3.Connection, persona_id: str) -> sqlite3.Row:
    row = conn.execute(
        "SELECT id, label, ai_persona, user_persona, core_revision, status, created_at, updated_at "
        "FROM daily_personas WHERE id=? AND status='active'",
        (persona_id,),
    ).fetchone()
    if row is None:
        raise NotFound("人格不存在")
    return row


def get_core_persona(
    settings_or_conn: Settings | sqlite3.Connection, persona_id: str,
) -> dict[str, Any]:
    """显式取得核心人格全部字段与核心版本；绝不查询或附带自定义块。"""
    conn, owned = _conn_from(settings_or_conn)
    try:
        row = _require_active_persona(conn, persona_id)
        from . import daily_personas
        return {
            "id": str(row["id"]),
            "label": str(row["label"]),
            "ai_persona": str(row["ai_persona"]),
            "user_persona": str(row["user_persona"]),
            "core_revision": int(row["core_revision"]),
            "status": str(row["status"]),
            "chat_model_role": daily_personas.get_persona_chat_model_role_conn(conn, str(row["id"])),
            "created_at": str(row["created_at"]),
            "updated_at": str(row["updated_at"]),
        }
    finally:
        if owned:
            conn.close()


def get_persona_identity(
    settings_or_conn: Settings | sqlite3.Connection, persona_id: str,
) -> dict[str, Any]:
    """供其他模块默认读取 AI 人设；不查询或返回用户资料与自定义块。"""
    conn, owned = _conn_from(settings_or_conn)
    try:
        row = conn.execute(
            "SELECT id, label, ai_persona, core_revision "
            "FROM daily_personas WHERE id=? AND status='active'",
            (persona_id,),
        ).fetchone()
        if row is None:
            raise NotFound("人格不存在")
        return {
            "id": str(row["id"]),
            "label": str(row["label"]),
            "ai_persona": str(row["ai_persona"]),
            "core_revision": int(row["core_revision"]),
        }
    finally:
        if owned:
            conn.close()


def get_user_profile(
    settings_or_conn: Settings | sqlite3.Connection, persona_id: str,
) -> dict[str, Any]:
    """仅在调用方明确需要用户资料时读取；不返回 AI 人设与自定义块。"""
    conn, owned = _conn_from(settings_or_conn)
    try:
        row = conn.execute(
            "SELECT id, user_persona, core_revision "
            "FROM daily_personas WHERE id=? AND status='active'",
            (persona_id,),
        ).fetchone()
        if row is None:
            raise NotFound("人格不存在")
        return {
            "id": str(row["id"]),
            "user_persona": str(row["user_persona"]),
            "core_revision": int(row["core_revision"]),
        }
    finally:
        if owned:
            conn.close()


def render_persona_identity(identity: dict[str, Any]) -> str:
    """只渲染 AI 身份与核心人设。"""
    text = str(identity.get("ai_persona") or "").strip()
    if not text:
        return ""
    return "【你是谁】\n" + text


def render_user_profile(profile: dict[str, Any]) -> str:
    """只渲染用户资料。"""
    text = str(profile.get("user_persona") or "").strip()
    if not text:
        return ""
    return (
        "【你眼中的对方】\n"
        "以下内容是你在相处中对她的理解与了解，不是冰冷的客观档案，也会随相处慢慢变化：\n"
        + text
    )

def render_background_identity(
    settings_or_conn: Settings | sqlite3.Connection, persona_id: str,
) -> str:
    """供后台原子记忆整理与夜间巩固使用的核心 AI 人设块（绝不带用户资料或自定义提示词）。"""
    try:
        ident = get_persona_identity(settings_or_conn, persona_id)
    except NotFound:
        return ""
    rendered = render_persona_identity(ident)
    if not rendered:
        return ""
    return (
        rendered
        + "\n（以上为你自身的核心身份与视角，仅用于保持第一人称口吻与理解判断，不得据此进入对话扮演或违背下方输出格式要求。）"
    )


def update_core_persona(
    settings: Settings,
    persona_id: str,
    *,
    expected_revision: int,
    label: str | None = None,
    ai_persona: str | None = None,
    user_persona: str | None = None,
) -> dict[str, Any]:
    if type(expected_revision) is not int or expected_revision < 1:
        raise InvalidRequest("expected_revision 必须是正整数")
    conn = connect(settings.db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = _require_active_persona(conn, persona_id)
        current_rev = int(row["core_revision"])
        if current_rev != expected_revision:
            raise Conflict("核心人格已被其他操作修改，请刷新核对后再保存")

        next_label = str(row["label"]) if label is None else str(label).strip()
        if not next_label or len(next_label) > MAX_LABEL_CHARS:
            raise InvalidRequest(f"人格名称不能为空且最多 {MAX_LABEL_CHARS} 字符")

        next_ai = str(row["ai_persona"]) if ai_persona is None else str(ai_persona)
        if len(next_ai) > MAX_AI_PERSONA_CHARS:
            raise InvalidRequest(f"AI 核心人设最多 {MAX_AI_PERSONA_CHARS} 字符")

        next_user = str(row["user_persona"]) if user_persona is None else str(user_persona)
        if len(next_user) > MAX_USER_PERSONA_CHARS:
            raise InvalidRequest(f"用户资料最多 {MAX_USER_PERSONA_CHARS} 字符")

        now = utcnow_iso()
        next_rev = current_rev + 1
        conn.execute(
            "UPDATE daily_personas SET label=?, ai_persona=?, user_persona=?, "
            "core_revision=?, updated_at=? WHERE id=?",
            (next_label, next_ai, next_user, next_rev, now, persona_id),
        )
        conn.execute("COMMIT")
        return get_core_persona(conn, persona_id)
    finally:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        conn.close()



def _create_digest(title: str, content: str, mode: str) -> str:
    return hashlib.sha256(
        json.dumps([title, content, mode], ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _validate_title(title: str) -> str:
    cleaned = str(title or "").strip()
    if not cleaned:
        raise InvalidRequest("提示词块标题不能为空")
    if len(cleaned) > MAX_BLOCK_TITLE_CHARS:
        raise InvalidRequest(f"提示词块标题最多 {MAX_BLOCK_TITLE_CHARS} 字符")
    return cleaned


def _validate_content(content: str) -> str:
    raw = str(content or "")
    if not raw.strip():
        raise InvalidRequest("提示词块正文不能为空")
    if len(raw) > MAX_BLOCK_CONTENT_CHARS:
        raise InvalidRequest(f"提示词块正文最多 {MAX_BLOCK_CONTENT_CHARS} 字符")
    return raw


def _validate_mode(mode: str) -> str:
    if mode not in VALID_MODES:
        raise InvalidRequest("生效方式必须是 active、on_demand 或 disabled")
    return mode


def _preview(text: str, limit: int = 120) -> str:
    collapsed = " ".join(text.split())
    if len(collapsed) <= limit:
        return collapsed
    return collapsed[:limit] + "…"


def _block_detail(row: sqlite3.Row) -> dict[str, Any]:
    content = str(row["content"])
    return {
        "id": str(row["id"]),
        "persona_id": str(row["persona_id"]),
        "title": str(row["title"]),
        "content": content,
        "char_count": len(content),
        "mode": str(row["mode"]),
        "sort_order": int(row["sort_order"]),
        "revision": int(row["revision"]),
        "created_at": str(row["created_at"]),
        "updated_at": str(row["updated_at"]),
    }


def list_blocks(
    settings: Settings,
    persona_id: str,
    *,
    mode: str | None = None,
    offset: int = 0,
    limit: int = PAGE_DEFAULT_LIMIT,
) -> dict[str, Any]:
    if mode is not None:
        _validate_mode(mode)
    offset = max(0, int(offset))
    limit = max(1, min(int(limit), PAGE_MAX_LIMIT))

    conn = connect(settings.db_path)
    try:
        _require_active_persona(conn, persona_id)
        counts = {m: 0 for m in VALID_MODES}
        for r in conn.execute(
            "SELECT mode, COUNT(*) AS cnt FROM daily_worldbook_blocks WHERE persona_id=? GROUP BY mode",
            (persona_id,),
        ):
            counts[str(r["mode"])] = int(r["cnt"])
        total_all = sum(counts.values())

        bounds = conn.execute(
            "SELECT MIN(sort_order) AS min_s, MAX(sort_order) AS max_s "
            "FROM daily_worldbook_blocks WHERE persona_id=?",
            (persona_id,),
        ).fetchone()
        min_sort = int(bounds["min_s"]) if bounds and bounds["min_s"] is not None else None
        max_sort = int(bounds["max_s"]) if bounds and bounds["max_s"] is not None else None

        where = "WHERE persona_id=?"
        params: list[Any] = [persona_id]
        if mode is not None:
            where += " AND mode=?"
            params.append(mode)
        total = counts[mode] if mode is not None else total_all

        rows = conn.execute(
            f"SELECT id, persona_id, title, content, mode, sort_order, revision, created_at, updated_at "
            f"FROM daily_worldbook_blocks {where} "
            f"ORDER BY sort_order ASC, created_at ASC, id ASC LIMIT ? OFFSET ?",
            (*params, limit, offset),
        ).fetchall()

        items = []
        for r in rows:
            s = int(r["sort_order"])
            content = str(r["content"])
            items.append({
                "id": str(r["id"]),
                "persona_id": str(r["persona_id"]),
                "title": str(r["title"]),
                "preview": _preview(content),
                "char_count": len(content),
                "mode": str(r["mode"]),
                "sort_order": s,
                "revision": int(r["revision"]),
                "can_move_up": (mode is None and min_sort is not None and s > min_sort),
                "can_move_down": (mode is None and max_sort is not None and s < max_sort),
                "created_at": str(r["created_at"]),
                "updated_at": str(r["updated_at"]),
            })

        next_offset = offset + len(items)
        return {
            "blocks": items,
            "total": total,
            "total_all": total_all,
            "active_count": counts["active"],
            "on_demand_count": counts["on_demand"],
            "disabled_count": counts["disabled"],
            "offset": offset,
            "limit": limit,
            "has_more": next_offset < total,
            "next_offset": next_offset,
        }
    finally:
        conn.close()


def get_block(settings: Settings, persona_id: str, block_id: str) -> dict[str, Any]:
    conn = connect(settings.db_path)
    try:
        _require_active_persona(conn, persona_id)
        row = conn.execute(
            "SELECT * FROM daily_worldbook_blocks WHERE id=? AND persona_id=?",
            (block_id, persona_id),
        ).fetchone()
        if row is None:
            raise NotFound("提示词块不存在")
        return _block_detail(row)
    finally:
        conn.close()


def create_block(
    settings: Settings,
    persona_id: str,
    *,
    title: str,
    content: str,
    mode: str = "active",
    idempotency_key: str | None = None,
) -> dict[str, Any]:
    clean_title = _validate_title(title)
    clean_content = _validate_content(content)
    clean_mode = _validate_mode(mode)
    idem = str(idempotency_key).strip() if idempotency_key else None
    if idem == "":
        idem = None
    req_digest = _create_digest(clean_title, clean_content, clean_mode) if idem is not None else None

    conn = connect(settings.db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        _require_active_persona(conn, persona_id)
        if idem is not None:
            existing = conn.execute(
                "SELECT * FROM daily_worldbook_blocks WHERE persona_id=? AND idempotency_key=?",
                (persona_id, idem),
            ).fetchone()
            if existing is not None:
                saved_digest = existing["request_digest"]
                if saved_digest != req_digest:
                    raise Conflict("相同请求标识不能更换标题、正文或生效方式")
                conn.execute("COMMIT")
                return _block_detail(existing)

        max_row = conn.execute(
            "SELECT COALESCE(MAX(sort_order), 0) FROM daily_worldbook_blocks WHERE persona_id=?",
            (persona_id,),
        ).fetchone()
        next_sort = int(max_row[0]) + 1
        ident = new_id("wb")
        now = utcnow_iso()
        conn.execute(
            "INSERT INTO daily_worldbook_blocks "
            "(id, persona_id, title, content, mode, sort_order, revision, idempotency_key, request_digest, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?)",
            (ident, persona_id, clean_title, clean_content, clean_mode, next_sort, idem, req_digest, now, now),
        )
        row = conn.execute("SELECT * FROM daily_worldbook_blocks WHERE id=?", (ident,)).fetchone()
        conn.execute("COMMIT")
        return _block_detail(row)
    finally:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        conn.close()


def update_block(
    settings: Settings,
    persona_id: str,
    block_id: str,
    *,
    expected_revision: int,
    title: str | None = None,
    content: str | None = None,
    mode: str | None = None,
) -> dict[str, Any]:
    if type(expected_revision) is not int or expected_revision < 1:
        raise InvalidRequest("expected_revision 必须是正整数")
    conn = connect(settings.db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        _require_active_persona(conn, persona_id)
        row = conn.execute(
            "SELECT * FROM daily_worldbook_blocks WHERE id=? AND persona_id=?",
            (block_id, persona_id),
        ).fetchone()
        if row is None:
            raise NotFound("提示词块不存在")
        current_rev = int(row["revision"])
        if current_rev != expected_revision:
            raise Conflict("该提示词块已被其他操作修改，请刷新核对后再保存")

        next_title = str(row["title"]) if title is None else _validate_title(title)
        next_content = str(row["content"]) if content is None else _validate_content(content)
        next_mode = str(row["mode"]) if mode is None else _validate_mode(mode)
        now = utcnow_iso()
        next_rev = current_rev + 1
        conn.execute(
            "UPDATE daily_worldbook_blocks "
            "SET title=?, content=?, mode=?, revision=?, updated_at=? "
            "WHERE id=? AND persona_id=?",
            (next_title, next_content, next_mode, next_rev, now, block_id, persona_id),
        )
        updated = conn.execute("SELECT * FROM daily_worldbook_blocks WHERE id=?", (block_id,)).fetchone()
        conn.execute("COMMIT")
        return _block_detail(updated)
    finally:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        conn.close()


def move_block(
    settings: Settings,
    persona_id: str,
    block_id: str,
    *,
    direction: str,
    expected_revision: int,
) -> dict[str, Any]:
    if direction not in {"up", "down"}:
        raise InvalidRequest("direction 必须是 up 或 down")
    if type(expected_revision) is not int or expected_revision < 1:
        raise InvalidRequest("expected_revision 必须是正整数")

    conn = connect(settings.db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        _require_active_persona(conn, persona_id)
        row = conn.execute(
            "SELECT * FROM daily_worldbook_blocks WHERE id=? AND persona_id=?",
            (block_id, persona_id),
        ).fetchone()
        if row is None:
            raise NotFound("提示词块不存在")
        current_rev = int(row["revision"])
        if current_rev != expected_revision:
            raise Conflict("该提示词块已被其他操作修改，请刷新列表后再调整顺序")

        cur_sort = int(row["sort_order"])
        if direction == "up":
            neighbor = conn.execute(
                "SELECT * FROM daily_worldbook_blocks "
                "WHERE persona_id=? AND sort_order < ? ORDER BY sort_order DESC LIMIT 1",
                (persona_id, cur_sort),
            ).fetchone()
        else:
            neighbor = conn.execute(
                "SELECT * FROM daily_worldbook_blocks "
                "WHERE persona_id=? AND sort_order > ? ORDER BY sort_order ASC LIMIT 1",
                (persona_id, cur_sort),
            ).fetchone()

        if neighbor is None:
            conn.execute("COMMIT")
            return {"moved": False, "items": [_block_detail(row)]}

        neighbor_id = str(neighbor["id"])
        neighbor_sort = int(neighbor["sort_order"])
        neighbor_rev = int(neighbor["revision"])
        temp_sort = int(conn.execute(
            "SELECT COALESCE(MAX(sort_order), 0) + 1 FROM daily_worldbook_blocks WHERE persona_id=?",
            (persona_id,),
        ).fetchone()[0])
        now = utcnow_iso()

        # Three-step swap using unused positive sort_order to satisfy UNIQUE(persona_id, sort_order) & CHECK(>=1).
        conn.execute("UPDATE daily_worldbook_blocks SET sort_order=? WHERE id=?", (temp_sort, block_id))
        conn.execute(
            "UPDATE daily_worldbook_blocks SET sort_order=?, revision=?, updated_at=? WHERE id=?",
            (cur_sort, neighbor_rev + 1, now, neighbor_id),
        )
        conn.execute(
            "UPDATE daily_worldbook_blocks SET sort_order=?, revision=?, updated_at=? WHERE id=?",
            (neighbor_sort, current_rev + 1, now, block_id),
        )

        cur_new = conn.execute("SELECT * FROM daily_worldbook_blocks WHERE id=?", (block_id,)).fetchone()
        nb_new = conn.execute("SELECT * FROM daily_worldbook_blocks WHERE id=?", (neighbor_id,)).fetchone()
        conn.execute("COMMIT")
        return {"moved": True, "items": [_block_detail(cur_new), _block_detail(nb_new)]}
    finally:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        conn.close()


def delete_block(
    settings: Settings,
    persona_id: str,
    block_id: str,
    *,
    expected_revision: int,
) -> None:
    if type(expected_revision) is not int or expected_revision < 1:
        raise InvalidRequest("expected_revision 必须是正整数")
    conn = connect(settings.db_path)
    try:
        conn.execute("BEGIN IMMEDIATE")
        _require_active_persona(conn, persona_id)
        row = conn.execute(
            "SELECT revision FROM daily_worldbook_blocks WHERE id=? AND persona_id=?",
            (block_id, persona_id),
        ).fetchone()
        if row is None:
            raise NotFound("提示词块不存在")
        if int(row["revision"]) != expected_revision:
            raise Conflict("该提示词块已被其他操作修改，请刷新后再删除")
        conn.execute("DELETE FROM daily_worldbook_blocks WHERE id=? AND persona_id=?", (block_id, persona_id))
        conn.execute("COMMIT")
    finally:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        conn.close()


# ── 回合快照（WorldbookSnapshot）与工具读取 ──────────────────────────────


def take_snapshot(conn: sqlite3.Connection, persona_id: str) -> dict[str, Any]:
    """在同一只读快照中读取核心人格与非 disabled 自定义块。"""
    core = get_core_persona(conn, persona_id)
    rows = conn.execute(
        "SELECT id, title, content, mode, sort_order, revision "
        "FROM daily_worldbook_blocks "
        "WHERE persona_id=? AND mode IN ('active', 'on_demand') "
        "ORDER BY sort_order ASC, created_at ASC, id ASC",
        (persona_id,),
    ).fetchall()
    blocks = [
        {
            "id": str(r["id"]),
            "title": str(r["title"]),
            "content": str(r["content"]),
            "mode": str(r["mode"]),
            "sort_order": int(r["sort_order"]),
            "revision": int(r["revision"]),
        }
        for r in rows
    ]
    return {
        **core,
        "blocks": blocks,
    }


def render_active_blocks(snapshot: dict[str, Any]) -> str:
    """将快照中的 active 自定义块按稳定顺序渲染为稳定前缀片段（不含版本/时间）。"""
    active = [b for b in (snapshot.get("blocks") or []) if b.get("mode") == "active"]
    if not active:
        return ""
    parts = [
        f"### {b['title']}\n{b['content'].strip()}"
        for b in active
        if str(b.get("content") or "").strip()
    ]
    if not parts:
        return ""
    return (
        "【补充提示与约定】\n"
        "（以下为你额外启用的对话约定与补充设定；若与【你是谁】中的核心身份冲突，以核心身份为准）\n"
        + "\n\n".join(parts)
    )

def list_snapshot_sections(
    snapshot: dict[str, Any], *, offset: int = 0, limit: int = PAGE_DEFAULT_LIMIT,
) -> dict[str, Any]:
    blocks = [b for b in (snapshot.get("blocks") or []) if b.get("mode") in {"active", "on_demand"}]
    offset = max(0, int(offset))
    limit = max(1, min(int(limit), PAGE_MAX_LIMIT))
    page = blocks[offset:offset + limit]
    next_offset = offset + len(page)
    return {
        "sections": [
            {
                "block_id": b["id"],
                "title": b["title"],
                "mode": b["mode"],
                "char_count": len(b["content"]),
                "revision": b["revision"],
                "note": "已常驻上下文，通常无需重复读取" if b["mode"] == "active" else "按需条目，可调用 read_worldbook_section 读取",
            }
            for b in page
        ],
        "total": len(blocks),
        "offset": offset,
        "limit": limit,
        "has_more": next_offset < len(blocks),
        "next_offset": next_offset,
    }


def read_snapshot_section(snapshot: dict[str, Any], block_id: str) -> dict[str, Any]:
    for b in snapshot.get("blocks") or []:
        if b["id"] == block_id and b.get("mode") in {"active", "on_demand"}:
            content = str(b["content"])
            return {
                "block_id": b["id"],
                "title": b["title"],
                "mode": b["mode"],
                "revision": b["revision"],
                "content": content[:TOOL_READ_MAX_CHARS],
                "truncated": len(content) > TOOL_READ_MAX_CHARS,
                "source_note": "当前人格的用户维护世界书设定",
            }
    raise NotFound("世界书条目不存在或已停用")
