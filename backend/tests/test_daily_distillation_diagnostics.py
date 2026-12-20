"""Failure diagnostics locate a bad stage without leaking source or provider data."""
import json
import logging
import pytest

from app.db import connect
from app.errors import UpstreamFailure
from app.services import daily_distillation as dd
from app.services.daily_distillation_diagnostics import AtomicDiagnostics
from test_daily_distillation import _make_model
from test_daily_distillation_operations import setup_chat, add_turns


def diagnostics(caplog):
    return [json.loads(r.getMessage().split(' ', 1)[1]) for r in caplog.records
            if r.getMessage().startswith('atomic_distillation_failed ')]


@pytest.mark.parametrize('failure,stage,reason,status', [
    ('http', 'request', 'provider_http_error', 429),
    ('timeout', 'request', 'provider_timeout', None),
    ('json', 'parse_json', 'invalid_output_json', None),
    ('items', 'validate_output', 'invalid_output_contract', None),
])
def test_failure_stage_is_logged_without_payload(client, settings, monkeypatch, caplog,
                                                 failure, stage, reason, status):
    _, cid = setup_chat(client, settings, monkeypatch)
    add_turns(client, cid, 0, 1)
    def model(*args, **kwargs):
        if failure == 'http':
            raise RuntimeError('模型服务返回 HTTP 429')
        if failure == 'timeout':
            try:
                raise TimeoutError('SECRET_PROVIDER_TOKEN source text')
            except TimeoutError as exc:
                raise RuntimeError('SECRET_UPSTREAM_BODY') from exc
        if failure == 'json':
            return {'content': 'SECRET_MODEL_BODY not JSON'}
        return {'content': json.dumps({'secret': 'SECRET_MODEL_BODY'})}
    with caplog.at_level(logging.WARNING), pytest.raises(UpstreamFailure):
        dd.run_distillation(settings, cid, request_model=model, intent='manual')
    [record] = diagnostics(caplog)
    assert (record['stage'], record['reason'], record['http_status']) == (stage, reason, status)
    assert record['conversation_id'] == cid and record['batch_id'].startswith('distill_')
    assert record['message_count'] == 2 and record['elapsed_ms'] >= 0
    assert 'SECRET_' not in caplog.text
    with connect(settings.db_path) as conn:
        assert conn.execute('SELECT status,error_code FROM daily_distillations WHERE conversation_id=?',
                            (cid,)).fetchone()[:] == ('failed', 'model_failed')
        assert conn.execute('SELECT COUNT(*) FROM daily_atomic_memories').fetchone()[0] == 0


def test_bad_source_in_second_batch_preserves_first_and_retry(client, settings, monkeypatch, caplog):
    _, cid = setup_chat(client, settings, monkeypatch)
    add_turns(client, cid, 0, 2)
    monkeypatch.setattr(dd, 'plan_even_prefix', lambda messages, **kw: (messages[:2], messages[2:], None))
    base = _make_model()
    calls = 0
    def model(profile, messages, tools=None):
        nonlocal calls
        calls += 1
        result = base(profile, messages, tools)
        if calls == 2:
            parsed = json.loads(result['content'])
            parsed['items'][0]['sources'] = [{'kind': 'user', 'message_id': 'SECRET_INVALID_REF'}]
            parsed['items'][0]['content'] = 'SECRET_MEMORY_BODY'
            result['content'] = json.dumps(parsed)
        return result
    with caplog.at_level(logging.WARNING), pytest.raises(UpstreamFailure):
        dd.run_distillation(settings, cid, request_model=model, intent='manual')
    [record] = diagnostics(caplog)
    assert (record['stage'], record['field'], record['item_ordinal'], record['reason']) == (
        'validate_item', 'sources', 1, 'invalid_source_references')
    assert 'SECRET_' not in caplog.text
    with connect(settings.db_path) as conn:
        rows = conn.execute('SELECT id,status FROM daily_distillations WHERE conversation_id=? ORDER BY rowid', (cid,)).fetchall()
        first = conn.execute('SELECT id,current_revision_id FROM daily_atomic_memories WHERE batch_id=?', (rows[0]['id'],)).fetchall()
    assert [r['status'] for r in rows] == ['succeeded', 'failed']
    dd.run_distillation(settings, cid, request_model=base, intent='manual')
    with connect(settings.db_path) as conn:
        assert [tuple(r) for r in conn.execute('SELECT id,current_revision_id FROM daily_atomic_memories WHERE batch_id=?', (rows[0]['id'],))] == [tuple(r) for r in first]
        assert conn.execute('SELECT status FROM daily_distillations WHERE id=?', (rows[1]['id'],)).fetchone()[0] == 'succeeded'


def test_unrecognized_exception_text_is_never_logged():
    diag = AtomicDiagnostics(stage='request')
    result = diag.failure(RuntimeError('HTTP 403 SECRET_TOKEN https://provider.invalid/private'))
    assert result['http_status'] is None
    assert result['reason'] == 'provider_request_failed'
    assert 'SECRET_' not in json.dumps(result)
