"""Current distillation survives failures and ownership changes without old tables."""
from contextlib import closing
from dataclasses import fields
import json

import pytest

from app.config import Settings, get_settings
from app.db import connect, tx
from app.errors import Conflict, UpstreamFailure
from app.services import daily_distillation as distill, daily_atomic_memories as atoms
from app.services import daily_recall_engine as recall, memory_prompts
from cleanup_fixtures import without_legacy_tables
from memory_fixtures import _persona, _conversation, _seed_turns, _configure


@pytest.fixture
def case(client, settings):
    without_legacy_tables(settings)
    persona = _persona(client)['id']
    conversation = _conversation(client, persona)['id']
    _seed_turns(settings, conversation, 2)
    _configure(client, 'memory_processing')
    client.patch(f'/api/daily/conversations/{conversation}', json={'distill_mode':'manual'})
    return persona, conversation


def model(settings, conversation, calls, callback=None):
    def request(profile, messages):
        calls.append(messages)
        # A model request must happen outside the DB write transaction.
        with closing(connect(settings.db_path)) as other:
            other.execute('BEGIN IMMEDIATE')
            other.rollback()
            row = other.execute('SELECT output_kind,status FROM daily_distillations WHERE conversation_id=? ORDER BY rowid DESC LIMIT 1', (conversation,)).fetchone()
            assert tuple(row) == ('atomic','running')
        if callback:
            callback()
        source = json.loads(messages[1]['content'])['messages'][0]
        return {'content':json.dumps({'items':[{'domain':'life','content':'我会提前核对安排。',
            'sources':[{'kind':source['role'],'message_id':source['message_id']}],
            'event_date_precision':'unknown','epistemic_status':'reported'}]})}
    return request


def current(settings, conversation):
    with closing(connect(settings.db_path)) as conn:
        return dict(conn.execute('SELECT * FROM daily_distillations WHERE conversation_id=? ORDER BY rowid DESC LIMIT 1', (conversation,)).fetchone())


def test_architecture_environment_cannot_restore_retired_paths(settings, monkeypatch):
    retired = {'distill_atomic_enabled','recall_engine','recall_v3_enabled','material_judge_enabled','topic_digest_enabled','topic_update_enabled'}
    assert not retired & {field.name for field in fields(Settings)}
    for name,value in {'AEVORA_DISTILL_ATOMIC':'0','AEVORA_RECALL_ENGINE':'v1','AEVORA_RECALL_V3':'0',
                       'AEVORA_MATERIAL_JUDGE':'1','AEVORA_TOPIC_DIGEST':'1','AEVORA_TOPIC_UPDATE':'1'}.items():
        monkeypatch.setenv(name,value)
    get_settings.cache_clear()
    try:
        loaded = get_settings()
        assert recall.engine_name(loaded) == 'v3'
        assert not any(hasattr(loaded, name) for name in retired)
    finally:
        get_settings.cache_clear()


def test_fixed_atomic_path_and_prompt_snapshot_before_write_lock(client, settings, case):
    persona, conversation = case
    original = memory_prompts.load(settings, 'distill_atomic')
    memory_prompts.change(settings, 'distill_atomic', expected_revision=original.revision,
                         request_id='b3-prompt-snapshot', body=original.body+'\n原子整理核验标记。')
    calls = []
    result = distill.run_distillation(settings, conversation, request_model=model(settings, conversation, calls), intent='manual')
    assert result['output_kind'] == 'atomic' and result['atomic_count'] == 1
    assert '原子整理核验标记。' in calls[0][0]['content']
    assert current(settings, conversation)['output_kind'] == 'atomic'
    with pytest.raises(Conflict, match='暂无未整理'):
        distill.run_distillation(settings, conversation, request_model=lambda *_:pytest.fail('processed scope repeated'), intent='manual')


@pytest.mark.parametrize('failure', ['file','publish'])
def test_failed_publication_stages_and_recovers_without_model(settings, case, monkeypatch, failure):
    persona, conversation = case
    calls = []
    attr = 'materialize_batch_snapshot' if failure == 'file' else 'insert_batch_atomic_memories_tx'
    original = getattr(atoms, attr)
    def broken(*args, **kwargs):
        if failure == 'publish':
            original(*args, **kwargs)
        raise OSError('synthetic publication failure')
    monkeypatch.setattr(atoms, attr, broken)
    with pytest.raises(UpstreamFailure):
        distill.run_distillation(settings, conversation, request_model=model(settings, conversation, calls), intent='manual')
    row = current(settings, conversation)
    assert row['status'] == 'staged' and row['output_kind'] == 'atomic' and row['staged_items_json']
    with closing(connect(settings.db_path)) as conn:
        assert conn.execute('SELECT COUNT(*) FROM daily_atomic_memories').fetchone()[0] == 0
        assert not conn.execute('SELECT distill_owner FROM daily_conversations WHERE id=?', (conversation,)).fetchone()[0]
    monkeypatch.setattr(atoms, attr, original)
    result = distill.run_distillation(settings, conversation, request_model=lambda *_:pytest.fail('staged output regenerated'), intent='manual')
    assert result['status'] == 'succeeded' and result['batch_id'] == row['id'] and len(calls) == 1
    assert result['atomic_count'] == 1


def test_expired_owner_stages_but_cannot_publish(settings, case):
    _, conversation = case
    calls = []
    def expire():
        with closing(connect(settings.db_path)) as conn, tx(conn):
            conn.execute("UPDATE daily_conversations SET distill_expires_at='2000-01-01T00:00:00Z' WHERE id=?", (conversation,))
    with pytest.raises(Conflict, match='暂存'):
        distill.run_distillation(settings, conversation, request_model=model(settings, conversation, calls, expire), intent='manual')
    assert current(settings, conversation)['status'] == 'staged'
    result = distill.run_distillation(settings, conversation, request_model=lambda *_:pytest.fail('expired staged result regenerated'), intent='manual')
    assert result['status'] == 'succeeded' and len(calls) == 1


def test_late_owner_cannot_replace_new_owner_or_staged_items(settings, case):
    _, conversation = case
    calls = []
    def takeover():
        with closing(connect(settings.db_path)) as conn, tx(conn):
            conn.execute("UPDATE daily_conversations SET distill_owner='replacement',distill_expires_at='2099-01-01T00:00:00Z' WHERE id=?", (conversation,))
            conn.execute("UPDATE daily_distillations SET owner_token='replacement',staged_items_json='[]' WHERE conversation_id=?", (conversation,))
    with pytest.raises(Conflict, match='接管'):
        distill.run_distillation(settings, conversation, request_model=model(settings, conversation, calls, takeover), intent='manual')
    row = current(settings, conversation)
    assert row['owner_token'] == 'replacement' and row['staged_items_json'] == '[]'
    with closing(connect(settings.db_path)) as conn:
        assert conn.execute('SELECT COUNT(*) FROM daily_atomic_memories').fetchone()[0] == 0
        assert conn.execute('SELECT distill_owner FROM daily_conversations WHERE id=?',(conversation,)).fetchone()[0] == 'replacement'


def test_retired_saved_profiles_and_prompt_slots_are_preserved(client, settings, case):
    from app import model_profiles
    path = settings.db_path.parent / 'model_profiles.json'
    profiles = json.loads(path.read_text())
    legacy = {'base_url':'https://provider.invalid/v1','model':'retired-synthetic','api_key':'synthetic-preserved',
              'max_input_tokens':200000,'hard_input_tokens':200000}
    profiles['material_judge'] = legacy.copy()
    profiles['topic_digest'] = legacy.copy()
    path.write_text(json.dumps(profiles))
    model_profiles.validate_saved_profiles(settings)
    result = client.get('/api/daily/model-profiles').json()
    assert not {'material_judge','topic_digest'} & set(result['roles'])
    retired = client.put('/api/daily/model-profiles/material_judge', json=legacy)
    assert retired.status_code == 422 and retired.json()['error']['message'] == '未知模型角色'
    _configure(client,'embedding')
    after = json.loads(path.read_text())
    assert after['material_judge'] == profiles['material_judge'] and after['topic_digest'] == profiles['topic_digest']
    with closing(connect(settings.db_path)) as conn, tx(conn):
        conn.execute("INSERT INTO daily_memory_prompts (key,current_body,current_revision,current_saved_at,previous_body,previous_revision,previous_saved_at,last_request_id,last_request_digest) VALUES ('material_judge','旧要求当前','old-current','2026-01-01','旧要求前版','old-previous','2025-01-01','preserved-request','preserved-digest')")
        before = tuple(conn.execute("SELECT * FROM daily_memory_prompts WHERE key='material_judge'").fetchone())
    assert 'material_judge' not in {item['key'] for item in memory_prompts.list_prompts(settings)['items']}
    with closing(connect(settings.db_path)) as conn:
        assert tuple(conn.execute("SELECT * FROM daily_memory_prompts WHERE key='material_judge'").fetchone()) == before
