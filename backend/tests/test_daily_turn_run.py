"""发送回合的拆分契约：合成模型、真实临时 SQLite 与线程／事务探针。"""

from app.services import daily_recall_engine
from app.services import daily_tool_loop
from app.services import daily_turn_run
import asyncio
import copy
import hashlib
import io
import json
import sqlite3
import threading
from types import SimpleNamespace

import pytest

from app.db import connect
from app.errors import Conflict, ServiceUnavailable, UpstreamFailure
from app.services import daily_model_io


class ConnectionProbe(sqlite3.Connection):
    """真实 Connection 子类，兼容服务的 isinstance 检查。"""
    def __init__(self, *args, faults, **kwargs):
        super().__init__(*args, **kwargs)
        self.owner = threading.get_ident()
        self.closed = 0
        self.transaction = False
        self.faults = faults

    def execute(self, sql, *args):
        assert threading.get_ident() == self.owner
        try:
            if self.faults.hook:
                self.faults.hook(self, sql)
            return super().execute(sql, *args)
        finally:
            self.transaction = self.in_transaction

    def close(self):
        assert threading.get_ident() == self.owner
        self.closed += 1
        super().close()


@pytest.fixture
def turn_run(client, settings, monkeypatch):
    persona = client.post('/api/daily/personas', json={'label': '发送契约', 'ai_persona': '准确'}).json()
    conv = client.post('/api/daily/conversations', json={'persona_id': persona['id']}).json()
    response = client.put('/api/daily/model-profiles/assistant_primary', json={
        'base_url': 'https://turn-contract.invalid/v1', 'model': 'synthetic-turn',
        'api_key': 'synthetic', 'max_input_tokens': 200000})
    assert response.status_code == 200
    probes, calls = [], []
    faults = SimpleNamespace(hook=None)

    def opened(path):
        probe = sqlite3.connect(str(path), isolation_level=None, timeout=5,
            factory=lambda *args, **kwargs: ConnectionProbe(*args, faults=faults, **kwargs))
        probe.row_factory = sqlite3.Row
        for pragma in ('journal_mode = WAL', 'synchronous = NORMAL', 'foreign_keys = ON', 'busy_timeout = 5000'):
            probe.execute('PRAGMA ' + pragma)
        probes.append(probe)
        return probe

    def model(profile, messages, tools=None):
        assert all(not p.transaction for p in probes)
        assert all(p.owner != threading.get_ident() for p in probes)
        calls.append(copy.deepcopy(messages))
        return {'content': '合成回复', 'tool_calls': []}

    async def recall(*args, **kwargs):
        assert all(not p.transaction for p in probes)
        return {'context': '', 'injected': [], 'reserved': [], 'scores': {}, 'engine': 'v2'}

    monkeypatch.setattr(daily_turn_run, 'connect', opened)
    monkeypatch.setattr(daily_model_io, '_request_model', model)
    monkeypatch.setattr(daily_recall_engine, 'prepare', recall)

    def send(text='  原始用户消息  ', key='turn-contract-key', **kwargs):
        return asyncio.run(daily_turn_run._send_turn_on_thread(settings, conv['id'], text, key, **kwargs))

    def rows(table):
        conn = connect(settings.db_path)
        try:
            return [dict(r) for r in conn.execute(f'SELECT * FROM {table} ORDER BY rowid')]
        finally:
            conn.close()

    def upload(conversation=None):
        response = client.post(f"/api/daily/conversations/{(conversation or conv)['id']}/assets",
            data={'persona_id': persona['id'], 'kind': 'file'},
            files={'file': ('contract.txt', io.BytesIO(b'synthetic attachment'), 'text/plain')})
        assert response.status_code == 201, response.text
        return response.json()['asset']['id']

    yield SimpleNamespace(settings=settings, persona=persona, conv=conv, probes=probes,
                          faults=faults, calls=calls, send=send, rows=rows, upload=upload)
    # Clean up the original implementation's deliberately reproduced leaked handles.
    for probe in probes:
        if not probe.closed:
            probe.close()


def test_normal_send_digest_and_completed_replay(turn_run):
    ctx = turn_run
    first = ctx.send()
    assert first['turn']['status'] == 'completed'
    assert [m['role'] for m in first['messages']] == ['user', 'assistant']
    assert first['messages'][0]['content'] == '原始用户消息'
    assert ctx.rows('daily_turns')[0]['request_digest'] == hashlib.sha256('原始用户消息'.encode()).hexdigest()
    assert ctx.send() == first
    assert len(ctx.calls) == 1
    assert len(ctx.rows('daily_source_messages')) == len(ctx.rows('daily_messages')) == 1
    assert all(p.closed == 1 for p in ctx.probes)


def test_attachment_digest_order_dedup_and_conflict(turn_run):
    ctx = turn_run
    asset = ctx.upload()
    result = ctx.send(asset_ids=[asset, asset])
    raw_asset = ctx.rows('daily_assets')[0]
    identity = f"v1-assets\0原始用户消息\0{asset}:{raw_asset['sha256']}"
    assert ctx.rows('daily_turns')[0]['request_digest'] == hashlib.sha256(identity.encode()).hexdigest()
    assert [a['asset_id'] for a in result['messages'][0]['assets']] == [asset]
    assert ctx.send(asset_ids=[asset]) == result
    with pytest.raises(Conflict, match='不同消息内容'):
        ctx.send(asset_ids=[])
    assert len(ctx.rows('daily_message_assets')) == len(ctx.calls) == 1
    assert all(p.closed == 1 for p in ctx.probes)


def test_topic_identity_rejects_change_before_replay(turn_run):
    from test_daily_context import _make_topic
    ctx = turn_run
    topic_id, _, _ = _make_topic(ctx.settings, ctx.persona['id'], 'contract-topic', '合成主题正文')
    first = ctx.send(topic_ids=[' ' + topic_id + ' ', topic_id])
    assert ctx.send(topic_ids=[topic_id]) == first
    with pytest.raises(Conflict, match='主题选择'):
        ctx.send(topic_ids=[])
    assert json.loads(ctx.rows('daily_turns')[0]['topic_ids']) == [topic_id]
    assert len(ctx.calls) == 1


@pytest.mark.parametrize('failure', ['model', 'assistant_save', 'cancel'])
def test_failed_attempt_preserves_source_and_retries_once(turn_run, monkeypatch, failure):
    ctx = turn_run
    original_model = daily_model_io._request_model
    original_reply = daily_tool_loop._reply_with_memory_tools
    if failure == 'model':
        def failed(*args, **kwargs):
            raise RuntimeError('synthetic provider failure')
        monkeypatch.setattr(daily_model_io, '_request_model', failed)
        expected = UpstreamFailure
    elif failure == 'assistant_save':
        conn = connect(ctx.settings.db_path)
        conn.execute("CREATE TRIGGER refuse_reply BEFORE INSERT ON daily_messages BEGIN SELECT RAISE(ABORT,'synthetic save failure'); END")
        conn.close()
        expected = ServiceUnavailable
    else:
        async def cancelled(*args, **kwargs):
            assert not kwargs['conn'].in_transaction
            raise asyncio.CancelledError()
        monkeypatch.setattr(daily_tool_loop, '_reply_with_memory_tools', cancelled)
        expected = asyncio.CancelledError
    with pytest.raises(expected):
        ctx.send()
    user = ctx.rows('daily_source_messages')[0]
    assert len(ctx.rows('daily_source_messages')) == 1 and user['content'] == '原始用户消息'
    assert not ctx.rows('daily_messages')
    assert all(p.closed == 1 for p in ctx.probes)
    if failure == 'cancel':
        assert ctx.rows('daily_turns')[0]['status'] == 'pending'
        assert daily_turn_run.recover_pending(ctx.settings) == 1
        assert ctx.rows('daily_turn_attempts')[0]['error_code'] == 'server_interrupted'
    else:
        assert ctx.rows('daily_turns')[0]['status'] == 'failed'
        expected_code = 'model_provider_failed' if failure == 'model' else 'assistant_persist_failed'
        assert ctx.rows('daily_turns')[0]['error_code'] == expected_code
        assert ctx.rows('daily_turn_attempts')[0]['error_code'] == expected_code
    monkeypatch.setattr(daily_model_io, '_request_model', original_model)
    monkeypatch.setattr(daily_tool_loop, '_reply_with_memory_tools', original_reply)
    if failure == 'assistant_save':
        conn = connect(ctx.settings.db_path)
        conn.execute('DROP TRIGGER refuse_reply')
        conn.close()
    result = ctx.send()
    assert result['turn']['status'] == 'completed' and result['turn']['attempt_count'] == 2
    assert ctx.rows('daily_source_messages') == [user]
    assert [a['status'] for a in ctx.rows('daily_turn_attempts')] == ['failed', 'completed']
    assert len(ctx.rows('daily_messages')) == 1
    assert ctx.send() == result
    assert all(p.closed == 1 for p in ctx.probes)


def test_existing_pending_turn_blocks_new_key_without_extra_source(turn_run, monkeypatch):
    ctx = turn_run
    async def cancelled(*args, **kwargs):
        raise asyncio.CancelledError()
    monkeypatch.setattr(daily_tool_loop, '_reply_with_memory_tools', cancelled)
    with pytest.raises(asyncio.CancelledError):
        ctx.send()
    for key in ('turn-contract-key', 'another-turn-key'):
        with pytest.raises(Conflict, match='处理中'):
            ctx.send(key=key)
    assert len(ctx.rows('daily_source_messages')) == len(ctx.rows('daily_turn_attempts')) == 1
    assert all(p.closed == 1 for p in ctx.probes)


def test_commit_failure_rolls_back_formal_reply_and_stream_completion(turn_run, monkeypatch):
    from concurrent.futures import Future
    from app.services import daily_chat_stream
    ctx = turn_run
    writer = daily_chat_stream.Writer(SimpleNamespace(settings=ctx.settings), Future(), False)
    monkeypatch.setattr(daily_chat_stream, 'current', lambda: writer)
    observed = []

    def fail_final_commit(probe, sql):
        if sql != 'COMMIT':
            return
        # Bypass this hook to inspect the real transaction immediately before commit.
        completed = sqlite3.Connection.execute(probe,
            "SELECT 1 FROM daily_chat_stream_events WHERE type='completed'").fetchone()
        if not completed:
            return
        observer = connect(ctx.settings.db_path)
        try:
            # Another connection cannot observe completion or the formal reply yet.
            assert not observer.execute('SELECT 1 FROM daily_messages').fetchone()
            assert not observer.execute("SELECT 1 FROM daily_chat_stream_events WHERE type='completed'").fetchone()
        finally:
            observer.close()
        observed.append(True)
        raise RuntimeError('synthetic final commit failure')

    ctx.faults.hook = fail_final_commit
    with pytest.raises(ServiceUnavailable, match='保存失败'):
        ctx.send()
    assert observed == [True]
    assert not ctx.rows('daily_messages')
    assert not [e for e in ctx.rows('daily_chat_stream_events') if e['type'] == 'completed']
    assert ctx.rows('daily_turns')[0]['error_code'] == 'assistant_persist_failed'
    assert len(ctx.rows('daily_source_messages')) == 1
    assert all(p.closed == 1 for p in ctx.probes)
