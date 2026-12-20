"""卡片事件与主题人工修订回执的共用账本。"""
from __future__ import annotations

import json
from typing import Any

from ..clock import utcnow_iso


def _event(
    conn,
    *,
    persona_id: str,
    event_type: str,
    payload: dict[str, Any],
    card_id: str | None = None,
    card_revision_id: str | None = None,
) -> None:
    conn.execute(
        "INSERT INTO daily_memory_events "
        "(persona_id,card_id,card_revision_id,type,payload,created_at) "
        "VALUES (?,?,?,?,?,?)",
        (
            persona_id, card_id, card_revision_id,
            event_type, json.dumps(payload, ensure_ascii=False, sort_keys=True), utcnow_iso(),
        ),
    )
