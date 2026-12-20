"""Scope constraints are model-correctable before DB writes or paid embedding calls."""
from dataclasses import replace
import hashlib
import json

import pytest

from app.db import connect, init_db
from app.services import daily_nightly_planning as planning
from app.services import daily_nightly_execution as execution
from app.services import memory_prompts
from test_daily_nightly_planning import _persona, _domain, _run


@pytest.fixture()
def prepared(isolated_settings, tmp_path):
    settings = replace(isolated_settings, db_path=tmp_path / 'scope.db',
                       nightly_consolidation_enabled=True)
    init_db(settings.db_path)
    conn = connect(settings.db_path)
    try:
        _persona(conn)
        _domain(conn)
        _run(conn)
        for i in range(6):
            body = f'我完成了项目的第{i}步。'
            conn.execute(
                "INSERT INTO daily_atomic_memories(id,persona_id,status,current_revision_id,domain_id,"
                "spoken_at,unresolved,triage_status,created_at,updated_at) "
                "VALUES (?, 'p1','active',?,'d1','2026-12-04T10:00:00Z',0,'pending','now','now')",
                (f'm{i}', f'r{i}'))
            conn.execute(
                "INSERT INTO daily_atomic_memory_revisions(id,atomic_memory_id,persona_id,revision_no,"
                "state,content,content_sha256,event_date_precision,epistemic_status,cues_json,"
                "entities_json,importance,edit_origin,created_at) "
                "VALUES (?,?,'p1',1,'current',?,?,'unknown','reported','[]','[]',0.5,'distill','now')",
                (f'r{i}', f'm{i}', body, hashlib.sha256(body.encode()).hexdigest()))
        conn.commit()
    finally:
        conn.close()
    return settings


def proposal(scope, **extra):
    return {'title': '项目进展', 'scope_desc': scope, 'atomic_ids': [f'm{i}' for i in range(6)], **extra}


@pytest.mark.parametrize('scope', ['密' * 41, 42, ['范围'], {'text': '范围'}])
def test_invalid_scope_is_rejected_before_db_or_embedding(prepared, monkeypatch, scope):
    # The second item is invalid: the earlier valid item must not be written either.
    monkeypatch.setattr(planning, 'connect', lambda *a: pytest.fail('invalid input must precede DB work'))
    monkeypatch.setattr(planning, '_embed_text', lambda *a: pytest.fail('must not pay for invalid input'))
    with pytest.raises(planning.PlanContractError, match=r'new_topics\[1\]\.scope_desc') as error:
        planning.save_domain_plan(prepared, 'p1', 'run1', 'work',
                                  new_topics=[proposal('有效'), proposal(scope)])
    assert '密密' not in str(error.value)
    with connect(prepared.db_path) as conn:
        assert conn.execute('SELECT count(*) FROM daily_nightly_plan_items').fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM daily_atomic_memories WHERE triage_status='pending'").fetchone()[0] == 6


@pytest.mark.parametrize('scope', ['', None, '界' * 40, '  ' + '界' * 40 + '  '])
def test_scope_boundary_and_existing_optional_behavior(prepared, monkeypatch, scope):
    monkeypatch.setattr(planning, '_embed_text', lambda *a: [])
    planning.inspect_domain(prepared, 'p1', 'run1', 'work')
    result = planning.save_domain_plan(prepared, 'p1', 'run1', 'work', new_topics=[proposal(scope)])
    assert len(result['saved_plan_items']) == 1
    with connect(prepared.db_path) as conn:
        stored = conn.execute('SELECT proposed_scope_desc FROM daily_nightly_plan_items').fetchone()[0]
        assert stored == (scope or '').strip()  # Reject overflow; never truncate valid prose.
        assert conn.execute('SELECT count(*) FROM daily_topics').fetchone()[0] == 0


def test_model_corrects_scope_then_plan_and_digest_publish(prepared, monkeypatch, caplog):
    profile = {'model': 'synthetic', 'base_url': 'https://model.invalid'}
    monkeypatch.setattr(planning, 'get_chat_profile', lambda *a: profile)
    monkeypatch.setattr(execution, 'get_chat_profile', lambda *a: profile)
    monkeypatch.setattr(planning, '_embed_text', lambda *a: [])
    saved = memory_prompts.change(prepared, 'nightly_plan',
        expected_revision=memory_prompts.load(prepared, 'nightly_plan').revision,
        request_id='keep-custom-prose', body='保留我自定义的写作风格。\n')
    requests = []
    def request(profile, messages):
        requests.append(len(messages))
        assert '保留我自定义的写作风格。' in messages[0]['content']
        assert 'scope_desc 是不超过40字' in messages[0]['content']
        step = len(requests)
        if step == 1:
            intent = {'tool': 'inspect_domain', 'arguments': {'domain': 'work'}}
        elif step == 2:
            intent = {'tool': 'save_domain_plan', 'arguments': {'domain': 'work', 'new_topics': [proposal('密' * 41)]}}
        elif step == 3:
            error = json.loads(messages[-1]['content'])['error']
            assert 'new_topics[0].scope_desc' in error and '40' in error and '41' in error
            assert '密密' not in error
            with connect(prepared.db_path) as conn:
                assert conn.execute('SELECT count(*) FROM daily_nightly_plan_items').fetchone()[0] == 0
            intent = {'tool': 'save_domain_plan', 'arguments': {'domain': 'work', 'new_topics': [proposal('项目阶段进展')]}}
        else:
            assert step == 4
            intent = {'tool': 'finish_nightly_planning', 'arguments': {'note': '完成'}}
        return json.dumps(intent, ensure_ascii=False)
    monkeypatch.setattr(planning, '_request', request)
    result = planning.plan_step1(prepared, 'p1', 'run1', 'token', max_steps=4)
    assert result['steps'] == 4 and result['note'] == '完成'
    assert memory_prompts.load(prepared, 'nightly_plan').revision == saved['revision']
    assert '密密' not in caplog.text
    def digest_request(profile, messages):
        payload = json.loads(messages[-1]['content'])
        if 'topic_name' in payload:
            return json.dumps({'body': '我完成了项目各阶段的工作。',
                               'cited_atomic_ids': [r['atomic_memory_id'] for r in payload['atomic_refs']],
                               'scope_desc': '项目阶段进展', 'new_aliases': []})
        return json.dumps({'verdicts': [{**r, 'verdict': 'new', 'reason': '首次整理'}
                                       for r in payload['atomic_refs']]})
    monkeypatch.setattr(execution, '_request', digest_request)
    outcome = execution.execute_step2(prepared, 'p1', 'run1')
    assert outcome['executed'] == 1, outcome
    with connect(prepared.db_path) as conn:
        assert conn.execute('SELECT status FROM daily_nightly_plan_items').fetchone()[0] == 'succeeded'
        assert conn.execute('SELECT name,scope_desc FROM daily_topics').fetchone()[:] == ('项目进展', '项目阶段进展')
        assert conn.execute('SELECT count(*) FROM daily_topic_digest_atomic_sources').fetchone()[0] == 6
