"""日常人格的列表、创建、首页原子绑定与核心修订入口。"""
from __future__ import annotations

from typing import Any

from ..clock import utcnow_iso
from ..config import Settings
from ..db import connect, tx
from ..errors import InvalidRequest
from ..ids import new_id
from . import daily_worldbook


def _persona(row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "label": row["label"],
        "ai_persona": row["ai_persona"],
        "user_persona": row["user_persona"],
        "core_revision": int(row["core_revision"]),
        "status": row["status"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def list_personas(settings: Settings) -> list[dict[str, Any]]:
    conn = connect(settings.db_path)
    try:
        return [_persona(row) for row in conn.execute(
            "SELECT id, label, ai_persona, user_persona, core_revision, status, created_at, updated_at "
            "FROM daily_personas WHERE status='active' ORDER BY created_at, id"
        )]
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
        ).fetchone())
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
