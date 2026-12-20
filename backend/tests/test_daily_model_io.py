"""合成 HTTP 请求契约与取消后的线程接收确认隔离。"""

from app.services import daily_tool_loop
import asyncio
import io
import json
import threading
import urllib.error
import xml.etree.ElementTree as ET

import pytest

from app.db import connect, tx
from app.services import daily_conversations, daily_personas
from app.services import daily_model_io as model_io
from app.services import chatgpt_model, token_count


PROFILE = {'base_url': 'https://provider.invalid/v1/', 'model': 'synthetic', 'api_key': 'synthetic'}
CALL = {'id': 'contract-call', 'type': 'function',
        'function': {'name': 'list_memories', 'arguments': '{}'}}
TOOLS = [{'type': 'function', 'function': {'name': 'list_memories'}}]


def response(message, **extra):
    return io.BytesIO(json.dumps({'choices': [{'message': message}], **extra}).encode())


@pytest.fixture
def wire(monkeypatch):
    calls, calibrations = [], []

    def install(result):
        def urlopen(request, timeout):
            calls.append((request, timeout))
            if isinstance(result, Exception):
                raise result
            return result
        monkeypatch.setattr(model_io.urllib.request, 'urlopen', urlopen)

    monkeypatch.setattr(token_count, 'calibrate', lambda *args: calibrations.append(args))
    return install, calls, calibrations


@pytest.mark.parametrize('endpoint', ['/v1/', '/v1/chat/completions'])
@pytest.mark.parametrize('tools', [None, [], TOOLS])
def test_json_request_payload_headers_timeout_and_calibration(wire, endpoint, tools):
    install, calls, calibrations = wire
    install(response({'content': '  合成正文  ', 'reasoning_content': '公开思考'}, usage={'prompt_tokens': 123}))
    messages = [{'role': 'user', 'content': '你好', '_response_secret': 'opaque', '_cache_hidden': True}]
    profile = PROFILE | {'base_url': 'https://provider.invalid' + endpoint, '_output_tokens': 1234}
    result = model_io._request_model(profile, messages, tools)
    request, timeout = calls[0]
    clean = [{'role': 'user', 'content': '你好'}]
    payload = {'model': 'synthetic', 'messages': clean, 'stream': False, 'max_tokens': 1234}
    if tools:
        payload.update(tools=tools, tool_choice='auto')
    assert json.loads(request.data) == payload
    assert request.full_url == 'https://provider.invalid/v1/chat/completions'
    assert request.method == 'POST' and timeout == 90
    assert request.get_header('Authorization') == 'Bearer synthetic'
    assert request.get_header('Content-type') == 'application/json'
    assert messages[0]['_response_secret'] == 'opaque'
    assert calibrations == [(clean, tools, 123)]
    assert result == {'content': '合成正文', 'tool_calls': [], 'usage': {'prompt_tokens': 123},
                      '_reasoning_text': '公开思考'}


def test_tool_response_preserves_reasoning_replay_and_calibration_failure(wire, monkeypatch, caplog):
    install, calls, _ = wire
    install(response({'content': None, 'tool_calls': [CALL], 'reasoning_content': '续答协议文本'}))

    def fail(*args):
        raise OSError('synthetic calibration failure')

    monkeypatch.setattr(token_count, 'calibrate', fail)
    result = model_io._request_model(PROFILE | {'api_key': ''}, [], TOOLS)
    assert result['content'] == '' and result['tool_calls'] == [CALL]
    assert result['_reasoning_replay'] == result['_reasoning_text'] == '续答协议文本'
    assert calls[0][0].get_header('Authorization') is None
    assert json.loads(calls[0][0].data)['max_tokens'] == 16000
    assert 'token 校准值无法持久化' in caplog.text


@pytest.mark.parametrize('status', [400, 404, 422, 503])
@pytest.mark.parametrize('tools', [None, TOOLS])
def test_http_error_classification_and_no_acceptance(wire, status, tools):
    install, _, _ = wire
    install(urllib.error.HTTPError(PROFILE['base_url'], status, 'synthetic', {}, io.BytesIO(b'error')))
    receipt = threading.Event()
    token = model_io._MODEL_HTTP_RECEIPT.set(receipt)
    try:
        expected = model_io.ToolCallsUnsupported if tools and status in {400, 404, 422} else RuntimeError
        with pytest.raises(expected) as caught:
            model_io._request_model(PROFILE, [], tools)
        if expected is model_io.ToolCallsUnsupported:
            assert caught.value.status_code == status
        else:
            assert str(caught.value) == f'模型服务返回 HTTP {status}'
        assert not receipt.is_set()
    finally:
        model_io._MODEL_HTTP_RECEIPT.reset(token)


@pytest.mark.parametrize('body', [b'reasoning_effort rejected', b'thinking rejected'])
def test_reasoning_rejection_is_not_tool_incompatibility(wire, body):
    install, _, _ = wire
    install(urllib.error.HTTPError(PROFILE['base_url'], 422, 'synthetic', {}, io.BytesIO(body)))
    with pytest.raises(RuntimeError, match='模型接口拒绝当前思考设置'):
        model_io._request_model(PROFILE | {'model': 'gpt-6', 'reasoning_effort': 'high'}, [], TOOLS)


def test_reasoning_options_are_sent(wire):
    install, calls, _ = wire
    install(response({'content': '合成回复'}))
    model_io._request_model(PROFILE | {'model': 'deepseek-chat', 'reasoning_effort': 'enabled'}, [])
    assert json.loads(calls[0][0].data)['thinking'] == {'type': 'enabled'}


@pytest.mark.parametrize('body,error', [
    (b'not-json', '无效响应'), (b'\xff', '无效响应'),
    (b'{}', '缺少 assistant'), (b'{"choices":[{"message":[] }]}', '无效 assistant'),
    (b'{"choices":[{"message":{"tool_calls":"bad"}}]}', '无效工具调用'),
    (b'{"choices":[{"message":{"content":" "}}]}', '空正文'),
])
def test_bad_response_after_http_acceptance_still_confirms_receipt(wire, body, error):
    install, _, _ = wire
    install(io.BytesIO(body))
    receipt = threading.Event()
    token = model_io._MODEL_HTTP_RECEIPT.set(receipt)
    try:
        with pytest.raises(RuntimeError, match=error):
            model_io._request_model(PROFILE, [])
        assert receipt.is_set()
    finally:
        model_io._MODEL_HTTP_RECEIPT.reset(token)


@pytest.mark.parametrize('error', [urllib.error.URLError('synthetic'), TimeoutError(), OSError()])
def test_connection_failure_has_no_receipt(wire, error):
    install, _, _ = wire
    install(error)
    receipt = threading.Event()
    token = model_io._MODEL_HTTP_RECEIPT.set(receipt)
    try:
        with pytest.raises(RuntimeError, match='无法连接模型服务或请求超时'):
            model_io._request_model(PROFILE, [])
        assert not receipt.is_set()
    finally:
        model_io._MODEL_HTTP_RECEIPT.reset(token)


def test_dsml_recursive_values_and_request_dispatch(wire):
    install, _, _ = wire
    content = ('前缀<｜｜DSML｜｜ calls><｜｜DSML｜｜ invoke name="contract">'
               '<｜｜DSML｜｜ parameter name="literal" string="true"> true </｜｜DSML｜｜ parameter>'
               '<parameter name="nested"><parameter name="items"><item>1</item><item>false</item></parameter>'
               '<parameter name="text">not-json</parameter><parameter name="empty"/></parameter>'
               '</｜｜DSML｜｜ invoke></｜｜DSML｜｜ calls>后缀')
    install(response({'content': content}))
    result = model_io._request_model(PROFILE, [], TOOLS)
    assert result['content'] == '前缀后缀'
    call = result['tool_calls'][0]
    assert call['id'].startswith('call_') and call['type'] == 'function'
    assert call['function']['name'] == 'contract'
    assert json.loads(call['function']['arguments']) == {
        'literal': ' true ', 'nested': {'items': [1, False], 'text': 'not-json', 'empty': ''},
    }
    install(response({'content': content}))
    with pytest.raises(RuntimeError, match='未启用工具'):
        model_io._request_model(PROFILE, [])


@pytest.mark.parametrize('content', [
    '<｜｜DSML｜｜ broken>', '<calls/>', '<calls><invoke></calls>',
    '<calls><other/></calls>', '<calls><invoke/></calls>',
    '<calls><invoke name="x"><other/></invoke></calls>',
    '<calls><invoke name="x"><parameter name="a"/><parameter name="a"/></invoke></calls>',
    '<calls><invoke name="x"/></calls><｜｜DSML｜｜ extra>',
])
def test_malformed_dsml_is_rejected(content):
    with pytest.raises(RuntimeError):
        model_io._parse_dsml_tool_calls(content)


@pytest.mark.parametrize('xml', [
    '<parameter><parameter/><parameter name="a"/></parameter>',
    '<parameter><parameter name="a"/><parameter name="a"/></parameter>',
    '<parameter><unsupported/></parameter>',
])
def test_invalid_nested_dsml_is_rejected(xml):
    with pytest.raises(ValueError):
        model_io._dsml_value(ET.fromstring(xml))


def test_subscription_reuses_adapter_and_current_receipt_without_api_http(monkeypatch):
    receipt = threading.Event()
    messages = [{'role': 'assistant', '_response_opaque': 'must remain'}]

    async def request(profile, actual, tools, *, on_accepted):
        assert actual is messages and tools is TOOLS
        assert on_accepted.__self__ is receipt
        on_accepted()
        return {'content': '订阅合成回复', 'tool_calls': []}

    monkeypatch.setattr(chatgpt_model, 'request', request)
    monkeypatch.setattr(model_io.urllib.request, 'urlopen', lambda *a, **kw: pytest.fail('unexpected API HTTP'))
    token = model_io._MODEL_HTTP_RECEIPT.set(receipt)
    try:
        assert model_io._request_model(PROFILE | {'provider': 'chatgpt_subscription'}, messages, TOOLS)['content'] == '订阅合成回复'
        assert receipt.is_set()
    finally:
        model_io._MODEL_HTTP_RECEIPT.reset(token)


def test_cancelled_json_thread_cannot_confirm_later_tool_context(client, settings, monkeypatch):
    persona = daily_personas.create_persona(settings, {'label': '接收确认隔离', 'ai_persona': '准确'})
    conn = connect(settings.db_path)
    for name in ('old', 'new'):
        conv = daily_conversations.create_conversation(settings, persona['id'], name)
        with tx(conn):
            conn.execute('INSERT INTO daily_turns '
                         '(id,conversation_id,idempotency_key,request_digest,status,user_message_id,created_at,updated_at) '
                         "VALUES (?,?,?,'synthetic','pending',?,?,?)",
                         (name, conv['id'], name, name+'-source', conv['created_at'], conv['created_at']))
            conn.execute('INSERT INTO daily_source_messages (id,conversation_id,turn_id,content,created_at) VALUES (?,?,?,?,?)',
                         (name+'-source', conv['id'], name, '你好', conv['created_at']))
            conn.execute('INSERT INTO daily_turn_attempts (id,turn_id,attempt_no,status,created_at) VALUES (?,?,1,\'running\',?)',
                         (name+'-attempt', name, conv['created_at']))
    convs = {row['id']: row['conversation_id'] for row in conn.execute('SELECT id,conversation_id FROM daily_turns')}
    started = {name: threading.Event() for name in convs}
    release = {name: threading.Event() for name in convs}
    late_read = threading.Event()
    receipts, counts = {}, {'old': 0, 'new': 0}

    class LateResponse(io.BytesIO):
        def read(self, *args):
            result = super().read(*args)
            late_read.set()
            return result

    def urlopen(request, timeout):
        name = json.loads(request.data)['model']
        counts[name] += 1
        receipt = model_io._MODEL_HTTP_RECEIPT.get()
        assert receipt is not None  # actual ContextVar propagation through to_thread
        if counts[name] == 1:
            return response({'tool_calls': [CALL | {'id': name+'-call'}]})
        receipts[name] = receipt
        started[name].set()
        assert release[name].wait(8), 'synthetic HTTP barrier timed out'
        if name == 'old':
            return LateResponse(json.dumps({'choices': [{'message': {'content': '迟到回复'}}]}).encode())
        return response({'content': '新请求完成'})

    monkeypatch.setattr(model_io.urllib.request, 'urlopen', urlopen)
    monkeypatch.setattr(token_count, 'calibrate', lambda *args: None)

    def sent(name):
        return [row[0] for row in conn.execute('SELECT sent_at FROM daily_turn_context_items WHERE turn_id=?', (name,))]

    async def wait_event(event):
        assert await asyncio.to_thread(event.wait, 5), 'synthetic orchestration barrier timed out'

    async def run():
        async def reply(name):
            return await daily_tool_loop._reply_with_memory_tools(
                settings, PROFILE | {'model': name, 'max_input_tokens': 200000}, persona, [],
                convs[name], persona['id'], name, conn=conn, attempt_id=name+'-attempt',
            )
        tasks = []
        try:
            old = asyncio.create_task(reply('old'))
            tasks.append(old)
            await wait_event(started['old'])
            assert sent('old') == [None, None]
            old.cancel()
            with pytest.raises(asyncio.CancelledError):
                await old
            new = asyncio.create_task(reply('new'))
            tasks.append(new)
            await wait_event(started['new'])
            assert receipts['old'] is not receipts['new']
            assert not receipts['new'].is_set()
            assert model_io._MODEL_HTTP_RECEIPT.get() is None
            release['old'].set()
            await wait_event(late_read)
            assert receipts['old'].is_set()
            assert not receipts['new'].is_set()
            await asyncio.sleep(.25)  # allow real receipt polling while the new HTTP request stays blocked
            assert sent('old') == sent('new') == [None, None]
            release['new'].set()
            assert await asyncio.wait_for(new, 5) == '新请求完成'
            assert all(sent('new')) and sent('old') == [None, None]
            assert counts == {'old': 2, 'new': 2}
        finally:
            for event in release.values():
                event.set()
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    try:
        asyncio.run(run())
    finally:
        conn.close()


def test_strip_minimax_tool_markup_variants():
    from app.services.daily_model_io import strip_minimax_tool_markup

    leaked = (
        ']<]minimax[>[<invoke name="call_internal_tool">]'
        '<]minimax[>[<tool_name>grep]<]minimax[>[</tool_name>]'
        '<]minimax[>[<path>/opt/Aevora/backend/app]<]minimax[>[</path>]'
        '<]minimax[>[</arguments>]<]minimax[>[</invoke>'
    )
    assert strip_minimax_tool_markup(leaked) == ("", True)
    assert strip_minimax_tool_markup("我先查一下。" + leaked) == ("我先查一下。", True)
    assert strip_minimax_tool_markup("改好了。]<]minimax[>[</tool_call>") == ("改好了。", True)
    assert strip_minimax_tool_markup(
        '前文<minimax:tool_call><invoke name="grep"></invoke></minimax:tool_call>后文'
    ) == ("前文后文", True)
    assert strip_minimax_tool_markup("实时对话用 MiniMax-M3.1-Flash 挺好。") == (
        "实时对话用 MiniMax-M3.1-Flash 挺好。",
        False,
    )


def test_stream_intercepts_split_minimax_markup_without_buffering(monkeypatch):
    import json
    from app.services import chat_model_stream as cms

    cms._BUFFERED.clear()

    chunks = [
        'data: ' + json.dumps({'choices': [{'index': 0, 'delta': {'content': '先查一下。]<]'}}]}) + '\n\n',
        'data: ' + json.dumps({'choices': [{'index': 0, 'delta': {'content': 'minimax[>[<invoke name="call_internal_tool">]<]minimax[>[</invoke>'}}]}) + '\n\n',
        'data: ' + json.dumps({'choices': [{'index': 0, 'delta': {'tool_calls': [{'index': 0, 'id': 'call_1', 'function': {'name': 'call_internal_tool', 'arguments': '{"tool_name":"read_file"}'}}]}}]}) + '\n\n',
        'data: ' + json.dumps({'choices': [{'index': 0, 'delta': {}, 'finish_reason': 'tool_calls'}]}) + '\n\n',
        'data: [DONE]\n\n',
    ]

    class FakeResponse:
        status_code = 200
        headers = {'content-type': 'text/event-stream'}
        async def __aenter__(self): return self
        async def __aexit__(self, *a): pass
        async def aiter_bytes(self):
            for c in chunks:
                yield c.encode('utf-8')

    class FakeClient:
        def __init__(self, *a, **kw): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *a): pass
        def stream(self, *a, **kw): return FakeResponse()

    class FakeWriter:
        def __init__(self):
            self.texts = []
            self.events = []
        def text(self, s): self.texts.append(s)
        def thinking(self, s): pass
        def emit(self, t, payload): self.events.append((t, payload))

    monkeypatch.setattr(cms.httpx, 'AsyncClient', FakeClient)
    writer = FakeWriter()
    profile = {'base_url': 'https://api.minimax.cn/v1/chat/completions', 'model': 'MiniMax-M3.1-Flash', 'api_key': 'k'}
    tools = [{'type': 'function', 'function': {'name': 'call_internal_tool', 'parameters': {'type': 'object'}}}]
    result = asyncio.run(cms.request(profile, [{'role': 'user', 'content': 'hi'}], tools, writer, lambda s: (s, []), RuntimeError))
    assert ''.join(writer.texts) == '先查一下。'
    assert result['content'] == '先查一下。'
    assert len(result['tool_calls']) == 1
    assert not cms._BUFFERED
    assert not any(ev[0] == 'compatibility' for ev in writer.events)


def test_stream_pure_minimax_markup_without_tool_calls_raises():
    from app.services import chat_model_stream as cms

    leaked = ']<]minimax[>[<invoke name="call_internal_tool">]<]minimax[>[</invoke>'
    with pytest.raises(cms.ProtocolError, match='未解析的工具调用标记'):
        cms._result({'content': leaked, 'tool_calls': []}, {}, 'stop', lambda s: (s, []), minimax=True)


def test_prefixed_unparsed_minimax_tool_envelope_raises_in_stream_and_sync(monkeypatch):
    import json
    from app.services import chat_model_stream as cms, daily_model_io as model_io

    leaked_with_prefix = (
        '我先查询一下记忆。]<]minimax[>[<invoke name="call_internal_tool">]'
        '<]minimax[>[<tool_name>grep]<]minimax[>[</tool_name>]<]minimax[>[</invoke>'
    )
    # Stream _result must reject prefixed unparsed tool invoke when no structured tool_calls
    with pytest.raises(cms.ProtocolError, match='未解析的工具调用标记'):
        cms._result({'content': leaked_with_prefix, 'tool_calls': []}, {}, 'stop', lambda s: (s, []), minimax=True)

    # Sync _request_model must also reject it
    class FakeHttpResp:
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def read(self):
            return json.dumps({
                'choices': [{'message': {'content': leaked_with_prefix, 'tool_calls': []}}],
                'usage': {},
            }).encode('utf-8')

    monkeypatch.setattr(model_io.urllib.request, 'urlopen', lambda req, timeout=90: FakeHttpResp())
    profile = {'base_url': 'https://api.minimax.cn/v1/chat/completions', 'model': 'MiniMax-M3.1-Flash', 'api_key': 'k'}
    with pytest.raises(RuntimeError, match='未解析的工具调用标记'):
        model_io._request_model(profile, [{'role': 'user', 'content': 'hi'}])


def test_literal_xml_in_code_blocks_and_non_minimax_models_preserved(monkeypatch):
    import json
    from app.services import chat_model_stream as cms, daily_model_io as model_io

    code_doc = (
        '下面是日志原文：\n'
        '```xml\n'
        '<minimax:tool_call><invoke name="grep"><parameter name="pattern">foo</parameter></invoke></minimax:tool_call>\n'
        '```\n'
        '行内示例：`]<]minimax[>[<invoke name="grep">]`。'
    )
    # Preserved by inspect_minimax_tool_markup even on MiniMax
    cleaned, stripped, has_invoke = model_io.inspect_minimax_tool_markup(code_doc)
    assert cleaned == code_doc
    assert not stripped
    assert not has_invoke

    # Preserved in sync _request_model across MiniMax, DeepSeek, and GPT
    class FakeHttpResp:
        def __enter__(self): return self
        def __exit__(self, *a): pass
        def read(self):
            return json.dumps({
                'choices': [{'message': {'content': code_doc, 'tool_calls': []}}],
                'usage': {},
            }).encode('utf-8')

    monkeypatch.setattr(model_io.urllib.request, 'urlopen', lambda req, timeout=90: FakeHttpResp())
    for model, url in (
        ('MiniMax-M3.1-Flash', 'https://api.minimax.cn/v1/chat/completions'),
        ('deepseek-chat', 'https://api.deepseek.com/v1/chat/completions'),
        ('gpt-6', 'https://api.openai.com/v1/chat/completions'),
    ):
        res = model_io._request_model({'base_url': url, 'model': model, 'api_key': 'k'}, [{'role': 'user', 'content': 'hi'}])
        assert res['content'] == code_doc

    # Preserved in SSE streaming on MiniMax
    cms._BUFFERED.clear()
    sse_chunks = [
        'data: ' + json.dumps({'choices': [{'index': 0, 'delta': {'content': code_doc[:30]}}]}) + '\n\n',
        'data: ' + json.dumps({'choices': [{'index': 0, 'delta': {'content': code_doc[30:]}}]}) + '\n\n',
        'data: ' + json.dumps({'choices': [{'index': 0, 'delta': {}, 'finish_reason': 'stop'}]}) + '\n\n',
        'data: [DONE]\n\n',
    ]

    class FakeResponse:
        status_code = 200
        headers = {'content-type': 'text/event-stream'}
        async def __aenter__(self): return self
        async def __aexit__(self, *a): pass
        async def aiter_bytes(self):
            for c in sse_chunks:
                yield c.encode('utf-8')

    class FakeClient:
        def __init__(self, *a, **kw): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *a): pass
        def stream(self, *a, **kw): return FakeResponse()

    class FakeWriter:
        def __init__(self): self.texts = []
        def text(self, s): self.texts.append(s)
        def thinking(self, s): pass
        def emit(self, t, p): pass

    monkeypatch.setattr(cms.httpx, 'AsyncClient', FakeClient)
    writer = FakeWriter()
    res = asyncio.run(cms.request(
        {'base_url': 'https://api.minimax.cn/v1/chat/completions', 'model': 'MiniMax-M3.1-Flash', 'api_key': 'k'},
        [{'role': 'user', 'content': 'hi'}], None, writer, lambda s: (s, []), RuntimeError,
    ))
    assert ''.join(writer.texts) == code_doc
    assert res['content'] == code_doc


def test_stream_preserves_split_inline_code_and_double_backticks_in_realtime(monkeypatch):
    import json
    from app.services import chat_model_stream as cms

    cms._BUFFERED.clear()

    cases = [
        # Case 1: opening backtick in chunk 1, XML + closing backtick + newline + trailing text in chunk 2
        [
            '示例：`',
            '<minimax:tool_call><invoke name="grep"></invoke></minimax:tool_call>`\n后续文字继续实时输出。',
        ],
        # Case 2: double-backtick inline code in a single chunk
        [
            '双反引号示例：``<minimax:tool_call><invoke name="grep"></invoke></minimax:tool_call>`` 后面还有正文。',
        ],
        # Case 3: split opening double-backtick across chunks
        [
            '拆分双反引号：`',
            '`]<]minimax[>[<invoke name="grep">]``\n下一行正常输出。',
        ],
    ]

    for parts in cases:
        sse_chunks = [
            'data: ' + json.dumps({'choices': [{'index': 0, 'delta': {'content': p}}]}) + '\n\n'
            for p in parts
        ] + [
            'data: ' + json.dumps({'choices': [{'index': 0, 'delta': {}, 'finish_reason': 'stop'}]}) + '\n\n',
            'data: [DONE]\n\n',
        ]

        class FakeResponse:
            status_code = 200
            headers = {'content-type': 'text/event-stream'}
            async def __aenter__(self): return self
            async def __aexit__(self, *a): pass
            async def aiter_bytes(self):
                for c in sse_chunks:
                    yield c.encode('utf-8')

        class FakeClient:
            def __init__(self, *a, **kw): pass
            async def __aenter__(self): return self
            async def __aexit__(self, *a): pass
            def stream(self, *a, **kw): return FakeResponse()

        class FakeWriter:
            def __init__(self): self.texts = []
            def text(self, s): self.texts.append(s)
            def thinking(self, s): pass
            def emit(self, t, p): pass

        monkeypatch.setattr(cms.httpx, 'AsyncClient', FakeClient)
        writer = FakeWriter()
        res = asyncio.run(cms.request(
            {'base_url': 'https://api.minimax.cn/v1/chat/completions', 'model': 'MiniMax-M3.1-Flash', 'api_key': 'k'},
            [{'role': 'user', 'content': 'hi'}], None, writer, lambda s: (s, []), RuntimeError,
        ))
        expected = ''.join(parts)
        assert ''.join(writer.texts) == expected
        assert res['content'] == expected


def test_minimax_profile_handles_split_dsml_without_leaking_fragments(monkeypatch):
    import json
    from app.services import chat_model_stream as cms, daily_model_io as model_io

    cms._BUFFERED.clear()
    dsml = (
        '<｜｜DSML｜｜ calls>'
        '<｜｜DSML｜｜ invoke name="call_internal_tool">'
        '<｜｜DSML｜｜ parameter name="tool_name" string="true">grep</｜｜DSML｜｜ parameter>'
        '</｜｜DSML｜｜ invoke>'
        '</｜｜DSML｜｜ calls>'
    )
    parts = ['先查询。' + dsml[:5], dsml[5:]]
    sse_chunks = [
        'data: ' + json.dumps({'choices': [{'index': 0, 'delta': {'content': p}}]}) + '\n\n'
        for p in parts
    ] + [
        'data: ' + json.dumps({'choices': [{'index': 0, 'delta': {}, 'finish_reason': 'stop'}]}) + '\n\n',
        'data: [DONE]\n\n',
    ]

    class FakeResponse:
        status_code = 200
        headers = {'content-type': 'text/event-stream'}
        async def __aenter__(self): return self
        async def __aexit__(self, *a): pass
        async def aiter_bytes(self):
            for c in sse_chunks:
                yield c.encode('utf-8')

    class FakeClient:
        def __init__(self, *a, **kw): pass
        async def __aenter__(self): return self
        async def __aexit__(self, *a): pass
        def stream(self, *a, **kw): return FakeResponse()

    class FakeWriter:
        def __init__(self):
            self.texts = []
            self.events = []
        def text(self, s): self.texts.append(s)
        def thinking(self, s): pass
        def emit(self, t, p): self.events.append((t, p))

    monkeypatch.setattr(cms.httpx, 'AsyncClient', FakeClient)
    writer = FakeWriter()
    profile = {'base_url': 'https://api.minimax.cn/v1/chat/completions', 'model': 'MiniMax-M3.1-Flash', 'api_key': 'k'}
    tools = [{'type': 'function', 'function': {'name': 'call_internal_tool', 'parameters': {'type': 'object'}}}]
    res = asyncio.run(cms.request(
        profile, [{'role': 'user', 'content': 'hi'}], tools, writer,
        model_io._parse_dsml_tool_calls, model_io.ToolCallsUnsupported,
    ))
    assert ''.join(writer.texts) == '先查询。'
    assert res['content'] == '先查询。'
    assert len(res['tool_calls']) == 1
    assert res['tool_calls'][0]['function']['name'] == 'call_internal_tool'
