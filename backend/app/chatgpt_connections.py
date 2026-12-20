"""Subscription model choices live separately from the existing API profiles."""
from __future__ import annotations

import json
from pathlib import Path

from . import chatgpt_auth
from .config import Settings
from .errors import InvalidRequest

PROVIDER = "chatgpt_subscription"
CHAT_ROLES = {"assistant_primary", "assistant_secondary"}


def root(settings: Settings) -> Path:
    return settings.db_path.parent / "chatgpt"


def read(settings: Settings) -> dict:
    try:
        data = json.loads((root(settings) / "profiles.json").read_text())
        if not isinstance(data, dict):
            raise ValueError()
        return data
    except FileNotFoundError:
        return {}
    except (ValueError, OSError):
        raise InvalidRequest("ChatGPT 模型配置无法读取") from None


def safe_choice(profile: dict) -> dict:
    return {key: profile.get(key) for key in ("base_url", "model", "account_id", "max_input_tokens", "hard_input_tokens", "model_context_tokens", "reasoning_effort", "background_reasoning_effort", "temperature")}


def deactivate(settings: Settings, role: str) -> None:
    # Do not create a new file for users who only use the existing API path.
    if not (root(settings) / "profiles.json").exists():
        return
    with chatgpt_auth.locked(root(settings)):
        values = read(settings)
        if role in values:
            values[role]["active"] = False
            chatgpt_auth.write_private(root(settings) / "profiles.json", values)


def save(settings: Settings, role: str, payload: dict) -> dict:
    from .model_profiles import validate_token_limits, validate_provider_wall, list_profiles
    if role not in CHAT_ROLES:
        raise InvalidRequest("ChatGPT 订阅目前仅用于聊天模型，后台模型请继续使用 API 连接")
    account_id = str(payload.get("account_id") or "")
    account = next((item for item in chatgpt_auth.list_accounts(root(settings)) if item["id"] == account_id), None)
    if not account or not account["connected"] or not account["plan_enabled"]:
        raise InvalidRequest("请先连接已授权使用订阅的 ChatGPT 账号")
    model = str(payload.get("model") or "").strip()
    if not model or len(model) > 200:
        raise InvalidRequest("请选择 ChatGPT 模型")
    available = chatgpt_auth.list_models(root(settings), account_id)
    if model not in {item["id"] for item in available}:
        raise InvalidRequest("所选模型不在当前账号的可用模型列表中，请刷新后选择")
    work, hard = validate_token_limits(payload)
    entry = {"provider": PROVIDER, "base_url": chatgpt_auth.RESOURCE, "model": model, "account_id": account_id,
             "max_input_tokens": work, "hard_input_tokens": hard, "active": True}
    raw_window = payload.get("model_context_tokens")
    if raw_window is not None:
        if isinstance(raw_window, bool) or not isinstance(raw_window, int) or raw_window <= 0:
            raise InvalidRequest("模型上下文窗口必须为正整数 tokens")
        entry["model_context_tokens"] = raw_window
    from .services import model_reasoning
    previous = read(settings).get(role, {})
    entry["reasoning_effort"] = model_reasoning.validate(entry, payload.get("reasoning_effort",
        previous.get("reasoning_effort") if previous.get("model") == model and previous.get("account_id") == account_id else "default"))
    entry["background_reasoning_effort"] = model_reasoning.validate(entry, payload.get("background_reasoning_effort",
        previous.get("background_reasoning_effort") if previous.get("model") == model and previous.get("account_id") == account_id else "default"))
    _, entry["window_source"] = validate_provider_wall(entry, role)
    with chatgpt_auth.locked(root(settings)):
        values = read(settings)
        values[role] = entry
        chatgpt_auth.write_private(root(settings) / "profiles.json", values)
    return next(item for item in list_profiles(settings) if item["role"] == role)
