"""Split atomic batches retain their operation group through failures and retries."""
import json
import pytest
from app.db import connect, tx
from app.errors import UpstreamFailure
from app.services import daily_distillation as dd
from test_daily_distillation import _persona, _conversation, _configure, _make_model, _send


def setup_chat(client, settings, monkeypatch):
    p = _persona(client)
    conv = _conversation(client, p['id'])['id']
    _configure(client, 'assistant_primary')
    _configure(client, 'memory_processing')
    monkeypatch.setattr('app.services.daily_model_io._request_model', _make_model())
    assert client.patch(f'/api/daily/conversations/{conv}', json={'distill_mode': 'manual'}).status_code == 200
    return p, conv


def add_turns(client, conv, start, count):
    for i in range(start, start + count):
        assert _send(client, conv, f'原文 {i}', key=f'operation-{i}').status_code == 200


def test_only_latest_operation_but_all_its_batches(client, settings, monkeypatch):
    _, conv = setup_chat(client, settings, monkeypatch)
    add_turns(client, conv, 0, 2)
    first = dd.run_distillation(settings, conv, request_model=_make_model(), intent='manual')
    add_turns(client, conv, 2, 4)
    monkeypatch.setattr(dd, 'plan_even_prefix', lambda messages, **kw: (messages[:2], messages[2:], None))
    second = dd.run_distillation(settings, conv, request_model=_make_model(), intent='manual')
    selected = dd.select_atomic_memories_for_injection(settings, conv)
    assert len(selected['injected']) == 4
    assert {r['batch_id'] for r in selected['injected']} == {b['batch_id'] for b in second['batches']}
    assert first['operation_id'] != second['operation_id']
    conn = connect(settings.db_path)
    assert conn.execute("SELECT status FROM daily_distillations WHERE id=?", (first['batch_id'],)).fetchone()[0] == 'succeeded'
    conn.close()


def test_partial_failure_and_retry_keep_successful_siblings(client, settings, monkeypatch):
    _, conv = setup_chat(client, settings, monkeypatch)
    add_turns(client, conv, 0, 3)
    monkeypatch.setattr(dd, 'plan_even_prefix', lambda messages, **kw: (messages[:2], messages[2:], None))
    calls = 0
    base = _make_model()
    def fail_second(profile, messages, tools=None):
        nonlocal calls
        calls += 1
        if calls > 1:
            raise TimeoutError('synthetic failure')
        return base(profile, messages, tools)
    with pytest.raises(UpstreamFailure):
        dd.run_distillation(settings, conv, request_model=fail_second, intent='manual')
    conn = connect(settings.db_path)
    rows = conn.execute('SELECT operation_id,status FROM daily_distillations WHERE conversation_id=? ORDER BY rowid', (conv,)).fetchall()
    conn.close()
    assert [r['status'] for r in rows] == ['succeeded', 'failed']
    assert rows[0]['operation_id'] == rows[1]['operation_id']
    result = dd.run_distillation(settings, conv, request_model=base, intent='manual')
    selected = dd.select_atomic_memories_for_injection(settings, conv)['injected']
    assert len(selected) == 3
    assert {r['operation_id'] for r in selected} == {result['operation_id']}


def test_rows_without_operation_are_not_guessed_into_one_group(client, settings, monkeypatch):
    _, conv = setup_chat(client, settings, monkeypatch)
    add_turns(client, conv, 0, 2)
    monkeypatch.setattr(dd, 'plan_even_prefix', lambda messages, **kw: (messages[:2], messages[2:], None))
    result = dd.run_distillation(settings, conv, request_model=_make_model(), intent='manual')
    conn = connect(settings.db_path)
    with tx(conn):
        conn.execute('UPDATE daily_distillations SET operation_id=NULL WHERE conversation_id=?', (conv,))
    conn.close()
    selected = dd.select_atomic_memories_for_injection(settings, conv)['injected']
    assert {r['batch_id'] for r in selected} == {result['batches'][-1]['batch_id']}
