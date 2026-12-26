"""Official ChatGPT-plan Responses transport, separate from API-key transport."""
from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import secrets
import logging
from pathlib import Path

import httpx

from .. import chatgpt_auth
from . import token_count, model_reasoning
from .chat_model_stream import _lines, MAX_FRAME

log = logging.getLogger("aevora.chatgpt")

NAMESPACE = "aevora"


def _scope(profile):
    return str(profile["account_id"]) + ":" + str(profile["model"])


def _content(content, role):
    if isinstance(content, str):
        return content
    if content is None:
        return ""
    if not isinstance(content, list):
        raise chatgpt_auth.ChatGPTError("消息包含此订阅连接不支持的内容。")
    result = []
    for part in content:
        kind = part.get("type") if isinstance(part, dict) else None
        if kind == "text":
            result.append({"type": "input_text" if role != "assistant" else "output_text", "text": str(part.get("text") or "")})
        elif kind == "image_url" and role == "user":
            image = part.get("image_url") or {}
            result.append({"type": "input_image", "image_url": image.get("url"), "detail": image.get("detail", "auto")})
        elif kind == "file" and role == "user":
            file = part.get("file") or {}
            if not file.get("file_data"):
                raise chatgpt_auth.ChatGPTError("此订阅连接需要直接传入文件内容。")
            result.append({"type": "input_file", "filename": file.get("filename", "attachment"), "file_data": file["file_data"]})
        else:
            raise chatgpt_auth.ChatGPTError("此订阅连接暂不支持该附件类型。")
    return result


def replay_items(items: list) -> list:
    """Whitelist replayable response fields; never display internal reasoning."""
    result = []
    for item in items:
        kind = item.get("type") if isinstance(item, dict) else None
        if kind == "reasoning":
            if item.get("encrypted_content"):
                result.append({k: copy.deepcopy(item[k]) for k in ("type", "id", "summary", "encrypted_content") if k in item})
        elif kind == "function_call":
            result.append({k: copy.deepcopy(item[k]) for k in ("type", "id", "call_id", "name", "namespace", "arguments", "status") if k in item})
        elif kind == "message" and item.get("role") == "assistant":
            result.append({k: copy.deepcopy(item[k]) for k in ("type", "id", "role", "content", "phase", "status") if k in item})
        elif kind is not None:
            raise chatgpt_auth.ChatGPTError("ChatGPT 返回了尚不支持的输出类型。")
    return result


def request_payload(profile, messages, tools=None, *, tool_choice=None):
    inputs = []
    for message in messages:
        role = message.get("role")
        if role == "tool":
            inputs.append({"type": "function_call_output", "call_id": message["tool_call_id"], "output": str(message.get("content") or "")})
            continue
        if role == "assistant" and message.get("_response_scope") == _scope(profile) and message.get("_response_items"):
            inputs.extend(replay_items(message["_response_items"]))
            continue
        if role not in {"system", "developer", "user", "assistant"}:
            raise chatgpt_auth.ChatGPTError("消息角色不受此订阅连接支持。")
        content = _content(message.get("content"), role)
        if content or not message.get("tool_calls"):
            inputs.append({"role": "developer" if role == "system" else role, "content": content})
        for call in message.get("tool_calls") or []:
            fn = call.get("function") or {}
            inputs.append({"type": "function_call", "call_id": call["id"], "name": fn["name"],
                           "namespace": NAMESPACE, "arguments": fn["arguments"]})
    payload = {"model": profile["model"], "input": inputs, "store": False, "stream": True}
    payload.update(model_reasoning.request_options(profile, responses=True))
    if len(model_reasoning.options(profile)) > 1:
        payload.setdefault("reasoning", {})["summary"] = "auto"
    if tools:
        definitions = []
        for tool in tools:
            if tool.get("type") != "function" or not isinstance(tool.get("function"), dict):
                raise chatgpt_auth.ChatGPTError("此订阅连接仅支持 Aevora 的函数工具。")
            fn = tool["function"]
            definitions.append({"type": "function", "name": fn["name"], "description": fn.get("description", ""),
                                "parameters": fn.get("parameters", {}), "strict": False})
        payload["tools"] = [{"type": "namespace", "name": NAMESPACE, "description": "Aevora 已提供并授权的工具", "tools": definitions}]
        if tool_choice is not None:
            payload["tool_choice"] = tool_choice
    return payload


# Opaque, process-local comparison tags. Never send them to the provider.
_CACHE_SALT = secrets.token_bytes(32)


def _cache_diagnostic(payload, usage):
    def tag(value):
        raw = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()
        return hashlib.blake2b(raw, key=_CACHE_SALT, digest_size=10).hexdigest()

    details = usage.get("input_tokens_details")
    if details is None or isinstance(details, dict) and "cached_tokens" not in details:
        state = "unreported"
    else:
        count = details.get("cached_tokens") if isinstance(details, dict) else None
        total = usage.get("input_tokens")
        if type(count) is not int or count < 0 or (type(total) is int and count > total):
            state = "invalid"
        else:
            state = "hit" if count else "miss"
    inputs = payload["input"]
    first = inputs[0] if inputs and inputs[0].get("role") == "developer" else None
    tools = payload.get("tools", [])
    return {
        "state": state, "process_tag": tag("process"),
        "first_developer_tag": tag(first) if first else None,
        "tools_tag": tag(tools), "tool_count": sum(len(t["tools"]) for t in tools),
        "input_items": len(inputs), "tool_outputs": sum(
            item.get("type") == "function_call_output" for item in inputs
        ),
        "has_cache_key": "prompt_cache_key" in payload,
    }


def _result(response, profile, tools):
    if response.get("status") != "completed" or not isinstance(response.get("output"), list):
        raise chatgpt_auth.ChatGPTError("ChatGPT 回复未完整结束，草稿已保留。", "chatgpt_incomplete")
    text, calls, seen = [], [], set()
    allowed = {tool["function"]["name"] for tool in tools or []}
    for item in response["output"]:
        if item.get("type") == "message":
            for part in item.get("content") or []:
                if part.get("type") == "output_text":
                    text.append(str(part.get("text") or ""))
                elif part.get("type") == "refusal":
                    text.append(str(part.get("refusal") or ""))
        elif item.get("type") == "function_call":
            call_id, name, arguments = item.get("call_id"), item.get("name"), item.get("arguments")
            if not isinstance(call_id, str) or not call_id or call_id in seen or name not in allowed or item.get("namespace", NAMESPACE) != NAMESPACE:
                raise chatgpt_auth.ChatGPTError("ChatGPT 返回了无效或未提供的工具调用。")
            try:
                args = json.loads(arguments)
                if not isinstance(args, dict):
                    raise ValueError()
            except (ValueError, TypeError):
                raise chatgpt_auth.ChatGPTError("ChatGPT 工具参数未完整接收。") from None
            seen.add(call_id)
            calls.append({"id": call_id, "type": "function", "function": {"name": name, "arguments": arguments}})
    content = "\n".join(text).strip()
    if not content and not calls:
        raise chatgpt_auth.ChatGPTError("ChatGPT 未返回可显示的回复。")
    usage = response.get("usage") or {}
    normalized_usage = {"prompt_tokens": usage.get("input_tokens"), "completion_tokens": usage.get("output_tokens"), "total_tokens": usage.get("total_tokens"),
                        "prompt_tokens_details": usage.get("input_tokens_details")}
    summaries = "\n".join(str(p.get("text") or "") for item in response["output"] if item.get("type") == "reasoning" for p in item.get("summary") or [] if p.get("type") == "summary_text")
    return {"content": content, "tool_calls": calls, "usage": normalized_usage, "_reasoning_text": summaries,
            "_response_items": replay_items(response["output"]), "_response_scope": _scope(profile)}


async def request(profile, messages, tools=None, writer=None, *, on_accepted=None, tool_choice=None):
    payload = request_payload(profile, messages, tools, tool_choice=tool_choice)
    token = await asyncio.to_thread(chatgpt_auth.access_token, Path(profile["_chatgpt_root"]), profile["account_id"])
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(90, connect=15), follow_redirects=False) as client:
            async with client.stream("POST", chatgpt_auth.RESOURCE + "/responses", json=payload,
                                     headers={"Authorization": "Bearer " + token, "Content-Type": "application/json",
                                              "Accept": "text/event-stream"}) as response:
                if not 200 <= response.status_code < 300:
                    raw = bytearray()
                    async for chunk in response.aiter_bytes():
                        raw.extend(chunk[:8192 - len(raw)])
                        if len(raw) >= 8192:
                            break
                    try:
                        data = json.loads(raw)
                    except ValueError:
                        data = None
                    if tools and tool_choice == "none" and response.status_code in {400, 404, 422}:
                        from . import daily_model_io
                        if daily_model_io.is_tool_compat_error(response.status_code, raw.decode(errors="replace")):
                            raise daily_model_io.ToolCallsUnsupported(response.status_code)
                    raise chatgpt_auth.upstream_error(response.status_code, data, response.headers.get("x-request-id"))
                if on_accepted is not None:
                    on_accepted()
                content_type = response.headers.get("content-type", "").strip().lower()
                # Some direct-route responses omit Content-Type. Accept only a
                # verified SSE body in that case; explicit other media still fail.
                if content_type and "text/event-stream" not in content_type:
                    raise chatgpt_auth.ChatGPTError("ChatGPT 未返回要求的流式响应。")
                if not content_type:
                    log.info("ChatGPT 订阅响应缺少 Content-Type，继续校验 SSE 正文（HTTP %s）", response.status_code)
                frame, size, terminal, streamed = [], 0, None, ""
                async for line in _lines(response):
                    if not content_type and line and not line.startswith((":", "data:", "event:", "id:", "retry:")):
                        raise chatgpt_auth.ChatGPTError("ChatGPT 未返回有效的流式数据。", "chatgpt_invalid_stream")
                    if line.startswith(":"):
                        continue
                    if line:
                        size += len(line.encode())
                        if size > MAX_FRAME:
                            raise chatgpt_auth.ChatGPTError("ChatGPT 流式数据超出上限。")
                        if line.startswith("data:"):
                            frame.append(line[5:].lstrip())
                        continue
                    if not frame:
                        size = 0
                        continue
                    raw = "\n".join(frame)
                    frame, size = [], 0
                    if raw == "[DONE]":
                        break
                    try:
                        event = json.loads(raw)
                    except ValueError:
                        raise chatgpt_auth.ChatGPTError("ChatGPT 流式数据格式无效。") from None
                    if not isinstance(event, dict):
                        raise chatgpt_auth.ChatGPTError("ChatGPT 流式数据格式无效。")
                    kind = event.get("type")
                    if kind in {"response.failed", "error"}:
                        error_data = event.get("response", event if event.get("error") else {"error": event})
                        raise chatgpt_auth.upstream_error(502, error_data, response.headers.get("x-request-id"))
                    if kind == "response.incomplete":
                        raise chatgpt_auth.ChatGPTError("ChatGPT 回复未完整结束，草稿已保留。", "chatgpt_incomplete")
                    if kind == "response.reasoning_summary_text.delta" and writer:
                        delta = event.get("delta")
                        if isinstance(delta, str):
                            writer.thinking(delta)
                    if kind in {"response.output_text.delta", "response.refusal.delta"}:
                        delta = event.get("delta")
                        if not isinstance(delta, str):
                            raise chatgpt_auth.ChatGPTError("ChatGPT 返回了无效正文增量。")
                        streamed += delta
                        if writer:
                            writer.text(delta)
                    if kind == "response.completed":
                        terminal = event.get("response")
                        break
                if not isinstance(terminal, dict):
                    raise chatgpt_auth.ChatGPTError("ChatGPT 连接中断，未确认回复完成，草稿已保留。", "chatgpt_stream_interrupted")
                result = _result(terminal, profile, tools)
                try:
                    result["_chatgpt_cache"] = _cache_diagnostic(payload, terminal.get("usage") or {})
                except Exception:
                    log.warning("ChatGPT cache diagnostics unavailable")
                if writer and not streamed and result["content"]:
                    writer.text(result["content"])
    except httpx.HTTPError:
        raise chatgpt_auth.ChatGPTError("无法连接 ChatGPT 或等待回复超时，草稿已保留。", "chatgpt_network_error") from None
    try:
        token_count.calibrate(messages, tools, result["usage"].get("prompt_tokens"))
    except OSError:
        pass
    return result
