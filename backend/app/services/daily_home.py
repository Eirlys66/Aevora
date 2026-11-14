"""Owner-wide Daily card bindings, stored as namespaced UI metadata.

Bindings never enter worldbooks/model prompts. Writers hold BEGIN IMMEDIATE,
so creating a persona and claiming a card is atomic, including request retries.
"""
from __future__ import annotations

import sqlite3

from ..clock import utcnow_iso
from ..config import Settings
from ..db import connect, tx
from ..errors import Conflict, InvalidRequest, NotFound

CARD_KEYS = ("soren", "astar")
PREFIX = "daily_home_card:"


def validate_card(card: str) -> None:
    if card not in CARD_KEYS:
        raise InvalidRequest("未知的人设卡")


def bindings(conn: sqlite3.Connection) -> dict[str, str | None]:
    result: dict[str, str | None] = dict.fromkeys(CARD_KEYS)
    for card in CARD_KEYS:
        row = conn.execute(
            "SELECT p.id FROM meta m JOIN daily_personas p ON p.id=m.value "
            "WHERE m.key=? AND p.status='active'", (PREFIX + card,),
        ).fetchone()
        if row:
            result[card] = row["id"]
    return result


def claim(conn: sqlite3.Connection, card: str, persona_id: str) -> None:
    """Caller must own the write transaction; existing claims are immutable."""
    validate_card(card)
    if not conn.execute("SELECT 1 FROM daily_personas WHERE id=? AND status='active'", (persona_id,)).fetchone():
        raise NotFound("人格不存在或已不可用")
    current = bindings(conn)
    if current[card] and current[card] != persona_id:
        raise Conflict("这张卡片已绑定人格，请刷新后进入")
    if any(value == persona_id for key, value in current.items() if key != card):
        raise Conflict("这个人格已经绑定另一张卡片")
    conn.execute(
        "INSERT INTO meta(key,value,updated_at) VALUES(?,?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at",
        (PREFIX + card, persona_id, utcnow_iso()),
    )


def list_bindings(settings: Settings) -> dict[str, str | None]:
    conn = connect(settings.db_path)
    try:
        return bindings(conn)
    finally:
        conn.close()


def bind_persona(settings: Settings, card: str, persona_id: str) -> dict[str, str | None]:
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            claim(conn, card, persona_id)
            return bindings(conn)
    finally:
        conn.close()
