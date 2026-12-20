"""B2 consumers run with retired tables/views truly absent."""

from app.services import daily_turn_context

from app.services import daily_tool_dispatch
from app.services import daily_model_io
from app.services import daily_tool_definitions
import json
from dataclasses import replace

import pytest

from app.db import connect, tx
from app.errors import Conflict, InvalidRequest, NotFound
from app.services import daily_atomic_memories as atomic, daily_emotion_cards as cards
from app.services import daily_self_awareness as cognition, daily_cognition_review as review
from app.services import daily_memory_browser as browser, daily_memory_edit as editor
from app.services import daily_digest_reads as digests, daily_memory_history as history
from cleanup_fixtures import OLD_TABLES, without_legacy_tables, seed_atomic, seed_topic


@pytest.fixture
def case(client, settings):
    without_legacy_tables(settings)
    result = seed_atomic(client, settings)
    result['topic'] = seed_topic(settings, result)
    return result


def call(settings, case, name, args, grants=None, budget=None, **kwargs):
    return daily_tool_dispatch._execute_memory_tool(settings, case['p'], f"turn_{case['c']}_1", 1,
                                      name, args, grants if grants is not None else set(),
                                      {'used': 0}, memory_source_read_budget=budget, **kwargs)


def test_no_old_objects_and_atomic_directory_sources(case, settings):
    c = connect(settings.db_path)
    assert not (OLD_TABLES | {'daily_memory_catalog'}) & {r[0] for r in c.execute('SELECT name FROM sqlite_schema')}
    c.close()
    directory = call(settings, case, 'list_memories', {})
    assert [m['id'] for m in directory['memories']] == [case['atomic']['id']]
    read = call(settings, case, 'read_memory', {'memory_id': case['atomic']['id']})
    assert read['body'] == case['atomic']['content'] and read['source_count'] == 1
    revisions = call(settings, case, 'list_memory_revisions', {'memory_id': case['atomic']['id']})
    assert revisions['revisions'][0]['id'] == case['atomic']['revision_id']
    args = {'memory_id': case['atomic']['id'], 'revision_id': case['atomic']['revision_id']}
    assert 'sources' in call(settings, case, 'read_memory_sources', args)
    found = call(settings, case, 'read_memory_sources', {**args, 'query': '用户', 'context_sentences': 0})
    assert found['messages'] and '用户' in found['messages'][0]['content']
    assert not any(t['function']['name'] == 'read_self_awareness_t2' for t in daily_tool_definitions.MEMORY_TOOLS)


@pytest.mark.parametrize('name', ['read_memory','list_memory_revisions','read_memory_sources','list_memory_emotion_cards','read_memory_emotion_card','list_emotion_card_revisions'])
def test_retired_ids_are_rejected_without_sql(case, settings, name):
    with pytest.raises((NotFound, InvalidRequest)):
        call(settings, case, name, {'memory_id': 'memory_retired', 'revision_id': 'rev_retired', 'card_id': 'feel_missing'})


def test_atomic_card_revisions_owner_edit_and_scope(case, client, settings):
    card = cards.create_emotion_card(settings, case['p'], '反思', '我想先核对安排。',
            [{'kind': 'user', 'id': case['user']}], 'cleanup-card-create',
            atomic_memory_id=case['atomic']['id'], card_type='reflection')
    revised = cards.revise_emotion_card(settings, card['id'], case['p'], '反思新版', '我决定先问清楚。',
            [{'kind': 'user', 'id': case['user']}], 'cleanup-card-revise', card['revision_id'])
    assert cards.read_memory_emotion_card_revision(settings, case['atomic']['id'], case['p'], card['id'], card['revision_id'])['title'] == '反思'
    assert len(cards.list_emotion_card_revisions(settings, case['atomic']['id'], case['p'], card['id'])['revisions']) == 2
    assert call(settings, case, 'read_memory_emotion_card', {'memory_id': case['atomic']['id'], 'card_id': card['id']})['body'] == '我决定先问清楚。'
    result = editor.revise(settings, case['p'], 'card', card['id'], '人工修订', '保留挂靠和来源。', revised['revision_id'], 'cleanup-card-owner')
    assert cards.read_emotion_card(settings, card['id'])['revision_id'] == result['revision_id']
    other = client.post('/api/daily/personas', json={'label': '其他人格'}).json()['id']
    with pytest.raises(NotFound):
        cards.read_memory_emotion_card_revision(settings, case['atomic']['id'], other, card['id'])
    with pytest.raises((NotFound, Conflict)):
        cards._save_revision(settings, 'card', other, '越界', '不应保存', [{'kind':'user','id':case['user']}],
                             'cleanup-card-forbidden', entity_id=card['id'], expected_revision_id=result['revision_id'])


def test_topic_owner_revision_keeps_atomic_sources_and_receipt(case, client, settings):
    topic = case['topic']
    endpoint = f"/api/daily/personas/{case['p']}/memory-center/items/topic/{topic['id']}/revisions"
    payload = {'title':'出行摘要修订','body':'我先核对出行时间。','expected_revision_id':topic['revision_id'],'idempotency_key':'cleanup-topic-owner'}
    response = client.post(endpoint, json=payload)
    assert response.status_code == 200, response.text
    revision = response.json()['revision_id']
    assert client.post(endpoint, json=payload).json()['revision_id'] == revision
    assert client.post(endpoint, json={**payload,'body':'另一个正文'}).status_code == 409
    sources = digests.read_digest_source_groups(settings, case['p'], topic['id'], revision)
    assert sources['direct'] == sources['carried'] == []
    assert sources['atomic']['carried'][0]['atomic_memory_id'] == case['atomic']['id']
    c = connect(settings.db_path)
    assert c.execute('SELECT state FROM daily_topic_digest_revisions WHERE id=?', (topic['revision_id'],)).fetchone()[0] == 'superseded'
    c.close()


def test_t3_chat_reflection_monthly_merge_frozen_evidence(case, client, settings):
    a = cognition.create_chat_self_awareness(settings, case['p'], '聊天认知', '我会先确认约定。', case['user'], 'cleanup-t3-chat')
    card = cards.create_emotion_card(settings, case['p'], '反思', '我想先确认出行时间。',
            [{'kind':'user','id':case['user']}], 'cleanup-reflect-card', atomic_memory_id=case['atomic']['id'],card_type='reflection')
    b = cognition.create_reflection_self_awareness(settings, case['p'], '反思认知', '我会提前确认。', [card['id']], 'cleanup-t3-reflect')
    opened = review.open_batch(settings, case['p'])
    decisions = [{'t3_id': a['id'], 'action':'merge', 'target_t3_id':b['id']},
                 {'t3_id': b['id'], 'action':'merge', 'target_t3_id':a['id']}]
    review.record_plan(settings, opened['run_id'], opened['token'], decisions)
    result = review.apply_batch(settings, opened['run_id'], opened['token'],
                               {review._merge_key([a['id'],b['id']]): {'title':'共同认识','body':'我会提前确认约定。'}})
    latest = review.latest_review(settings, case['p'])
    merged = latest['items'][0]['result_id']
    read = cognition.read_self_awareness(settings, merged, persona_id=case['p'])
    assert {(x['id'],x['revision_id']) for x in read['source_predecessors']} == {(a['id'],a['revision_id']),(b['id'],b['revision_id'])}
    assert read['source_chat'][0]['source_user_message_id'] == case['user']
    old = cognition.read_self_awareness(settings, b['id'], revision_id=b['revision_id'],persona_id=case['p'])
    assert old['source_cards'][0]['card_revision_id'] == card['revision_id']
    cards.revise_emotion_card(settings,card['id'],case['p'],'反思已改','后来修订的判断。',[{'kind':'user','id':case['user']}],'cleanup-reflect-card-v2',card['revision_id'])
    old = cognition.read_self_awareness(settings,b['id'],revision_id=b['revision_id'],persona_id=case['p'])
    assert old['source_cards'][0]['card_revision_id'] == card['revision_id']
    view = browser.detail(settings,case['p'],'cognition',merged)
    assert {(x['id'],x['revision_id']) for x in view['links'] if x['kind']=='cognition'} == {(a['id'],a['revision_id']),(b['id'],b['revision_id'])}
    review.close_batch(settings, opened['run_id'], opened['token'])


def _rows(name, args, result, wrapped=False, native=False):
    function = {'name':'call_internal_tool' if wrapped else name,
                'arguments':json.dumps({'tool_name':name,'arguments':args} if wrapped else args)}
    payload = {'tool_calls':[{'id':'call1','function':function}]}
    if native:
        payload['response_items']=[{'type':'function_call','call_id':'call1',**function},
                                   {'type':'function_call_output','call_id':'call1','output':json.dumps(result,ensure_ascii=False)}]
    return [{'kind':'tool_call_batch','payload':payload},
            {'kind':'tool_result','payload':{'tool_call_id':'call1','content':json.dumps({'ok':True,'result':result},ensure_ascii=False)}}]


@pytest.mark.parametrize('wrapped',[False,True])
@pytest.mark.parametrize('native',[False,True])
def test_history_invalidates_deleted_memory_keeps_call_pairs(case, settings, wrapped, native):
    source = case['atomic']
    rows = _rows('read_memory',{'memory_id':source['id']},{'memory_id':source['id'],'revision_id':source['revision_id'],'body':'不能复活的旧正文'},wrapped,native)
    c = connect(settings.db_path)
    assert history.fold_rows(c,case['p'],rows) is rows
    c.execute("UPDATE daily_atomic_memories SET status='deleted' WHERE id=?", (source['id'],))
    folded = history.fold_rows(c,case['p'],rows)
    assert '不能复活' not in json.dumps(folded,ensure_ascii=False)
    assert folded[0]['payload']['tool_calls'][0]['id'] == folded[1]['payload']['tool_call_id'] == 'call1'
    assert '不能复活' in json.dumps(rows,ensure_ascii=False)
    ordinary = _rows('read_file',{'path':'notes.txt'},{'content':'普通工具结果'},wrapped,native)
    assert history.fold_rows(c,case['p'],ordinary) is ordinary
    c.close()


@pytest.mark.parametrize('wrapped', [False, True])
def test_real_chat_direct_and_wrapped_memory_chain(case, client, settings, monkeypatch, wrapped):
    from memory_fixtures import _configure
    _configure(client, 'assistant_primary')
    monkeypatch.setattr(daily_model_io, '_TOOL_SUPPORT_CACHE', {})
    source = case['atomic']
    steps = [
        ('list_memories', {}),
        ('read_memory', {'memory_id':source['id']}),
        ('list_memory_revisions', {'memory_id':source['id']}),
        ('read_memory_sources', {'memory_id':source['id'],'revision_id':source['revision_id']}),
        ('read_memory_sources', {'memory_id':source['id'],'revision_id':source['revision_id'],'query':'用户'}),
        ('save_emotion_card', {'operation':'create','title':'感受','body':'我想先确认约定。',
            'memory_sources':[{'memory_id':source['id'],'revision_id':source['revision_id'],'source_refs':[1]}]}),
        ('list_memory_emotion_cards', {'memory_id':source['id']}),
    ]
    requests, results = [], []
    def model(profile, messages, tools=None):
        receipt = daily_model_io._MODEL_HTTP_RECEIPT.get()
        if receipt is not None:
            receipt.set()
        requests.append(messages)
        current = [json.loads(m['content']) for m in messages if m.get('role')=='tool']
        if len(requests) > 1:
            results.append(current[-1])
        if len(requests) <= len(steps):
            name, args = steps[len(requests)-1]
        elif len(requests) == len(steps)+1:
            saved = next(r['result'] for r in results if r.get('result',{}).get('card_id'))
            name, args = 'read_memory_emotion_card', {'memory_id':source['id'],'card_id':saved['card_id']}
        else:
            return {'content':'测试完成','tool_calls':[]}
        return {'content':'','tool_calls':[{'id':f"step{len(requests)}",'type':'function','function':{
            'name':'call_internal_tool' if wrapped else name,
            'arguments':json.dumps({'tool_name':name,'arguments':args} if wrapped else args,ensure_ascii=False)}}]}
    monkeypatch.setattr(daily_model_io,'_request_model',model)
    response = client.post(f"/api/daily/conversations/{case['c']}/turns",json={'content':'请检查记忆。','idempotency_key':'cleanup-real-chat-001'})
    assert response.status_code == 200, response.text
    assert len(results) == 8
    assert all(r['ok'] for r in results), results
    assert results[-1]['result']['body'] == '我想先确认约定。'
    assert results[4]['result']['turn_source_chars_used'] > 0

    # A later chat replays folded copies; the original paired evidence stays in T0.
    c = connect(settings.db_path)
    evidence = c.execute('SELECT id,payload_json,payload_sha256 FROM daily_turn_context_items WHERE turn_id=? ORDER BY ordinal',
                         (response.json()['turn']['id'],)).fetchall()
    c.execute("UPDATE daily_atomic_memories SET status='deleted' WHERE id=?", (source['id'],))
    c.close()
    follow = client.post(f"/api/daily/conversations/{case['c']}/turns",json={'content':'继续聊。','idempotency_key':'cleanup-real-chat-002'})
    assert follow.status_code == 200, follow.text
    tool_text = json.dumps([m for m in requests[-1] if m.get('role')=='tool' or m.get('tool_calls')],ensure_ascii=False)
    assert '我想先确认约定。' not in tool_text and source['content'] not in tool_text
    assert 'historical_unavailable' in tool_text and '已失效' in tool_text
    daily_turn_context.assert_calls_paired(requests[-1])
    c = connect(settings.db_path)
    assert [tuple(r) for r in c.execute('SELECT id,payload_json,payload_sha256 FROM daily_turn_context_items WHERE turn_id=? ORDER BY ordinal',
               (response.json()['turn']['id'],))] == [tuple(r) for r in evidence]
    c.close()


def test_topic_owner_edit_rechecks_nightly_lease(case, settings, monkeypatch):
    from app.clock import utcnow_iso
    from app.services import daily_memory_store
    topic = case['topic']
    c = connect(settings.db_path)
    now = utcnow_iso()
    c.execute("INSERT INTO daily_nightly_runs (id,persona_id,run_date,status,created_at,updated_at) VALUES ('lease_run',?,'2026-11-28','planning',?,?)",(case['p'],now,now))
    c.close()
    real = daily_memory_store._atomic_write
    def race(*args):
        real(*args)
        c = connect(settings.db_path)
        c.execute("INSERT INTO daily_nightly_plan_items (id,run_id,persona_id,domain_id,action,target_topic_id,base_digest_revision_id,status,lease_token,lease_until,created_at,updated_at) VALUES ('lease_item','lease_run',?,?,'assign_existing',?,?,'running','token','2099-01-01T00:00:00Z',?,?)",(case['p'],case['atomic']['domain_id'],topic['id'],topic['revision_id'],now,now))
        c.close()
    monkeypatch.setattr(daily_memory_store,'_atomic_write',race)
    with pytest.raises(Conflict,match='正在生成'):
        editor.revise(settings,case['p'],'topic',topic['id'],'竞争修订','不应覆盖发布。',topic['revision_id'],'cleanup-topic-race')
    assert digests.read_digest_revision(settings,case['p'],topic['id'])['revision_id'] == topic['revision_id']


@pytest.mark.parametrize('restriction',['private','deleted'])
def test_model_reads_reject_hidden_atom_and_card_versions(case,settings,restriction):
    card = cards.create_emotion_card(settings,case['p'],'评论','这份评论也不可越界。',
        [{'kind':'user','id':case['user']}],'cleanup-hidden-card',atomic_memory_id=case['atomic']['id'])
    c = connect(settings.db_path)
    if restriction=='private':
        domain = c.execute("SELECT id FROM daily_domains WHERE persona_id=? AND system_key='private'",(case['p'],)).fetchone()[0]
        c.execute('UPDATE daily_atomic_memories SET domain_id=? WHERE id=?',(domain,case['atomic']['id']))
    else:
        c.execute("UPDATE daily_atomic_memories SET status='deleted' WHERE id=?",(case['atomic']['id'],))
    c.close()
    for name in ['read_memory','list_memory_revisions','read_memory_sources','list_memory_emotion_cards','read_memory_emotion_card','list_emotion_card_revisions']:
        with pytest.raises((NotFound,InvalidRequest)):
            call(settings,case,name,{'memory_id':case['atomic']['id'],'revision_id':case['atomic']['revision_id'],'card_id':card['id']})


def test_topic_digest_read_is_scoped_frozen_and_checks_hash(case,client,settings):
    topic=case['topic']; endpoint=f"/api/daily/personas/{case['p']}/topics/{topic['id']}/digest"
    response=client.get(endpoint)
    assert response.status_code==200,response.text
    assert response.json()['body']==topic['body']
    assert response.json()['sources'][0]['atomic_memory_id']==case['atomic']['id']
    other=client.post('/api/daily/personas',json={'label':'摘要越界人格'}).json()['id']
    assert client.get(endpoint.replace(case['p'],other)).status_code==404
    from app.services import daily_memory_store
    c=connect(settings.db_path)
    path=c.execute('SELECT relative_path FROM daily_topic_digest_revisions WHERE id=?',(topic['revision_id'],)).fetchone()[0]
    c.close()
    (daily_memory_store._memory_root(settings)/path).write_text('被损坏的文件')
    assert client.get(endpoint).status_code==503


def test_shared_audit_uses_atomic_dependencies_without_mutating_t0(case,settings):
    from app.services import daily_memory_audit as audit
    card=cards.create_emotion_card(settings,case['p'],'感受','我想核对约定。',
        [{'kind':'user','id':case['user']}],'cleanup-audit-card',atomic_memory_id=case['atomic']['id'])
    c=connect(settings.db_path)
    before=list(c.iterdump());c.close()
    impact=audit.deletion_impact(settings,'conversation',case['c'])
    assert impact['memory_ids']==[case['atomic']['id']]
    assert impact['emotion_card_ids']==[card['id']]
    card_impact=audit.deletion_impact(settings,'card',card['id'])
    assert card_impact['dependencies']['linked_atomic_memories'][0]['id']==case['atomic']['id']
    audit.inspect_store(settings)
    c=connect(settings.db_path)
    assert list(c.iterdump())==before
    c.close()


@pytest.mark.parametrize('wrapped',[False,True])
@pytest.mark.parametrize('native',[False,True])
@pytest.mark.parametrize('invalid',['deleted_card','missing_card','wrong_memory','foreign_card','foreign_revision'])
def test_history_card_version_directory_rechecks_card_and_ownership(case,client,settings,wrapped,native,invalid):
    card=cards.create_emotion_card(settings,case['p'],'旧版卡片标题','我想核对约定。',
        [{'kind':'user','id':case['user']}],'history-card-directory',atomic_memory_id=case['atomic']['id'])
    cards.revise_emotion_card(settings,card['id'],case['p'],'新版卡片标题','我会先确认。',
        [{'kind':'user','id':case['user']}],'history-card-directory-v2',card['revision_id'])
    args={'memory_id':case['atomic']['id'],'card_id':card['id']}
    result=call(settings,case,'list_emotion_card_revisions',args)
    assert [r['state'] for r in result['revisions']]==['current','superseded']
    rows=_rows('list_emotion_card_revisions',args,result,wrapped,native)
    c=connect(settings.db_path)
    assert history.fold_rows(c,case['p'],rows) is rows
    c.close()
    if invalid in {'wrong_memory','foreign_card','foreign_revision'}:
        other=seed_atomic(client,settings,persona=case['p'] if invalid!='foreign_card' else None)
        if invalid=='wrong_memory':
            args={**args,'memory_id':other['atomic']['id']}
        else:
            other_card=cards.create_emotion_card(settings,other['p'],'另一张卡','另一张卡的正文。',
                [{'kind':'user','id':other['user']}],'history-other-card-directory',atomic_memory_id=other['atomic']['id'])
            if invalid=='foreign_card':
                args={**args,'card_id':other_card['id']}
            else:
                result={**result,'revisions':[{**result['revisions'][0],'revision_id':other_card['revision_id']}]}
        rows=_rows('list_emotion_card_revisions',args,result,wrapped,native)
    c=connect(settings.db_path)
    if invalid=='deleted_card':
        c.execute("UPDATE daily_emotion_cards SET status='deleted' WHERE id=?",(card['id'],))
    elif invalid=='missing_card':
        rows=_rows('list_emotion_card_revisions',{**args,'card_id':'feel_missing'},result,wrapped,native)
    assert c.execute('SELECT status FROM daily_atomic_memories WHERE id=?',(case['atomic']['id'],)).fetchone()[0]=='active'
    durable=list(c.iterdump())
    original=json.dumps(rows,ensure_ascii=False)
    folded=history.fold_rows(c,case['p'],rows)
    assert '卡片标题' not in json.dumps(folded,ensure_ascii=False)
    assert '已失效' in json.dumps(folded,ensure_ascii=False)
    assert folded[0]['payload']['tool_calls'][0]['id']==folded[1]['payload']['tool_call_id']=='call1'
    assert json.dumps(rows,ensure_ascii=False)==original
    assert list(c.iterdump())==durable
    c.close()


@pytest.mark.parametrize('wrapped',[False,True])
def test_next_chat_folds_deleted_card_version_titles_while_atom_remains_active(case,client,settings,monkeypatch,wrapped):
    from memory_fixtures import _configure
    _configure(client,'assistant_primary')
    card=cards.create_emotion_card(settings,case['p'],'审计专用版本标题','我想先确认。',
        [{'kind':'user','id':case['user']}],'history-card-next-chat',atomic_memory_id=case['atomic']['id'])
    seen=[]
    def model(profile,messages,tools=None):
        seen.append(json.dumps(messages,ensure_ascii=False))
        receipt=daily_model_io._MODEL_HTTP_RECEIPT.get()
        if receipt is not None:
            receipt.set()
        if len(seen)==1:
            args={'memory_id':case['atomic']['id'],'card_id':card['id']}
            return {'content':'','tool_calls':[{'id':'history-card-versions','type':'function','function':{
                'name':'call_internal_tool' if wrapped else 'list_emotion_card_revisions',
                'arguments':json.dumps({'tool_name':'list_emotion_card_revisions','arguments':args} if wrapped else args)}}]}
        return {'content':'测试结束。','tool_calls':[]}
    monkeypatch.setattr(daily_model_io,'_request_model',model)
    endpoint=f"/api/daily/conversations/{case['c']}/turns"
    first=client.post(endpoint,json={'content':'查看版本目录。','idempotency_key':'card-history-chat-001'})
    assert first.status_code==200,first.text
    assert '审计专用版本标题' in seen[-1]
    c=connect(settings.db_path)
    evidence=list(c.execute('SELECT payload_json,payload_sha256 FROM daily_turn_context_items WHERE turn_id=? ORDER BY ordinal',(first.json()['turn']['id'],)))
    c.execute("UPDATE daily_emotion_cards SET status='deleted' WHERE id=?",(card['id'],))
    assert c.execute('SELECT status FROM daily_atomic_memories WHERE id=?',(case['atomic']['id'],)).fetchone()[0]=='active'
    c.close()
    follow=client.post(endpoint,json={'content':'继续。','idempotency_key':'card-history-chat-002'})
    assert follow.status_code==200,follow.text
    assert '审计专用版本标题' not in seen[-1] and '已失效' in seen[-1]
    daily_turn_context.assert_calls_paired(json.loads(seen[-1]))
    c=connect(settings.db_path)
    assert [tuple(r) for r in c.execute('SELECT payload_json,payload_sha256 FROM daily_turn_context_items WHERE turn_id=? ORDER BY ordinal',(first.json()['turn']['id'],))]==[tuple(r) for r in evidence]
    c.close()
