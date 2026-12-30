"""日常人格的列表、创建、首页原子绑定与核心修订入口。"""
from __future__ import annotations

from typing import Any

from ..clock import utcnow_iso
from ..config import Settings
from ..db import connect, tx
from ..errors import InvalidRequest, NotFound
from ..ids import new_id
from . import daily_worldbook


CHAT_MODEL_ROLES = ("assistant_primary", "assistant_secondary")
_CHAT_MODEL_ROLE_PREFIX = "persona_chat_model_role:"


def get_persona_chat_model_role_conn(conn, persona_id: str | None) -> str:
    pid = str(persona_id or "").strip()
    if not pid:
        return "assistant_primary"
    row = conn.execute(
        "SELECT value FROM meta WHERE key=?",
        (f"{_CHAT_MODEL_ROLE_PREFIX}{pid}",),
    ).fetchone()
    val = str(row["value"]).strip() if row is not None and row["value"] is not None else ""
    return val if val in CHAT_MODEL_ROLES else "assistant_primary"


def get_persona_chat_model_role(settings: Settings, persona_id: str | None) -> str:
    pid = str(persona_id or "").strip()
    if not pid:
        return "assistant_primary"
    conn = connect(settings.db_path)
    try:
        return get_persona_chat_model_role_conn(conn, pid)
    finally:
        conn.close()


def set_persona_chat_model_role(settings: Settings, persona_id: str, role: str) -> dict[str, str]:
    if role not in CHAT_MODEL_ROLES:
        raise InvalidRequest(f"不支持的聊天模型角色：{role}")
    conn = connect(settings.db_path)
    try:
        exists = conn.execute(
            "SELECT id FROM daily_personas WHERE id=? AND status='active'",
            (persona_id,),
        ).fetchone()
        if exists is None:
            raise NotFound(f"人格不存在：{persona_id}")
        now = utcnow_iso()
        with tx(conn):
            conn.execute(
                "INSERT INTO meta (key, value, updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                (f"{_CHAT_MODEL_ROLE_PREFIX}{persona_id}", role, now),
            )
        return {"persona_id": persona_id, "chat_model_role": role}
    finally:
        conn.close()


def _persona(row, *, chat_model_role: str = "assistant_primary") -> dict[str, Any]:
    return {
        "id": row["id"],
        "label": row["label"],
        "ai_persona": row["ai_persona"],
        "user_persona": row["user_persona"],
        "core_revision": int(row["core_revision"]),
        "status": row["status"],
        "activity_enabled": bool(row["activity_enabled"]) if "activity_enabled" in row.keys() else True,
        "chat_model_role": chat_model_role if chat_model_role in CHAT_MODEL_ROLES else "assistant_primary",
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def list_personas(settings: Settings) -> list[dict[str, Any]]:
    conn = connect(settings.db_path)
    try:
        role_map: dict[str, str] = {}
        for mr in conn.execute("SELECT key, value FROM meta WHERE key LIKE ?", (f"{_CHAT_MODEL_ROLE_PREFIX}%",)):
            pid = str(mr["key"])[len(_CHAT_MODEL_ROLE_PREFIX):]
            val = str(mr["value"] or "").strip()
            if val in CHAT_MODEL_ROLES:
                role_map[pid] = val
        return [
            _persona(row, chat_model_role=role_map.get(str(row["id"]), "assistant_primary"))
            for row in conn.execute(
                "SELECT id, label, ai_persona, user_persona, core_revision, status, created_at, updated_at, "
                "NOT EXISTS (SELECT 1 FROM meta WHERE key='persona_paused:' || daily_personas.id) AS activity_enabled "
                "FROM daily_personas WHERE status='active' ORDER BY created_at, id"
            )
        ]
    finally:
        conn.close()


def create_persona(settings: Settings, data: dict[str, Any]) -> dict[str, Any]:
    from . import daily_home

    home_card = data.get("home_card")
    if home_card is not None:
        daily_home.validate_card(home_card)
    if not data["label"].strip():
        raise InvalidRequest("人格显示名称不能为空")
    now, ident = utcnow_iso(), new_id("persona")
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            existing_id = None
            if home_card is not None:
                existing_id = daily_home.bindings(conn)[home_card]
                if existing_id:
                    ident = existing_id
            if not existing_id:
                conn.execute(
                    "INSERT INTO daily_personas (id,label,ai_persona,user_persona,created_at,updated_at) "
                    "VALUES (?,?,?,?,?,?)",
                    (ident, data["label"].strip(), str(data.get("ai_persona") or ""),
                     str(data.get("user_persona") or ""), now, now),
                )
                from . import daily_autonomy_config
                daily_autonomy_config.initialize_persona(conn, settings, ident)
                if home_card is not None:
                    daily_home.claim(conn, home_card, ident)
        created = _persona(conn.execute(
            "SELECT id, label, ai_persona, user_persona, core_revision, status, created_at, updated_at "
            "FROM daily_personas WHERE id=?", (ident,),
        ).fetchone(), chat_model_role=get_persona_chat_model_role_conn(conn, ident))
    finally:
        conn.close()
    from . import daily_domains

    daily_domains.ensure_seeded(settings, ident)
    return created


def update_persona(settings: Settings, ident: str, data: dict[str, Any]) -> dict[str, Any]:
    expected_rev = data.get("expected_revision")
    if type(expected_rev) is not int or expected_rev < 1:
        raise InvalidRequest("修改人格必须提供有效的 expected_revision")
    return daily_worldbook.update_core_persona(
        settings,
        ident,
        expected_revision=expected_rev,
        label=data.get("label"),
        ai_persona=data.get("ai_persona"),
        user_persona=data.get("user_persona"),
    )
