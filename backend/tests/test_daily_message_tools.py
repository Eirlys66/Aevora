import json

from app.services import daily_model_io
from app.db import connect, tx
from app.services import daily_message_tools
from test_daily_time_usage import _setup


def tool_reply(client, settings, monkeypatch):
    conv = _setup(client, monkeypatch)
    calls = []
    def model(profile, messages, tools=None):
        receipt = daily_model_io._MODEL_HTTP_RECEIPT.get()
        if receipt:
            receipt.set()
        calls.append(messages)
        if len(calls) == 1:
            return {'content': '检查工具。', 'tool_calls': [
                {'id': 'tools-one', 'type': 'function', 'function': {'name': 'list_memories', 'arguments': '{}'}},
                {'id': 'tools-two', 'type': 'function', 'function': {'name': 'unknown_example', 'arguments': '{}'}},
            ]}
        return {'content': '检查完成。', 'tool_calls': []}
    monkeypatch.setattr(daily_model_io, '_request_model', model)
    response = client.post(f'/api/daily/conversations/{conv}/turns', json={
        'content': '合成工具记录测试', 'idempotency_key': 'tool-evidence-test'})
    assert response.status_code == 200, response.text
    data = response.json()
    return conv, data['turn'], calls


def test_persistent_results_are_paged_scoped_and_read_only(client, settings, monkeypatch):
    conv, turn, calls = tool_reply(client, settings, monkeypatch)
    message = turn['assistant_message_id']
    url = f'/api/daily/conversations/{conv}/messages/{message}/tools'
    before = len(calls)
    first = client.get(url + '?limit=1').json()
    assert first['total'] == 2 and first['has_more'] and first['next_offset'] == 1
    assert first['items'][0]['name'] == 'list_memories'
    assert first['items'][0]['status'] == 'completed'
    assert first['items'][0]['delivered'] is True
    second = client.get(url + '?limit=1&offset=1').json()
    assert second['items'][0]['status'] == 'failed'
    assert '当前工具集合' in second['items'][0]['result']
    assert not second['has_more'] and len(calls) == before
    messages = client.get(f'/api/daily/conversations/{conv}/messages').json()['messages']
    assert next(m for m in messages if m['id'] == message)['tool_call_count'] == 2
    assert client.get(url.replace(conv, 'unrelated-conversation')).status_code == 404
    assert client.get(url.replace(message, turn['user_message_id'])).status_code == 404
    assert client.get(url + '?limit=21').status_code == 422
    # Prove this service opens mode=ro/query_only; no application connect/init path.
    import sqlite3
    from types import SimpleNamespace
    real = sqlite3.connect
    observed = []
    def readonly(filename, **kw):
        assert filename.endswith('?mode=ro') and kw.get('uri')
        conn = real(filename, **kw)
        conn.set_trace_callback(observed.append)
        return conn
    monkeypatch.setattr(daily_message_tools, 'sqlite3', SimpleNamespace(connect=readonly, Row=sqlite3.Row))
    assert client.get(url).status_code == 200
    assert 'PRAGMA query_only=ON' in observed
    assert not any(s.lstrip().upper().startswith(('UPDATE ', 'INSERT ', 'DELETE ')) for s in observed)
    assert len(calls) == before


def test_corrupt_evidence_is_not_displayed_as_success(client, settings, monkeypatch):
    conv, turn, _ = tool_reply(client, settings, monkeypatch)
    conn = connect(settings.db_path)
    with tx(conn):
        conn.execute("UPDATE daily_turn_context_items SET payload_json=? WHERE turn_id=? AND kind='tool_result' AND call_id='tools-one'",
                     (json.dumps({'content': 'forged success'}), turn['id']))
    conn.close()
    data = client.get(f"/api/daily/conversations/{conv}/messages/{turn['assistant_message_id']}/tools").json()
    assert data['state'] == 'partial'
    assert 'forged success' not in json.dumps(data)


def test_external_error_and_plaintext_are_rendered_without_executing():
    text, failed, _ = daily_message_tools._result('UNTRUSTED_EXTERNAL_DATA:\n{"ok":false,"error":"失败"}')
    assert failed and '失败' in text
    text, failed, _ = daily_message_tools._result('{"content":[{"type":"text","text":"<script>doNotRun()</script>"}]}')
    assert text == '<script>doNotRun()</script>' and not failed
