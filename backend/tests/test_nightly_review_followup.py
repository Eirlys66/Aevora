"""Follow-up audit: persisted topic names, repairable planner errors and uncited updates."""
import hashlib
import json

import pytest

from app.db import connect
from app.errors import InvalidRequest, ServiceUnavailable, Conflict, StaleReference
from app.services import daily_nightly_execution as execution
from app.services import daily_nightly_planning as planning
from app.services import daily_digest_store as digests
from test_daily_nightly_planning import _atomic, _topic
from test_nightly_audit_fixes import case, _first_digest, _plan_item, _refs, _stage


def add_pending(case, mid='m2', rev='r2'):
    c = connect(case.db_path)
    _atomic(c, mid=mid, rev=rev)
    c.execute('UPDATE daily_atomic_memory_revisions SET content_sha256=? WHERE id=?',
              (hashlib.sha256('记忆内容'.encode()).hexdigest(), rev))
    c.close()


@pytest.mark.parametrize('kwargs', [{}, {'assign_to_existing': [], 'new_topics': [], 'keep_standalone': []}])
def test_empty_plan_is_actionable_error_without_db_writes(case, kwargs):
    with pytest.raises(InvalidRequest, match='不能同时为空'):
        planning.save_domain_plan(case, 'p1', 'run1', 'work', **kwargs)
    c = connect(case.db_path)
    assert c.execute('SELECT count(*) FROM daily_nightly_plan_items').fetchone()[0] == 0
    c.close()


def test_planner_recovers_actual_conflict_notfound_and_empty_plan_in_same_bounded_run(case, monkeypatch):
    c = connect(case.db_path)
    _topic(c)
    c.close()
    intents = [
        ('save_domain_plan', {'domain': 'work', 'assign_to_existing': [{'topic_id': 't1', 'atomic_ids': ['m1']}]}),
        ('inspect_domain', {'domain': 'work'}),
        ('save_domain_plan', {'domain': 'work', 'assign_to_existing': [{'topic_id': 't1', 'atomic_ids': ['m1']}]}),
        ('link_topics', {'source_topic_id': 't1', 'target_topic_id': 'unpublished-topic'}),
        ('save_domain_plan', {'domain': 'work'}),
        ('finish_nightly_planning', {'note': '修正后完成'}),
    ]
    seen = []
    def request(profile, messages):
        step = len(seen)
        if step in (1, 4, 5):
            seen.append(json.loads(messages[-1]['content'])['error'])
        else:
            seen.append('ok')
        name, args = intents[step]
        return json.dumps({'tool': name, 'arguments': args})
    monkeypatch.setattr(planning, '_request', request)
    monkeypatch.setattr(planning, 'get_chat_profile', lambda *a: {})
    result = planning.plan_step1(case, 'p1', 'run1', 'token', max_steps=6)
    assert result['steps'] == 6 and result['note'] == '修正后完成'
    assert '查看范围' in seen[1]
    assert '主题不存在' in seen[4]
    assert '不能同时为空' in seen[5]
    c = connect(case.db_path)
    assert c.execute('SELECT count(*) FROM daily_nightly_plan_items').fetchone()[0] == 1
    assert c.execute('SELECT status FROM daily_nightly_runs').fetchone()[0] == 'executing'
    c.close()


def test_planner_does_not_swallow_upstream_failures(case, monkeypatch):
    monkeypatch.setattr(planning, 'get_chat_profile', lambda *a: {})
    def request(*a):
        raise ServiceUnavailable('synthetic upstream failure')
    monkeypatch.setattr(planning, '_request', request)
    with pytest.raises(ServiceUnavailable):
        planning.plan_step1(case, 'p1', 'run1', 'token', max_steps=2)


def test_new_topic_normalized_name_matches_planner_lookup(case):
    _plan_item(case)
    c = connect(case.db_path)
    c.execute("UPDATE daily_nightly_plan_items SET proposed_title='Ａevora   项目' WHERE id='item1'")
    c.close()
    _stage(case)
    published = execution.publish_artifact(case, 'item1', run_id='run1', persona_id='p1')
    c = connect(case.db_path)
    topic = c.execute("SELECT name,normalized_name FROM daily_topics WHERE id='t1'").fetchone()
    assert topic['name'] == 'Ａevora   项目'
    assert topic['normalized_name'] == planning._normalize_name(topic['name']) == 'aevora 项目'
    assert c.execute('SELECT title FROM daily_topic_digest_revisions WHERE id=?', (published['revision_id'],)).fetchone()[0] == topic['name']
    c.close()


@pytest.mark.parametrize('recovery', [False, True])
def test_uncited_update_keeps_old_revision_and_metadata_without_writing_file(case, monkeypatch, recovery):
    base = _first_digest(case)
    add_pending(case)
    _plan_item(case, iid='item2', mid='m2', base=base, action='assign_existing',
               status='running' if recovery else 'planned')
    c = connect(case.db_path)
    c.execute("UPDATE daily_topics SET name='真实标题',scope_desc='原有范围',aliases_json='[\"原别名\"]' WHERE id='t1'")
    c.execute("UPDATE daily_nightly_plan_items SET proposed_title=NULL WHERE id='item2'")
    c.close()
    verdicts = [{**_refs(case, 'm2')[0], 'verdict': 'new'}]
    if recovery:
        execution.stage_artifact(case, 'item2', body='不应覆盖原摘要的无引用正文', cited=[],
            scope_desc='不应覆盖的范围', new_aliases=['不应追加'], verdicts=verdicts)
    else:
        monkeypatch.setattr(execution, '_model_verdicts', lambda *a: verdicts)
        monkeypatch.setattr(execution, 'generate_digest_body', lambda *a, **k: {
            'body': '不应覆盖原摘要的无引用正文', 'cited_atomic_ids': [],
            'scope_desc': '不应覆盖的范围', 'new_aliases': ['不应追加']})
    monkeypatch.setattr(digests, '_write_digest_file', lambda *a: pytest.fail('uncited update writes a new file'))
    result = execution.execute_step2(case, 'p1', 'run1')
    assert result['executed'] == 1 and result['results'][0]['status'] == 'no_change'
    c = connect(case.db_path)
    assert c.execute("SELECT current_revision_id FROM daily_topic_digests WHERE topic_id='t1'").fetchone()[0] == base
    assert c.execute('SELECT count(*) FROM daily_topic_digest_revisions').fetchone()[0] == 1
    topic = c.execute("SELECT name,scope_desc,aliases_json FROM daily_topics WHERE id='t1'").fetchone()
    assert tuple(topic) == ('真实标题', '原有范围', '["原别名"]')
    disposition = c.execute("SELECT outcome,digest_revision_id FROM daily_atomic_topic_dispositions WHERE plan_item_id='item2'").fetchone()
    assert tuple(disposition) == ('considered', None)
    memory = c.execute("SELECT topic_id,absorbed_in_revision,nightly_reviewed_revision_id FROM daily_atomic_memories WHERE id='m2'").fetchone()
    assert tuple(memory) == (None, None, 'r2')
    assert tuple(c.execute("SELECT status,lease_token FROM daily_nightly_plan_items WHERE id='item2'").fetchone()) == ('no_change', None)
    c.close()


@pytest.mark.parametrize('recovery', [False, True])
def test_source_free_existing_placeholder_cannot_finish_without_real_citation(case, monkeypatch, recovery):
    base = _first_digest(case)
    add_pending(case)
    c = connect(case.db_path)
    c.execute('DELETE FROM daily_topic_digest_atomic_sources WHERE digest_revision_id=?', (base,))
    c.close()
    _plan_item(case, iid='item2', mid='m2', base=base, action='assign_existing',
               status='running' if recovery else 'planned')
    verdicts = [{**_refs(case, 'm2')[0], 'verdict': 'new'}]
    if recovery:
        execution.stage_artifact(case, 'item2', body='仍然没有引用的正文', cited=[],
                                 scope_desc='', new_aliases=[], verdicts=verdicts)
    else:
        monkeypatch.setattr(execution, '_model_verdicts', lambda *a: verdicts)
        monkeypatch.setattr(execution, 'generate_digest_body', lambda *a, **k: {
            'body': '仍然没有引用的正文', 'cited_atomic_ids': [], 'scope_desc': '', 'new_aliases': []})
    monkeypatch.setattr(digests, '_write_digest_file', lambda *a: pytest.fail('source-free update published'))
    for _ in range(3):
        execution.execute_step2(case, 'p1', 'run1')
    c = connect(case.db_path)
    item = c.execute("SELECT status,error_code FROM daily_nightly_plan_items WHERE id='item2'").fetchone()
    assert item['status'] == 'failed'
    assert item['error_code'] == ('invalid_material_contract' if recovery else 'retries_exhausted')
    assert c.execute('SELECT count(*) FROM daily_topic_digest_revisions').fetchone()[0] == 1
    assert c.execute("SELECT triage_status FROM daily_atomic_memories WHERE id='m2'").fetchone()[0] == 'pending'
    c.close()


@pytest.mark.parametrize('change', ['base', 'lease', 'revision'])
def test_uncited_recovery_still_checks_concurrency_fences(case, monkeypatch, change):
    base = _first_digest(case)
    add_pending(case)
    _plan_item(case, iid='item2', mid='m2', base=base, action='assign_existing')
    execution.stage_artifact(case, 'item2', body='未采用材料', cited=[], scope_desc='', new_aliases=[],
                             verdicts=[{**_refs(case, 'm2')[0], 'verdict': 'new'}])
    c = connect(case.db_path)
    if change == 'base':
        c.execute("UPDATE daily_topic_digests SET current_revision_id=NULL WHERE topic_id='t1'")
    elif change == 'lease':
        c.execute("UPDATE daily_nightly_plan_items SET lease_token='replacement' WHERE id='item2'")
    else:
        c.execute("UPDATE daily_atomic_memories SET current_revision_id=NULL WHERE id='m2'")
    c.close()
    with pytest.raises((Conflict, StaleReference)):
        execution.publish_artifact(case, 'item2', run_id='run1', persona_id='p1', lease_token='owner-token')
    c = connect(case.db_path)
    assert c.execute("SELECT count(*) FROM daily_atomic_topic_dispositions WHERE plan_item_id='item2'").fetchone()[0] == 0
    c.close()


def test_empty_citation_model_draft_cannot_rewrite_existing_body(case, monkeypatch):
    monkeypatch.setattr(execution, 'get_chat_profile', lambda *a: {})
    monkeypatch.setattr(execution, '_request', lambda *a: json.dumps({
        'body': '模型擅自改写的无引用正文', 'cited_atomic_ids': []}))
    result = execution.generate_digest_body(case, 'p1', '原题', atomic_refs=[{
        **_refs(case)[0], 'content': '本批材料'}], base_body='应当保留的原摘要。', verdicts=[])
    assert result['body'] == '应当保留的原摘要。'
    assert result['cited_atomic_ids'] == []


def test_source_free_base_all_covered_still_requires_grounded_generation(case, monkeypatch):
    base = _first_digest(case)
    add_pending(case)
    c = connect(case.db_path)
    c.execute('DELETE FROM daily_topic_digest_atomic_sources WHERE digest_revision_id=?', (base,))
    c.close()
    _plan_item(case, iid='item2', mid='m2', base=base, action='assign_existing', status='planned')
    monkeypatch.setattr(execution, '_model_verdicts', lambda *a: [{
        **_refs(case, 'm2')[0], 'verdict': 'covered', 'basis': '测试事实'}])
    monkeypatch.setattr(execution, 'generate_digest_body', lambda *a, **k: {
        'body': '有来源的更新', 'cited_atomic_ids': ['m2'], 'scope_desc': '', 'new_aliases': []})
    result = execution.execute_step2(case, 'p1', 'run1')
    assert result['results'][0]['status'] == 'published'
    c = connect(case.db_path)
    assert c.execute('SELECT count(*) FROM daily_topic_digest_revisions').fetchone()[0] == 2
    assert c.execute('SELECT count(*) FROM daily_topic_digest_atomic_sources').fetchone()[0] == 1
    assert c.execute("SELECT outcome FROM daily_atomic_topic_dispositions WHERE plan_item_id='item2'").fetchone()[0] == 'absorbed'
    assert c.execute('SELECT disposition FROM daily_topic_digest_atomic_sources').fetchone()[0] == 'cited'
    c.close()
