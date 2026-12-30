"""内部工具本次调用的共享状态与当前用户来源校验。"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from ..config import Settings
from ..db import connect
from ..errors import InvalidRequest


@dataclass(frozen=True)
class ToolContext:
    """只封装原引用；授权集合和预算字典不复制、不按真假值重建。"""
    settings: Settings
    persona_id: str
    turn_id: str
    tool_sequence: int
    read_grants: set[tuple[str, str, int]]
    emotion_read_budget: dict[str, int]
    self_awareness_read_budget: dict[str, int]
    core_memory_read_budget: dict[str, int]
    memory_source_read_budget: dict[str, int]
    topic_read_grants: set[str]
    conversation_id: str
    worldbook_snapshot: dict[str, Any] | None
    reading_contexts: set[tuple[str, str, str, int]] | None = None


def _turn_user_source_id(settings: Settings, persona_id: str, turn_id: str) -> str:
    """当前轮的用户原文 ID：心语卡评论与 chat 认知条目的对话出处共用。"""
    conn = connect(settings.db_path)
    try:
        row = conn.execute(
            "SELECT source.id FROM daily_visible_inputs source "
            "JOIN daily_conversations conversation ON conversation.id=source.conversation_id "
            "WHERE source.turn_id=? AND conversation.persona_id=?",
            (turn_id, persona_id),
        ).fetchone()
    finally:
        conn.close()
    if row is None:
        raise InvalidRequest("当前对话没有可追溯的用户原文，未保存")
    return str(row["id"])
