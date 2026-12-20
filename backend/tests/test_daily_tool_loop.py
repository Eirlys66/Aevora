"""工具循环职责拆分契约：同一场景用于拆分前后，所有模型响应均为合成。"""

from app.services import daily_chat_stream
from app.services import daily_tool_loop
from app.services import daily_tool_segments
import asyncio
import copy
import json
import threading
from types import SimpleNamespace

import pytest

from app.db import connect, tx
from app.services import daily_conversations, daily_personas, daily_model_io
from app.services import daily_tool_dispatch, daily_turn_context


PROFILE = {'base_url': 'https://tool-loop.invalid/v1', 'model': 'synthetic-loop',
           'api_key': 'synthetic', 'max_input_tokens': 200000}


def call(call_id, name='read_memory'):
    return {'id': call_id, 'type': 'function',
            'function': {'name': name, 'arguments': '{}'}}


class PresentationProbe:
    """只观察编排与展示的交接；真实展示持久化由 stream/thinking 回归覆盖。"""
    streaming = False
    paused = None
    tool = None

    def __init__(self):
        self.stop = threading.Event()
        self.results = []
        self.events = []
        self.owner = threading.get_ident()

    def begin_model(self):
        assert threading.get_ident() == self.owner
        self.events.append('request')

    def end_model(self, response):
        self.events.append('response')

    def flush(self):
        assert threading.get_ident() == self.owner

    def require(self, conn):
        # SQLite itself rejects a connection used by another thread.
        assert threading.get_ident() == self.owner
        conn.execute('SELECT 1')

    def tool_start(self, item):
        assert self.tool is None
        self.tool = {'call_id': item['id']}

    def tool_result(self, messages, *, status=None):
        assert threading.get_ident() == self.owner
        assert messages[0]['tool_call_id'] == self.tool['call_id']
        self.results.append((messages[0], status or 'completed'))
        self.events.append(messages[0]['tool_call_id'])
        self.tool = None

    def tool_end(self, status):
        # A completed tool must already have ended before a later pause.
        assert self.tool is None


@pytest.fixture
def loop_run(client, settings, monkeypatch):
    persona = daily_personas.create_persona(settings, {'label': '合成循环', 'ai_persona': '准确'})
    conv = daily_conversations.create_conversation(settings, persona['id'], '循环契约')
    conn = connect(settings.db_path)
    with tx(conn):
        conn.execute("INSERT INTO daily_turns (id,conversation_id,idempotency_key,request_digest,status,user_message_id,created_at,updated_at) VALUES ('loop-turn',?,'loop-key','synthetic','pending','loop-source',?,?)",
                     (conv['id'], conv['created_at'], conv['created_at']))
        conn.execute("INSERT INTO daily_source_messages (id,conversation_id,turn_id,content,created_at) VALUES ('loop-source',?,'loop-turn','合成问题',?)",
                     (conv['id'], conv['created_at']))
        for number in (1, 2):
            conn.execute("INSERT INTO daily_turn_attempts (id,turn_id,attempt_no,status,created_at) VALUES (?,'loop-turn',?,'running',?)",
                         (f'loop-attempt-{number}', number, conv['created_at']))
    probe = PresentationProbe()
    monkeypatch.setattr(daily_chat_stream, 'current', lambda: probe)
    outcome = {}

    def reply(attempt=1):
        return asyncio.run(daily_tool_loop._reply_with_memory_tools(
            settings, PROFILE, persona, [], conv['id'], persona['id'], 'loop-turn',
            conn=conn, attempt_id=f'loop-attempt-{attempt}', outcome=outcome))

    def rows():
        return list(conn.execute('SELECT * FROM daily_turn_context_items ORDER BY rowid'))

    yield SimpleNamespace(reply=reply, conn=conn, probe=probe, outcome=outcome, rows=rows)
    conn.close()


def test_multi_batch_preserves_shared_references_and_attempt_isolation(loop_run, monkeypatch):
    ctx = loop_run
    requests, states, receipts = [], [], []
    batches = [[call('one'), call('two', 'list_memories')], [call('three')], []]

    def model(profile, messages, tools=None):
        receipts.append(daily_model_io._MODEL_HTTP_RECEIPT.get())
        receipts[-1].set()
        requests.append((messages, copy.deepcopy(messages)))
        # Each tool result has already completed presentation before next request.
        assert [m['tool_call_id'] for m, _ in ctx.probe.results] == (
            [] if len(requests) == 1 else ['one', 'two'] if len(requests) == 2 else ['one', 'two', 'three'])
        return {'content': '最终回复' if len(requests) == 3 else '',
                'tool_calls': batches[len(requests) - 1]}

    def execute(*args):
        states.append(args)
        args[6].add(('source', 'revision', 1))
        args[9]['used'] += 1
        return json.dumps({'ok': True, 'result': args[5]['id']})

    monkeypatch.setattr(daily_model_io, '_request_model', model)
    monkeypatch.setattr(daily_tool_dispatch, '_run_memory_tool', execute)
    assert ctx.reply() == '最终回复'
    assert len({id(receipt) for receipt in receipts}) == 3
    assert daily_model_io._MODEL_HTTP_RECEIPT.get() is None
    assert [a[4] for a in states] == [0, 1, 2]
    for position in (6, 7, 9, 10, 11, 12):
        assert all(a[position] is states[0][position] for a in states)
    assert states[0][8] is states[1][8] and states[0][8] == set()
    assert states[2][8] == {('source', 'revision', 1)}
    assert states[0][9] == {'used': 3}
    assert requests[0][0] is requests[1][0] is requests[2][0]
    assert [m['tool_call_id'] for m in requests[-1][1] if m['role'] == 'tool'] == ['one', 'two', 'three']
    rows = ctx.rows()
    assert [r['kind'] for r in rows] == ['tool_call_batch', 'tool_result', 'tool_result', 'tool_call_batch', 'tool_result']
    assert all(r['sent_at'] for r in rows)
    assert [status for _, status in ctx.probe.results] == ['completed'] * 3

    # A new attempt on the same turn starts fresh, without copying the old state.
    old_states, old_messages = states[:], requests[0][0]
    requests.clear()
    states.clear()
    ctx.probe.results.clear()
    assert ctx.reply(attempt=2) == '最终回复'
    assert requests[0][0] is not old_messages
    for position in (6, 7, 9, 10, 11, 12):
        assert states[0][position] is not old_states[0][position]
    assert states[0][8] == set() and states[0][4] == 0
    assert len(ctx.rows()) == 10


@pytest.mark.parametrize('failure', ['tool_record', 'delivery_confirmation'])
def test_persistence_failure_stops_without_reclassifying_success(loop_run, monkeypatch, failure):
    ctx = loop_run
    requests = []
    original = daily_turn_context.record_item

    def record(conn, **kwargs):
        if failure == 'tool_record' and kwargs['kind'] == 'tool_result':
            raise RuntimeError('synthetic result write failure')
        return original(conn, **kwargs)

    class FailingConfirmation:
        def __getattr__(self, name):
            return getattr(ctx.conn, name)

        def executemany(self, sql, values):
            # Fail after a real first update, proving that confirmation rolls back.
            ctx.conn.execute(sql, list(values)[0])
            raise RuntimeError('synthetic confirmation write failure')

    def model(profile, messages, tools=None):
        requests.append(1)
        daily_model_io._MODEL_HTTP_RECEIPT.get().set()
        return {'content': '', 'tool_calls': [call('saved-tool')]} if len(requests) == 1 else {'content': '已接收', 'tool_calls': []}

    monkeypatch.setattr(daily_turn_context, 'record_item', record)
    monkeypatch.setattr(daily_model_io, '_request_model', model)
    monkeypatch.setattr(daily_tool_dispatch, '_run_memory_tool', lambda *args: '{"ok":true,"result":"saved"}')
    # Inject at the connection boundary, not at any extraction-specific method.
    original_reply = daily_tool_loop._reply_with_memory_tools
    if failure == 'delivery_confirmation':
        async def reply(*args, **kwargs):
            kwargs['conn'] = FailingConfirmation()
            return await original_reply(*args, **kwargs)
        monkeypatch.setattr(daily_tool_loop, '_reply_with_memory_tools', reply)
    with pytest.raises(daily_turn_context.ToolTranscriptError, match='持久化'):
        ctx.reply()
    assert len(requests) == (1 if failure == 'tool_record' else 2)
    assert len(ctx.probe.results) == 1 and ctx.probe.results[0][1] == 'completed'
    assert json.loads(ctx.probe.results[0][0]['content'])['ok'] is True
    rows = ctx.rows()
    assert len(rows) == (0 if failure == 'tool_record' else 2)
    assert all(r['sent_at'] is None for r in rows)
    assert not ctx.conn.in_transaction


@pytest.mark.parametrize('reason', ['budget', 'interrupted'])
def test_pause_after_success_does_not_reopen_completed_tool(loop_run, monkeypatch, reason):
    ctx = loop_run
    original_charge = daily_tool_loop._charge_segment
    rounds = 0

    def charge(*args, **kwargs):
        nonlocal rounds
        if kwargs.get('rounds'):
            rounds += 1
            if rounds == 2 and reason == 'budget':
                return args[1], 'budget'
        return original_charge(*args, **kwargs)

    def execute(*args):
        if reason == 'interrupted':
            ctx.probe.stop.set()
        return '{"ok":true,"result":"completed before pause"}'

    monkeypatch.setattr(daily_tool_loop, '_charge_segment', charge)
    monkeypatch.setattr(daily_model_io, '_request_model', lambda *args: {'content': '', 'tool_calls': [call('completed-tool')]})
    monkeypatch.setattr(daily_tool_dispatch, '_run_memory_tool', execute)
    assert ctx.reply() == daily_tool_segments.pause_message(reason)
    assert ctx.outcome['paused'] == reason and ctx.probe.paused == reason
    assert ctx.probe.results[0][1] == 'completed'
    assert len(ctx.probe.results) == 1
    assert len(ctx.rows()) == 2 and all(r['sent_at'] is None for r in ctx.rows())


def test_batch_payload_persists_reasoning_content(loop_run, monkeypatch):
    """工具批次落库必须保留 reasoning_content，否则跨 attempt 重放会被 DS thinking 拒 400。"""
    ctx = loop_run

    def model(profile, messages, tools=None):
        receipt = daily_model_io._MODEL_HTTP_RECEIPT.get()
        if receipt is not None:
            receipt.set()
        if not ctx.probe.results:
            return {'content': '', 'tool_calls': [call('one')], '_reasoning_replay': '先查一下再答'}
        return {'content': '完成', 'tool_calls': []}

    monkeypatch.setattr(daily_model_io, '_request_model', model)
    assert ctx.reply() == '完成'
    batches = [r for r in ctx.rows() if r['kind'] == 'tool_call_batch']
    assert batches
    assert json.loads(batches[0]['payload_json'])['reasoning_content'] == '先查一下再答'
