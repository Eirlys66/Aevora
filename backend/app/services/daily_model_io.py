"""日常模型同步请求、DSML 兼容与共享 HTTP 接收确认上下文。"""
from __future__ import annotations

import asyncio
from contextvars import ContextVar
from threading import Event
import json
import logging
import re
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from typing import Any

from ..ids import new_id
from . import token_count

log = logging.getLogger("aevora.daily")

_TOOL_SUPPORT_CACHE: dict[tuple[str, str], bool] = {}


# Each HTTP request owns its receipt; a cancelled legacy thread cannot confirm
# a later request. to_thread propagates this ContextVar without sharing SQLite.
_MODEL_HTTP_RECEIPT: ContextVar[Event | None] = ContextVar("model_http_receipt", default=None)


# 模型返回的 tool_call 形态非法时的固定文案。最外层失败兜底会重写异常消息，
# 只有这一条要原样透出：它是可诊断的上游格式问题，不是"模型服务不可用"。
INVALID_TOOL_CALL_MESSAGE = "模型返回的工具调用缺少有效 ID"


_TOOL_COMPAT_EXCLUDED = (
    "context_length_exceeded",
    "context length",
    "maximum context",
    "too many tokens",
    "token limit",
    "prompt is too long",
    "input is too long",
    "invalid schema",
    "json schema",
    "function.parameters",
    "tools[",
    "schema validation",
    "invalid_api_key",
    "insufficient_quota",
    "quota exceeded",
    "rate_limit",
    "model_not_found",
    "model not found",
    "does not exist",
)

_TOOL_SUBJECT_TOKENS = (
    "tool_choice",
    "tool_calls",
    "tools",
    "function_call",
    "function calling",
    "tool use",
    "tool calling",
)

_TOOL_UNSUPPORTED_SIGNALS = (
    "not supported",
    "unsupported",
    "does not support",
    "doesn't support",
    "not allowed",
    "unrecognized",
    "unknown parameter",
    "unknown field",
    "extra inputs are not permitted",
    "not available",
    "not enabled",
    "cannot be used",
    "no endpoints found",
    "not implemented",
)


def is_tool_compat_error(status_code: int, error_text: str) -> bool:
    """仅当上游 HTTP 400/404/422 明确拒绝工具能力、tools 参数或 tool_choice 选项时返回 True。

    优先解析结构化错误字段（code/type/param/message），明确排除上下文超限、
    参数 schema 错误、认证/额度/模型不存在等普通请求失败，禁止仅凭关键词误判。
    """
    if status_code not in {400, 404, 422}:
        return False
    raw = str(error_text or "")
    lowered = raw.lower()

    code = ""
    err_type = ""
    param = ""
    msg = lowered
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError):
        parsed = None
    if isinstance(parsed, dict):
        err_obj = parsed.get("error") if isinstance(parsed.get("error"), dict) else parsed
        code = str(err_obj.get("code") or "").lower()
        err_type = str(err_obj.get("type") or "").lower()
        param = str(err_obj.get("param") or "").lower()
        if isinstance(err_obj.get("message"), str):
            msg = err_obj["message"].lower()
        elif isinstance(parsed.get("detail"), str):
            msg = parsed["detail"].lower()

    combined = f"{code} {err_type} {param} {msg} {lowered}"
    if any(exc in combined for exc in _TOOL_COMPAT_EXCLUDED):
        return False

    has_tool_subject = (
        param in {"tool_choice", "tools", "tool_calls", "function_call", "functions"}
        or any(tok in f"{code} {msg} {lowered}" for tok in _TOOL_SUBJECT_TOKENS)
    )
    if not has_tool_subject:
        return False

    if any(sig in f"{code} {msg} {lowered}" for sig in _TOOL_UNSUPPORTED_SIGNALS):
        return True
    if ("tool_choice" in param or "tool_choice" in msg) and "invalid value" in msg:
        return True
    return False


class ToolCallsUnsupported(Exception):
    def __init__(self, status_code: int) -> None:
        self.status_code = status_code


def _dump_wake_payload(request_payload: dict[str, Any], profile: dict[str, Any], base: str) -> None:
    """唤醒回合（``_autonomous_wake``）发出前把请求快照落盘，供失败后离线复现。

    由 ``AEVORA_WAKE_PAYLOAD_DIR`` 门控，未设置时不产生任何文件。载荷不含
    鉴权头；目录不存在时惰性创建，写失败只记日志不影响本次请求。
    """
    import os

    directory = os.environ.get("AEVORA_WAKE_PAYLOAD_DIR")
    if not directory or not profile.get("_autonomous_wake"):
        return
    try:
        os.makedirs(directory, exist_ok=True)
        turn_id = str(profile.get("_turn_id") or "unknown")
        path = os.path.join(directory, f"wake-payload-{turn_id}.json")
        with open(path, "w", encoding="utf-8") as fh:
            json.dump({"endpoint": base + "/chat/completions", "model": profile.get("model"),
                       "payload": request_payload}, fh, ensure_ascii=False)
    except (OSError, TypeError, ValueError):
        log.warning("唤醒请求快照落盘失败，本次请求继续")


def _request_model(
    profile: dict[str, str],
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]] | None = None,
    *,
    tool_choice: str | None = None,
) -> dict[str, Any]:
    if profile.get("provider") == "chatgpt_subscription":
        from .chatgpt_model import request as subscription_request
        receipt = _MODEL_HTTP_RECEIPT.get()
        kw = {'on_accepted': receipt.set if receipt else None}
        if tool_choice is not None:
            kw['tool_choice'] = tool_choice
        return asyncio.run(subscription_request(profile, messages, tools, **kw))
    messages = [{k: v for k, v in row.items() if not k.startswith(("_response_", "_cache_"))} for row in messages]
    base = profile["base_url"].rstrip("/")
    endpoint = base if base.endswith("/chat/completions") else base + "/chat/completions"
    request_payload: dict[str, Any] = {"model": profile["model"], "messages": messages, "stream": False,
        "max_tokens": int(profile.get("_output_tokens") or 16000)}
    if tools:
        request_payload.update({"tools": tools, "tool_choice": tool_choice or "auto"})
    from . import model_reasoning, model_sampling
    request_payload.update(model_reasoning.request_options(profile))
    request_payload.update(model_sampling.request_options(profile))
    payload = json.dumps(request_payload).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    if profile.get("api_key"):
        headers["Authorization"] = f"Bearer {profile['api_key']}"
    _dump_wake_payload(request_payload, profile, base)
    request = urllib.request.Request(endpoint, data=payload, method="POST", headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=90) as response:
            receipt = _MODEL_HTTP_RECEIPT.get()
            if receipt is not None:
                receipt.set()
            data = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read(8192).decode('utf-8', errors='replace')
        # 上游错误体之前只用来匹配关键词就被丢弃，失败时只剩一句状态码，没法
        # 区分网关抖动和请求被拒。把状态码、请求 ID 与错误体记进日志再走分派。
        request_id = exc.headers.get("x-request-id") or exc.headers.get("X-Request-Id") or ""
        log.warning("模型请求被拒 HTTP %s model=%s request_id=%s body=%s",
                    exc.code, profile.get("model"), request_id, body[:2000])
        error = body.lower()
        if exc.code in {400, 422} and 'temperature' in request_payload and 'temperature' in error:
            raise model_sampling.TemperatureRejected() from None
        if exc.code in {400,422} and profile.get('reasoning_effort','default')!='default':
            if 'reasoning_effort' in error or 'thinking' in error:
                raise RuntimeError('模型接口拒绝当前思考设置，请在模型配置中选择“跟随平台”或接口支持的档位') from None
        if tools and exc.code in {400, 404, 422}:
            if tool_choice != "none" or is_tool_compat_error(exc.code, error):
                raise ToolCallsUnsupported(exc.code) from None
        raise RuntimeError(f"模型服务返回 HTTP {exc.code}") from None
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise RuntimeError("无法连接模型服务或请求超时") from exc
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise RuntimeError("模型服务返回了无效响应") from exc
    try:
        message = data["choices"][0]["message"]
    except (KeyError, IndexError, TypeError):
        log.warning("模型响应缺少 assistant 消息 model=%s response=%s",
                    profile.get("model"), json.dumps(data, ensure_ascii=False)[:2000])
        raise RuntimeError("模型服务响应缺少 assistant 消息") from None
    if not isinstance(message, dict):
        raise RuntimeError("模型服务返回了无效 assistant 消息")
    usage = data.get("usage") or {}
    if isinstance(usage, dict):
        try:
            token_count.calibrate(messages, tools, usage.get("prompt_tokens"))
        except OSError:
            log.warning("token 校准值无法持久化；本次响应仍正常返回")
    tool_calls = message.get("tool_calls") or []
    content = message.get("content")
    if not isinstance(tool_calls, list):
        raise RuntimeError("模型服务返回了无效工具调用")
    if not tool_calls and isinstance(content, str) and "<｜｜DSML｜｜" in content:
        if tools is None:
            raise RuntimeError("模型在未启用工具的响应中返回了 DSML 调用")
        content, tool_calls = _parse_dsml_tool_calls(content)
    minimax_stripped = False
    minimax_unparsed_invoke = False
    if isinstance(content, str) and is_minimax_profile(profile):
        content, minimax_stripped, minimax_unparsed_invoke = inspect_minimax_tool_markup(content)
    if tool_calls:
        return {"content": content.strip() if isinstance(content, str) else "", "tool_calls": tool_calls, "usage": usage, "_reasoning_text": model_reasoning.visible_text(message),
            **({"_reasoning_replay": message["reasoning_content"]} if isinstance(message.get("reasoning_content"), str) else {})}
    if minimax_unparsed_invoke:
        raise RuntimeError("模型输出了未解析的工具调用标记")
    if not isinstance(content, str) or not content.strip():
        if minimax_stripped:
            raise RuntimeError("模型输出了未解析的工具调用标记")
        log.warning("模型返回空正文 model=%s reasoning_len=%s finish=%s", profile.get("model"),
                    len(message.get("reasoning_content") or ""), data.get("choices", [{}])[0].get("finish_reason"))
        if data["choices"][0].get("finish_reason") == "stop" and model_reasoning.visible_text(message).strip():
            from .chat_model_stream import ReasoningOnly
            raise ReasoningOnly(model_reasoning.visible_text(message))
        raise RuntimeError("模型服务返回空正文")
    return {"content": content.strip(), "tool_calls": [], "usage": usage, "_reasoning_text": model_reasoning.visible_text(message)}


_DSML_TAG = "<｜｜DSML｜｜"
MINIMAX_TOOL_MARKERS = ("]<]minimax[>[", "<minimax:tool_call>", "</minimax:tool_call>")
_MINIMAX_TOOL_BLOCK_RE = re.compile(
    r"<minimax:tool_call>.*?(?:</minimax:tool_call>|$)"
    r"|\]<\]minimax\[>\[.*?(?:</invoke>(?:\s*</(?:minimax:tool_call|tool_call)>)?|</(?:minimax:tool_call|tool_call)>|$)"
    r"|</minimax:tool_call>",
    flags=re.DOTALL | re.IGNORECASE,
)
_MINIMAX_INVOKE_HINT_RE = re.compile(
    r"<minimax:tool_call>|<invoke\b|<tool_name>|<parameter\b",
    flags=re.IGNORECASE,
)
_FENCE_OPEN_RE = re.compile(r"^[ \t]{0,3}(`{3,}|~{3,})")
_INLINE_CODE_RE = re.compile(r"(`+)(?:(?!\1)[^\n])+\1")


def is_minimax_profile(profile: dict[str, Any] | None) -> bool:
    if not isinstance(profile, dict):
        return False
    model = str(profile.get("model") or "").lower()
    base = str(profile.get("base_url") or "").lower()
    return "minimax" in model or "minimax" in base


def _split_markdown_code(text: str) -> list[tuple[bool, str]]:
    """Split text into (is_code, chunk) segments preserving fenced and inline code."""
    segments: list[tuple[bool, str]] = []
    fence_char = ""
    fence_len = 0
    plain_lines: list[str] = []
    code_lines: list[str] = []

    def flush_plain() -> None:
        if not plain_lines:
            return
        block = "".join(plain_lines)
        plain_lines.clear()
        pos = 0
        for m in _INLINE_CODE_RE.finditer(block):
            if m.start() > pos:
                segments.append((False, block[pos:m.start()]))
            segments.append((True, m.group(0)))
            pos = m.end()
        if pos < len(block):
            segments.append((False, block[pos:]))

    for line in text.splitlines(keepends=True):
        if fence_char:
            code_lines.append(line)
            stripped_line = line.lstrip(" \t")
            if stripped_line.startswith(fence_char * fence_len):
                rest = stripped_line.lstrip(fence_char).strip()
                if not rest:
                    segments.append((True, "".join(code_lines)))
                    code_lines.clear()
                    fence_char = ""
                    fence_len = 0
            continue
        m = _FENCE_OPEN_RE.match(line)
        if m:
            flush_plain()
            fence = m.group(1)
            fence_char = fence[0]
            fence_len = len(fence)
            code_lines.append(line)
        else:
            plain_lines.append(line)

    if code_lines:
        segments.append((True, "".join(code_lines)))
    flush_plain()
    return segments


def inspect_minimax_tool_markup(content: str) -> tuple[str, bool, bool]:
    """Strip leaked MiniMax native XML tool-call markup outside Markdown code blocks.

    Returns (cleaned_content, stripped, has_unparsed_invoke).
    """
    if not content:
        return content, False, False
    lower = content.lower()
    if not any(marker in lower for marker in MINIMAX_TOOL_MARKERS):
        return content, False, False
    out: list[str] = []
    stripped = False
    has_unparsed_invoke = False
    for is_code, chunk in _split_markdown_code(content):
        if is_code:
            out.append(chunk)
            continue
        def _replace(match: re.Match[str]) -> str:
            nonlocal stripped, has_unparsed_invoke
            stripped = True
            if _MINIMAX_INVOKE_HINT_RE.search(match.group(0)):
                has_unparsed_invoke = True
            return ""
        out.append(_MINIMAX_TOOL_BLOCK_RE.sub(_replace, chunk))
    if not stripped:
        return content, False, False
    return "".join(out).strip(), True, has_unparsed_invoke


def strip_minimax_tool_markup(content: str) -> tuple[str, bool]:
    """Strip leaked MiniMax native XML tool-call control markup outside Markdown code."""
    cleaned, stripped, _ = inspect_minimax_tool_markup(content)
    return cleaned, stripped


def _dsml_value(element: ET.Element) -> Any:
    children = list(element)
    raw_text = (element.text or "").strip()
    if element.attrib.get("string", "false").lower() == "true":
        return "".join(element.itertext())
    if raw_text:
        try:
            return json.loads(raw_text)
        except json.JSONDecodeError:
            return raw_text
    if not children:
        return ""
    if all(child.tag == "item" for child in children):
        return [_dsml_value(child) for child in children]
    parameters = [child for child in children if child.tag == "parameter"]
    if len(parameters) == len(children):
        result: dict[str, Any] = {}
        for child in parameters:
            name = child.attrib.get("name")
            if not name or name in result:
                raise ValueError("DSML 参数缺少名称或名称重复")
            result[name] = _dsml_value(child)
        return result
    raise ValueError("DSML 参数包含不支持的结构")


def _parse_dsml_tool_calls(content: str) -> tuple[str, list[dict[str, Any]]]:
    """将模型以 DSML 文本返回的工具调用转换为兼容的结构化调用。

    有些 OpenAI 兼容服务把工具调用标记放进 assistant.content，而不是
    choices[].message.tool_calls。只接受这里注册并由后续 dispatcher 校验的
    invoke/parameter 结构；坏格式不作为普通聊天内容展示。
    """
    normalized = content
    replacements = {
        f"{_DSML_TAG} calls>": "<calls>",
        f"{_DSML_TAG} invoke ": "<invoke ",
        f"{_DSML_TAG} parameter ": "<parameter ",
        "</｜｜DSML｜｜ calls>": "</calls>",
        "</｜｜DSML｜｜ invoke>": "</invoke>",
        "</｜｜DSML｜｜ parameter>": "</parameter>",
    }
    for source, target in replacements.items():
        normalized = normalized.replace(source, target)

    match = re.search(r"<calls>.*?</calls>", normalized, flags=re.DOTALL)
    if match is None:
        raise RuntimeError("模型服务返回了无法解析的 DSML 工具调用")
    try:
        root = ET.fromstring(match.group(0))
    except ET.ParseError as exc:
        raise RuntimeError("模型服务返回了无效的 DSML 工具调用") from exc
    if root.tag != "calls" or not list(root):
        raise RuntimeError("模型服务返回了空的 DSML 工具调用")

    calls: list[dict[str, Any]] = []
    for invoke in root:
        if invoke.tag != "invoke":
            raise RuntimeError("模型服务返回了不支持的 DSML 调用结构")
        name = invoke.attrib.get("name", "")
        if not name or len(name) > 80:
            raise RuntimeError("模型服务返回的 DSML 工具名称无效")
        arguments: dict[str, Any] = {}
        for parameter in invoke:
            if parameter.tag != "parameter":
                raise RuntimeError("模型服务返回了不支持的 DSML 参数结构")
            parameter_name = parameter.attrib.get("name")
            if not parameter_name or parameter_name in arguments:
                raise RuntimeError("模型服务返回了缺少名称或重复的 DSML 参数")
            arguments[parameter_name] = _dsml_value(parameter)
        calls.append({
            "id": new_id("call"),
            "type": "function",
            "function": {"name": name, "arguments": json.dumps(arguments, ensure_ascii=False)},
        })

    remaining = normalized[:match.start()] + normalized[match.end():]
    if _DSML_TAG in remaining:
        raise RuntimeError("模型服务在 DSML 工具调用之外返回了未处理标记")
    return remaining.strip(), calls
