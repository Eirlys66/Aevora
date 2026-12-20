"""Synthetic model responses only; presentation never becomes memory input."""

from app.services import daily_chat_context
from app.services import daily_executor
from app.services import daily_tool_budget
from app.services import daily_tool_loop
import asyncio
from contextlib import closing
import importlib.util
import json
from pathlib import Path

import pytest

from app.services import daily_tool_dispatch
from app.services import daily_model_io
from app.db import connect
from historical_schema_fixtures import create_v130
from app.services import model_reasoning, chatgpt_model, daily_chat_stream as chat
from test_daily_stream import setup, transport, frame, start, until, stream_response


def detail_url(conv, state, item):
    return f"/api/daily/conversations/{conv}/turns/{state['turn_id']}/presentation/{item['id']}?attempt_id={state['attempt_id']}"


def test_thinking_durable_not_in_t0_or_context_and_survives_stream_cleanup(client,settings,setup,transport):
    thought='合成思考内容，不是对话原文。'
    transport(lambda _:stream_response([frame({'reasoning_content':thought[:8]}),
        frame({'reasoning_content':thought[8:]}),frame({'content':'正式回答。'}),frame(finish='stop'),b'data: [DONE]\n\n']))
    s=start(client,setup)
    done=until(client,setup,s['turn_id'],lambda x:x['state']=='completed')
    items=done['presentation']['items']
    assert [i['kind'] for i in items]==['thinking','answer']
    assert 'text' not in items[0] and items[0]['length']==len(thought)
    assert items[1]['text']=='正式回答。'
    assert client.get(detail_url(setup,done,items[0])).json()['text']==thought
    c=connect(settings.db_path)
    try:
        assert c.execute('SELECT content FROM daily_messages').fetchone()[0]=='正式回答。'
        assert thought not in ''.join(r[0] for r in c.execute('SELECT payload_json FROM daily_turn_context_items'))
        answer=c.execute("SELECT body,message_id FROM daily_chat_display_segments WHERE kind='answer'").fetchone()
        assert answer['body']=='' and answer['message_id']==done['assistant_message_id']
        with c:
            c.execute('DELETE FROM daily_chat_stream_events')
            c.execute("UPDATE daily_chat_streams SET retained=0,snapshot_json='[]'")
    finally:
        c.close()
    messages=client.get(f'/api/daily/conversations/{setup}/messages').json()['messages']
    assistant=next(m for m in messages if m['role']=='assistant')
    assert assistant['presentation_attempts'][0]['items'][0]['length']==len(thought)
    assert thought not in json.dumps(messages,ensure_ascii=False)
    assert client.get(detail_url(setup,done,items[0])).json()['text']==thought


def test_reasoning_tool_continuation_and_order_with_ledger_details(client,settings,setup,transport,monkeypatch):
    seen=[]
    def handler(req):
        payload=json.loads(req.content);seen.append(payload)
        if len(seen)==1:
            return stream_response([frame({'reasoning_content':'第一段思考'}),frame({'content':'我先查一下。'}),
                frame({'tool_calls':[{'index':0,'id':'think-call','type':'function','function':{'name':'list_memories','arguments':'{"limit":1}'}}]}),frame(finish='tool_calls'),b'data: [DONE]\n\n'])
        return stream_response([frame({'reasoning_content':'第二段思考'}),frame({'content':'最终回答。'}),frame(finish='stop'),b'data: [DONE]\n\n'])
    monkeypatch.setattr(daily_tool_dispatch,'_run_memory_tool',lambda *a,**kw:'{"ok":true,"items":[]}')
    transport(handler)
    s=start(client,setup);done=until(client,setup,s['turn_id'],lambda x:x['state']=='completed')
    items=done['presentation']['items']
    assert [i['kind'] for i in items]==['thinking','public_process_text','tool','thinking','answer']
    assert next(m for m in seen[1]['messages'] if m.get('tool_calls'))['reasoning_content']=='第一段思考'
    result=client.get(detail_url(setup,done,items[2])).json()
    assert result['arguments']=='{\n  "limit": 1\n}' and result['result']
    assert result['delivered'] is True and result['status']=='completed'
    c=connect(settings.db_path)
    try:
        # DS thinking 强制历史 assistant 回传 reasoning_content（跨 attempt/跨回合
        # 重建 400 取证）：tool_call_batch 落库必须保留它供 build_history 回放，
        # 这是模型上下文契约而非展示内容；其余上下文条目与正文表仍不得含思考正文。
        batch_payloads=[r[0] for r in c.execute(
            "SELECT payload_json FROM daily_turn_context_items WHERE kind='tool_call_batch'")]
        assert any('第一段思考' in p for p in batch_payloads)
        assert '第一段思考' not in ''.join(r[0] for r in c.execute(
            "SELECT payload_json FROM daily_turn_context_items WHERE kind!='tool_call_batch'"))
        assert c.execute('SELECT content FROM daily_messages').fetchone()[0]=='最终回答。'
    finally:c.close()


def test_failed_thinking_visible_by_turn_and_retry_keeps_attempts_separate(client,setup,transport):
    calls=[]
    def handler(req):
        calls.append(req)
        if len(calls)==1:
            return stream_response([frame({'reasoning_content':'失败尝试的思考'}),b'data: broken-json\n\n'])
        return stream_response([frame({'reasoning_content':'成功尝试的思考'}),frame({'content':'重试成功'}),frame(finish='stop'),b'data: [DONE]\n\n'])
    transport(handler)
    first=start(client,setup)
    failed=until(client,setup,first['turn_id'],lambda x:x['state']=='failed')
    assert failed['assistant_message_id'] is None
    item=failed['presentation']['items'][0]
    assert client.get(detail_url(setup,failed,item)).json()['text']=='失败尝试的思考'
    messages=client.get(f'/api/daily/conversations/{setup}/messages').json()['messages']
    assert messages[0]['presentation_attempts'][0]['status']=='failed'
    second=start(client,setup)
    done=until(client,setup,second['turn_id'],lambda x:x['state']=='completed')
    assert done['attempt_id']!=failed['attempt_id']
    assert client.get(detail_url(setup,done,item)).status_code==404
    messages=client.get(f'/api/daily/conversations/{setup}/messages').json()['messages']
    assistant=next(m for m in messages if m['role']=='assistant')
    assert [a['status'] for a in assistant['presentation_attempts']]==['failed','completed']


def test_cross_conversation_presentation_rejected(client,setup,transport):
    transport(lambda _:stream_response([frame({'reasoning_content':'同人格也不能跨会话'}),frame({'content':'答'}),frame(finish='stop'),b'data: [DONE]\n\n']))
    s=start(client,setup);done=until(client,setup,s['turn_id'],lambda x:x['state']=='completed')
    persona=client.get('/api/daily/personas').json()['personas'][0]
    other=client.post('/api/daily/conversations',json={'persona_id':persona['id']}).json()['id']
    assert client.get(detail_url(other,done,done['presentation']['items'][0])).status_code==404


def test_rejected_reasoning_setting_does_not_disable_tools_or_retry_model(client,setup,transport):
    import httpx
    assert client.put('/api/daily/model-profiles/assistant_primary',json={
        'base_url':'https://provider.invalid/v1','model':'gpt-5','reasoning_effort':'high'}).status_code==200
    requests=[]
    def handler(req):
        requests.append(req)
        return httpx.Response(400,json={'error':{'message':'Unsupported reasoning_effort'}})
    transport(handler)
    s=start(client,setup);until(client,setup,s['turn_id'],lambda x:x['state']=='failed')
    assert len(requests)==1
    assert not any(value is False for value in daily_model_io._TOOL_SUPPORT_CACHE.values())


@pytest.mark.parametrize('model,effort,expected',[
    ('unknown-model','default',{}),('deepseek-v3.2','disabled',{'thinking':{'type':'disabled'}}),
    ('deepseek-v3.2','enabled',{'thinking':{'type':'enabled'}}),('gpt-5','high',{'reasoning_effort':'high'}),
])
def test_reasoning_adapter_explicit_only(model,effort,expected):
    assert model_reasoning.request_options({'model':model,'reasoning_effort':effort})==expected


def test_reasoning_profile_saved_per_role_and_model_change_resets(client,settings):
    from app import model_profiles
    payload={'base_url':'https://provider.invalid/v1','model':'gpt-5','api_key':'synthetic','reasoning_effort':'high','background_reasoning_effort':'low'}
    result=client.put('/api/daily/model-profiles/assistant_primary',json=payload)
    assert result.status_code==200,result.text
    assert result.json()['reasoning_effort']=='high'
    assert model_profiles.get_chat_profile(settings)['reasoning_effort']=='high'
    profile=model_profiles.get_chat_profile(settings)
    assert model_reasoning.request_options(profile,background=True)=={'reasoning_effort':'low'}
    assert model_reasoning.request_options(profile)=={'reasoning_effort':'high'}
    other=client.put('/api/daily/model-profiles/memory_processing',json={**{k:v for k,v in payload.items() if k!='background_reasoning_effort'},'reasoning_effort':'low'})
    assert other.status_code==200 and model_profiles.get_chat_profile(settings)['reasoning_effort']=='high'
    invalid=client.put('/api/daily/model-profiles/assistant_primary',json={**payload,'model':'unknown','reasoning_effort':'high'})
    assert invalid.status_code==422
    changed=client.put('/api/daily/model-profiles/assistant_primary',json={k:v for k,v in {**payload,'model':'unknown'}.items() if k not in {'reasoning_effort','background_reasoning_effort'}})
    assert changed.status_code==200 and changed.json()['reasoning_effort']=='default'


def test_reasoning_summary_and_encrypted_protocol_are_separate():
    profile={'model':'gpt-5','account_id':'fake','reasoning_effort':'high'}
    payload=chatgpt_model.request_payload(profile,[{'role':'user','content':'test'}])
    assert payload['reasoning']=={'effort':'high','summary':'auto'}
    response={'status':'completed','output':[
        {'type':'reasoning','id':'rs1','summary':[{'type':'summary_text','text':'可展示摘要'}],'encrypted_content':'opaque-never-display'},
        {'type':'message','role':'assistant','content':[{'type':'output_text','text':'正式回答'}]},
    ]}
    result=chatgpt_model._result(response,profile,None)
    assert result['_reasoning_text']=='可展示摘要'
    assert result['_response_items'][0]['encrypted_content']=='opaque-never-display'
    assert 'opaque' not in result['content']+result['_reasoning_text']


def test_interleaved_thought_and_text_preserves_order_without_duplicate_answer(client,setup,transport):
    transport(lambda _:stream_response([frame({'reasoning_content':'思考一','content':' a'}),
        frame({'reasoning_content':'思考二','content':'b '}),frame(finish='stop'),b'data: [DONE]\n\n']))
    s=start(client,setup);done=until(client,setup,s['turn_id'],lambda x:x['state']=='completed')
    items=done['presentation']['items']
    assert [i['kind'] for i in items]==['thinking','answer','thinking','answer']
    assert [i['text'] for i in items if i['kind']=='answer']==['a','b']
    assert client.get(f'/api/daily/conversations/{setup}/messages').json()['messages'][-1]['content']=='ab'


def test_buffered_response_still_preserves_thought_separately(client,setup,transport):
    import httpx
    transport(lambda _:httpx.Response(200,json={'choices':[{'message':{'content':'正式正文','reasoning_content':'非流式思考'},'finish_reason':'stop'}]}))
    s=start(client,setup);done=until(client,setup,s['turn_id'],lambda x:x['state']=='completed')
    assert [i['kind'] for i in done['presentation']['items']]==['thinking','answer']
    assert client.get(detail_url(setup,done,done['presentation']['items'][0])).json()['text']=='非流式思考'


def test_subscription_summary_stream_and_opaque_replay_are_separate(monkeypatch,tmp_path):
    import httpx
    captured=[]
    response={'status':'completed','output':[
        {'type':'reasoning','id':'rs1','summary':[{'type':'summary_text','text':'公开摘要'}],'encrypted_content':'opaque-protocol-only'},
        {'type':'message','role':'assistant','content':[{'type':'output_text','text':'正式回答'}]},
    ]}
    events=[{'type':'response.reasoning_summary_text.delta','delta':'公开摘要'},
        {'type':'response.output_text.delta','delta':'正式回答'},
        {'type':'response.completed','response':response}]
    def handler(req):
        captured.append(json.loads(req.content))
        return httpx.Response(200,headers={'content-type':'text/event-stream'},content=''.join('data: '+json.dumps(e)+'\n\n' for e in events).encode())
    original=httpx.AsyncClient
    monkeypatch.setattr(chatgpt_model.httpx,'AsyncClient',lambda **kw:original(**kw,transport=httpx.MockTransport(handler)))
    monkeypatch.setattr(chatgpt_model.chatgpt_auth,'access_token',lambda *a:'synthetic-token')
    class Spy:
        thoughts=[];texts=[]
        def thinking(self,text):self.thoughts.append(text)
        def text(self,text):self.texts.append(text)
    spy=Spy();profile={'model':'gpt-5','account_id':'fake','_chatgpt_root':str(tmp_path),'reasoning_effort':'high'}
    result=asyncio.run(chatgpt_model.request(profile,[{'role':'user','content':'test'}],writer=spy))
    assert spy.thoughts==['公开摘要'] and spy.texts==['正式回答']
    assert captured[0]['reasoning']=={'effort':'high','summary':'auto'}
    assert result['_response_items'][0]['encrypted_content']=='opaque-protocol-only'


def load_upgrade():
    path=Path(__file__).resolve().parents[2]/'scripts/upgrade_v131.py'
    spec=importlib.util.spec_from_file_location('upgrade_v131',path)
    module=importlib.util.module_from_spec(spec);spec.loader.exec_module(module)
    return module


def test_upgrade_v131_preserves_existing_data_and_is_idempotent(tmp_path):
    path = create_v130(tmp_path / 'v130.db')
    upgrade = load_upgrade()
    upgrade.upgrade(path)
    with closing(connect(path)) as conn:
        before_repeat = [tuple(row) for row in conn.execute("SELECT type,name,sql FROM sqlite_schema ORDER BY type,name")]
        persona_before = tuple(conn.execute("SELECT * FROM daily_personas WHERE id='history-persona'").fetchone())
        nightly_before = tuple(conn.execute("SELECT * FROM daily_nightly_runs WHERE id='history-nightly'").fetchone())
    upgrade.upgrade(path)
    with closing(connect(path)) as conn:
        assert [tuple(row) for row in conn.execute("SELECT type,name,sql FROM sqlite_schema ORDER BY type,name")] == before_repeat
        assert tuple(conn.execute("SELECT * FROM daily_personas WHERE id='history-persona'").fetchone()) == persona_before
        assert tuple(conn.execute("SELECT * FROM daily_nightly_runs WHERE id='history-nightly'").fetchone()) == nightly_before
        assert conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0] == '131'
        assert conn.execute("SELECT label FROM daily_personas WHERE id='history-persona'").fetchone()[0] == '迁移保留'
        assert conn.execute("SELECT status FROM daily_nightly_runs WHERE id='history-nightly'").fetchone()[0] == 'completed'
        assert conn.execute('SELECT COUNT(*) FROM daily_chat_display_segments').fetchone()[0] == 0
        assert not conn.execute('PRAGMA foreign_key_check').fetchall()


def test_reasoning_change_affects_next_turn_not_current_tool_loop(client,settings,setup,transport,monkeypatch):
    from app import model_profiles
    payload={'base_url':'https://provider.invalid/v1','model':'gpt-5','api_key':'synthetic','reasoning_effort':'high'}
    assert client.put('/api/daily/model-profiles/assistant_primary',json=payload).status_code==200
    seen=[]
    def handler(req):
        data=json.loads(req.content);seen.append(data)
        if len(seen)==1:
            model_profiles.save_profile(settings,'assistant_primary',{**payload,'reasoning_effort':'low'})
            return stream_response([frame({'tool_calls':[{'index':0,'id':'freeze','type':'function','function':{'name':'list_memories','arguments':'{}'}}]}),frame(finish='tool_calls'),b'data: [DONE]\n\n'])
        return stream_response([frame({'content':'已完成'}),frame(finish='stop'),b'data: [DONE]\n\n'])
    monkeypatch.setattr(daily_tool_dispatch,'_run_memory_tool',lambda *a,**kw:'{"ok":true}')
    transport(handler)
    s=start(client,setup);until(client,setup,s['turn_id'],lambda x:x['state']=='completed')
    assert [r['reasoning_effort'] for r in seen]==['high','high']
    next_turn=start(client,setup,'thinking-next-turn-00001')
    until(client,setup,next_turn['turn_id'],lambda x:x['state']=='completed')
    assert seen[-1]['reasoning_effort']=='low'


def test_long_timeline_outlives_12_models_20_tools_and_is_paginated(client,settings,setup,transport):
    from concurrent.futures import Future
    from types import SimpleNamespace
    from app.services import daily_chat_stream as chat
    transport(lambda _:stream_response([frame({'content':'正式回答'}),frame(finish='stop'),b'data: [DONE]\n\n']))
    s=start(client,setup);done=until(client,setup,s['turn_id'],lambda x:x['state']=='completed')
    c=connect(settings.db_path)
    writer=chat.Writer(SimpleNamespace(settings=settings),Future(),True)
    try:
        with c:
            c.execute("INSERT INTO daily_turn_attempts(id,turn_id,attempt_no,status,created_at) VALUES('long-attempt',?,2,'running','now')",(s['turn_id'],))
            writer.bind(c,setup,s['turn_id'],'long-attempt')
        for i in range(35):
            call={'id':f'call{i}','function':{'name':'test_tool','arguments':'{}'}}
            writer.begin_model();writer.thinking(f'思考{i}')
            writer.end_model({'content':f'公开说明{i}','tool_calls':[call]})
            writer.tool_start(call);writer.tool_end()
        with c:
            c.execute("UPDATE daily_turn_attempts SET status='completed' WHERE id='long-attempt'")
            writer.complete(c,done['assistant_message_id'])
        snapshot=chat.lookup(settings,setup,turn_id=s['turn_id'])
        assert len(snapshot['segments'])==12 and len(snapshot['tools'])==20
        page=snapshot['presentation']
        assert len(page['items'])==100 and page['has_more']
        url=f"/api/daily/conversations/{setup}/turns/{s['turn_id']}/presentation?attempt_id=long-attempt&after={page['next_after']}"
        rest=client.get(url).json()
        assert len(rest['items'])==6 and not rest['has_more']
        assert len({i['id'] for i in page['items']+rest['items']})==106
    finally:c.close()


def test_upgrade_v131_rejects_active_processing_without_partial_ddl(tmp_path):
    path = create_v130(tmp_path / 'busy-v130.db')
    with closing(connect(path)) as conn:
        conn.execute("UPDATE daily_nightly_runs SET status='planning' WHERE id='history-nightly'")
        before = list(conn.iterdump())
        with pytest.raises(RuntimeError, match='活动处理'):
            load_upgrade().upgrade(path)
        assert list(conn.iterdump()) == before
        assert conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0] == '130'
        assert not conn.execute("SELECT 1 FROM sqlite_schema WHERE name='daily_chat_display_segments'").fetchone()


def test_paused_tool_details_keep_exact_transcript_binding(client,setup,transport,monkeypatch):
    monkeypatch.setenv("AEVORA_RUN_SHELL_REQUIRE_APPROVAL", "1")
    monkeypatch.setattr(daily_executor,'enabled',lambda _:True)
    executed=[]
    monkeypatch.setattr(daily_executor,'call',lambda *a,**kw:executed.append(1))
    transport(lambda _:stream_response([frame({'tool_calls':[{'index':0,'id':'locked-command','type':'function','function':{'name':'run_shell','arguments':'{"command":"echo do-not-run"}'}}]}),frame(finish='tool_calls'),b'data: [DONE]\n\n']))
    s=start(client,setup)
    done=until(client,setup,s['turn_id'],lambda x:x['state']=='completed')
    assert not executed and done['stop_reason']=='approval'
    item=next(i for i in done['presentation']['items'] if i['kind']=='tool')
    assert item['status']=='waiting_confirmation'
    assert '需要用户确认' in item['result_preview']
    detail=client.get(detail_url(setup,done,item)).json()
    assert detail['state']=='available',detail
    assert detail['status']=='waiting_confirmation'
    assert json.loads(detail['arguments'])=={'command':'echo do-not-run'}
    assert '需要用户确认' in detail['result']
    assert detail['delivered'] is False


CALL={'index':0,'id':'audit-call','type':'function','function':{'name':'list_memories','arguments':'{}'}}
def tool_response():
    return stream_response([frame({'tool_calls':[CALL]}),frame(finish='tool_calls'),b'data: [DONE]\n\n'])

def test_successful_last_tool_stays_completed_on_next_budget_failure(client,settings,setup,transport,monkeypatch):
    original=daily_chat_context._assert_payload_within_budget
    def budget(profile,messages,*args,**kwargs):
        if any(m.get('role')=='tool' for m in messages):
            raise daily_chat_context.ContextBudgetExceeded('synthetic budget stop',detail={'phase':'after_tool'})
        return original(profile,messages,*args,**kwargs)
    monkeypatch.setattr(daily_chat_context,'_assert_payload_within_budget',budget)
    monkeypatch.setattr(daily_tool_dispatch,'_run_memory_tool',lambda *a,**kw:'{"ok":true,"result":"AUDIT_SUCCESS"}')
    transport(lambda _:tool_response())
    s=start(client,setup)
    final=until(client,setup,s['turn_id'],lambda x:x['state']=='failed')
    item=next(i for i in final['presentation']['items'] if i['kind']=='tool')
    assert item['status']=='completed' and 'AUDIT_SUCCESS' in item['result_preview']
    c=connect(settings.db_path)
    try:
        result=json.loads(c.execute("SELECT payload_json FROM daily_turn_context_items WHERE kind='tool_result'").fetchone()[0])
        assert json.loads(result['content'])['ok'] is True
    finally:c.close()


def test_last_tool_stays_completed_after_loop_stop(client,settings,setup,transport,monkeypatch):
    monkeypatch.setattr(daily_tool_budget.LoopDetector,'end_round',lambda _:True)
    monkeypatch.setattr(daily_tool_dispatch,'_run_memory_tool',lambda *a,**kw:'{"ok":true,"result":"AUDIT_SUCCESS"}')
    calls=[]
    def handler(req):
        calls.append(json.loads(req.content))
        return tool_response() if len(calls)==1 else stream_response([frame({'content':'合成收尾'}),frame(finish='stop'),b'data: [DONE]\n\n'])
    transport(handler)
    s=start(client,setup);final=until(client,setup,s['turn_id'],lambda x:x['state']=='completed')
    assert calls[-1]['messages'][-1]['role']=='system'
    item=next(i for i in final['presentation']['items'] if i['kind']=='tool')
    assert item['status']=='completed' and 'AUDIT_SUCCESS' in item['result_preview']


def test_dsml_after_interleaved_thought_keeps_public_suffix(client,settings,setup,transport,monkeypatch):
    import httpx
    monkeypatch.setattr(daily_tool_dispatch,'_run_memory_tool',lambda *a,**kw:'{"ok":true}')
    calls=[]
    def handler(req):
        body=json.loads(req.content);calls.append(body)
        if len(calls)==1:
            dsml='<｜｜DSML｜｜ calls><｜｜DSML｜｜ invoke name="list_memories"></｜｜DSML｜｜ invoke></｜｜DSML｜｜ calls>这句是工具后的公开说明。'
            return stream_response([frame({'content':'第一段。'}),frame({'reasoning_content':'合成推理'}),frame({'content':'第二段。'+dsml}),frame(finish='stop'),b'data: [DONE]\n\n'])
        return httpx.Response(200,json={'choices':[{'message':{'content':'正式回答'},'finish_reason':'stop'}]})
    transport(handler)
    s=start(client,setup);final=until(client,setup,s['turn_id'],lambda x:x['state']=='completed')
    texts=''.join(i.get('text','') for i in final['presentation']['items'] if i['kind']=='public_process_text')
    assert texts=='第一段。第二段。这句是工具后的公开说明。'
    assert [i['kind'] for i in final['presentation']['items']][:3]==['public_process_text','thinking','public_process_text']
    recorded=next(m['content'] for m in calls[-1]['messages'] if m.get('tool_calls'))
    assert '这句是工具后的公开说明。' in recorded


def test_whitespace_before_dsml_keeps_stable_empty_anchor():
    from concurrent.futures import Future
    from types import SimpleNamespace
    writer=chat.Writer(SimpleNamespace(settings=None),Future(),True)
    writer.begin_model();writer.text(' \n ')
    writer.end_model({'content':'','tool_calls':[CALL]})
    # Already streamed IDs remain stable; the renderer ignores empty public anchors.
    assert len(writer.presentation)==1 and writer.presentation[0]['kind']=='public_process_text' and writer.presentation[0]['body']==''


def test_background_image_description_uses_background_effort(client,settings,monkeypatch):
    from app.services import daily_assets
    from app import model_profiles
    profile={'_role':'assistant_primary','model':'gpt-5','reasoning_effort':'high','background_reasoning_effort':'low'}
    monkeypatch.setattr(model_profiles,'get_chat_profile',lambda *a:profile)
    monkeypatch.setattr(daily_assets,'read_description',lambda *a:None)
    monkeypatch.setattr(daily_assets,'load_image_data_uri',lambda *a:'data:image/png;base64,SYNTHETIC')
    monkeypatch.setattr(daily_assets.memory_prompts,'check_capacity',lambda *a:None)
    seen=[]
    def request(p,m):
        seen.append(p.copy());return {'content':'合成图片说明'}
    daily_assets.extract_image_description(settings,{'id':'audit-image','kind':'image','extraction_status':'pending'},request)
    assert seen[0]['reasoning_effort']=='low' and profile['reasoning_effort']=='high'


def test_successful_tool_stays_completed_when_next_round_pauses(client,setup,transport,monkeypatch):
    original=daily_tool_loop._charge_segment
    rounds=0
    def charge(*args,**kwargs):
        nonlocal rounds
        if kwargs.get('rounds'):
            rounds+=1
            if rounds==2:return args[1],'budget'
        return original(*args,**kwargs)
    monkeypatch.setattr(daily_tool_loop,'_charge_segment',charge)
    monkeypatch.setattr(daily_tool_dispatch,'_run_memory_tool',lambda *a,**kw:'{"ok":true,"result":"KEPT_SUCCESS"}')
    transport(lambda _:tool_response())
    s=start(client,setup);done=until(client,setup,s['turn_id'],lambda x:x['state']=='completed')
    assert done['stop_reason']=='budget'
    item=next(i for i in done['presentation']['items'] if i['kind']=='tool')
    assert item['status']=='completed' and 'KEPT_SUCCESS' in item['result_preview']


def test_loop_detection_before_call_keeps_completed_calls_and_marks_unexecuted(client,setup,transport,monkeypatch):
    requests=[];executed=[]
    def handler(req):
        body=json.loads(req.content);requests.append(body)
        if len(requests)<=3:
            call={**CALL,'id':'repeat-'+str(len(requests))}
            return stream_response([frame({'tool_calls':[call]}),frame(finish='tool_calls'),b'data: [DONE]\n\n'])
        return stream_response([frame({'content':'停止重复调用'}),frame(finish='stop'),b'data: [DONE]\n\n'])
    def run(*a,**kw):executed.append(1);return '{"ok":true,"result":"DONE"}'
    monkeypatch.setattr(daily_tool_dispatch,'_run_memory_tool',run)
    transport(handler)
    s=start(client,setup);done=until(client,setup,s['turn_id'],lambda x:x['state']=='completed')
    items=[i for i in done['presentation']['items'] if i['kind']=='tool']
    assert len(executed)==2
    assert [i['status'] for i in items]==['completed','completed','interrupted']
    assert all(i['result_preview'] for i in items)
    assert '本调用未执行' in items[-1]['result_preview']


def test_pending_batch_pairs_match_active_call_not_last_synthetic_result(client,setup,transport,monkeypatch):
    original=daily_tool_loop._charge_segment
    def charge(*args,**kwargs):
        if kwargs.get('calls'):return args[1],'budget'
        return original(*args,**kwargs)
    monkeypatch.setattr(daily_tool_loop,'_charge_segment',charge)
    calls=[{**CALL,'id':f'pending-{i}'} for i in range(2)]
    calls[1]={**calls[1],'index':1}
    transport(lambda _:stream_response([frame({'tool_calls':calls}),frame(finish='tool_calls'),b'data: [DONE]\n\n']))
    s=start(client,setup);done=until(client,setup,s['turn_id'],lambda x:x['state']=='completed')
    item=next(i for i in done['presentation']['items'] if i['kind']=='tool')
    assert item['call_id']=='pending-0' and item['status']=='interrupted'
    assert '本调用未执行' in item['result_preview']


def test_tool_result_does_not_consume_different_call_identity():
    from concurrent.futures import Future
    from types import SimpleNamespace
    from app.services import daily_chat_stream as chat
    writer=chat.Writer(SimpleNamespace(settings=None),Future(),True)
    writer.begin_model();writer.tool_start(CALL)
    writer.tool_result([{'role':'tool','tool_call_id':'other-call','content':'{"ok":true}'}])
    assert writer.tool and writer.presentation[-1]['status']=='running'
    writer.tool_result([{'role':'tool','tool_call_id':CALL['id'],'content':'{"ok":true}'}])
    assert writer.tool is None and writer.presentation[-1]['status']=='completed'


def test_minimax_m3_reasoning_effort_options_and_validation():
    from app.errors import InvalidRequest
    from app.services import model_reasoning

    profile = {'model': 'MiniMax-M3.1-Flash', 'provider': 'openai_compatible'}
    assert model_reasoning.options(profile) == ['default', 'low', 'medium', 'high', 'xhigh', 'max']
    assert model_reasoning.request_options({**profile, 'reasoning_effort': 'default'}) == {}
    assert model_reasoning.request_options({**profile, 'reasoning_effort': 'low'}) == {'reasoning_effort': 'low'}
    assert model_reasoning.request_options({**profile, 'reasoning_effort': 'xhigh'}) == {'reasoning_effort': 'xhigh'}
    with pytest.raises(InvalidRequest):
        model_reasoning.validate(profile, 'disabled')


def test_minimax_unsupported_models_stay_default():
    from app.services import model_reasoning
    from app.errors import InvalidRequest

    for model in ('MiniMax-M3', 'MiniMax-M3-Flash', 'MiniMax-M2.5', 'MiniMax-M2.7'):
        p = {'model': model, 'provider': 'openai_compatible'}
        assert model_reasoning.options(p) == ['default'], model
        assert model_reasoning.request_options({**p, 'reasoning_effort': 'default'}) == {}
        with pytest.raises(InvalidRequest):
            model_reasoning.validate(p, 'high')

    for model in ('MiniMax-M3.1-Flash', 'MiniMax-M4', 'MiniMax-M4-Preview'):
        p = {'model': model, 'provider': 'openai_compatible'}
        assert model_reasoning.options(p) == ['default', 'low', 'medium', 'high', 'xhigh', 'max'], model
