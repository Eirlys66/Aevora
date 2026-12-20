"""Isolated profiles and synthetic transports; no real credentials or model calls."""
import io
import json
import urllib.error

import httpx
import pytest

from app import model_profiles
from app.db import connect
from app.errors import InvalidRequest, ServiceUnavailable
from app.services import daily_model_io, model_reasoning, model_sampling, memory_prompts
from app.services import daily_nightly_execution as execution
from app.services import daily_nightly_planning as planning
from test_daily_stream import setup, transport, frame, start, until, stream_response


def save(client, role, **patch):
    response = client.put('/api/daily/model-profiles/' + role, json={
        'base_url': 'https://synthetic.invalid/v1', 'model': 'synthetic',
        'api_key': 'synthetic-key-' + role, **patch})
    assert response.status_code == 200, response.text
    return response.json()


def test_temperature_roundtrip_defaults_clear_preserve_and_reset(client, settings):
    assert save(client, 'assistant_primary')['temperature'] is None
    assert save(client, 'assistant_primary', temperature=0)['temperature'] == 0
    assert save(client, 'assistant_primary')['temperature'] == 0
    assert model_profiles.get_chat_profile(settings)['temperature'] == 0
    listing = client.get('/api/daily/model-profiles').json()
    primary = next(p for p in listing['profiles'] if p['role'] == 'assistant_primary')
    assert primary['connections']['openai_compatible']['temperature'] == 0
    assert 'synthetic-key' not in json.dumps(listing)
    assert save(client, 'assistant_primary', temperature=None)['temperature'] is None
    assert 'temperature' not in model_profiles.get_chat_profile(settings)
    save(client, 'assistant_primary', temperature=1.3)
    assert save(client, 'assistant_primary', model='different')['temperature'] is None
    save(client, 'assistant_primary', model='different', temperature=.4)
    assert save(client, 'assistant_primary', model='different', base_url='https://other.invalid/v1')['temperature'] is None


@pytest.mark.parametrize('value', [-.1, 2.1, True, '1', {}, []])
def test_invalid_temperature_does_not_replace_profile(client, settings, value):
    save(client, 'assistant_primary', temperature=.6)
    response = client.put('/api/daily/model-profiles/assistant_primary', json={
        'base_url': 'https://synthetic.invalid/v1', 'model': 'synthetic', 'temperature': value})
    assert response.status_code == 422
    assert model_profiles.get_chat_profile(settings)['temperature'] == .6


@pytest.mark.parametrize('value', [float('nan'), float('inf'), float('-inf')])
def test_nonfinite_temperature_rejected(value):
    with pytest.raises(InvalidRequest):
        model_sampling.validate(value)


@pytest.mark.parametrize('role', ['embedding', 'reranker'])
def test_non_sampling_roles_reject_temperature(client, role):
    result = client.put('/api/daily/model-profiles/' + role, json={
        'base_url': 'https://synthetic.invalid/v1', 'model': 'synthetic', 'temperature': .5})
    assert result.status_code == 422


def test_subscription_does_not_silently_accept_temperature(client):
    result = client.put('/api/daily/model-profiles/assistant_primary', json={
        'provider': 'chatgpt_subscription', 'base_url': 'https://synthetic.invalid/v1',
        'model': 'synthetic', 'temperature': .5})
    assert result.status_code == 422 and '温度' in result.text


def test_dedicated_roles_and_background_sampling_are_independent(client, settings):
    save(client, 'assistant_primary', temperature=1.2)
    save(client, 'memory_processing', temperature=.1)
    night = save(client, 'nightly_processing', temperature=.3, model='deepseek-v3.2', reasoning_effort='enabled')
    assert night['title'] == '夜间整理模型'
    assert night['connections'] is None
    assert model_profiles.get_chat_profile(settings, 'memory_processing')['temperature'] == .1
    main = model_profiles.get_chat_profile(settings)
    assert model_sampling.request_options(main) == {'temperature': 1.2}
    assert model_sampling.request_options(main, background=True) == {}
    assert 'temperature' not in model_reasoning.for_background(main)
    nightly = model_profiles.get_chat_profile(settings, 'nightly_processing')
    assert model_sampling.request_options(nightly, background=True) == {'temperature': .3}
    assert model_reasoning.request_options(nightly, background=True) == {'thinking': {'type': 'enabled'}}
    assert main['temperature'] == 1.2


def test_buffered_temperature_and_explicit_error_never_disable_tools(monkeypatch):
    seen = []
    profile = {'model': 'synthetic', 'base_url': 'https://synthetic.invalid/v1', 'temperature': 0}
    def wire(request, **kwargs):
        seen.append(json.loads(request.data))
        return io.BytesIO(b'{"choices":[{"message":{"content":"ok"}}]}')
    monkeypatch.setattr(daily_model_io.urllib.request, 'urlopen', wire)
    assert daily_model_io._request_model(profile, [])['content'] == 'ok'
    assert seen[0]['temperature'] == 0
    def reject(request, **kwargs):
        seen.append(json.loads(request.data))
        raise urllib.error.HTTPError(request.full_url, 400, 'bad', {}, io.BytesIO(b'Unsupported temperature'))
    monkeypatch.setattr(daily_model_io.urllib.request, 'urlopen', reject)
    with pytest.raises(RuntimeError, match='拒绝当前温度'):
        daily_model_io._request_model(profile, [], [{'type': 'function'}])
    assert len(seen) == 2


def test_stream_tool_continuation_freezes_temperature(client, settings, setup, transport, monkeypatch):
    from app.services import daily_tool_dispatch
    save(client, 'assistant_primary', temperature=.8)
    seen = []
    def handle(req):
        payload = json.loads(req.content); seen.append(payload)
        if len(seen) == 1:
            save(client, 'assistant_primary', temperature=.2)
            return stream_response([frame({'tool_calls': [{'index': 0, 'id': 'lookup', 'type': 'function',
                'function': {'name': 'list_memories', 'arguments': '{}'}}]}), frame(finish='tool_calls'), b'data: [DONE]\n\n'])
        return stream_response([frame({'content': '合成续答'}), frame(finish='stop'), b'data: [DONE]\n\n'])
    monkeypatch.setattr(daily_tool_dispatch, '_run_memory_tool', lambda *a, **kw: '{"items":[]}')
    transport(handle)
    state = start(client, setup)
    until(client, setup, state['turn_id'], lambda s: s['state'] == 'completed')
    assert [p['temperature'] for p in seen] == [.8, .8]
    assert model_profiles.get_chat_profile(settings)['temperature'] == .2


def test_stream_temperature_rejection_does_not_retry_or_disable_tools(client, setup, transport):
    save(client, 'assistant_primary', temperature=.8)
    seen = []
    def handle(req):
        seen.append(req)
        return httpx.Response(400, json={'error': {'message': 'Unsupported temperature'}})
    transport(handle)
    state = start(client, setup)
    done = until(client, setup, state['turn_id'], lambda s: s['state'] == 'failed')
    assert len(seen) == 1
    assert '温度' in done['error']['message']
    assert not any(v is False for v in daily_model_io._TOOL_SUPPORT_CACHE.values())


def test_nightly_all_three_calls_use_dedicated_wire_and_preserve_custom_prompts(client, settings, monkeypatch):
    from test_daily_nightly_planning import _persona, _run
    save(client, 'assistant_primary', temperature=1.1, model='main')
    save(client, 'nightly_processing', temperature=.25, model='night')
    conn = connect(settings.db_path)
    with conn:
        _persona(conn); _run(conn)
    conn.close()
    changed = memory_prompts.change(settings, 'nightly_plan', expected_revision=memory_prompts.load(settings, 'nightly_plan').revision,
                                    request_id='independent-nightly', body='用户改过的夜间写作要求')
    seen = []
    replies = [json.dumps({'tool': 'finish_nightly_planning', 'arguments': {'note': 'ok'}}),
               '{"verdicts":[]}', '{"body":"合成摘要","cited_atomic_ids":["a1"]}']
    def wire(req, **kwargs):
        seen.append((req, json.loads(req.data)))
        return io.BytesIO(json.dumps({'choices': [{'message': {'content': replies.pop(0)}}]}).encode())
    monkeypatch.setattr(planning.urllib.request, 'urlopen', wire)
    planning.plan_step1(settings, 'p1', 'run1', 'tok', max_steps=1)
    execution._model_verdicts(settings, {'persona_id': 'p1', 'atomic_refs': []})
    execution.generate_digest_body(settings, 'p1', '主题',
        atomic_refs=[{'atomic_memory_id': 'a1', 'content': '合成来源'}], base_body='', verdicts=[])
    assert len(seen) == 3
    for req, payload in seen:
        assert payload['model'] == 'night' and payload['temperature'] == .25
        assert req.get_header('Authorization') == 'Bearer synthetic-key-nightly_processing'
    assert '用户改过的夜间写作要求' in seen[0][1]['messages'][0]['content']
    prompt = next(p for p in memory_prompts.list_prompts(settings)['items'] if p['key'] == 'nightly_plan')
    assert prompt['role'] == 'nightly_processing' and prompt['body'] == changed['body']


def test_missing_nightly_profile_never_falls_back_or_calls_network(client, settings, monkeypatch):
    save(client, 'assistant_primary')
    def unexpected(*a, **kw):
        pytest.fail('missing dedicated profile must not contact chat or any provider')
    monkeypatch.setattr(planning.urllib.request, 'urlopen', unexpected)
    with pytest.raises(InvalidRequest, match='夜间整理模型尚未配置'):
        planning.plan_step1(settings, 'missing-persona', 'missing-run', 'tok')
    with pytest.raises(InvalidRequest, match='夜间整理模型尚未配置'):
        execution._model_verdicts(settings, {})
    with pytest.raises(InvalidRequest, match='夜间整理模型尚未配置'):
        execution.generate_digest_body(settings, 'p1', 't',
            atomic_refs=[{'atomic_memory_id': 'a1', 'content': '合成'}], base_body='', verdicts=[])


@pytest.mark.parametrize('module', [planning, execution])
def test_nightly_wire_reports_rejected_temperature(module, monkeypatch):
    def reject(req, **kwargs):
        raise urllib.error.HTTPError(req.full_url, 422, 'bad', {}, io.BytesIO(b'Unsupported temperature'))
    monkeypatch.setattr(module.urllib.request, 'urlopen', reject)
    with pytest.raises(ServiceUnavailable, match='拒绝当前温度'):
        module._request({'base_url': 'https://synthetic.invalid', 'model': 'night', 'temperature': .2}, [])


@pytest.mark.parametrize('module_name', ['daily_cognition_planner', 'daily_reflection_review'])
def test_memory_processing_wire_sends_and_rejects_temperature(module_name, monkeypatch):
    import importlib
    module = importlib.import_module(f'app.services.{module_name}')
    seen = []

    class Resp:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self):
            return json.dumps({'choices': [{'message': {'content': '{}'}}]}).encode()

    def ok(req, **kwargs):
        seen.append(json.loads(req.data.decode()))
        return Resp()

    monkeypatch.setattr(module.urllib.request, 'urlopen', ok)
    module._request({'base_url': 'https://synthetic.invalid', 'model': 'mem', 'temperature': .3}, [])
    assert seen[0]['temperature'] == .3

    def reject(req, **kwargs):
        raise urllib.error.HTTPError(req.full_url, 422, 'bad', {}, io.BytesIO(b'Unsupported temperature'))

    monkeypatch.setattr(module.urllib.request, 'urlopen', reject)
    with pytest.raises(ServiceUnavailable, match='拒绝当前温度'):
        module._request({'base_url': 'https://synthetic.invalid', 'model': 'mem', 'temperature': .3}, [])


def test_distillation_preserves_temperature_rejected_message(client, settings, monkeypatch):
    from app.db import connect, tx
    from app.errors import UpstreamFailure
    from app.services import daily_distillation, model_sampling

    save(client, 'memory_processing', temperature=.4)
    pid = client.post('/api/daily/personas', json={'label': '蒸馏测试', 'ai_persona': '温和'}).json()['id']
    cid = client.post('/api/daily/conversations', json={'persona_id': pid, 'title': 't'}).json()['id']
    conn = connect(settings.db_path)
    now = '2026-12-06T00:00:00Z'
    with tx(conn):
        conn.execute(
            "UPDATE daily_conversations SET distill_mode='manual' WHERE id=?",
            (cid,),
        )
        conn.execute(
            "INSERT INTO daily_turns (id, conversation_id, idempotency_key, request_digest, status, attempt_count, seq, user_message_id, assistant_message_id, created_at, updated_at) "
            "VALUES ('t1', ?, 'k1', 'd1', 'completed', 1, 1, 'm1', NULL, ?, ?)",
            (cid, now, now),
        )
        conn.execute(
            "INSERT INTO daily_source_messages (id, conversation_id, turn_id, content, created_at) VALUES ('m1', ?, 't1', 'hello', ?)",
            (cid, now),
        )
    conn.close()

    def reject(*args, **kwargs):
        raise model_sampling.TemperatureRejected()

    monkeypatch.setattr(daily_distillation, '_distill_atomic_with_model', reject)
    with pytest.raises(UpstreamFailure, match='拒绝当前温度'):
        daily_distillation.run_distillation(settings, cid, request_model=lambda *a, **kw: None, intent='manual')


def test_nightly_execution_uses_nightly_processing_role_for_digest_revisions():
    assert execution.ROLE == 'nightly_processing'
    assert not hasattr(execution, 'DIGEST_ROLE')
