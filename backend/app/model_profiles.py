"""通用模型角色配置。凭证只写入服务端私有文件，读取响应绝不返回凭证。"""

from __future__ import annotations

import json
import logging
import os
import tempfile
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from .config import Settings
from . import chatgpt_connections, chatgpt_auth, model_presets, search_profiles
from .errors import InvalidRequest, UpstreamFailure
from .services import model_reasoning, model_sampling

log = logging.getLogger(__name__)

ROLE_TITLES = {
    "assistant_primary": "主聊天模型",
    "assistant_secondary": "第二聊天模型",
    "memory_processing": "记忆处理模型",
    "nightly_processing": "夜间整理模型",
    "cognition_processing": "认知处理模型",
    "user_profile": "用户近况维护模型",
    "reading_processing": "阅读整理模型",
    "embedding": "向量模型",
    "reranker": "重排模型",
}

#: 搜索 API 不是聊天角色，因此不进 ``ROLE_TITLES``：它没有模型名、没有
#: 上下文窗口、不参与 token 容量核算，也不需要从 /models 探测任何东西。
#: 各来源独立配置，共用同一份 0600 私有配置文件，用保留键存放。
#: 读写的入口是 :func:`list_search_api` / :func:`save_search_api`，
#: 工具层只通过 :func:`search_api_config` 取用。
SEARCH_API_ROLE = "search_api"
DEFAULT_SEARCH_BASE_URL = search_profiles.DEFAULT_SEARCH_BASE_URL
DEFAULT_SEARCH_COUNT = search_profiles.DEFAULT_SEARCH_COUNT

# 日常区工作窗口与模型硬墙，均为 tokens；不兼容旧字符字段。
DEFAULT_MAX_INPUT_TOKENS = 200_000
DEFAULT_HARD_INPUT_TOKENS = 900_000
OUTPUT_RESERVE_TOKENS = 16_000
SOFT_TRIGGER_RATIO = 0.50
BLOCK_TRIGGER_RATIO = 0.85


def validate_token_limits(profile: dict[str, Any], *, retain: bool = True) -> tuple[int, int]:
    values = []
    for key, default in (("max_input_tokens", DEFAULT_MAX_INPUT_TOKENS),
                         ("hard_input_tokens", DEFAULT_HARD_INPUT_TOKENS)):
        raw = profile.get(key)
        if raw is None or raw == "":
            raw = default
        if isinstance(raw, bool) or not isinstance(raw, int) or raw <= 0:
            raise InvalidRequest(f"{key} 必须是正整数 tokens")
        values.append(raw)
    work, hard = values
    if (retain and not (work * SOFT_TRIGGER_RATIO < work * BLOCK_TRIGGER_RATIO
            <= work - OUTPUT_RESERVE_TOKENS <= hard)) or (not retain and work > hard):
        raise InvalidRequest(
            "容量配置必须满足：50% 软触发线 < 85% 阻塞线 ≤ 工作窗口 − 16000 tokens 输出预留 ≤ 硬墙",
            detail={"max_input_tokens": work, "hard_input_tokens": hard},
        )
    return work, hard


def fetch_provider_window(profile: dict[str, Any]) -> int:
    """只读模型元数据；不记录请求头或上游响应正文。"""
    if profile.get("provider") == chatgpt_connections.PROVIDER:
        # Account model catalog does not promise context-window metadata.
        raise InvalidRequest("请填写已核实的模型上下文窗口，或使用输入硬墙兜底")
    base = str(profile.get("base_url") or "").rstrip("/")
    if base.endswith("/chat/completions"):
        base = base[:-len("/chat/completions")]
    request = urllib.request.Request(base + "/models", headers={
        "Accept": "application/json",
        **({"Authorization": "Bearer " + str(profile["api_key"])} if profile.get("api_key") else {}),
    })
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            return None
    try:
        with urllib.request.build_opener(NoRedirect).open(request, timeout=15) as response:
            data = json.loads(response.read(1_000_001))
        for model in data.get("data", []):
            if model.get("id") == profile.get("model"):
                value = model.get("context_window") or model.get("context_length")
                if isinstance(value, int) and not isinstance(value, bool) and value > 0:
                    return value
    except (OSError, ValueError, TypeError, AttributeError):
        pass
    raise InvalidRequest("无法从模型接口核验实际上下文窗口；请确认 /models 返回 context_window 或 context_length 后再配置硬墙")


WINDOW_FALLBACK_NOTICE = "未能获取模型窗口，已按硬墙值处理"


def resolve_model_window(profile: dict[str, Any]) -> tuple[int | None, str]:
    """模型上下文窗口取值（阶段三 0b）。

    优先级：手动 ``model_context_tokens`` > ``/models`` 返回值 > 未知
    （返回 ``(None, "hard_fallback")``）。调用方对未知窗口**不得拒绝**：
    按硬墙值处理并提示（见 :data:`WINDOW_FALLBACK_NOTICE`）。
    """
    raw = profile.get("model_context_tokens")
    if raw is not None and raw != "":
        if isinstance(raw, bool) or not isinstance(raw, int) or raw <= 0:
            raise InvalidRequest("model_context_tokens 必须是正整数 tokens")
        return int(raw), "manual"
    try:
        return fetch_provider_window(profile), "provider"
    except InvalidRequest:
        return None, "hard_fallback"


def validate_provider_wall(profile: dict[str, Any], role: str) -> tuple[dict[str, str] | None, str]:
    """核验「硬墙 ≤ 窗口 − 输出预留」（阶段三 0c 最后一道不等式）。

    窗口未知时**不再拒绝**（阶段三 0b）：保存与启动照常，跳过这道核验，
    记录日志并返回提示（界面据此显示「未能获取模型窗口，已按硬墙值处理」）。
    返回 ``(notice, window_source)``；``notice`` 为 ``None`` 表示无需提示。
    """
    if role in {"embedding", "reranker"} or not profile.get("model") or not profile.get("base_url"):
        return None, ""
    _, hard = validate_token_limits(profile, retain=role in {"assistant_primary", "assistant_secondary"})
    reserve = {"memory_processing": 8_000, "cognition_processing": 8_000, "reading_processing": 8_000, "user_profile": 4_096}.get(role, OUTPUT_RESERVE_TOKENS)
    window, source = resolve_model_window(profile)
    if window is None:
        log.warning("%s role=%s hard_input_tokens=%s", WINDOW_FALLBACK_NOTICE, role, hard)
        return {"code": "window_unavailable", "message": WINDOW_FALLBACK_NOTICE}, source
    if hard >= window - reserve:
        raise InvalidRequest(
            "输入硬墙必须小于模型实际上下文窗口减输出预留",
            detail={"hard_input_tokens": hard, "context_window_tokens": window,
                    "output_reserve_tokens": reserve},
        )
    return None, source


def validate_saved_profiles(settings: Settings) -> None:
    for role, profile in _read(settings).items():
        # 搜索 API 不是聊天角色：没有模型名也没有窗口，跳过容量核验，
        # 否则启动时会因为它"缺 model 字段"被误判成坏配置。
        if role in {SEARCH_API_ROLE, "material_judge", "topic_digest"}:
            continue
        validate_token_limits(profile, retain=role in {"assistant_primary", "assistant_secondary"})
        validate_provider_wall(profile, role)


def character_capacity(profile: dict[str, Any]) -> int:
    """仍按字符规划的日常认知任务使用保守折算；配置层不再保留字符字段。"""
    from .services.token_count import SAFETY_FACTOR
    return int(int(profile.get("max_input_tokens") or DEFAULT_MAX_INPUT_TOKENS) / (1.2 * SAFETY_FACTOR))


def search_api_config(settings: Settings) -> dict[str, Any] | None:
    entry = _read_api(settings).get(SEARCH_API_ROLE)
    return search_profiles.connections(entry) if isinstance(entry, dict) else None


def list_search_api(settings: Settings) -> dict[str, Any]:
    entry = _read_api(settings).get(SEARCH_API_ROLE)
    return search_profiles.view(entry if isinstance(entry, dict) else {})


def save_search_api(settings: Settings, payload: dict[str, Any]) -> dict[str, Any]:
    profiles = _read_api(settings)
    old = profiles.get(SEARCH_API_ROLE)
    profiles[SEARCH_API_ROLE] = search_profiles.merge(old if isinstance(old, dict) else {}, payload)
    _write_private(_path(settings), profiles)
    return search_profiles.view(profiles[SEARCH_API_ROLE])


def _path(settings: Settings) -> Path:
    return settings.db_path.parent / "model_profiles.json"


def _read_api(settings: Settings) -> dict[str, dict[str, Any]]:
    path = _path(settings)
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError("模型配置文件无法读取") from exc
    return value if isinstance(value, dict) else {}


def _read(settings: Settings) -> dict[str, dict[str, Any]]:
    values = _read_api(settings)
    for role, profile in chatgpt_connections.read(settings).items():
        if role in chatgpt_connections.CHAT_ROLES and profile.get("active"):
            values[role] = profile
    return values


def list_profiles(settings: Settings) -> list[dict[str, Any]]:
    stored = _read(settings)
    api_profiles = _read_api(settings)
    subscription_profiles = chatgpt_connections.read(settings)
    result = []
    for role, title in ROLE_TITLES.items():
        profile = stored.get(role, {})
        result.append({
            "role": role,
            "title": title,
            "provider": profile.get("provider", "openai_compatible"),
            "base_url": profile.get("base_url", ""),
            "model": profile.get("model", ""),
            "credential_configured": bool(profile.get("account_id")) if profile.get("provider") == chatgpt_connections.PROVIDER else bool(profile.get("api_key")),
            "account_id": profile.get("account_id"),
            "connections": {
                "openai_compatible": {**chatgpt_connections.safe_choice(api_profiles.get(role, {})),
                                      "credential_configured": bool(api_profiles.get(role, {}).get("api_key"))},
                "chatgpt_subscription": chatgpt_connections.safe_choice(subscription_profiles.get(role, {})),
            } if role in chatgpt_connections.CHAT_ROLES else None,
            "enabled": bool(profile.get("model") and profile.get("base_url")),
            "used_in_daily_chat": role in {
                "assistant_primary", "assistant_secondary", "memory_processing", "nightly_processing", "cognition_processing", "user_profile", "reading_processing", "embedding", "reranker",
            },
            "max_input_tokens": validate_token_limits(profile, retain=role in {"assistant_primary", "assistant_secondary"})[0],
            "hard_input_tokens": validate_token_limits(profile, retain=role in {"assistant_primary", "assistant_secondary"})[1],
            # 模型上下文窗口（阶段三 0b）：手动值与解析来源随档案暴露，
            # hard_fallback 时界面据此提示「未能获取模型窗口，已按硬墙值处理」。
            "model_context_tokens": _normalized_positive_int(profile.get("model_context_tokens")),
            "window_source": str(profile.get("window_source") or "") or None,
            "window_notice": WINDOW_FALLBACK_NOTICE if profile.get("window_source") == "hard_fallback" else None,
            # 可选精排阈值（0–1）：目前只有 reranker 用。缺配 = None，
            # 消费方回退代码常量；展示出来便于核对"阈值跟着档案走"。
            "reasoning_effort": profile.get("reasoning_effort") or "default",
            "temperature": model_sampling.validate(profile.get("temperature")),
            "background_reasoning_effort": profile.get("background_reasoning_effort") or "default",
            "reasoning_options": model_reasoning.options(profile),
            "threshold": _normalized_threshold(profile),
            # 精排协议：前端只对 reranker 卡片显示这个选择。
            "protocol": _normalized_protocol(profile) if role == "reranker" else None,
        })
    return result


def _normalized_threshold(profile: dict[str, Any]) -> float | None:
    value = profile.get("threshold")
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if 0.0 <= number <= 1.0 else None


def _normalized_positive_int(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return None
    return value


def save_profile(settings: Settings, role: str, payload: dict[str, Any]) -> dict[str, Any]:
    if role not in ROLE_TITLES:
        raise InvalidRequest("未知模型角色")
    provider = str(payload.get("provider") or "openai_compatible").strip()
    if provider == chatgpt_connections.PROVIDER:
        if payload.get("temperature") is not None:
            raise InvalidRequest("当前订阅连接未接入温度设置，请保持跟随平台")
        return chatgpt_connections.save(settings, role, payload)
    if provider != "openai_compatible":
        raise InvalidRequest("当前聊天适配器仅支持 OpenAI 兼容接口")
    base_url = str(payload.get("base_url") or "").strip().rstrip("/")
    model = str(payload.get("model") or "").strip()
    if not base_url or len(base_url) > 500:
        raise InvalidRequest("base_url 不能为空且长度不得超过 500")
    parsed = urlparse(base_url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise InvalidRequest("base_url 必须是有效的 HTTP 或 HTTPS 地址")
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise InvalidRequest("base_url 不得包含凭据、查询参数或片段")
    if parsed.scheme != "https" and parsed.hostname not in {"localhost", "127.0.0.1", "::1"}:
        raise InvalidRequest("非本机模型服务必须使用 HTTPS")
    if len(model) > 200:
        raise InvalidRequest("model 长度不得超过 200")

    all_profiles = _read_api(settings)
    old = all_profiles.get(role, {})
    raw_key = str(payload.get("api_key") or "").strip()
    preset_id = str(payload.get("preset_id") or "").strip()
    if payload.get("clear_credential") is True:
        api_key = ""
    elif raw_key:
        api_key = raw_key
    elif preset_id:
        preset = model_presets.resolve_preset(settings, preset_id)
        api_key = str(preset.get("api_key") or "").strip()
    else:
        api_key = str(old.get("api_key") or "")
    limits = {key: payload.get(key, old.get(key))
              for key in ("max_input_tokens", "hard_input_tokens")}
    max_input_tokens, hard_input_tokens = validate_token_limits(limits, retain=role in {"assistant_primary", "assistant_secondary"})
    # 手动模型窗口（阶段三 0b）：未传时保留旧值；显式传 null/空 表示清除。
    model_context_tokens = old.get("model_context_tokens")
    if "model_context_tokens" in payload:
        raw = payload.get("model_context_tokens")
        if raw is None or (isinstance(raw, str) and not raw.strip()):
            model_context_tokens = None
        else:
            if isinstance(raw, bool) or not isinstance(raw, int) or raw <= 0:
                raise InvalidRequest("model_context_tokens 必须是正整数 tokens")
            model_context_tokens = int(raw)
    # 精排阈值（可选，0–1）：未传时保留旧值；显式传 null/空 表示清除，
    # 清除后消费方回退代码常量。阈值跟档案走，换模型时一起改。
    threshold = old.get("threshold")
    if "threshold" in payload:
        raw = payload.get("threshold")
        if raw is None or (isinstance(raw, str) and not raw.strip()):
            threshold = None
        else:
            try:
                number = float(raw)
            except (TypeError, ValueError) as exc:
                raise InvalidRequest("threshold 必须是 0 到 1 之间的数字") from exc
            if not 0.0 <= number <= 1.0:
                raise InvalidRequest("threshold 必须在 0 到 1 之间")
            threshold = number
    entry: dict[str, Any] = {
        "provider": provider,
        "base_url": base_url,
        "model": model,
        "api_key": api_key,
        "max_input_tokens": max_input_tokens,
        "hard_input_tokens": hard_input_tokens,
    }
    temperature = model_sampling.validate(payload.get("temperature", old.get("temperature")
        if old.get("model") == model and old.get("base_url") == base_url else None))
    if role in {"embedding", "reranker"} and temperature is not None:
        raise InvalidRequest("向量与精排角色不使用温度设置")
    if temperature is not None:
        entry["temperature"] = temperature
    entry["reasoning_effort"] = model_reasoning.validate(entry, payload.get("reasoning_effort",
        old.get("reasoning_effort") if old.get("model") == model and old.get("base_url") == base_url else "default"))
    entry["background_reasoning_effort"] = model_reasoning.validate(entry, payload.get("background_reasoning_effort",
        old.get("background_reasoning_effort") if old.get("model") == model and old.get("base_url") == base_url else "default"))
    if role not in {"assistant_primary","assistant_secondary"} and entry["background_reasoning_effort"] != "default":
        raise InvalidRequest("独立后台思考设置仅用于聊天连接；后台专用模型请直接调整思考设置")
    if role in {"embedding", "reranker"} and (entry["reasoning_effort"] != "default" or entry["background_reasoning_effort"] != "default"):
        raise InvalidRequest("向量与精排角色不使用思考设置")
    # 精排协议：只有 reranker 角色有这个字段；未传/传 null 时保留旧值
    # （默认 chat）。null 表示"这一项不动"，不表示"清除"——协议没有"空"
    # 这种状态，清除它就是非法值。
    if role == "reranker":
        protocol = str(old.get("protocol") or "chat")
        raw = payload.get("protocol")
        if raw is not None:
            value = str(raw).strip().lower()
            if value not in {"chat", "api"}:
                raise InvalidRequest("精排协议只能是 chat 或 api")
            protocol = value
        entry["protocol"] = protocol
    if model_context_tokens is not None:
        entry["model_context_tokens"] = model_context_tokens
    if threshold is not None:
        entry["threshold"] = threshold
    # 窗口核验（阶段三 0b）：解析结果来源随档案持久化；窗口未知时不再
    # 拒绝保存——记日志，返回值带提示，界面显示「未能获取模型窗口，
    # 已按硬墙值处理」。
    wall_notice, window_source = validate_provider_wall(entry, role)
    entry["window_source"] = window_source
    all_profiles[role] = entry
    _write_private(_path(settings), all_profiles)
    if base_url and api_key:
        model_presets.upsert_preset(settings, base_url, api_key)
    chatgpt_connections.deactivate(settings, role)
    result = next(item for item in list_profiles(settings) if item["role"] == role)
    if wall_notice is not None:
        result["window_notice"] = wall_notice["message"]
    return result


def list_available_models(settings: Settings, role: str) -> list[str]:
    """从已保存的 OpenAI 兼容配置读取模型 ID；绝不返回或记录凭证。"""
    if role not in ROLE_TITLES:
        raise InvalidRequest("未知模型角色")
    profile = _read(settings).get(role, {})
    if profile.get("provider") == chatgpt_connections.PROVIDER:
        return [item["id"] for item in chatgpt_auth.list_models(chatgpt_connections.root(settings), profile["account_id"])]
    base_url = str(profile.get("base_url") or "").strip().rstrip("/")
    if not base_url:
        raise InvalidRequest("请先保存接口地址")
    parsed = urlparse(base_url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise InvalidRequest("已保存的接口地址无效")
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise InvalidRequest("已保存的接口地址无效")
    if parsed.scheme != "https" and parsed.hostname not in {"localhost", "127.0.0.1", "::1"}:
        raise InvalidRequest("非本机模型服务必须使用 HTTPS")

    path = parsed.path.rstrip("/")
    if path.endswith("/chat/completions"):
        path = path[: -len("/chat/completions")]
    if not path.endswith("/models"):
        path += "/models"
    endpoint = parsed._replace(path=path).geturl()
    headers = {"Accept": "application/json"}
    api_key = str(profile.get("api_key") or "")
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    request = urllib.request.Request(endpoint, headers=headers, method="GET")

    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, response_headers, new_url):
            return None

    try:
        opener = urllib.request.build_opener(_NoRedirect)
        with opener.open(request, timeout=20) as response:
            data = json.loads(response.read(1_000_001).decode("utf-8"))
    except urllib.error.HTTPError as exc:
        # Do not include upstream response bodies: they may echo request details.
        raise UpstreamFailure("获取模型列表失败", detail={"provider_status": exc.code}) from None
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise UpstreamFailure("无法连接模型服务或请求超时") from exc
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise UpstreamFailure("模型服务返回了无效的模型列表") from exc

    if not isinstance(data, dict) or not isinstance(data.get("data"), list):
        raise UpstreamFailure("模型服务返回了不支持的模型列表格式")
    models: list[str] = []
    seen: set[str] = set()
    for item in data["data"]:
        if not isinstance(item, dict):
            continue
        model_id = item.get("id")
        if isinstance(model_id, str) and model_id.strip():
            model_id = model_id.strip()
        if isinstance(model_id, str) and model_id and model_id not in seen:
            seen.add(model_id)
            models.append(model_id)
        if len(models) >= 500:
            break
    return models


def _write_private(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=".model_profiles.", dir=path.parent)
    temp_path = Path(temp_name)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(value, handle, ensure_ascii=False, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, path)
        os.chmod(path, 0o600)
    except BaseException:
        try:
            os.close(fd)
        except OSError:
            pass
        temp_path.unlink(missing_ok=True)
        raise


def get_chat_profile(settings: Settings, role: str = "assistant_primary") -> dict[str, Any]:
    profile = _read(settings).get(role, {})
    if not profile.get("model") or not profile.get("base_url"):
        title = ROLE_TITLES.get(role, role)
        raise InvalidRequest(f"{title}尚未配置", detail={"role": role})
    result: dict[str, Any] = {key: str(profile.get(key) or "") for key in ("base_url", "model", "api_key")}
    if profile.get("provider") == chatgpt_connections.PROVIDER:
        result.update(provider=chatgpt_connections.PROVIDER, account_id=profile["account_id"],
                      _chatgpt_root=str(chatgpt_connections.root(settings)))
    result["reasoning_effort"] = profile.get("reasoning_effort") or "default"
    result.update(model_sampling.request_options(profile))
    result["background_reasoning_effort"] = profile.get("background_reasoning_effort") or "default"
    result["_role"] = role
    result["max_input_tokens"], result["hard_input_tokens"] = validate_token_limits(profile, retain=role in {"assistant_primary", "assistant_secondary"})
    # 可选阈值随档案透传（目前仅 reranker 消费）：换模型时阈值一起换，
    # 不让旧模型的校准分数套在新模型头上。缺配/无效则不出现该键。
    threshold = _normalized_threshold(profile)
    if threshold is not None:
        result["threshold"] = threshold
    # 精排协议（目前仅 reranker 消费）：``chat`` 让聊天模型打分，``api`` 调
    # 专用 rerank 接口。它是"这个模型怎么调"的一部分，随档案走。
    protocol = _normalized_protocol(profile)
    if protocol != "chat":
        result["protocol"] = protocol
    return result


def _normalized_protocol(profile: dict[str, Any]) -> str:
    value = str(profile.get("protocol") or "chat").strip().lower()
    return value if value in {"chat", "api"} else "chat"


def list_api_presets(settings: Settings) -> list[dict[str, Any]]:
    return model_presets.list_presets(settings, seed_profiles=_read_api(settings))


def delete_api_preset(settings: Settings, preset_id: str) -> dict[str, Any]:
    return model_presets.delete_preset(settings, preset_id)
