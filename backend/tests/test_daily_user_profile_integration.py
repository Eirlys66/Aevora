"""Actual send/distill paths; shared facts are dynamic, frozen, and never T0 sources."""
import copy
import json

import pytest
from app.db import connect
from app.errors import UpstreamFailure
from app.services import daily_distillation as distill, daily_atomic_memories as atomic
from app.services import daily_user_profile_worker as worker
from app.services import daily_user_profile_jobs as jobs
from app.services import daily_user_profile_store as store
from test_daily_user_profile import configured, change, seed, item, response
from test_daily_turn_run import turn_run
from test_daily_atomic_distillation import _setup_conv_with_turns

URL='/api/daily/user-profile'


def test_real_send_registers_once_and_injects_frozen_profile_outside_cache(client, turn_run):
    ctx=turn_run
    change(client,'save',{'topic':'近期项目','content':'周六继续整理照片','kind':'task'})
    change(client,'enabled',True)
    first=ctx.send('本次真实用户消息',key='shared-real-once')
    ctx.send('本次真实用户消息',key='shared-real-once')
    rows=ctx.rows('daily_user_profile_jobs')
    assert len(rows)==1 and rows[0]['source_id']==first['turn']['user_message_id']
    system=ctx.calls[0][0]
    assert '周六继续整理照片' not in system['content']
    assert '周六继续整理照片' not in system['_cache_segments']['stable']
    assert '周六继续整理照片' not in system['_cache_segments']['dynamic']
    assert sum(str(m.get('content','')).count('周六继续整理照片') for m in ctx.calls[0])==1
    assert all('周六继续整理照片' not in row['content'] for row in ctx.rows('daily_source_messages'))
    assert any(e['type']=='daily.user_profile.injected' for e in ctx.rows('daily_events'))


def test_profile_changes_preserve_prefix_through_long_history(client,turn_run):
    ctx=turn_run
    for n in range(20):
        seed(client,ctx.settings,cid=ctx.conv['id'],text=f'历史原文{n}：'+('聊天内容'*100),enqueue=False)
    view=change(client,'save',{'topic':'安排','content':'周六做项目','kind':'task'})
    key=view['items'][0]['key']
    change(client,'enabled',True)
    ctx.send('当前用户问题一',key='prefix-one')
    first=ctx.calls[-1]
    change(client,'save',{'key':key,'topic':'安排','content':'周日做项目','kind':'task'})
    ctx.send('当前用户问题二',key='prefix-two')
    second=ctx.calls[-1]
    at=next(i for i,m in enumerate(first) if '【共享用户近况】' in str(m.get('content','')))
    assert at>20 and first[:at]==second[:at]
    for messages,text in ((first,'周六做项目'),(second,'周日做项目')):
        profile_at=next(i for i,m in enumerate(messages) if text in str(m.get('content','')))
        assert messages[profile_at]['role']=='system'
        assert messages[profile_at+1]['content'].startswith('<message_time ')
        assert messages[profile_at+2]['role']=='user'
        assert sum(str(m.get('content','')).count(text) for m in messages)==1


def test_profile_snapshot_survives_background_update_and_tool_continuation(client,turn_run,monkeypatch):
    from app.services import daily_model_io
    ctx=turn_run
    saved=change(client,'save',{'topic':'项目','content':'周六继续项目','kind':'task'})
    enabled=change(client,'enabled',True)
    requests=[]
    def model(profile,messages,tools=None):
        receipt=daily_model_io._MODEL_HTTP_RECEIPT.get()
        if receipt is not None:receipt.set()
        requests.append(copy.deepcopy(messages))
        if len(requests)==1:
            store.change(ctx.settings,expected_revision=enabled['revision'],request_id='background-change',
                         op='save',value={'key':saved['items'][0]['key'],'topic':'项目','content':'周日继续项目','kind':'task'})
            return {'content':'','tool_calls':[{'id':'profile-read','type':'function',
                    'function':{'name':'list_memories','arguments':'{}'}}]}
        return {'content':'完成','tool_calls':[]}
    monkeypatch.setattr(daily_model_io,'_request_model',model)
    ctx.send('先查记忆再回答',key='profile-tools')
    assert len(requests)==2 and any(m['role']=='tool' for m in requests[1])
    for messages in requests:
        body='\n'.join(str(m.get('content','')) for m in messages)
        assert body.count('周六继续项目')==1 and '周日继续项目' not in body
        assert '共享用户近况' not in messages[0]['content']
    ctx.send('新回合',key='profile-after-update')
    assert '周日继续项目' in '\n'.join(str(m.get('content','')) for m in requests[-1])


def test_profile_reserves_atomic_recall_and_final_payload_budget(client,turn_run,monkeypatch):
    from app.services import daily_chat_context as context
    ctx=turn_run
    change(client,'save',{'topic':'大项目','content':'项目安排'*30,'kind':'task'})
    change(client,'enabled',True)
    tokens,chars=context._recall_max_tokens,context._recall_max_chars
    reservations=[]
    # A small synthetic wall keeps recall below its unrelated fixed character cap.
    monkeypatch.setattr(context,'_input_budget',lambda *a:15000)
    def remaining_tokens(settings,persona,history,already_context,*args,**kwargs):
        result=tokens(settings,persona,history,already_context,*args,**kwargs)
        if '共享用户近况' in already_context:
            assert result<tokens(settings,persona,history,'',*args,**kwargs)
            reservations.append('tokens')
        assert '共享用户近况' not in kwargs.get('direct_context','')
        return result
    def remaining_chars(settings,persona,history,already_context,*args,**kwargs):
        assert already_context.count('【共享用户近况】')==1
        reservations.append('chars')
        return chars(settings,persona,history,already_context,*args,**kwargs)
    monkeypatch.setattr(context,'_recall_max_tokens',remaining_tokens)
    monkeypatch.setattr(context,'_recall_max_chars',remaining_chars)
    payloads=[]
    original=context._assert_payload_within_budget
    def final_check(profile,messages,tools,**kwargs):
        body='\n'.join(str(m.get('content','')) for m in messages)
        assert body.count('【共享用户近况】')==1
        payloads.append(kwargs['phase'])
        return original(profile,messages,tools,**kwargs)
    monkeypatch.setattr(context,'_assert_payload_within_budget',final_check)
    ctx.send('本轮检查预算',key='profile-budget')
    assert reservations.count('tokens')>=2 and reservations.count('chars')==1
    assert 'first_request' in payloads and len(payloads)>=2


@pytest.mark.parametrize('valid',[True,False])
def test_atomic_side_output_is_one_call_and_cannot_fail_valid_atoms(configured,monkeypatch,valid):
    client,settings=configured
    pid,cid=_setup_conv_with_turns(client,settings,[('我定了周六继续开发','我们继续吧')])
    monkeypatch.setattr(distill,'get_chat_profile',lambda *a:{'model':'fake-memory','max_input_tokens':200000})
    calls=[]
    def model(*args):
        calls.append(args)
        out={'items':[]}
        if valid:out['profile_updates']=[item(sources=['umsg_1'])]
        return {'content':json.dumps(out),'usage':{'prompt_tokens':50}}
    result=distill.run_distillation(settings,cid,request_model=model,intent='manual')
    assert result['status']=='succeeded' and len(calls)==1
    assert '同时校对' in calls[0][1][0]['content'] or '用本组新增完整聊天' in calls[0][1][0]['content']
    assert worker.run_once(settings,request_model=lambda *a:pytest.fail('side output already came from atomic call')) is valid
    view=client.get(URL).json()
    assert len(view['items'])==int(valid)
    assert view['jobs'][0]['status']==('done' if valid else 'failed')
    assert view['jobs'][0]['kind']=='digest'
    with connect(settings.db_path) as conn:
        assert conn.execute('SELECT status FROM daily_distillations WHERE id=?',(result['batch_id'],)).fetchone()[0]=='succeeded'


def test_atomic_staged_recovery_preserves_side_result_without_second_model(configured,monkeypatch):
    client,settings=configured
    pid,cid=_setup_conv_with_turns(client,settings,[('定了周六继续开发','好的')])
    monkeypatch.setattr(distill,'get_chat_profile',lambda *a:{'model':'fake-memory','max_input_tokens':200000})
    materialize=atomic.materialize_batch_snapshot
    monkeypatch.setattr(atomic,'materialize_batch_snapshot',lambda *a,**k:(_ for _ in ()).throw(OSError('synthetic write fail')))
    calls=[]
    def model(*args):
        calls.append(args)
        return {'content':json.dumps({'items':[],'profile_updates':[item(sources=['umsg_1'])]})}
    with pytest.raises(UpstreamFailure,match='暂存'):
        distill.run_distillation(settings,cid,request_model=model,intent='manual')
    assert worker.run_once(settings,request_model=lambda *a:pytest.fail('batch not published')) is False
    assert client.get(URL).json()['items']==[]
    with connect(settings.db_path) as conn:
        stored=conn.execute('SELECT staged_items_json FROM daily_distillations').fetchone()[0]
        assert isinstance(json.loads(stored),list)
        assert conn.execute('SELECT status FROM daily_user_profile_jobs').fetchone()[0]=='waiting'
    monkeypatch.setattr(atomic,'materialize_batch_snapshot',materialize)
    result=distill.run_distillation(settings,cid,request_model=model,intent='manual')
    assert result['status']=='succeeded' and len(calls)==1
    assert worker.run_once(settings,request_model=lambda *a:pytest.fail('must reuse saved side output'))
    assert len(client.get(URL).json()['items'])==1


def test_disabled_distillation_has_no_side_prompt_job_or_model(configured,monkeypatch):
    client,settings=configured;change(client,'enabled',False)
    pid,cid=_setup_conv_with_turns(client,settings,[('周六写代码','好')])
    monkeypatch.setattr(distill,'get_chat_profile',lambda *a:{'model':'memory','max_input_tokens':200000})
    seen=[]
    distill.run_distillation(settings,cid,request_model=lambda *a:seen.append(a) or {'content':'{"items":[]}'},intent='manual')
    assert 'profile_updates' not in seen[0][1][0]['content']
    assert client.get(URL).json()['jobs']==[]


@pytest.mark.parametrize('source',['natural','scheduled'])
def test_both_wake_channels_use_one_frozen_shared_context_and_never_enqueue(client,turn_run,source):
    ctx=turn_run
    change(client,'save',{'topic':'项目','content':'周六继续项目','kind':'task'})
    change(client,'enabled',True)
    ctx.send('系统自主唤醒通知',key='wake-'+source,wake_meta={'source':source,'reason':'测试'})
    content='\n'.join(str(row.get('content') or '') for row in ctx.calls[0])
    assert content.count('周六继续项目')==1
    assert ctx.rows('daily_user_profile_jobs')==[]
    with connect(ctx.settings.db_path) as conn:
        timeline=distill._timeline(conn,ctx.conv['id'])
        assert all(row['content']!='系统自主唤醒通知' for row in timeline)
