"""Memory browsing and owner correction; synthetic records, no model/network."""
import hashlib
import json
from concurrent.futures import ThreadPoolExecutor

import pytest

from app.clock import utcnow_iso
from app.db import connect, tx
from app.services import daily_emotion_cards as memories, daily_memory_store
from cleanup_fixtures import seed_atomic, seed_topic
from app.services import daily_core_memories as cores, daily_self_awareness as cognition
from app.services import daily_memory_edit as editor
from memory_fixtures import _seed_turns


def base(persona):
    return f'/api/daily/personas/{persona}/memory-center'


def url(p, kind, ident):
    return base(p) + f'/items/{kind}/{ident}'


def rows(settings, sql, args=()):
    conn = connect(settings.db_path)
    try: return [dict(r) for r in conn.execute(sql, args)]
    finally: conn.close()


@pytest.fixture
def seed(client, settings):
    case = seed_atomic(client, settings, '我记录了出行计划。\n\n我还记录了工作安排。', batch_id='browser_batch')
    case['topic'] = seed_topic(settings, case, '出行', ids=('browser_topic','browser_digest','browser_digest_rev'), body='这是原始主题摘要。')
    p, user, atom = case['p'], case['user'], case['atomic']
    case['card'] = memories.create_emotion_card(settings,p,'反思卡','我需要先确认出行时间。',
                        [{'kind':'user','id':user}],'browser-card-001',atomic_memory_id=atom['id'],card_type='reflection')
    case['cognition'] = cognition.create_self_awareness(settings,p,'认知','我倾向提前规划。','browser-t3-0001')
    case['core'] = cores.create_core_memory(settings,p,'核心记忆','我珍视可靠的约定。',[case['cognition']['id']],'browser-t4-0001')
    _seed_recall(settings,p,case['c'],case['topic'])
    return case


def correction(title, expected, key='browser-correct-0001', body='我修订了正文。'):
    return {'title':title,'body':body,'expected_revision_id':expected,'idempotency_key':key}


def test_all_stage_reads_are_read_only(client,settings,seed,monkeypatch):
    p=seed['p']
    conn=connect(settings.db_path); before_dump=list(conn.iterdump()); conn.close()
    for kind in ['batch','card','topic','cognition','core']:
        r=client.get(base(p)+f'/items/{kind}'); assert r.status_code==200,r.text
        if kind == 'batch':
            assert r.json()['items'][0]['title'] == seed['c']
    found = client.get(base(p) + '/items/batch', params={'q': seed['c']}).json()
    assert [item['id'] for item in found['items']] == ['browser_batch']
    targets=[('batch','browser_batch'),('topic','browser_topic')]+[(k,seed[k]['id']) for k in ['atomic','card','cognition','core']]
    for kind,ident in targets:
        r=client.get(url(p,kind,ident)); assert r.status_code==200,r.text
        assert 'owner_token' not in r.text and 'relative_path' not in r.text
        if kind == 'batch':
            assert r.json()['conversation_id'] == seed['c']
    counts=client.get(base(p)).json()['counts']
    assert counts['atomic']==1 and not {'memory','material','run'} & counts.keys()
    conn=connect(settings.db_path); assert list(conn.iterdump())==before_dump; conn.close()


@pytest.mark.parametrize('kind',['atomic','card','topic','cognition','core','batch'])
def test_persona_scope(client,seed,kind):
    other=client.post('/api/daily/personas',json={'label':'另一个人格'}).json()['id']
    ident={'topic':'browser_topic','batch':'browser_batch'}.get(kind) or seed[kind]['id']
    assert client.get(url(other,kind,ident)).status_code==404
    if kind not in ['atomic','batch']:
        assert client.get(url(other,kind,ident)+'/revisions').status_code==404
        assert client.post(url(other,kind,ident)+'/revisions',json=correction('越界',seed['card']['revision_id'])).status_code==404
    assert client.get(url(other,'user',seed['user'])).status_code==404


def test_retired_batch_cannot_be_reintroduced(client, settings, seed):
    import sqlite3
    c=connect(settings.db_path)
    try:
        with pytest.raises(sqlite3.OperationalError, match='result_body'):
            c.execute("UPDATE daily_distillations SET output_kind='legacy_t1',result_body='旧产物正文' WHERE id='browser_batch'")
    finally:
        c.close()
    result=client.get(url(seed['p'],'batch','browser_batch')).json()
    assert not [x for x in result['links'] if x['kind']=='memory']
    assert any(x['id']==seed['user'] for x in result['links'])





@pytest.mark.parametrize('kind',['card','cognition','core'])
def test_existing_revision_services_and_history(client,settings,seed,kind):
    item=seed[kind];endpoint=url(seed['p'],kind,item['id'])
    payload=correction('人工修订',item['revision_id'],key=f'correct-{kind}-001')
    r=client.post(endpoint+'/revisions',json=payload);assert r.status_code==200,r.text
    d=client.get(endpoint).json();assert d['revision_no']==2 and d['editable']
    assert any('人工修订' in n for n in d['notes'])
    old=client.get(endpoint,params={'revision':item['revision_id']}).json()
    assert old['revision_no']==1 and not old['editable']
    assert len(client.get(endpoint+'/revisions').json()['items'])==2


def test_reflection_revision_keeps_frozen_card(client,settings,seed):
    p=seed['p']; card=seed['card']
    t3=cognition.create_reflection_self_awareness(settings,p,'反思认知','我学会先确认。',[card['id']],'reflection-browser-001')
    r=client.post(url(p,'card',card['id'])+'/revisions',json=correction('卡片新版',card['revision_id']));assert r.status_code==200,r.text
    r=client.post(url(p,'cognition',t3['id'])+'/revisions',json=correction('认知新版',t3['revision_id'],key='reflection-edit-0001'));assert r.status_code==200,r.text
    sources=rows(settings,'SELECT card_revision_id FROM daily_self_awareness_card_sources WHERE revision_id=?',(r.json()['revision_id'],))
    assert sources[0]['card_revision_id']==card['revision_id']


def test_chat_cognition_revision_keeps_origin(client,settings,seed):
    t3=cognition.create_chat_self_awareness(settings,seed['p'],'对话认知','我有自己的习惯。',seed['user'],'chat-browser-0001')
    r=client.post(url(seed['p'],'cognition',t3['id'])+'/revisions',json=correction('修改',t3['revision_id']));assert r.status_code==200,r.text
    assert rows(settings,'SELECT origin FROM daily_self_awareness WHERE id=?',(t3['id'],))[0]['origin']=='chat'
    assert rows(settings,'SELECT source_user_message_id FROM daily_self_awareness_chat_sources WHERE revision_id=?',(r.json()['revision_id'],))[0]['source_user_message_id']==seed['user']


def test_topic_edit_is_versioned_idempotent_and_keeps_carried_sources(client,settings,seed):
    endpoint=url(seed['p'],'topic','browser_topic');payload=correction('出行摘要新版','browser_digest_rev')
    old=client.get(endpoint).json()
    r=client.post(endpoint+'/revisions',json=payload);assert r.status_code==200,r.text
    rid=r.json()['revision_id']; assert client.post(endpoint+'/revisions',json=payload).json()['revision_id']==rid
    assert client.post(endpoint+'/revisions',json={**payload,'body':'不同内容'}).status_code==409
    assert client.get(endpoint,params={'revision':'browser_digest_rev'}).json()['body']==old['body']
    current=client.get(endpoint).json(); assert current['revision_no']==2
    assert current['links'][0]['revision_id']==seed['atomic']['revision_id']
    assert current['links'][0]['relation']=='沿革来源'
    assert rows(settings,"SELECT status FROM daily_recall_index_jobs WHERE entity_id='browser_digest'")[0]['status']=='pending'


def test_topic_concurrent_late_save_rejected(client,settings,seed):
    def edit(i):
        try:
            editor.revise(settings,seed['p'],'topic','browser_topic',f'修订{i}','我记录可靠信息。','browser_digest_rev',f'concurrent-edit-{i}')
            return 200
        except Exception as e:
            from app.errors import Conflict
            assert isinstance(e,Conflict),repr(e)
            return 409
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(edit,[1,2]))==[200,409]
    assert len(rows(settings,"SELECT * FROM daily_topic_digest_revisions WHERE topic_id='browser_topic'"))==2
    assert client.get(url(seed['p'],'topic','browser_topic'),params={'revision':'browser_digest_rev'}).json()['body']=='这是原始主题摘要。'


def test_frozen_message_hash_and_corrupt_file(client,settings,seed):
    endpoint=url(seed['p'],'user',seed['user'])
    assert client.get(endpoint,params={'expected_sha256':'0'*64}).status_code==409
    expected=hashlib.sha256('用户第 1 句。'.encode()).hexdigest()
    assert client.get(endpoint,params={'expected_sha256':expected}).status_code==200
    row=rows(settings,'SELECT relative_path FROM daily_emotion_card_revisions WHERE id=?',(seed['card']['revision_id'],))[0]
    path=daily_memory_store._memory_root(settings)/row['relative_path']; path.write_text('损坏')
    assert client.get(url(seed['p'],'card',seed['card']['id'])).status_code==503
    assert path.read_text()=='损坏'


def test_search_filter_and_auth(client,seed):
    p=seed['p']
    assert client.get(base(p)+'/items/batch',params={'q':"%'; DROP TABLE daily_topics;--"}).json()['total']==0
    assert client.get(base(p)+'/items/batch',params={'conversation':seed['c']}).json()['total']==1
    assert client.get(base(p)+'/items/topic',params={'conversation':seed['c']}).status_code==422
    assert client.get(base(p)+'/items/batch',params={'offset':-1}).status_code==422
    assert client.get(base(p),headers={'Authorization':'Bearer wrong'}).status_code==401
    assert client.post(url(p,'card',seed['card']['id'])+'/revisions',json={**correction('修改',seed['card']['revision_id']),'actor':'system'}).status_code==422
    for retired in ['memory','material','run']:
        assert client.get(base(p)+f'/items/{retired}').status_code==404


def test_topic_rollback_preserves_old_file_and_pointer(client,settings,seed,monkeypatch):
    endpoint=url(seed['p'],'topic','browser_topic')
    old=client.get(endpoint).json()
    def fail(*args,**kwargs):
        raise RuntimeError('synthetic index registration failure')
    monkeypatch.setattr(editor.daily_recall_index,'enqueue_for_digest',fail)
    with pytest.raises(RuntimeError,match='synthetic index'):
        client.post(endpoint+'/revisions',json=correction('回滚测试','browser_digest_rev'))
    now=client.get(endpoint).json()
    assert now['revision_id']==old['revision_id'] and now['body']==old['body']
    assert len(rows(settings,"SELECT * FROM daily_topic_digest_revisions WHERE topic_id='browser_topic'"))==1


def test_history_pagination_and_filters(client,settings,seed):
    m=seed['card'];p=seed['p'];expected=m['revision_id']
    for i in range(31):
        r=client.post(url(p,'card',m['id'])+'/revisions',json=correction(f'第{i}次',expected,key=f'pagination-correction-{i}'))
        assert r.status_code==200,r.text
        expected=r.json()['revision_id']
    first=client.get(url(p,'card',m['id'])+'/revisions').json()
    second=client.get(url(p,'card',m['id'])+'/revisions',params={'offset':30}).json()
    assert len(first['items'])==30 and first['has_more']
    assert len(second['items'])==2 and not second['has_more']
    assert not {r['id'] for r in first['items']} & {r['id'] for r in second['items']}
    assert client.get(base(p)+'/items/card',params={'status':'archived'}).json()['total']==0
    assert client.get(base(p)+'/items/card',params={'since':'2000-01-01','until':'2099-12-31'}).json()['total']==1
    assert client.get(base(p)+'/items/card',params={'since':'2099-01-01'}).json()['total']==0
    assert client.get(base(p)+'/items/card',params={'since':'2026-99-99'}).status_code==422





def _seed_recall(settings,p,c,m):
    from app.services import daily_turn_context, daily_message_recall
    conn=connect(settings.db_path)
    try:
        with tx(conn):
            turn=f'turn_{c}_1';attempt='browser_recall_attempt';now=utcnow_iso()
            conn.execute("INSERT INTO daily_turn_attempts (id,turn_id,attempt_no,status,created_at,finished_at) VALUES (?,?,1,'completed',?,?)",(attempt,turn,now,now))
            record=daily_turn_context.record_item(conn,turn_id=turn,attempt_id=attempt,ordinal=0,kind='recalled_memory',payload={'title':'一批记忆','content':'当时召回的片段'},trust_class='recalled_background',material_role='memory_background',source_kind='topic_digest',entity_id=m['digest_id'],revision_id=m['revision_id'],paragraph_no=1)
            daily_message_recall.save_manifest(conn,c,turn,attempt,[record],'v2')
        daily_message_recall.mark_sent(conn,c,turn,attempt)
    finally:conn.close()


def test_reverse_recall_links_use_successful_attempt_and_exact_version(client,settings,seed):
    p=seed['p'];m=seed['topic'];endpoint=url(p,'topic',m['id'])
    d=client.get(endpoint).json()
    reply=next(l for l in d['links'] if l['kind']=='assistant')
    assert '快照' in reply['title']
    source=client.get(url(p,'assistant',reply['id'])).json()
    recall=client.get(f"/api/daily/conversations/{source['conversation_id']}/messages/{reply['id']}/recall").json()
    assert recall['state']=='available' and recall['items'][0]['content']=='当时召回的片段'
    r=client.post(endpoint+'/revisions',json=correction('新版',m['revision_id']))
    assert r.status_code==200,r.text
    current=client.get(endpoint).json()
    assert not [l for l in current['links'] if l['kind']=='assistant']
    assert any(l['kind']=='assistant' for l in client.get(endpoint,params={'revision':m['revision_id']}).json()['links'])



def test_core_retry_returns_own_revision_after_a_later_edit(client,seed):
    item=seed['core'];endpoint=url(seed['p'],'core',item['id'])
    first=correction('第一次修订',item['revision_id'],key='core-own-receipt-first')
    a=client.post(endpoint+'/revisions',json=first);assert a.status_code==200,a.text
    second=correction('第二次修订',a.json()['revision_id'],key='core-own-receipt-second')
    b=client.post(endpoint+'/revisions',json=second);assert b.status_code==200,b.text
    replay=client.post(endpoint+'/revisions',json=first)
    assert replay.status_code==200 and replay.json()['revision_id']==a.json()['revision_id']
    assert client.get(endpoint).json()['revision_id']==b.json()['revision_id']


@pytest.fixture(autouse=True)
def no_retired_schema(client, settings):
    from cleanup_fixtures import without_legacy_tables
    without_legacy_tables(settings)
