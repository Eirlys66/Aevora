"""Shared read-only background context for cognition pipeline model calls.

Assembles four bounded background blocks (excluding custom worldbook blocks):
1. Core AI persona identity
2. Persona-local user profile
3. Active T4 core memories (resident prose + brief index of other active T4s)
4. Global shared recent user profile (when enabled)
"""
from __future__ import annotations

import logging

from ..config import Settings
from ..db import connect
from . import daily_core_memories, daily_user_profile_store, daily_worldbook

log = logging.getLogger("aevora.daily.cognition_context")


def shared_recent_context(conn) -> str:
    """Return global shared user recent profile context if enabled; empty otherwise."""
    try:
        snap = daily_user_profile_store.snapshot(conn)
        return str(snap.get("context") or "").strip()
    except Exception:  # noqa: BLE001 —— 近况为增强上下文，不可读时不阻断认知流程
        log.warning("读取共享用户近况失败，认知背景省略近况段")
        return ""


def build_background(
    settings: Settings,
    persona_id: str,
    *,
    include_t4: bool = True,
) -> str:
    """Assemble AI persona + user profile + T4 core memories + shared recent profile."""
    persona: dict | None = None
    shared_ctx = ""
    extra_t4_titles: list[str] = []

    conn = connect(settings.db_path)
    try:
        row = conn.execute("SELECT * FROM daily_personas WHERE id=?", (persona_id,)).fetchone()
        if row is not None:
            persona = dict(row)
        shared_ctx = shared_recent_context(conn)
        if include_t4:
            other_rows = conn.execute(
                "SELECT title FROM daily_core_memories "
                "WHERE persona_id=? AND status='active' AND residency_state!='resident' "
                "ORDER BY updated_at DESC, id DESC LIMIT 20",
                (persona_id,),
            ).fetchall()
            extra_t4_titles = [str(r["title"]).strip() for r in other_rows if str(r["title"] or "").strip()]
    finally:
        conn.close()

    parts: list[str] = []
    if persona is not None:
        identity = daily_worldbook.render_persona_identity(persona).strip()
        if identity:
            parts.append(identity)
        user_prof = daily_worldbook.render_user_profile(persona).strip()
        if user_prof:
            parts.append(user_prof)

    if include_t4:
        try:
            resident_ctx, _ = daily_core_memories.load_resident_context(settings, persona_id)
            if resident_ctx.strip():
                parts.append(resident_ctx.strip())
        except Exception:  # noqa: BLE001
            log.warning("读取常驻 T4 核心记忆失败，认知背景省略常驻段；persona_id=%s", persona_id)
        if extra_t4_titles:
            parts.append(
                "【其他已有核心记忆（非当前常驻，避免重复升格）】\n"
                + "\n".join(f"- {title}" for title in extra_t4_titles)
            )

    if shared_ctx:
        parts.append("【共享用户近况】\n" + shared_ctx)

    return "\n\n".join(parts)
