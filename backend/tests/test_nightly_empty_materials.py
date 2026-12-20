"""Regressions for BUG-20261127-01: no source-free plans or publications."""
import hashlib
import json

import pytest

from app.db import connect
from app.errors import InvalidRequest, ServiceUnavailable
from app.services import daily_nightly_execution as execution
from app.services import daily_nightly_planning as planning
from test_daily_nightly_planning import _topic, _atomic
from test_nightly_audit_fixes import case, _plan_item, _refs, _stage, _first_digest


@pytest.mark.parametrize('group', ['new_topics', 'assign_to_existing'])
@pytest.mark.parametrize('ids', [None, [], 'm1', [None], [{}], [1]])
def test_rejects_missing_empty_or_malformed_ids_without_saving(case, group, ids):
    c = connect(case.db_path)
    _topic(c)
    c.close()
    planning.inspect_domain(case, 'p1', 'run1', 'work')
    item = {'title': '新主题', 'topic_id': 't1', 'memory_ids': ['m1']}
    if ids is not None:
        item['atomic_ids'] = ids
    with pytest.raises(InvalidRequest, match='atomic_ids'):
        planning.save_domain_plan(case, 'p1', 'run1', 'work', **{group: [item]})
    c = connect(case.db_path)
    assert c.execute('SELECT count(*) FROM daily_nightly_plan_items').fetchone()[0] == 0
    assert c.execute("SELECT triage_status FROM daily_atomic_memories WHERE id='m1'").fetchone()[0] == 'pending'
    c.close()


@pytest.mark.parametrize('kwargs', [
    {'new_topics': 'bad'}, {'assign_to_existing': {}},
    {'new_topics': ['bad']}, {'keep_standalone': 'm1'}, {'keep_standalone': [{}]},
])
def test_malformed_collections_are_repairable_errors(case, kwargs):
    with pytest.raises(InvalidRequest):
        planning.save_domain_plan(case, 'p1', 'run1', 'work', **kwargs)


def test_planner_gets_error_and_repairs_within_existing_loop(case, monkeypatch, caplog):
    c = connect(case.db_path)
    _topic(c)
    c.close()
    calls = []
    def request(profile, messages):
        calls.append(messages[-1]['content'])
        step = len(calls)
        if step == 1:
            return json.dumps({'tool': 'inspect_domain', 'arguments': {'domain': 'work'}})
        if step == 2:
            return json.dumps({'tool': 'save_domain_plan', 'arguments': {
                'domain': 'work', 'new_topics': [{'title': '新主题', 'memory_ids': ['m1']}]}})
        if step == 3:
            assert 'atomic_ids' in json.loads(messages[-1]['content'])['error']
            return json.dumps({'tool': 'save_domain_plan', 'arguments': {
                'domain': 'work', 'new_topics': [{'title': '新主题', 'atomic_ids': ['m1']}]}})
        assert json.loads(messages[-1]['content'])['saved_plan_items']
        return json.dumps({'tool': 'finish_nightly_planning', 'arguments': {'note': '完成'}})
    monkeypatch.setattr(planning, 'get_chat_profile', lambda *a: {})
    monkeypatch.setattr(planning, '_request', request)
    out = planning.plan_step1(case, 'p1', 'run1', 'tok', max_steps=4)
    assert out['steps'] == 4
    c = connect(case.db_path)
    row = c.execute('SELECT atomic_refs_json FROM daily_nightly_plan_items').fetchone()
    assert json.loads(row[0])[0]['atomic_memory_id'] == 'm1'
    c.close()
    assert 'nightly_plan_rejected run=run1' in caplog.text
    assert '记忆内容' not in caplog.text


def test_empty_legacy_plan_fails_before_any_model_call(case, monkeypatch):
    _plan_item(case, status='planned')
    c = connect(case.db_path)
    c.execute("UPDATE daily_nightly_plan_items SET atomic_refs_json='[]'")
    c.close()
    monkeypatch.setattr(execution, '_model_verdicts', lambda *a: pytest.fail('empty material sent to model'))
    out = execution.execute_step2(case, 'p1', 'run1')
    assert out['executed'] == 0 and out['results'][0]['status'] == 'failed'
    c = connect(case.db_path)
    row = c.execute('SELECT status,error_code FROM daily_nightly_plan_items').fetchone()
    assert tuple(row) == ('failed', 'invalid_material_contract')
    assert c.execute('SELECT count(*) FROM daily_topics').fetchone()[0] == 0
    c.close()


@pytest.mark.parametrize('refs,cited,body', [
    ([], [], '暂无原子记忆，摘要待生成。'),
    (None, [], '非空占位正文'),
    (None, ['not-frozen'], '无来源正文'),
    (None, ['m1', 'm1'], '重复引用'),
    (None, ['m1'], ''),
])
def test_old_staged_invalid_artifacts_never_write_or_publish(case, monkeypatch, refs, cited, body):
    _plan_item(case)
    _stage(case)
    c = connect(case.db_path)
    staged = {'body': body, 'sha256': hashlib.sha256(body.encode()).hexdigest(),
              'cited': cited, 'verdicts': [], 'scope_desc': '', 'new_aliases': []}
    c.execute('UPDATE daily_nightly_plan_items SET atomic_refs_json=?,staged_artifact_json=?',
              (json.dumps(_refs(case) if refs is None else refs), json.dumps(staged)))
    c.close()
    from app.services import daily_digest_store
    monkeypatch.setattr(daily_digest_store, '_write_digest_file', lambda *a: pytest.fail('invalid artifact written'))
    out = execution.execute_step2(case, 'p1', 'run1')
    assert out['results'][0]['status'] == 'failed'
    c = connect(case.db_path)
    assert c.execute('SELECT status FROM daily_nightly_plan_items').fetchone()[0] == 'failed'
    assert c.execute('SELECT count(*) FROM daily_topic_digests').fetchone()[0] == 0
    c.close()


@pytest.mark.parametrize('cited', [[], None, 'm1', ['other'], ['m1', 'm1']])
def test_new_digest_rejects_uncited_or_invalid_model_output(case, monkeypatch, cited):
    monkeypatch.setattr(execution, 'get_chat_profile', lambda *a: {})
    monkeypatch.setattr(execution, '_request', lambda *a: json.dumps({
        'body': '非空占位正文', 'cited_atomic_ids': cited}))
    with pytest.raises(ServiceUnavailable):
        execution.generate_digest_body(case, 'p1', '主题', atomic_refs=[{
            **_refs(case)[0], 'content': '真实材料'}], base_body='', verdicts=[])


@pytest.mark.parametrize('existing', [False, True])
def test_digest_model_receives_actual_title_and_source(case, monkeypatch, existing):
    base = _first_digest(case) if existing else None
    mid = 'm2' if existing else 'm1'
    if existing:
        c = connect(case.db_path)
        _atomic(c, mid='m2', rev='r2')
        c.execute("UPDATE daily_atomic_memory_revisions SET content_sha256=? WHERE id='r2'",
                  (hashlib.sha256('记忆内容'.encode()).hexdigest(),))
        c.execute("UPDATE daily_topics SET name='实际已有主题' WHERE id='t1'")
        c.close()
    _plan_item(case, iid='item2', base=base, mid=mid,
               action='assign_existing' if existing else 'create_topic', status='planned')
    if existing:
        c = connect(case.db_path)
        c.execute("UPDATE daily_nightly_plan_items SET proposed_title=NULL WHERE id='item2'")
        c.close()
    monkeypatch.setattr(execution, '_model_verdicts', lambda *a: [{**_refs(case, mid)[0], 'verdict': 'new'}])
    monkeypatch.setattr(execution, 'get_chat_profile', lambda *a: {})
    seen = []
    def request(profile, messages):
        payload = json.loads(messages[-1]['content'])
        seen.append(payload)
        return json.dumps({'body': '根据真实材料产生的摘要', 'cited_atomic_ids': [mid]})
    monkeypatch.setattr(execution, '_request', request)
    out = execution.execute_step2(case, 'p1', 'run1')
    assert out['executed'] == 1, out
    assert seen[0]['topic_name'] == ('实际已有主题' if existing else '主题')
    assert seen[0]['atomic_refs'][0]['content'] == '记忆内容'
    c = connect(case.db_path)
    title = c.execute("SELECT r.title FROM daily_topic_digest_revisions r JOIN daily_nightly_plan_items p "
                      "ON p.result_digest_revision_id=r.id WHERE p.id='item2'").fetchone()[0]
    assert title == ('实际已有主题' if existing else '主题')
    assert c.execute("SELECT count(*) FROM daily_topic_digest_atomic_sources WHERE atomic_memory_id=?", (mid,)).fetchone()[0] >= 1
    c.close()


def test_finish_reports_inspected_pending_without_marking_it_absorbed(case, caplog):
    c = connect(case.db_path)
    _topic(c)
    c.close()
    planning.inspect_domain(case, 'p1', 'run1', 'work')
    out = planning.finish_nightly_planning(case, 'p1', 'run1')
    assert out['deferred_inspected_pending'] == 1
    assert 'inspected_pending_without_plan=1' in caplog.text
    c = connect(case.db_path)
    assert c.execute("SELECT triage_status FROM daily_atomic_memories WHERE id='m1'").fetchone()[0] == 'pending'
    c.close()


def test_model_uncited_output_retries_then_publishes_valid_citation(case, monkeypatch):
    _plan_item(case, status='planned')
    monkeypatch.setattr(execution, '_model_verdicts', lambda *a: [{**_refs(case)[0], 'verdict': 'new'}])
    monkeypatch.setattr(execution, 'get_chat_profile', lambda *a: {})
    calls = []
    def request(*a):
        calls.append(1)
        return json.dumps({'body': '主题正文', 'cited_atomic_ids': [] if len(calls) == 1 else ['m1']})
    monkeypatch.setattr(execution, '_request', request)
    first = execution.execute_step2(case, 'p1', 'run1')
    assert first['executed'] == 0
    c = connect(case.db_path)
    assert c.execute('SELECT count(*) FROM daily_topics').fetchone()[0] == 0
    assert c.execute('SELECT status FROM daily_nightly_plan_items').fetchone()[0] == 'planned'
    c.close()
    second = execution.execute_step2(case, 'p1', 'run1')
    assert second['executed'] == 1 and len(calls) == 2


def test_invalid_intents_remain_bounded_and_do_not_log_raw_payload(case, monkeypatch, caplog):
    calls = []
    monkeypatch.setattr(planning, 'get_chat_profile', lambda *a: {})
    def request(*a):
        calls.append(1)
        return '{"tool":{},"arguments":["PRIVATE_RAW_PAYLOAD"]}'
    monkeypatch.setattr(planning, '_request', request)
    result = planning.plan_step1(case, 'p1', 'run1', 'token', max_steps=3)
    assert len(calls) == 3 and result['note'] == 'step_limit'
    assert 'PRIVATE_RAW_PAYLOAD' not in caplog.text
    c = connect(case.db_path)
    assert c.execute('SELECT count(*) FROM daily_nightly_plan_items').fetchone()[0] == 0
    c.close()
