"""既有连接收尾缺口的独立探针；拒绝结果与关闭责任分别断言。"""

from app.services import daily_distillation
from app.services import daily_turn_run
import hashlib
import pytest

from app.db import connect
from app.errors import InvalidRequest
from test_daily_turn_run import turn_run


@pytest.mark.parametrize('case', ['missing', 'foreign', 'not_ready', 'asset_query', 'digest'])
def test_connection_closes_before_request_transaction(turn_run, client, monkeypatch, case):
    ctx = turn_run
    asset = 'nonexistent-asset'
    if case == 'foreign':
        other = client.post('/api/daily/conversations', json={'persona_id': ctx.persona['id']}).json()
        asset = ctx.upload(other)
    elif case in ('not_ready', 'digest'):
        asset = ctx.upload()
        if case == 'not_ready':
            conn = connect(ctx.settings.db_path)
            conn.execute("UPDATE daily_assets SET status='unavailable' WHERE id=?", (asset,))
            conn.close()
    if case == 'asset_query':
        def query_failure(probe, sql):
            if sql.startswith('SELECT * FROM daily_assets'):
                raise RuntimeError('synthetic asset query failure')
        ctx.faults.hook = query_failure
    if case == 'digest':
        def digest_failure(*args):
            raise RuntimeError('synthetic digest failure')
        monkeypatch.setattr(hashlib, 'sha256', digest_failure)
    error, message = {
        'missing': (InvalidRequest, f'附件不存在：{asset}'),
        'foreign': (InvalidRequest, f'附件属于其他会话，不能跨会话发送：{asset}'),
        'not_ready': (InvalidRequest, f'附件尚未就绪：{asset}'),
        'asset_query': (RuntimeError, 'synthetic asset query failure'),
        'digest': (RuntimeError, 'synthetic digest failure'),
    }[case]
    with pytest.raises(error) as exc:
        ctx.send(asset_ids=[asset])
    assert str(exc.value) == message
    assert len(ctx.probes) == 1
    assert ctx.probes[0].closed == 1
    assert not ctx.rows('daily_turns') and not ctx.calls


@pytest.mark.parametrize('kwargs', [{'text': '   '}, {'asset_ids': [str(i) for i in range(99)]}, {'topic_ids': list('abcdef')}])
def test_validation_before_connect_opens_nothing(turn_run, kwargs):
    with pytest.raises(InvalidRequest):
        turn_run.send(**kwargs)
    assert not turn_run.probes


def test_context_exception_closes_and_keeps_recoverable_source(turn_run, monkeypatch):
    def failed(*args, **kwargs):
        raise RuntimeError('synthetic context failure')
    monkeypatch.setattr(daily_distillation, 'select_atomic_memories_for_injection', failed)
    with pytest.raises(RuntimeError, match='synthetic context failure'):
        turn_run.send()
    assert all(p.closed == 1 for p in turn_run.probes)
    assert turn_run.rows('daily_source_messages')[0]['content'] == '原始用户消息'
    assert turn_run.rows('daily_turns')[0]['status'] == 'pending'
    assert daily_turn_run.recover_pending(turn_run.settings) == 1


def test_connection_failure_preserves_error_without_close(turn_run, monkeypatch):
    def failed(path):
        raise RuntimeError('synthetic open failure')
    monkeypatch.setattr(daily_turn_run, 'connect', failed)
    with pytest.raises(RuntimeError, match='synthetic open failure'):
        turn_run.send()
    assert not turn_run.probes
