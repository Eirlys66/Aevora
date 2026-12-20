"""Shared-profile real SQLite pipeline, lifecycle, source checks and concurrency fences."""
from datetime import timedelta
import json

import pytest

from app.clock import iso_utc, utcnow, utcnow_iso
from app.db import connect, tx
from app.ids import new_id
from app.services import daily_user_profile_store as store
from app.services import daily_user_profile_jobs as jobs
from app.services import daily_user_profile_worker as worker
from app.services import daily_user_profile_policy as policy
from app.services import daily_user_profile_initialize as initialize
from app.services import daily_user_profile_digest as digest
from app.services import daily_user_profile as profile_svc

URL='/api/daily/user-profile'


def change(client, op, value=None):
    revision=client.get(URL).json()['revision']
    response=client.put(URL,json=dict(expected_revision=revision,request_id=new_id('save'),op=op,value=value))
    assert response.status_code==200,response.text
    return response.json()


def seed(client, settings, *, text='定了周六完成项目', when=None, kind='user', enqueue=True, cid=None):
    if cid is None:
        p=client.post('/api/daily/personas',json={'label':new_id('p'),'user_persona':'固定资料'}).json()['id']
        cid=client.post('/api/daily/conversations',json={'persona_id':p}).json()['id']
    uid,tid=new_id('message'),new_id('turn')
    stamp=when or utcnow_iso()
    conn=connect(settings.db_path)
    try:
        with tx(conn):
            seq=conn.execute('SELECT COALESCE(MAX(seq),0)+1 FROM daily_turns WHERE conversation_id=?',(cid,)).fetchone()[0]
            conn.execute("INSERT INTO daily_turns(id,conversation_id,idempotency_key,request_digest,status,seq,user_message_id,turn_kind,created_at,updated_at) VALUES(?,?,?,?,'completed',?,?,?,?,?)",(tid,cid,tid,tid,seq,uid,kind,stamp,stamp))
            conn.execute('INSERT INTO daily_source_messages(id,conversation_id,turn_id,content,created_at) VALUES(?,?,?,?,?)',(uid,cid,tid,text,stamp))
            if enqueue:
                store.enqueue_message(conn,uid)
    finally:
        conn.close()
    return uid,cid


@pytest.fixture
def configured(client, settings):
    result=client.put('/api/daily/model-profiles/user_profile',json={'provider':'openai_compatible','base_url':'https://mock.invalid','model':'fake-small'})
    assert result.status_code==200,result.text
    change(client,'enabled',True)
    return client,settings


def response(updates=None, state=None):
    return {'content':json.dumps({'updates':updates or [],'state':state},ensure_ascii=False),'usage':{'prompt_tokens':100,'completion_tokens':20}}


def item(**patch):
    return {'topic':'项目','category':'recent','subcategory':'projects','kind':'project','content':'已开始项目，周六继续','reason':'项目仍有后续','sources':['U1'],**patch}


def test_default_auth_readonly_and_owner_cas_idempotency(client,settings):
    assert client.get(URL,headers={'Authorization':'Bearer bad'}).status_code==401
    view=client.get(URL).json();assert view['enabled'] is False and view['preview']==''
    with connect(settings.db_path) as c:
        assert c.execute('SELECT COUNT(*) FROM daily_user_profile_document').fetchone()[0]==0
    body=dict(expected_revision=view['revision'],request_id='one',op='save',value={'content':'周六做项目','topic':'项目','kind':'task'})
    saved=client.put(URL,json=body);assert saved.status_code==200,saved.text
    assert client.put(URL,json=body).json()['revision']==saved.json()['revision']
    assert client.put(URL,json={**body,'value':{'content':'另一件事'}}).status_code==409
    assert client.put(URL,json={**body,'request_id':'two'}).status_code==409
    assert client.put(URL,json={'expected_revision':True,'request_id':'bad','op':'clear'}).status_code==422
    assert client.put(URL,json={'expected_revision':saved.json()['revision'],'request_id':'bad','op':'enabled','value':'true'}).status_code==422


def test_global_queue_dedup_real_sources_and_shared_snapshot(configured):
    client,settings=configured
    first,c1=seed(client,settings);second,c2=seed(client,settings,text='项目已结束')
    wake,_=seed(client,settings,kind='autonomous_wake')
    with connect(settings.db_path) as c:
        with tx(c):store.enqueue_message(c,first)
        assert c.execute('SELECT COUNT(*) FROM daily_user_profile_jobs').fetchone()[0]==2
        assert store.source(c,wake) is None
    assert worker.run_once(settings,request_model=lambda *a:response([item()]))
    existing=client.get(URL).json()['items'][0]
    assert first in existing['sources']
    assert worker.run_once(settings,request_model=lambda *a:response([item(ref='P1',status='done',content='项目已经完成')]))
    view=client.get(URL).json();assert view['items'][0]['status']=='done' and view['preview']==''
    with connect(settings.db_path) as c:
        assert all(r[0]=='固定资料' for r in c.execute('SELECT user_persona FROM daily_personas'))
        assert store.snapshot(c)['context']==''
    source=client.get(URL+'/sources/'+second).json()
    assert source['conversation_id']==c2 and source['sha256']


def test_current_source_required_no_forged_ids_and_three_attempts(configured):
    client,settings=configured
    seed(client,settings)
    calls=[]
    for _ in range(5):worker.run_once(settings,request_model=lambda *a:calls.append(a) or response([item(sources=['fabricated'])]))
    view=client.get(URL).json()
    assert len(calls)==3 and view['items']==[]
    assert view['jobs'][0]['status']=='failed' and view['jobs'][0]['attempts']==3
    assert client.post(URL+f"/jobs/{view['jobs'][0]['seq']}/retry").status_code==200
    assert worker.run_once(settings,request_model=lambda *a:response([item()]))


def test_missing_model_does_not_consume_or_block_messages(client,settings):
    change(client,'enabled',True);seed(client,settings)
    assert worker.run_once(settings,request_model=lambda *a:pytest.fail('no configured model')) is False
    view=client.get(URL).json();assert view['jobs'][0]['attempts']==0 and view['model']['configured'] is False


@pytest.mark.parametrize('operation',['disable','clear','delete','manual'])
def test_inflight_result_cannot_undo_owner_or_switch(configured,operation):
    client,settings=configured
    change(client,'save',{'topic':'项目','content':'人工确认的项目','kind':'project'})
    seed(client,settings)
    job=jobs.claim(settings);assert job
    result={'parsed':{'updates':[item(ref='P1')],'state':None}}
    if operation=='disable':change(client,'enabled',False)
    elif operation=='clear':change(client,'clear')
    elif operation=='delete':change(client,'delete',{'key':client.get(URL).json()['items'][0]['key']})
    else:change(client,'save',{'key':client.get(URL).json()['items'][0]['key'],'topic':'项目','content':'人工最新纠正','kind':'project'})
    assert jobs.save_result(settings,job,result) is (operation in ('delete','manual'))
    assert jobs.apply_result(settings,job,result) is False
    view=client.get(URL).json()
    assert not any(e['content']=='已开始项目，周六继续' for e in view['items'])


def test_dual_workers_expired_token_reclaim_and_durable_result(configured):
    client,settings=configured
    seed(client,settings)
    first=jobs.claim(settings);assert first and jobs.claim(settings) is None
    with connect(settings.db_path) as c:c.execute("UPDATE daily_user_profile_jobs SET lease_until='2000-01-01T00:00:00Z'")
    second=jobs.claim(settings);assert second['lease_token']!=first['lease_token']
    result={'parsed':{'updates':[item()],'state':None},'usage':{}}
    assert jobs.save_result(settings,first,result) is False
    assert jobs.apply_result(settings,first,result) is False
    assert jobs.save_result(settings,second,result)
    with connect(settings.db_path) as c:c.execute("UPDATE daily_user_profile_jobs SET lease_until='2000-01-01T00:00:00Z'")
    assert worker.run_once(settings,request_model=lambda *a:pytest.fail('saved output must resume without another call'))
    assert len(client.get(URL).json()['items'])==1


def test_changed_source_rejected_and_old_fact_cannot_replace_new(configured):
    client,settings=configured
    uid,_=seed(client,settings);job=jobs.claim(settings)
    with connect(settings.db_path) as c:c.execute('UPDATE daily_source_messages SET content=? WHERE id=?',('原文已修改',uid))
    result={'parsed':{'updates':[item()],'state':None}}
    assert jobs.save_result(settings,job,result)
    assert jobs.apply_result(settings,job,result) is False
    assert client.get(URL).json()['items']==[]
    seed(client,settings,when=iso_utc(utcnow()-timedelta(days=1)))
    assert worker.run_once(settings,request_model=lambda *a:response([item()]))
    seed(client,settings,when=iso_utc(utcnow()-timedelta(days=2)))
    assert worker.run_once(settings,request_model=lambda *a:response([item(ref='P1',content='更旧的进度')]))
    assert client.get(URL).json()['items'][0]['content']=='已开始项目，周六继续'


def test_current_activity_separate_and_read_does_not_refresh(configured):
    client,settings=configured
    seed(client,settings,text='准备睡觉了')
    assert worker.run_once(settings,request_model=lambda *a:response(state={'text':'准备睡觉','phase':'planned','ttl_minutes':600,'sources':['U1']}))
    first=client.get(URL).json();second=client.get(URL).json()
    assert first['revision']==second['revision'] and first['current_state']==second['current_state'] and first['items']==[]
    assert '准备睡觉' in first['preview']
    with connect(settings.db_path) as c:
        raw=c.execute('SELECT payload FROM daily_user_profile_document').fetchone()[0]
        assert 'Z' in json.loads(raw)['current_state']['event_at']
        row,document=store.read(c)
        assert store.snapshot(c,now=document['current_state']['expires_at'])['context']==''


def test_lifecycle_seven_days_archives_without_model_or_completion():
    now=1000000
    context=dict(key='a',category='recent',content='持续状态',kind='context',status='active',source_ts=now,sources=['x'])
    task={**context,'key':'b','kind':'task','due_at':now+1}
    project={**context,'key':'c','kind':'project','expires_at':now+10*86400}
    assert policy.lifecycle(context,now+7*86400-1)=='active'
    assert policy.lifecycle(context,now+7*86400)=='retired'
    assert policy.lifecycle(task,now+7*86400)=='unknown'
    assert policy.lifecycle(project,now+7*86400)=='active'
    assert policy.lifecycle(project,now+10*86400)=='unknown'
    document={'entries':{'a':context,'b':task},'current_state':None}
    policy.maintain(document,now+20*86400)
    assert set(document['entries'])=={'a','b'} and task['status']=='unknown'


def test_manual_budget_atomic_emoji_counts_and_persistent_tombstone(configured):
    client,settings=configured
    view=change(client,'save',{'topic':'计划','content':'😀'*160,'kind':'task'})
    response_=client.put(URL,json={'op':'save','value':{'content':'😀'*161,'kind':'task'},'request_id':'overflow','expected_revision':view['revision']})
    assert response_.status_code==422
    # A queued source accepted before deletion must remain blocked.
    seed(client,settings)
    key=view['items'][0]['key'];change(client,'delete',{'key':key})
    for _ in range(3):worker.run_once(settings,request_model=lambda *a:response([item(topic='计划')]))
    assert client.get(URL).json()['items']==[]


@pytest.mark.parametrize('topic,content',[
    ('项目','删除后重新确认下周继续'),
    ('新主题','已开始项目，周六继续'),
    ('项目','已开始项目，周六继续'),
])
def test_new_confirmation_recreates_without_reviving_or_duplicating_tombstone(configured,monkeypatch,topic,content):
    client,settings=configured
    stamp=utcnow_iso()
    monkeypatch.setattr(store,'utcnow_iso',lambda:stamp)
    old_id,cid=seed(client,settings,when=stamp)
    assert worker.run_once(settings,request_model=lambda *a:response([item()]))
    old_key=client.get(URL).json()['items'][0]['key']
    change(client,'delete',{'key':old_key})
    new_id,_=seed(client,settings,cid=cid,when=stamp,text='我重新确认继续项目')
    assert worker.run_once(settings,request_model=lambda *a:response([item(topic=topic,content=content,sources=['U2'])]))
    current=client.get(URL).json()['items']
    assert len(current)==1 and current[0]['key']!=old_key
    new_key=current[0]['key']
    assert new_id in current[0]['sources'] and old_id not in current[0]['sources']
    # A subsequent confirmation must update the live entry, even with the old barrier present.
    seed(client,settings,cid=cid,when=stamp,text='项目又有新进展')
    assert worker.run_once(settings,request_model=lambda *a:response([item(topic=topic,content='项目新进展',sources=['U3'])]))
    assert [e['key'] for e in client.get(URL).json()['items']]==[new_key]
    with connect(settings.db_path) as conn:
        _,document=store.read(conn)
    assert document['entries'][old_key]['deleted'] is True
    assert document['entries'][old_key]['sources']==[old_id]
    assert len(document['entries'])==2


@pytest.mark.parametrize('source_ts,source_order,refs,digest,explicit_ref,allowed',[
    (100,11,['new'],False,False,True),  # Same-second acceptance after deletion.
    (101,11,['new'],True,False,True),   # New evidence from initialization/digest too.
    (101,9,['new'],False,False,False),  # Future-dated old queued source.
    (99,11,['new'],False,False,False),  # An old fact is not a new confirmation.
    (100,10,['new'],False,False,False),
    (101,11,['old','new'],False,False,False),
    (101,11,[],True,False,False),       # Consolidation cannot undo a deletion.
    (101,11,['new'],False,True,False),  # The deleted key itself stays immutable.
])
def test_deletion_fence_requires_fresh_evidence(source_ts,source_order,refs,digest,explicit_ref,allowed):
    from app.services.daily_user_profile_updates import _apply_analysis, _profile_refs
    deleted=dict(key='deleted',category='recent',topic='项目',content='旧项目',kind='project',
                 status='active',deleted=True,source_ts=100,source_order=10,sources=['old-id'])
    document={'entries':{'deleted':deleted},'current_state':None}
    job=dict(digest=digest,consolidation=digest,source_id='new-id',source_ts=0,
             _source_times={'new':source_ts,'old':90},_source_orders={'new':source_order,'old':1},
             _refs=_profile_refs(document))
    update=item(content='新的项目确认',sources=refs,**({'ref':'P1'} if explicit_ref else {}))
    changed=_apply_analysis(document,{'updates':[update]}, {'new':'new-id','old':'old-id'},job)
    assert changed is allowed
    assert bool(document['_analysis_errors']) is not allowed
    assert document['entries']['deleted']==deleted and deleted['deleted'] is True
    assert len(document['entries'])==1+int(allowed)


def test_unrelated_tombstone_does_not_block_merge_without_new_confirmation():
    from app.services.daily_user_profile_updates import _apply_analysis, _profile_refs
    now=policy.time.time()
    one=dict(key='one',category='recent',topic='第一阶段',content='正在做项目',kind='project',
             status='active',source_ts=now,source_order=1,sources=['m1'])
    two={**one,'key':'two','topic':'第二阶段','content':'项目已有进展','source_order':2,'sources':['m2']}
    deleted={**one,'key':'deleted','topic':'已删除的其他事情','content':'无关旧事','deleted':True,'sources':['m0']}
    document={'entries':{'one':one,'two':two,'deleted':deleted},'current_state':None}
    job=dict(digest=True,consolidation=True,source_ts=0,_refs=_profile_refs(document))
    update=item(topic='合并后的项目',content='项目已有进展，仍在继续',sources=[],merge_from=['P1','P2'])
    assert _apply_analysis(document,{'updates':[update]}, {},job)
    assert document['_analysis_errors']==[]
    live=[e for e in document['entries'].values() if not e.get('deleted')]
    assert len(live)==1 and set(live[0]['sources'])=={'m1','m2'} and live[0]['source_ts']==now
    assert document['entries']['deleted']==deleted


def test_initialize_explicit_fixed_seven_day_window_and_no_state(configured):
    client,settings=configured
    inside,_=seed(client,settings,when=iso_utc(utcnow()-timedelta(days=6)),enqueue=False)
    outside,_=seed(client,settings,when=iso_utc(utcnow()-timedelta(days=8)),enqueue=False)
    with connect(settings.db_path) as c:assert c.execute('SELECT COUNT(*) FROM daily_user_profile_jobs').fetchone()[0]==0
    revision=client.get(URL).json()['revision']
    args=dict(expected_revision=revision,request_id='init-once')
    first=initialize.start(settings,**args);assert initialize.start(settings,**args)==first
    with connect(settings.db_path) as c:
        payload=store.loads(c.execute('SELECT payload FROM daily_user_profile_jobs').fetchone()[0])
        assert inside in payload['evidence'] and outside not in payload['evidence']
    seen=[]
    def model(profile,messages):
        seen.append(messages)
        return {'content':json.dumps({'profile_updates':[item(sources=[inside])]}),'usage':{}}
    assert worker.run_once(settings,request_model=model)
    view=client.get(URL).json()
    assert view['initialization']['batches']=={'done':1} and view['current_state'] is None
    assert outside not in json.dumps(seen)


def test_prompts_combined_snapshot_preserves_original_and_two_versions(configured):
    from app.services import memory_prompts
    client,settings=configured
    seed(client,settings)
    job=jobs.claim(settings)
    frozen=job['payload']['frozen']
    assert '以恋人的身份照看' in frozen['prompt']
    old=memory_prompts.load(settings,'user_profile_rules')
    saved=memory_prompts.change(settings,'user_profile_rules',expected_revision=old.revision,request_id='p1',body='新的共用规则')
    assert '以恋人的身份照看' in frozen['prompt'] and '新的共用规则' not in frozen['prompt']
    assert saved['previous']['body']==old.body
    back=memory_prompts.change(settings,'user_profile_rules',expected_revision=saved['revision'],request_id='p2',rollback=True)
    assert back['body']==old.body and back['previous'] is None


def test_same_second_late_retry_keeps_newer_global_source(configured):
    client,settings=configured
    stamp=utcnow_iso()
    old,_=seed(client,settings,when=stamp)
    first=jobs.claim(settings)
    jobs.fail(settings,first,'synthetic first failure')
    with connect(settings.db_path) as c:
        c.execute("UPDATE daily_user_profile_jobs SET status='failed' WHERE seq=?",(first['seq'],))
    new,_=seed(client,settings,text='这是更新的进度',when=stamp)
    assert worker.run_once(settings,request_model=lambda *a:response([item(content='更新的项目进度')]))
    jobs.retry(settings,first['seq'])
    assert worker.run_once(settings,request_model=lambda *a:response([item(ref='P1',content='旧消息迟到的进度')]))
    assert client.get(URL).json()['items'][0]['content']=='更新的项目进度'


def test_current_user_source_must_be_in_every_message_update(configured):
    client,settings=configured
    old,cid=seed(client,settings,enqueue=False)
    current,_=seed(client,settings,cid=cid)
    job=jobs.claim(settings)
    result={'parsed':{'updates':[item(sources=['U1'])],'state':None}}
    assert job['payload']['labeled']['U2']['id']==current
    assert jobs.save_result(settings,job,result)
    with pytest.raises(Exception,match='当前用户消息'):
        jobs.apply_result(settings,job,result)
    assert client.get(URL).json()['items']==[]


def test_upstream_prompt_prose_is_complete_and_exact_snapshot():
    import hashlib
    from app.services.daily_user_profile_prompt_defaults import SPECS
    expected = {
        'user_profile_rules': 'e0820df3e70d324113904e7e57e2151c1cbe8abe905734f520286bb8ea4b8bb0',
        'user_profile_message': 'c4173c284dff2c5ced946fbdeaab00f7503ed748a4d61bce29dd6670526927ee',
        'user_profile_digest': 'dadbcbae30826b1c98ef737b60d0b5e0097b2920a506cdcdab7c426fea76645e',
    }
    for key, digest in expected.items():
        assert hashlib.sha256(SPECS[key]["body"].encode()).hexdigest() == digest
    assert "profile_updates数组，最多24项" in SPECS["user_profile_digest"]["body"]
    assert "不要用历史消息更新此刻活动" in SPECS["user_profile_digest"]["body"]


def test_owner_edit_preserves_pending_other_fact_and_forces_rebase(configured):
    client,settings=configured
    change(client,'save',{'topic':'现有安排','content':'人工安排','kind':'task'})
    uid,_=seed(client,settings,text='另一个新项目已启动')
    job=jobs.claim(settings)
    view=client.get(URL).json();key=view['items'][0]['key']
    change(client,'save',{'key':key,'topic':'现有安排','content':'最新人工安排','kind':'task'})
    result={'parsed':{'updates':[item()],'state':None}}
    assert jobs.save_result(settings,job,result)
    assert jobs.apply_result(settings,job,result) is False
    view=client.get(URL).json();assert view['jobs'][0]['status']=='queued'
    assert worker.run_once(settings,request_model=lambda *a:response([item()]))
    assert {e['content'] for e in client.get(URL).json()['items']}=={'最新人工安排','已开始项目，周六继续'}


@pytest.mark.parametrize('op,value',[('save',{'key':[],'content':'有效'}),('save',{'kind':[],'content':'有效'}),('save',{'status':{},'content':'有效'}),('state',{'text':'活动','phase':[]}),('state',{'text':'活动','ttl_minutes':True})])
def test_owner_malformed_values_reject_without_server_error(client,op,value):
    revision=client.get(URL).json()['revision']
    result=client.put(URL,json={'op':op,'value':value,'expected_revision':revision,'request_id':'malformed'})
    assert result.status_code==422,result.text
    assert client.get(URL).json()['revision']==revision


def test_write_budget_check_never_reads_calibration_file(client,settings,monkeypatch):
    from app.services import token_count
    monkeypatch.setattr(token_count,'_state',lambda *a:pytest.fail('file I/O inside document transaction'))
    change(client,'save',{'content':'安全的人工事项','kind':'task'})


def test_model_usage_recorded_even_when_output_is_malformed(configured):
    client,settings=configured
    seed(client,settings)
    worker.run_once(settings,request_model=lambda *a:{'content':'not JSON','usage':{'prompt_tokens':120,'completion_tokens':3}})
    with connect(settings.db_path) as conn:
        events=[json.loads(r[0]) for r in conn.execute("SELECT payload FROM daily_events WHERE type='daily.user_profile.model_call'")]
        assert len(events)==1 and events[0]['usage']['prompt_tokens']==120
        assert events[0]['usage']['completion_tokens']==3 and events[0]['status']=='received'


def test_deleted_source_cannot_reappear_with_new_key_topic_and_wording(configured):
    client,settings=configured
    seed(client,settings)
    assert worker.run_once(settings,request_model=lambda *a:response([item()]))
    view=client.get(URL).json();change(client,'delete',{'key':view['items'][0]['key']})
    with connect(settings.db_path) as conn:
        row=conn.execute('SELECT seq FROM daily_user_profile_jobs').fetchone()
        conn.execute("UPDATE daily_user_profile_jobs SET status='failed' WHERE seq=?",(row['seq'],))
    jobs.retry(settings,row['seq'])
    for _ in range(3):worker.run_once(settings,request_model=lambda *a:response([item(topic='换了名字的事项',content='重新表述的同件事情')]))
    assert client.get(URL).json()['items']==[]


def test_disabled_page_never_claims_items_are_injected(client):
    view=change(client,'save',{'content':'人工事项','kind':'task'})
    assert view['items'][0]['included'] is False and view['preview']==''
    enabled=change(client,'enabled',True)
    assert enabled['items'][0]['included'] is True
    disabled=change(client,'enabled',False)
    assert disabled['items'][0]['included'] is False and disabled['preview']==''


def test_user_profile_model_wall_uses_actual_4096_output_reserve(settings,monkeypatch):
    from app import model_profiles
    monkeypatch.setattr(model_profiles,'fetch_provider_window',lambda p:12000)
    profile={'model':'small','base_url':'https://mock.invalid','max_input_tokens':7000,'hard_input_tokens':7500}
    notice,_=model_profiles.validate_provider_wall(profile,'user_profile')
    assert notice is None


def test_merge_without_new_fact_keeps_confirmation_and_latest_same_second_order():
    import copy
    from app.services.daily_user_profile_updates import _apply_analysis, _profile_refs
    now=store.seconds(utcnow_iso())
    one=dict(key='one',category='recent',topic='项目一',kind='project',content='第一阶段',status='active',source_ts=now,source_order=10,sources=['m1'])
    two={**one,'key':'two','topic':'项目二','content':'第二阶段','source_order':20,'sources':['m2']}
    document={'entries':{'one':one,'two':two},'current_state':None}
    context=dict(digest=True,consolidation=True,source_ts=0,_refs=_profile_refs(document),_base_entries=copy.deepcopy(document['entries']),defer_budget=True)
    assert _apply_analysis(document,{'updates':[{'ref':'P1','merge_from':['P2'],'topic':'项目合并','content':'两阶段的共同项目'}],'state':None},{},context)
    merged=document['entries']['one']
    assert len(document['entries'])==1
    assert merged['source_ts']==now and merged['source_order']==20 and set(merged['sources'])=={'m1','m2'}
    context.update(_refs=_profile_refs(document),_source_times={'m1':now},_source_orders={'m1':10})
    assert _apply_analysis(document,{'updates':[{'ref':'P1','content':'旧阶段迟到覆盖','sources':['m1']}],'state':None},{'m1':'m1'},context) is False
    assert document['entries']['one']['content']=='两阶段的共同项目'


def test_material_hides_deleted_entries_while_preserving_active_refs():
    from app.services.daily_user_profile_prompts import material
    from app.services.daily_user_profile_updates import _profile_refs
    deleted = dict(key='k1', category='recent', subcategory='plans', topic='已删计划',
                   content='旧内容', kind='task', status='active', deleted=True, source_ts=100, sources=['m1'])
    active = dict(key='k2', category='recent', subcategory='projects', topic='进行中项目',
                  content='新内容', kind='project', status='active', deleted=False, source_ts=200, sources=['m2'])
    doc = {'entries': {'k1': deleted, 'k2': active}, 'current_state': None}
    items = material(doc)
    assert [it['ref'] for it in items] == ['P2']
    assert items[0]['topic'] == '进行中项目'
    assert _profile_refs(doc)['P2']['key'] == 'k2'


def test_partial_invalid_update_preserves_valid_updates_and_state(configured):
    client, settings = configured
    seed(client, settings, text='今天决定周末去露营，顺便收拾帐篷')
    job = jobs.claim(settings)
    assert job is not None
    result = {
        'parsed': {
            'updates': [
                item(topic='周末露营', content='决定周末去露营并收拾帐篷', subcategory='plans', kind='task',
                     sources=['U1'], reason='周末安排'),
                item(ref='P99', topic='无效编号', content='不应阻断合法项', sources=['U1'], reason='测试'),
            ],
            'state': {'text': '正在筹备周末露营', 'phase': 'planned', 'sources': ['U1']},
        },
        'usage': {'prompt_tokens': 10, 'completion_tokens': 10},
    }
    assert jobs.apply_result(settings, job, result) is True
    data = client.get(URL).json()
    assert any(it['topic'] == '周末露营' for it in data['items'])
    assert data['current_state'] and '露营' in data['current_state']['text']
