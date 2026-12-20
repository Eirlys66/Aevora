"""Chat advisories stay bounded regardless of diagnostic history size."""
from contextlib import closing
import json

from app.db import connect, tx


def test_notice_projection_clears_on_distillation_and_ignores_other_events(client, settings):
    persona = client.post('/api/daily/personas', json={'label': '容量提醒'}).json()
    cid = client.post('/api/daily/conversations', json={'persona_id': persona['id']}).json()['id']
    url = f'/api/daily/conversations/{cid}/context-notice'
    assert client.get(url).json() == {'notice': None}

    def record(kind, payload=None):
        with closing(connect(settings.db_path)) as conn, tx(conn):
            conn.execute("INSERT INTO daily_events(conversation_id,type,payload,created_at) VALUES(?,?,?,?)",
                         (cid, kind, json.dumps(payload or {}), '2026-12-12T00:00:00Z'))

    record('daily.context.notice', {'private_diagnostic': 'must not be transferred'})
    with closing(connect(settings.db_path)) as conn, tx(conn):
        conn.executemany("INSERT INTO daily_events(conversation_id,type,payload,created_at) VALUES(?,?,?,?)",
                         [(cid, 'daily.model.usage', '{"large":"diagnostic"}', '2026-12-12T00:00:00Z')] * 1201)
    data = client.get(url).json()
    assert data['notice']['type'] == 'daily.context.notice'
    assert set(data['notice']) == {'seq', 'type', 'created_at'}
    assert len(json.dumps(data)) < 200
    record('daily.distillation.succeeded')
    assert client.get(url).json() == {'notice': None}
    record('daily.distillation.failed')
    assert client.get(url).json() == {'notice': None}
    record('daily.context.notice')
    assert client.get(url).json()['notice']['seq'] > data['notice']['seq']
    other = client.post('/api/daily/conversations', json={'persona_id': persona['id']}).json()['id']
    assert client.get(f'/api/daily/conversations/{other}/context-notice').json() == {'notice': None}


def test_notice_requires_existing_conversation_and_auth(client):
    assert client.get('/api/daily/conversations/nonexistent/context-notice').status_code == 404
    client.headers.pop('Authorization', None)
    assert client.get('/api/daily/conversations/nonexistent/context-notice').status_code == 401
