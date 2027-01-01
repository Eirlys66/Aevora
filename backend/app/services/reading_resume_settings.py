"""列车读书室 R1：全局续读前情容量设置与小窗口模型兼容上限。"""

from __future__ import annotations

import json
from contextlib import closing
from typing import Any

from .. import model_profiles
from ..clock import utcnow_iso
from ..config import Settings
from ..db import connect, tx
from ..errors import InvalidRequest

META_KEY = "reading_resume_settings"
VALID_RESUME_BUDGETS: tuple[int, ...] = (8000, 12000, 16000, 24000)
DEFAULT_RESUME_BUDGET = 16000


def _read_budget_conn(conn: Any) -> int:
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (META_KEY,)).fetchone()
    if not row:
        return DEFAULT_RESUME_BUDGET
    try:
        parsed = json.loads(row["value"])
    except (TypeError, ValueError):
        return DEFAULT_RESUME_BUDGET
    raw = parsed.get("resume_max_chars") if isinstance(parsed, dict) else None
    if type(raw) is int and raw in VALID_RESUME_BUDGETS:
        return raw
    return DEFAULT_RESUME_BUDGET


def get_resume_settings(settings: Settings) -> dict[str, Any]:
    with closing(connect(settings.db_path)) as conn:
        value = _read_budget_conn(conn)
    return {
        "resume_max_chars": value,
        "default_resume_max_chars": DEFAULT_RESUME_BUDGET,
        "allowed_options": list(VALID_RESUME_BUDGETS),
    }


def get_resume_max_chars(settings: Settings) -> int:
    with closing(connect(settings.db_path)) as conn:
        return _read_budget_conn(conn)


def update_resume_settings(settings: Settings, resume_max_chars: Any) -> dict[str, Any]:
    if type(resume_max_chars) is not int or resume_max_chars not in VALID_RESUME_BUDGETS:
        opts = " / ".join(str(v) for v in VALID_RESUME_BUDGETS)
        raise InvalidRequest(f"续读前情容量仅支持 {opts} 字符档位")
    payload = json.dumps({"resume_max_chars": resume_max_chars}, ensure_ascii=False)
    with closing(connect(settings.db_path)) as conn, tx(conn):
        conn.execute(
            "INSERT INTO meta (key, value, updated_at) VALUES (?, ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at",
            (META_KEY, payload, utcnow_iso()),
        )
    return {
        "resume_max_chars": resume_max_chars,
        "default_resume_max_chars": DEFAULT_RESUME_BUDGET,
        "allowed_options": list(VALID_RESUME_BUDGETS),
    }


def resolve_effective_resume_budget(
    settings: Settings,
    persona_id: str | None,
    configured_budget: int | None = None,
) -> tuple[int, dict[str, Any]]:
    """按全局配置和当前人格聊天模型窗口计算本次实际生效的续读前情预算。"""
    configured = get_resume_max_chars(settings) if configured_budget is None else int(configured_budget)
    max_input_tokens: int | None = None
    if persona_id:
        try:
            from . import daily_personas

            role = daily_personas.get_persona_chat_model_role(settings, persona_id)
            profile = model_profiles.get_chat_profile(settings, role)
            raw_tokens = profile.get("max_input_tokens")
            if type(raw_tokens) is int and raw_tokens > 0:
                max_input_tokens = raw_tokens
        except Exception:
            max_input_tokens = None

    effective = configured
    if max_input_tokens is not None:
        if max_input_tokens < 32_000:
            effective = min(configured, 8000)
        elif max_input_tokens < 64_000:
            effective = min(configured, 12000)

    return effective, {
        "configured_budget": configured,
        "effective_budget": effective,
        "capped_by_model_window": effective < configured,
        "model_max_input_tokens": max_input_tokens,
    }
