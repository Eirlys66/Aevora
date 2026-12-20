"""人格／会话边界：省略与清空、计时与暂停、事件事务。"""
from contextlib import closing
import hashlib

import pytest

from app.db import connect, tx
from app.errors import InvalidRequest
from app.services import daily_conversations
from app.services import daily_personas
from app.services import notifications


@pytest.fixture
def conversation(client):
    persona = client.post('/api/daily/personas', json={'label': '会话契约'}).json()
    response = client.post('/api/daily/conversations', json={
        'persona_id': persona['id'], 'distill_mode': 'idle',
        'distill_idle_minutes': 30, 'distill_idle_min_messages': 20,
    })
    assert response.status_code == 201, response.text
    return response.json()


def test_omitted_settings_and_explicit_null_are_distinct(client, settings, conversation):
    ident = conversation['id']
    daily_conversations.update_conversation_settings(settings, ident, retain_count=25)
    with closing(connect(settings.db_path)) as conn, tx(conn):
        conn.execute("UPDATE daily_conversations SET distill_idle_anchor_at=?,"
                     "distill_auto_paused=1,distill_auto_error='test failure' WHERE id=?",
                     ('2020-01-01T00:00:00Z', ident))
    for result in (
        daily_conversations.update_conversation_settings(settings, ident),
        client.patch(f'/api/daily/conversations/{ident}', json={}).json(),
    ):
        assert result['retain_count'] == 25
        assert result['distill_mode'] == 'idle'
        assert result['distill_idle_minutes'] == 30
        assert result['distill_idle_min_messages'] == 20
        assert result['distill_idle_anchor_at'] == '2020-01-01T00:00:00Z'
        assert result['distill_auto_paused'] == 1
        assert result['distill_auto_error'] == 'test failure'

    response = client.patch(f'/api/daily/conversations/{ident}', json={
        'retain_count': None, 'distill_idle_minutes': None, 'distill_idle_min_messages': None,
    })
    assert response.status_code == 200, response.text
    result = response.json()
    assert result['retain_count'] is None
    assert result['distill_idle_minutes'] is None
    assert result['distill_idle_min_messages'] is None
    assert result['distill_idle_anchor_at'] != '2020-01-01T00:00:00Z'
    assert result['distill_auto_paused'] == 1
    assert result['distill_auto_error'] == 'test failure'


@pytest.mark.parametrize('replying', [False, True])
def test_idle_settings_restart_clock_without_clearing_failure_pause(
    client, settings, conversation, replying,
):
    ident = conversation['id']
    with closing(connect(settings.db_path)) as conn, tx(conn):
        conn.execute("UPDATE daily_conversations SET distill_idle_anchor_at=?,"
                     "distill_auto_paused=1,distill_auto_error='test failure' WHERE id=?",
                     ('2020-01-01T00:00:00Z', ident))
        if replying:
            conn.execute("INSERT INTO daily_turns "
                         "(id,conversation_id,seq,idempotency_key,request_digest,status,user_message_id,created_at,updated_at) "
                         "VALUES ('pending-turn',?,1,'pending-key','digest','pending','pending-source',?,?)",
                         (ident, conversation['created_at'], conversation['created_at']))
            conn.execute("INSERT INTO daily_source_messages "
                         "(id,conversation_id,turn_id,content,created_at) "
                         "VALUES ('pending-source',?,'pending-turn','输入',?)",
                         (ident, conversation['created_at']))
    result = daily_conversations.update_conversation_settings(settings, ident, idle_minutes=40)
    if replying:
        assert result['distill_idle_anchor_at'] is None
    else:
        assert result['distill_idle_anchor_at'] not in (None, '2020-01-01T00:00:00Z')
    assert result['distill_auto_paused'] == 1
    assert result['distill_auto_error'] == 'test failure'
    result = daily_conversations.update_conversation_settings(settings, ident, mode='manual')
    assert result['distill_idle_anchor_at'] is None
    assert result['distill_idle_minutes'] == 40
    assert result['distill_auto_paused'] == 1


def test_rename_changes_only_display_name_and_preserves_idle_state(client, settings, conversation):
    ident = conversation['id']
    with closing(connect(settings.db_path)) as conn, tx(conn):
        conn.execute("UPDATE daily_conversations SET distill_idle_anchor_at=?,"
                     "distill_auto_paused=1,distill_auto_error='keep failure' WHERE id=?",
                     ('2020-01-01T00:00:00Z', ident))
    before = daily_conversations.conversation_detail(settings, ident)
    response = client.patch(f'/api/daily/conversations/{ident}/title', json={'title': '  自定义窗口  '})
    assert response.status_code == 200, response.text
    after = response.json()
    assert after['title'] == '自定义窗口'
    assert {key: value for key, value in after.items() if key not in ('title', 'updated_at')} == {
        key: value for key, value in before.items() if key not in ('title', 'updated_at')}
    listing = client.get(f"/api/daily/personas/{conversation['persona_id']}/conversations").json()
    assert listing['conversations'][0]['title'] == '自定义窗口'


@pytest.mark.parametrize('title', ['', '   ', None, '名' * 201])
def test_invalid_rename_does_not_change_conversation(client, settings, conversation, title):
    ident = conversation['id']
    before = daily_conversations.conversation_detail(settings, ident)
    response = client.patch(f'/api/daily/conversations/{ident}/title', json={'title': title})
    assert response.status_code in (400, 422), response.text
    assert daily_conversations.conversation_detail(settings, ident) == before


def test_archived_or_missing_conversation_cannot_be_renamed(client, conversation):
    ident = conversation['id']
    preview = client.get(f'/api/daily/conversations/{ident}/deletion-impact').json()
    response = client.request('DELETE', f'/api/daily/conversations/{ident}', json={'plan_digest': preview['plan_digest']})
    assert response.status_code == 200, response.text
    for target in (ident, 'conversation_missing'):
        assert client.patch(f'/api/daily/conversations/{target}/title', json={'title': '新名称'}).status_code == 404


def test_conversation_create_and_event_notification_roll_back_together(
    client, settings, monkeypatch,
):
    persona = daily_personas.create_persona(settings, {'label': '事件事务'})

    def fail(conn, conversation_id, kind, payload):
        assert conn.execute('SELECT 1 FROM daily_conversations WHERE id=?',
                            (conversation_id,)).fetchone()
        assert conn.execute('SELECT 1 FROM daily_events WHERE conversation_id=? AND type=?',
                            (conversation_id, kind)).fetchone()
        assert payload == {'persona_id': persona['id']}
        raise RuntimeError('notification failure')

    monkeypatch.setattr(notifications, 'conversation_event', fail)
    with pytest.raises(RuntimeError, match='notification failure'):
        daily_conversations.create_conversation(settings, persona['id'], '事务')
    assert daily_conversations.list_conversations(settings, persona['id']) == []
    with closing(connect(settings.db_path)) as conn:
        assert conn.execute('SELECT COUNT(*) FROM daily_events').fetchone()[0] == 0


def test_event_cursor_order_and_empty_page_are_preserved(client, settings, conversation):
    ident = conversation['id']
    with closing(connect(settings.db_path)) as conn, tx(conn):
        for value in range(3):
            daily_conversations._event(conn, ident, None, 'daily.test.contract', {'value': value})
    first = client.get(f'/api/daily/conversations/{ident}/events', params={'limit': 2}).json()
    assert [event['type'] for event in first['events']] == [
        'daily.conversation.created', 'daily.test.contract',
    ]
    assert first['has_more'] is True
    second = daily_conversations.list_events(settings, ident, after=first['next_cursor'], limit=2)
    assert [event['payload'] for event in second['events']] == [{'value': 1}, {'value': 2}]
    assert second['next_cursor'] > first['next_cursor']
    empty = daily_conversations.list_events(settings, ident, after=second['next_cursor'])
    assert empty == {'events': [], 'next_cursor': second['next_cursor'], 'has_more': False}


@pytest.mark.parametrize('revision', [None, True, '1', 0, -1])
def test_persona_service_rejects_invalid_revision_without_writes(client, settings, revision):
    persona = daily_personas.create_persona(settings, {'label': '版本校验', 'ai_persona': '原设定'})
    with pytest.raises(InvalidRequest, match='expected_revision'):
        daily_personas.update_persona(settings, persona['id'], {'label': '不应写入', 'expected_revision': revision})
    assert daily_personas.list_personas(settings) == [persona]


def test_archive_retains_messages_assets_memory_sources_and_files(client, settings):
    from app.services import daily_assets, daily_atomic_memories, daily_domains
    from test_daily_assets import _upload
    from test_daily_atomic_memories import _seed_persona_and_messages

    persona_id, ident = _seed_persona_and_messages(client, settings)
    upload = _upload(client, persona_id, ident)
    assert upload.status_code == 201, upload.text
    asset_id = upload.json()['asset']['id']
    domain = daily_domains.list_domains(settings, persona_id)[0]
    daily_atomic_memories.materialize_batch_snapshot(
        settings, persona_id=persona_id, batch_id='batch_1', payload={'contract': 'archive'},
    )
    with closing(connect(settings.db_path)) as conn, tx(conn):
        daily_assets.bind_message_assets(
            conn, turn_id='turn_1', source_message_id='umsg_1', assistant_message_id=None,
            asset_ids=[asset_id], purpose='user_attachment', persona_id=persona_id,
            conversation_id=ident,
        )
        source = conn.execute('SELECT content FROM daily_source_messages WHERE id=?', ('umsg_1',)).fetchone()[0]
        daily_atomic_memories.insert_batch_atomic_memories_tx(
            conn, settings, batch_id='batch_1', persona_id=persona_id, conversation_id=ident,
            items=[{'content': '保留来源的原子记忆', 'domain_id': domain['id'],
                    'event_date_precision': 'unknown', 'epistemic_status': 'confirmed',
                    'sources': [{'kind': 'user', 'message_id': 'umsg_1', 'turn_id': 'turn_1',
                                 'content_sha256': hashlib.sha256(source.encode()).hexdigest()}]}],
            enqueue_index=False,
        )

    tables = ('daily_turns', 'daily_source_messages', 'daily_messages', 'daily_assets',
              'daily_message_assets', 'daily_distillations', 'daily_atomic_memories',
              'daily_atomic_memory_revisions', 'daily_atomic_memory_sources')

    def rows():
        with closing(connect(settings.db_path)) as conn:
            return {table: [tuple(row) for row in conn.execute(f'SELECT * FROM {table} ORDER BY rowid')]
                    for table in tables}

    def files():
        roots = (settings.daily_media_dir, settings.db_path.parent / 'memories')
        return {str(path): path.read_bytes() for root in roots for path in root.rglob('*') if path.is_file()}

    before_rows, before_files = rows(), files()
    assert all(before_rows.values())
    assert before_files
    preview = client.get(f'/api/daily/conversations/{ident}/deletion-impact').json()
    response = client.request('DELETE', f'/api/daily/conversations/{ident}',
                              json={'plan_digest': preview['plan_digest']})
    assert response.status_code == 200, response.text
    assert response.json()['backend_records_retained'] is True
    assert rows() == before_rows
    assert files() == before_files
    assert daily_conversations.list_conversations(settings, persona_id) == []
    assert daily_conversations.conversation_detail(settings, ident)['archived_at']
    messages = daily_conversations.list_messages(settings, ident)
    assert [message['id'] for message in messages] == ['umsg_1', 'amsg_1']
    assert messages[0]['assets'][0]['asset_id'] == asset_id
    repeated = daily_conversations.archive_conversation_window(settings, ident, '')
    assert repeated['already_archived'] is True
    events = daily_conversations.list_events(settings, ident)['events']
    assert [event['type'] for event in events].count('daily.conversation.window_archived') == 1
