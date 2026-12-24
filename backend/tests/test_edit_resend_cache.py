"""A1: Edit-resend request structure preservation (tools + tool_choice='none') and hard execution guard."""
from __future__ import annotations

import pytest

import json
import httpx

from app.services import chatgpt_model, daily_chat_context, daily_model_io, daily_tool_loop
from test_daily_message_actions import action, page, response, send
from test_daily_stream import setup, transport  # noqa: F401


def test_chatgpt_request_payload_sets_tool_choice_only_when_explicit():
    profile = {"model": "gpt-5.4", "provider": "chatgpt_subscription", "account_id": "acc1"}
    messages = [{"role": "system", "content": "sys"}, {"role": "user", "content": "hi"}]
    tools = [{"type": "function", "function": {"name": "list_memories", "description": "d", "parameters": {"type": "object"}}}]

    normal = chatgpt_model.request_payload(profile, messages, tools)
    assert "tools" in normal
    assert "tool_choice" not in normal

    replacement = chatgpt_model.request_payload(profile, messages, tools, tool_choice="none")
    assert replacement["tools"] == normal["tools"]
    assert replacement["tool_choice"] == "none"


def test_edit_resend_preserves_tools_and_prefix_with_tool_choice_none(client, setup, transport):
    conv_id = setup
    calls: list[dict] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        calls.append(body)
        return response(f"reply-{len(calls)}")

    transport(handler)
    send(client, conv_id, "第一轮问题", "edit-cache-k1")
    send(client, conv_id, "第二轮原始问题", "edit-cache-k2")
    u2 = [m for m in page(client, conv_id) if m["role"] == "user"][-1]

    send(client, conv_id, "第二轮编辑后问题", "edit-cache-k2-edit", **action(u2, "edit_resend"))
    assert len(calls) == 3

    normal_call = calls[1]
    edit_call = calls[2]

    # 1. Exact same tools list (order, names, descriptions, parameters)
    assert normal_call.get("tools") and len(normal_call["tools"]) > 0
    assert edit_call["tools"] == normal_call["tools"]
    # 2. Normal send uses tool_choice='auto'; edit-resend uses tool_choice='none'
    assert normal_call.get("tool_choice") == "auto"
    assert edit_call.get("tool_choice") == "none"
    # 3. Identical system prompt and earlier history prefix
    assert edit_call["messages"][0] == normal_call["messages"][0]
    prefix_len = len(normal_call["messages"]) - 1
    assert edit_call["messages"][:prefix_len] == normal_call["messages"][:prefix_len]
    # 4. Replacement notice placed immediately before final user message
    assert edit_call["messages"][-2]["role"] == "system"
    assert "重新生成文字回答" in edit_call["messages"][-2]["content"]
    assert edit_call["messages"][-1]["role"] == "user"
    assert "第二轮编辑后问题" in str(edit_call["messages"][-1]["content"])


def test_edit_resend_rejects_model_tool_calls_with_zero_side_effects(client, setup, transport, monkeypatch):
    conv_id = setup
    executed_tools: list[str] = []

    async def boom_execute(self, resp):
        executed_tools.append("executed")
        raise AssertionError("tool execution must never be reached during edit-resend")

    monkeypatch.setattr(daily_tool_loop._MemoryToolRun, "_execute_batch", boom_execute)
    n = {"c": 0}

    def handler(req: httpx.Request) -> httpx.Response:
        n["c"] += 1
        if n["c"] == 1:
            return response("初次正常回答")
        # Model ignores tool_choice='none' and emits a mutating tool call
        return response("", tool_calls=[{
            "id": "call_illegal_1",
            "type": "function",
            "function": {"name": "create_todo", "arguments": '{"title": "illegal"}'},
        }])

    transport(handler)
    send(client, conv_id, "初始消息", "edit-cache-guard-1")
    u1 = [m for m in page(client, conv_id) if m["role"] == "user"][-1]
    send(client, conv_id, "改一下再说", "edit-cache-guard-edit", expected="failed", **action(u1, "edit_resend"))
    # Replacement turn must NOT execute any tool or overwrite original reply
    assert executed_tools == []
    msgs = page(client, conv_id)
    assert msgs[-1]["content"] == "初次正常回答"


def test_edit_resend_falls_back_once_on_tool_unsupported_but_not_on_timeout(client, setup, transport):
    conv_id = setup
    calls: list[dict] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        calls.append({"has_tools": bool(body.get("tools")), "tool_choice": body.get("tool_choice")})
        if len(calls) == 1:
            return response("初次回答")
        if body.get("tools") and body.get("tool_choice") == "none":
            return httpx.Response(400, json={"error": {"message": "tool_choice none is not supported"}})
        return response("降级纯文字重发成功")

    transport(handler)
    send(client, conv_id, "问题一", "edit-cache-fb-1")
    u1 = [m for m in page(client, conv_id) if m["role"] == "user"][-1]
    send(client, conv_id, "问题一改", "edit-cache-fb-edit", **action(u1, "edit_resend"))
    assert len(calls) == 3
    assert calls[1] == {"has_tools": True, "tool_choice": "none"}
    assert calls[2] == {"has_tools": False, "tool_choice": None}
    assert page(client, conv_id)[-1]["content"] == "降级纯文字重发成功"

    # Generic timeout must NOT blindly retry
    timeout_calls: list[dict] = []

    def timeout_handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        timeout_calls.append({"has_tools": bool(body.get("tools")), "tool_choice": body.get("tool_choice")})
        raise httpx.ReadTimeout("upstream timed out")

    transport(timeout_handler)
    u1_now = [m for m in page(client, conv_id) if m["role"] == "user"][-1]
    send(client, conv_id, "问题一再改", "edit-cache-fb-timeout", expected="failed", **action(u1_now, "edit_resend"))
    assert len(timeout_calls) == 1


def test_edit_resend_respects_replacement_keep_tools_opt_out_and_budget_includes_tools(client, setup, transport, settings, monkeypatch):
    conv_id = setup
    budget_tools_seen: list[bool] = []
    orig_assert = daily_chat_context._assert_payload_within_budget

    def spy_budget(profile, messages, tools, **kwargs):
        if kwargs.get("phase") == "replacement":
            budget_tools_seen.append(bool(tools))
        return orig_assert(profile, messages, tools, **kwargs)

    monkeypatch.setattr(daily_chat_context, "_assert_payload_within_budget", spy_budget)
    calls: list[dict] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        calls.append({"has_tools": bool(body.get("tools")), "tool_choice": body.get("tool_choice")})
        return response(f"ok-{len(calls)}")

    transport(handler)
    send(client, conv_id, "初始", "edit-cache-opt-1")
    u1 = [m for m in page(client, conv_id) if m["role"] == "user"][-1]

    # Default (replacement_keep_tools=True): budget check includes tools
    send(client, conv_id, "改1", "edit-cache-opt-e1", **action(u1, "edit_resend"))
    assert budget_tools_seen[-1] is True
    assert calls[-1] == {"has_tools": True, "tool_choice": "none"}

    # Opt-out (replacement_keep_tools=False): falls back to low-input text-only path
    object.__setattr__(settings, "replacement_keep_tools", False)
    try:
        u1_now = [m for m in page(client, conv_id) if m["role"] == "user"][-1]
        send(client, conv_id, "改2", "edit-cache-opt-e2", **action(u1_now, "edit_resend"))
        assert budget_tools_seen[-1] is False
        assert calls[-1] == {"has_tools": False, "tool_choice": None}
    finally:
        object.__setattr__(settings, "replacement_keep_tools", True)


def test_edit_resend_non_streaming_generic_400_no_fallback_but_tool_error_triggers_unsupported(monkeypatch):
    """Item 6 (non-streaming): generic 400/404/422 must NOT raise ToolCallsUnsupported on tool_choice='none'."""
    import io, urllib.error
    from app.services import daily_model_io

    def _raise_http(code: int, body: str):
        def _fake_open(*_a, **_k):
            raise urllib.error.HTTPError("http://test/v1/chat/completions", code, "err", {}, io.BytesIO(body.encode("utf-8")))
        return _fake_open

    profile = {"base_url": "http://test/v1", "api_key": "k", "model": "m", "temperature": 0.7}
    tools = [{"type": "function", "function": {"name": "list_memories", "parameters": {"type": "object"}}}]

    monkeypatch.setattr(daily_model_io.urllib.request, "urlopen", _raise_http(400, '{"error":"context_length_exceeded"}'))
    with pytest.raises(RuntimeError) as exc_info:
        daily_model_io._request_model(profile, [{"role": "user", "content": "hi"}], tools, tool_choice="none")
    assert not isinstance(exc_info.value, daily_model_io.ToolCallsUnsupported)

    monkeypatch.setattr(daily_model_io.urllib.request, "urlopen", _raise_http(400, '{"error":"tool_choice=none is not supported"}'))
    with pytest.raises(daily_model_io.ToolCallsUnsupported):
        daily_model_io._request_model(profile, [{"role": "user", "content": "hi"}], tools, tool_choice="none")


def test_edit_resend_streaming_generic_400_no_fallback_but_tool_error_triggers_unsupported(monkeypatch):
    """Item 6 (streaming): generic 400 must raise ProtocolError, while explicit tool_choice rejection raises ToolCallsUnsupported."""
    import asyncio
    from app.services import chat_model_stream, daily_model_io

    class _FakeResp:
        def __init__(self, code: int, body: bytes):
            self.status_code = code
            self.headers = {}
            self._body = body
        async def __aenter__(self):
            return self
        async def __aexit__(self, *_a):
            return False
        async def aiter_bytes(self):
            yield self._body

    class _FakeClient:
        def __init__(self, code: int, body: bytes):
            self._code, self._body = code, body
        async def __aenter__(self):
            return self
        async def __aexit__(self, *_a):
            return False
        def stream(self, *_a, **_k):
            return _FakeResp(self._code, self._body)

    class _Writer:
        def emit(self, *_a, **_k): pass

    profile = {"base_url": "http://test/v1", "api_key": "k", "model": "m", "temperature": 0.7}
    tools = [{"type": "function", "function": {"name": "list_memories", "parameters": {"type": "object"}}}]

    monkeypatch.setattr(chat_model_stream.httpx, "AsyncClient", lambda **_k: _FakeClient(400, b'{"error":"bad prompt"}'))
    with pytest.raises(chat_model_stream.ProtocolError):
        asyncio.run(chat_model_stream.request(
            profile, [{"role": "user", "content": "hi"}], tools, _Writer(),
            daily_model_io._parse_dsml_tool_calls, daily_model_io.ToolCallsUnsupported, tool_choice="none",
        ))

    monkeypatch.setattr(chat_model_stream.httpx, "AsyncClient", lambda **_k: _FakeClient(422, b'{"error":"unsupported parameter: tool_choice"}'))
    with pytest.raises(daily_model_io.ToolCallsUnsupported):
        asyncio.run(chat_model_stream.request(
            profile, [{"role": "user", "content": "hi"}], tools, _Writer(),
            daily_model_io._parse_dsml_tool_calls, daily_model_io.ToolCallsUnsupported, tool_choice="none",
        ))


def test_edit_resend_chatgpt_subscription_compat_fallback(monkeypatch, tmp_path):
    """Item 6 (ChatGPT subscription): only explicit tool_choice/tools rejection triggers ToolCallsUnsupported."""
    import asyncio
    from app.services import chatgpt_model, daily_model_io
    chatgpt_auth = chatgpt_model.chatgpt_auth

    class _FakeResp:
        def __init__(self, code: int, body: bytes):
            self.status_code = code
            self.headers = {}
            self._body = body
        async def __aenter__(self):
            return self
        async def __aexit__(self, *_a):
            return False
        async def aiter_bytes(self):
            yield self._body

    class _FakeClient:
        def __init__(self, code: int, body: bytes):
            self._code, self._body = code, body
        async def __aenter__(self):
            return self
        async def __aexit__(self, *_a):
            return False
        def stream(self, *_a, **_k):
            return _FakeResp(self._code, self._body)

    monkeypatch.setattr(chatgpt_auth, "access_token", lambda *_a, **_k: "tok")
    profile = {"provider": "chatgpt_subscription", "_chatgpt_root": str(tmp_path), "account_id": "acc1", "model": "gpt-5"}
    tools = [{"type": "function", "function": {"name": "list_memories", "parameters": {"type": "object"}}}]

    monkeypatch.setattr(chatgpt_model.httpx, "AsyncClient", lambda **_k: _FakeClient(400, b'{"error":{"message":"quota exceeded"}}'))
    with pytest.raises(chatgpt_auth.ChatGPTError):
        asyncio.run(chatgpt_model.request(profile, [{"role": "user", "content": "hi"}], tools, tool_choice="none"))

    monkeypatch.setattr(chatgpt_model.httpx, "AsyncClient", lambda **_k: _FakeClient(400, b'{"error":{"message":"tool_choice none is not supported"}}'))
    with pytest.raises(daily_model_io.ToolCallsUnsupported):
        asyncio.run(chatgpt_model.request(profile, [{"role": "user", "content": "hi"}], tools, tool_choice="none"))


def test_is_tool_compat_error_rejects_false_positives_and_accepts_explicit_unsupported():
    """Part 1: reproduced false positives (context length / tool schema) must NOT trigger fallback."""
    from app.services.daily_model_io import is_tool_compat_error

    # Must NOT fallback (false positives reproduced by audit + generic errors)
    assert is_tool_compat_error(400, "context length exceeded: 12000 tokens in messages and 4000 in tools") is False
    assert is_tool_compat_error(400, "invalid schema for tools[0].function.parameters") is False
    assert is_tool_compat_error(400, '{"error":{"code":"context_length_exceeded","message":"too many tokens in tools"}}') is False
    assert is_tool_compat_error(422, '{"error":{"message":"invalid schema in function.parameters","param":"tools"}}') is False
    assert is_tool_compat_error(404, '{"error":{"code":"model_not_found","message":"model does not exist"}}') is False
    assert is_tool_compat_error(400, '{"error":{"code":"insufficient_quota","message":"quota exceeded"}}') is False
    assert is_tool_compat_error(500, '{"error":{"message":"tool_choice is not supported"}}') is False

    # MUST fallback (explicit unsupported / rejected tool_choice or tools capability)
    assert is_tool_compat_error(400, '{"error":{"message":"tool_choice=none is not supported","param":"tool_choice"}}') is True
    assert is_tool_compat_error(400, '{"error":{"message":"This model does not support tools"}}') is True
    assert is_tool_compat_error(422, '{"detail":[{"loc":["body","tool_choice"],"msg":"Extra inputs are not permitted"}]}') is True
    assert is_tool_compat_error(404, '{"error":{"message":"No endpoints found that support tool use"}}') is True
    assert is_tool_compat_error(400, '{"error":{"param":"tool_choice","message":"invalid value: none"}}') is True


def test_edit_resend_context_length_and_schema_errors_do_not_fallback_all_paths(monkeypatch, tmp_path):
    """Part 1: non-streaming, streaming, and ChatGPT paths must not fallback on context-length or tool-schema 400."""
    import asyncio, io, urllib.error
    from app.services import chat_model_stream, chatgpt_model, daily_model_io
    chatgpt_auth = chatgpt_model.chatgpt_auth

    tools = [{"type": "function", "function": {"name": "list_memories", "parameters": {"type": "object"}}}]
    profile = {"base_url": "http://test/v1", "api_key": "k", "model": "m", "temperature": 0.7}

    for bad_body in (
        "context length exceeded: 12000 tokens in messages and 4000 in tools",
        "invalid schema for tools[0].function.parameters",
    ):
        # Non-streaming
        def _fake_open(*_a, _b=bad_body, **_k):
            raise urllib.error.HTTPError("http://test/v1/chat/completions", 400, "err", {}, io.BytesIO(_b.encode()))
        monkeypatch.setattr(daily_model_io.urllib.request, "urlopen", _fake_open)
        with pytest.raises(RuntimeError) as exc1:
            daily_model_io._request_model(profile, [{"role": "user", "content": "hi"}], tools, tool_choice="none")
        assert not isinstance(exc1.value, daily_model_io.ToolCallsUnsupported)

        # Streaming
        class _Resp:
            status_code = 400
            headers = {}
            async def __aenter__(self): return self
            async def __aexit__(self, *_a): return False
            async def aiter_bytes(self): yield bad_body.encode()
        class _Client:
            async def __aenter__(self): return self
            async def __aexit__(self, *_a): return False
            def stream(self, *_a, **_k): return _Resp()
        class _W:
            def emit(self, *_a, **_k): pass
        monkeypatch.setattr(chat_model_stream.httpx, "AsyncClient", lambda **_k: _Client())
        with pytest.raises(chat_model_stream.ProtocolError):
            asyncio.run(chat_model_stream.request(
                profile, [{"role": "user", "content": "hi"}], tools, _W(),
                daily_model_io._parse_dsml_tool_calls, daily_model_io.ToolCallsUnsupported, tool_choice="none",
            ))

        # ChatGPT subscription
        monkeypatch.setattr(chatgpt_auth, "access_token", lambda *_a, **_k: "tok")
        monkeypatch.setattr(chatgpt_model.httpx, "AsyncClient", lambda **_k: _Client())
        cg_prof = {"provider": "chatgpt_subscription", "_chatgpt_root": str(tmp_path), "account_id": "a", "model": "gpt-5"}
        with pytest.raises(chatgpt_auth.ChatGPTError):
            asyncio.run(chatgpt_model.request(cg_prof, [{"role": "user", "content": "hi"}], tools, tool_choice="none"))
