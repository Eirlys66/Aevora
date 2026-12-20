"""Daily payload ordering, stable time anchors and provider-reported cache usage."""

from app.services import daily_chat_context
import pytest

from app.services import daily_model_io
from app.db import connect, tx
from app.services import daily_distillation, daily_usage
from app.services.daily_time import message_time


@pytest.mark.parametrize('usage,cached,ratio', [
    ({'prompt_tokens': 100, 'prompt_tokens_details': {'cached_tokens': 60}}, 60, .6),
    ({'prompt_tokens': 100, 'prompt_cache_hit_tokens': 0}, 0, 0),
    ({'input_tokens': 100, 'input_tokens_details': {'cached_tokens': 25}}, 25, .25),
    ({'prompt_tokens': 100}, None, None),
    ({'prompt_tokens': 100, 'prompt_tokens_details': {'cached_tokens': 101}}, None, None),
    ({'prompt_tokens': 100, 'prompt_cache_hit_tokens': True}, None, None),
    (None, None, None),
])
def test_usage_normalization(usage, cached, ratio):
    normalized = daily_usage.normalize(usage)
    assert normalized['cached_tokens'] == cached
    assert normalized['hit_ratio'] == ratio


def test_tools_and_time_rule_precede_dynamic_recall():
    persona = dict(ai_persona='PERSONA', user_persona='', prompt_enabled=True, system_prompt='RULES')
    def build(recall):
        return daily_chat_context._openai_messages(persona, [{'role': 'user', 'content': 'BODY'}], memory_tools=True,
                                      external_tool_context='GUIDE', recall_context=recall)
    first, second = build('RECALL_ONE'), build('RECALL_TWO')
    system = first[0]['content']
    assert system.index('PERSONA') < system.index('【工具与行动能力】') < system.index('GUIDE')
    assert first[0] == second[0]
    assert 'RECALL_ONE' not in system and first[1]['content'] == 'RECALL_ONE'
    assert first[2]['content'] == 'BODY'


def _setup(client, monkeypatch):
    persona = client.post('/api/daily/personas', json={'label': '时间缓存测试'}).json()
    conv = client.post('/api/daily/conversations', json={'persona_id': persona['id']}).json()['id']
    assert client.put('/api/daily/model-profiles/assistant_primary', json={
        'base_url': 'https://provider.invalid/v1', 'model': 'test-model', 'api_key': 'synthetic',
    }).status_code == 200
    monkeypatch.setattr(daily_chat_context, '_persona_cognition', _empty_cognition)
    return conv


async def _empty_cognition(*args):
    return {'resident_context': '', 'residency_persona_context': ''}


def _send(client, conv, key):
    result = client.post(f'/api/daily/conversations/{conv}/turns', json={'content': '你好', 'idempotency_key': key})
    assert result.status_code == 200, result.text
    return result.json()


def test_tool_chain_usage_aggregate_and_time_stability(client, settings, monkeypatch):
    conv = _setup(client, monkeypatch)
    seen = []
    def model(profile, messages, tools=None):
        seen.append([dict(m) for m in messages])
        if len(seen) == 1:
            return {'content': '', 'tool_calls': [{'id': 'cache-call', 'type': 'function', 'function': {
                'name': 'list_memories', 'arguments': '{}'}}],
                'usage': {'prompt_tokens': 100, 'prompt_tokens_details': {'cached_tokens': 50}}}
        return {'content': '回复', 'tool_calls': [], 'usage': {'prompt_tokens': 200, 'prompt_cache_hit_tokens': 150}}
    monkeypatch.setattr(daily_model_io, '_request_model', model)
    _send(client, conv, 'cache-usage-request-00001')
    status = daily_distillation.latest_status(settings, conv)
    assert status['cache_usage']['cached_tokens'] == 200
    assert status['cache_usage']['prompt_tokens'] == 300
    assert status['cache_usage']['hit_ratio'] == pytest.approx(2 / 3)
    assert len(status['cache_usage']['requests']) == 2
    users = [[m['content'] for m in messages if m['role'] == 'user'] for messages in seen]
    assert users[0] == users[1]
    assert users[0] == ['你好']
    anchors = [m['content'] for m in seen[0] if m['role'] == 'system' and m['content'].startswith('<message_time')]
    assert len(anchors) == 1 and 'Asia/Shanghai' in anchors[0]
    assert 'since_previous_user_seconds' not in anchors[0]
    conn = connect(settings.db_path)
    try:
        assert conn.execute('SELECT content FROM daily_source_messages').fetchone()[0] == '你好'
        timeline = daily_distillation._timeline(conn, conv)
        item = timeline[0]
        with tx(conn):
            conn.execute("UPDATE daily_source_messages SET created_at='2026-11-13T10:00:00Z'")
        # New turn's interval must include source messages even if they leave the raw history.
        _send(client, conv, 'cache-usage-request-00002')
        latest = daily_distillation._timeline(conn, conv)[-2]
        latest['created_at'] = '2026-11-15T13:30:00Z'
        anchor = message_time(conn, settings, latest, latest['turn_id'])
        assert '2026-11-15T21:30:00+08:00' in anchor
        assert 'since_previous_user_seconds="185400"' in anchor
        item['created_at'] = '2026-11-13T10:00:00Z'
        historical = message_time(conn, settings, item, 'other-turn')
        assert '2026-11-13T18:00:00+08:00' in historical
        assert historical == message_time(conn, settings, item, item['turn_id'])
    finally:
        conn.close()


def test_missing_cache_metric_keeps_round_total_unknown(client, settings, monkeypatch):
    conv = _setup(client, monkeypatch)
    monkeypatch.setattr(daily_model_io, '_request_model', lambda *_: {'content': '回复', 'tool_calls': [], 'usage': {'prompt_tokens': 100}})
    _send(client, conv, 'cache-usage-unknown-00001')
    usage = daily_distillation.latest_status(settings, conv)['cache_usage']
    assert usage['cached_tokens'] is None and usage['hit_ratio'] is None
    assert usage['complete'] is False


def test_subscription_cache_details_preserved():
    from app.services import chatgpt_model
    response = {'status': 'completed', 'output': [{'type': 'message', 'role': 'assistant', 'content': [{'type': 'output_text', 'text': '合成回答'}]}],
                'usage': {'input_tokens': 100, 'input_tokens_details': {'cached_tokens': 80}, 'output_tokens': 10}}
    result = chatgpt_model._result(response, {'account_id': 'synthetic', 'model': 'test'}, [])
    assert daily_usage.normalize(result['usage'])['cached_tokens'] == 80


def test_invalid_or_missing_timestamp_never_invents_now(settings):
    class NoDatabase:
        def execute(self, *_):
            raise AssertionError('invalid timestamp must not query')
    assert message_time(NoDatabase(), settings, {'created_at': 'invalid'}, 'turn') == ''
    assert message_time(NoDatabase(), settings, {}, 'turn') == ''
