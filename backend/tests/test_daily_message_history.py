"""隔离库中的大历史、游标边界、旧接口与权限归属。"""
from contextlib import closing

import pytest

from app.db import connect, tx


@pytest.fixture
def history(client, settings):
    persona = client.post('/api/daily/personas', json={'label': '历史分页'}).json()
    conversation = client.post('/api/daily/conversations', json={'persona_id': persona['id']}).json()
    cid, now = conversation['id'], conversation['created_at']
    with closing(connect(settings.db_path)) as conn, tx(conn):
        for i in range(1001):
            turn, user, reply = f'turn-{i}', f'user-{i}', f'reply-{i}'
            conn.execute("INSERT INTO daily_turns "
                         "(id,conversation_id,seq,idempotency_key,request_digest,status,user_message_id,"
                         "created_at,updated_at) VALUES (?,?,?,?,?,'completed',?,?,?)",
                         (turn, cid, i + 1, turn, 'digest', user, now, now))
            conn.execute("INSERT INTO daily_source_messages (id,conversation_id,turn_id,content,created_at) "
                         "VALUES (?,?,?,?,?)", (user, cid, turn, f'输入 {i}', now))
            conn.execute("INSERT INTO daily_messages (id,conversation_id,turn_id,content,created_at) "
                         "VALUES (?,?,?,?,?)", (reply, cid, turn, f'回复 {i}', now))
            conn.execute("UPDATE daily_turns SET assistant_message_id=? WHERE id=?", (reply, turn))
    return cid


def page(client, cid, **query):
    response = client.get(f'/api/daily/conversations/{cid}/messages', params={'paged': True, 'limit': 60, **query})
    assert response.status_code == 200, response.text
    return response.json()


def test_history_beyond_1000_is_reachable_without_duplicates(client, history):
    result = page(client, history)
    assert len(result['messages']) == 60
    assert result['messages'][-1]['id'] == 'reply-1000'
    assert result['has_newer'] is False
    ids = [message['id'] for message in result['messages']]
    while result['has_older']:
        result = page(client, history, before=result['messages'][0]['id'])
        ids = [message['id'] for message in result['messages']] + ids
    expected = [ident for i in range(1001) for ident in (f'user-{i}', f'reply-{i}')]
    assert ids == expected


def test_source_jump_and_forward_pages_preserve_order(client, history):
    result = page(client, history, around='reply-1')
    assert 'reply-1' in [message['id'] for message in result['messages']]
    assert result['has_newer'] is True
    ids = [message['id'] for message in result['messages']]
    while result['has_newer']:
        result = page(client, history, after=ids[-1])
        ids.extend(message['id'] for message in result['messages'])
    assert ids == [ident for i in range(1001) for ident in (f'user-{i}', f'reply-{i}')]


def test_empty_cursor_pages_and_legacy_contract(client, history):
    assert page(client, history, before='user-0')['messages'] == []
    assert page(client, history, after='reply-1000')['messages'] == []
    around = page(client, history, around='reply-900', limit=1)
    assert [message['id'] for message in around['messages']] == ['reply-900']
    assert around['has_older'] and around['has_newer']
    response = client.get(f'/api/daily/conversations/{history}/messages')
    assert set(response.json()) == {'messages'}
    assert len(response.json()['messages']) == 500
    assert response.json()['messages'][-1]['tool_call_count'] == 0


def test_cursor_is_scoped_to_conversation(client, history):
    persona = client.post('/api/daily/personas', json={'label': '另一个人格'}).json()
    other = client.post('/api/daily/conversations', json={'persona_id': persona['id']}).json()['id']
    for cursor in ('user-0', 'missing'):
        response = client.get(f'/api/daily/conversations/{other}/messages', params={'paged': True, 'around': cursor})
        assert response.status_code == 404
    assert page(client, other) == {'messages': [], 'has_older': False, 'has_newer': False}
    assert client.get('/api/daily/conversations/missing/messages', params={'paged': True}).status_code == 404


def test_ambiguous_cursor_is_rejected_and_endpoint_stays_authenticated(client, history):
    url = f'/api/daily/conversations/{history}/messages'
    assert client.get(url, params={'paged': True, 'before': 'user-0', 'after': 'reply-1'}).status_code == 422
    assert client.get(url, params={'paged': True}, headers={'Authorization': 'Bearer invalid'}).status_code == 401
