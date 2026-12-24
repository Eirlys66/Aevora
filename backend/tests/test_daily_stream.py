"""Real application orchestration with a fragmented async HTTP model transport."""

from app.services import daily_chat_context
from app.services import daily_executor
from app.services import daily_tool_budget
from app.services import daily_turn_run
import asyncio
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
import httpx
import pytest
from app.services import daily_tool_dispatch
from app.services import daily_model_io
from app.db import connect,tx
from app.services import daily_chat_stream as chat, chat_model_stream as model

_REAL_REQUEST_MODEL = daily_model_io._request_model


def frame(delta=None,finish=None,usage=None):
    data={'choices':[{'index':0,'delta':delta or {},'finish_reason':finish}]}
    if usage is not None:data={'choices':[], 'usage':usage}
    return ('data: '+json.dumps(data,ensure_ascii=False)+'\r\n\r\n').encode()


class Pieces(httpx.AsyncByteStream):
    def __init__(self,chunks,delay=.01,closed=None):self.chunks=chunks;self.delay=delay;self.closed=closed
    async def __aiter__(self):
        for part in self.chunks:
            if part is None:await asyncio.sleep(60)
            else:
                await asyncio.sleep(self.delay)
                yield part
    async def aclose(self):
        if self.closed:self.closed.set()


@pytest.fixture
def setup(client,monkeypatch):
    model._BUFFERED.clear();daily_model_io._TOOL_SUPPORT_CACHE.clear()
    p=client.post('/api/daily/personas',json={'label':'流式测试','ai_persona':'准确'}).json()
    conv=client.post('/api/daily/conversations',json={'persona_id':p['id']}).json()
    configured=client.put('/api/daily/model-profiles/assistant_primary',json={'base_url':'https://provider.invalid/v1','model':'stream-test','api_key':'synthetic-only'})
    assert configured.status_code==200
    monkeypatch.setattr(daily_model_io,'_request_model',lambda *_:{'content':'旧入口回复','tool_calls':[],'usage':{}})
    return conv['id']


@pytest.fixture
def transport(monkeypatch):
    original=httpx.AsyncClient
    def install(handler):
        monkeypatch.setattr(model.httpx,'AsyncClient',lambda **kw:original(**kw,transport=httpx.MockTransport(handler)))
    return install


def start(client,conv,key='stream-request-00001'):
    r=client.post(f'/api/daily/conversations/{conv}/turns/start',json={'content':'你好','idempotency_key':key})
    assert r.status_code==202,r.text
    return r.json()


def state(client,conv,turn):
    r=client.get(f'/api/daily/conversations/{conv}/turns/{turn}/status');assert r.status_code==200,r.text
    return r.json()


def until(client,conv,turn,predicate):
    end=time.monotonic()+5
    while time.monotonic()<end:
        s=state(client,conv,turn)
        if predicate(s):return s
        time.sleep(.02)
    raise AssertionError(s)


def stream_response(parts,**kw):return httpx.Response(200,headers={'content-type':'text/event-stream'},stream=Pieces(parts,**kw))


def test_real_delta_before_completion_and_durable_single_message(client,settings,setup,transport):
    text='真正的中文流式内容，尚未结束。'
    raw=frame({'content':text})
    transport(lambda _:stream_response([raw[:14],raw[14:27],raw[27:],None]))
    s=start(client,setup)
    partial=until(client,setup,s['turn_id'],lambda x:bool(x['segments'] and x['segments'][0]['text']))
    assert partial['state']=='generating'
    c=connect(settings.db_path)
    assert c.execute('select count(*) from daily_messages').fetchone()[0]==0
    snap=json.loads(c.execute('select snapshot_json from daily_chat_streams').fetchone()[0])
    assert snap['segments'][0]['text'] in text;c.close()
    client.post(f'/api/daily/conversations/{setup}/stop')
    final=until(client,setup,s['turn_id'],lambda x:x['state']=='completed')
    assert final['turn_status']=='completed'
    c=connect(settings.db_path);assert c.execute("select count(*) from daily_messages where role='assistant'").fetchone()[0]==1
    assert text not in c.execute('select content from daily_messages').fetchone()[0];c.close()


def test_completion_usage_and_repeated_subscriptions_do_not_execute_again(client,settings,setup,transport):
    calls=[]
    def handler(req):
        calls.append(json.loads(req.content));return stream_response([frame({'content':'完整回复'}),frame(finish='stop'),frame(usage={'prompt_tokens':400}),b'data: [DONE]\n\n'])
    transport(handler);s=start(client,setup);final=until(client,setup,s['turn_id'],lambda x:x['state']=='completed')
    for _ in range(2):
        response=client.get(f"/api/daily/conversations/{setup}/turns/{s['turn_id']}/stream?attempt_id={s['attempt_id']}&after=0")
        assert 'completed' in response.text
    assert len(calls)==1
    replay=start(client,setup);assert replay['turn_id']==s['turn_id']
    legacy=client.post(f'/api/daily/conversations/{setup}/turns',json={'content':'你好','idempotency_key':'stream-request-00001'})
    assert legacy.status_code==200 and len(calls)==1
    assert final['assistant_message_id']
    c=connect(settings.db_path);assert c.execute('select content from daily_messages').fetchone()[0]=='完整回复';c.close()


def test_parallel_same_key_old_and_new_entry_share_one_attempt(client,setup,transport):
    closed=threading.Event();calls=[]
    def handler(req):calls.append(1);return stream_response([frame({'content':'长一点的可见文本等待停止'}),None],closed=closed)
    transport(handler)
    with ThreadPoolExecutor(max_workers=2) as pool:
        s=start(client,setup)
        waiting=pool.submit(client.post,f'/api/daily/conversations/{setup}/turns',json={'content':'你好','idempotency_key':'stream-request-00001'})
        again=start(client,setup);assert again['attempt_id']==s['attempt_id']
        bad=client.post(f'/api/daily/conversations/{setup}/turns/start',json={'content':'换内容','idempotency_key':'stream-request-00001'})
        assert bad.status_code==409
        until(client,setup,s['turn_id'],lambda x:x['state']=='generating')
        client.post(f'/api/daily/conversations/{setup}/stop')
        assert waiting.result(5).status_code==200
    assert len(calls)==1 and closed.wait(1)


@pytest.mark.parametrize('ending',[[],[frame(finish='length'),b'data: [DONE]\n\n'],[b'data: broken-json\n\n']])
def test_incomplete_output_never_commits_assistant(client,settings,setup,transport,ending):
    transport(lambda _:stream_response([frame({'content':'这只是未完成的临时文字'}),*ending]))
    s=start(client,setup);failed=until(client,setup,s['turn_id'],lambda x:x['state']=='failed')
    assert failed['turn_status']=='failed' and failed['error']
    c=connect(settings.db_path);assert c.execute('select count(*) from daily_messages').fetchone()[0]==0;c.close()


def test_native_fragmented_tool_parameters_execute_once_without_broadcasting_args(client,settings,setup,transport,monkeypatch):
    requests=[];executed=[]
    def handler(req):
        data=json.loads(req.content);requests.append(data)
        if len(requests)==1:return stream_response([frame({'content':'我先查询一下。'}),
            frame({'tool_calls':[{'index':0,'id':'call-real','type':'function','function':{'name':'list_memories','arguments':'{"limit":'}}]}),
            frame({'tool_calls':[{'index':0,'function':{'arguments':'1}'}}]}),frame(finish='tool_calls'),b'data: [DONE]\n\n'])
        return stream_response([frame({'content':'这是最终回答。'}),frame(finish='stop'),b'data: [DONE]\n\n'])
    def run(*args,**kw):executed.append(args);return json.dumps({"ok":True,"private_result":"x"*200+"not-for-broadcast"})
    monkeypatch.setattr(daily_tool_dispatch,'_run_memory_tool',run);transport(handler)
    s=start(client,setup);done=until(client,setup,s['turn_id'],lambda x:x['state']=='completed')
    assert len(executed)==1 and len(requests)==2
    assert done['tools'][0]['status']=='completed' and done['segments'][0]['phase']=='process'
    c=connect(settings.db_path);assert c.execute('select content from daily_messages').fetchone()[0]=='这是最终回答。'
    public=''.join(x[0] for x in c.execute('select payload_json from daily_chat_stream_events'))
    assert 'not-for-broadcast' not in public
    for row in c.execute('select payload_json from daily_chat_stream_events'):
        for item in json.loads(row[0]).get('display_items',[]):
            assert len(item.get('arguments_preview',''))<=40
            assert len(item.get('result_preview',''))<=120
            assert 'arguments' not in item
    c.close()


def test_lookup_lost_start_response_and_wrong_conversation(client,setup,transport):
    transport(lambda _:stream_response([frame({'content':'最终回复'}),frame(finish='stop'),b'data: [DONE]\n\n']))
    s=start(client,setup)
    found=client.get(f'/api/daily/conversations/{setup}/turns/lookup?idempotency_key=stream-request-00001')
    assert found.status_code==200 and found.json()['turn_id']==s['turn_id']
    assert client.get(f"/api/daily/conversations/not-this-one/turns/{s['turn_id']}/status").status_code==404
    assert client.get(f"/api/daily/conversations/{setup}/turns/{s['turn_id']}/status",headers={'Authorization':''}).status_code==401
    until(client,setup,s['turn_id'],lambda x:x['state']=='completed')


def test_snapshot_reset_for_cursor_gap_and_attempt_change(client,settings,setup,transport):
    transport(lambda _:stream_response([frame({'content':'最终回复'}),frame(finish='stop'),b'data: [DONE]\n\n']))
    s=start(client,setup);until(client,setup,s['turn_id'],lambda x:x['state']=='completed')
    snap,events=chat.read_events(settings,setup,s['turn_id'],'wrong-attempt',99999)
    assert events is None and snap['attempt_id']==s['attempt_id']
    response=client.get(f"/api/daily/conversations/{setup}/turns/{s['turn_id']}/stream?attempt_id=wrong&after=99999")
    assert 'event: snapshot' in response.text


def test_stream_rejection_falls_back_once_but_not_network_failure(client,setup,transport):
    requests=[]
    def handler(req):
        data=json.loads(req.content);requests.append(data)
        if data['stream']:return httpx.Response(400,json={'error':'stream is not supported'})
        return httpx.Response(200,json={'choices':[{'message':{'content':'缓冲兼容回复'},'finish_reason':'stop'}]})
    transport(handler);s=start(client,setup);until(client,setup,s['turn_id'],lambda x:x['state']=='completed')
    assert [r['stream'] for r in requests]==[True,False]


def test_save_failure_rolls_back_completed_marker(client,settings,setup,transport):
    transport(lambda _:stream_response([frame({'content':'不能保存的回复'}),frame(finish='stop'),b'data: [DONE]\n\n']))
    c=connect(settings.db_path)
    c.execute("CREATE TRIGGER fail_assistant BEFORE INSERT ON daily_messages BEGIN SELECT RAISE(ABORT,'injected'); END");c.close()
    s=start(client,setup);until(client,setup,s['turn_id'],lambda x:x['state']=='failed')
    c=connect(settings.db_path);assert not c.execute("select 1 from daily_chat_stream_events where type='completed'").fetchone();assert not c.execute('select 1 from daily_messages').fetchone();c.close()


def test_preflight_rejection_is_zero_write(client,settings,setup):
    c=connect(settings.db_path);before=c.execute('select count(*) from daily_turns').fetchone()[0];c.close()
    r=client.post(f'/api/daily/conversations/{setup}/turns/start',json={'content':'','idempotency_key':'invalid-empty-0001'})
    assert r.status_code==422
    c=connect(settings.db_path);assert c.execute('select count(*) from daily_turns').fetchone()[0]==before;assert c.execute('select count(*) from daily_chat_streams').fetchone()[0]==0;c.close()


def test_partial_tool_arguments_never_execute(client,settings,setup,transport,monkeypatch):
    executed=[];monkeypatch.setattr(daily_tool_dispatch,'_run_memory_tool',lambda *a,**kw:executed.append(1))
    transport(lambda _:stream_response([frame({'tool_calls':[{'index':0,'id':'badcall','function':{'name':'list_memories','arguments':'{"lim'}}]}),frame(finish='tool_calls'),b'data: [DONE]\n\n']))
    s=start(client,setup);until(client,setup,s['turn_id'],lambda x:x['state']=='failed');assert not executed


def test_reasoning_is_not_broadcast(client,settings,setup,transport):
    content='普通文本，不显示内部推理。'
    transport(lambda _:stream_response([frame({'reasoning_content':'PRIVATE_REASONING_ONLY','content':content[:9]}),frame({'content':content[9:]}),frame(finish='stop'),b'data: [DONE]\n\n']))
    s=start(client,setup);until(client,setup,s['turn_id'],lambda x:x['state']=='completed')
    c=connect(settings.db_path);assert 'PRIVATE_REASONING_ONLY' not in ''.join(x[0] for x in c.execute('select payload_json from daily_chat_stream_events'));c.close()


def test_restart_recovery_preserves_draft_and_rejects_stale_writer(client,settings,setup):
    from concurrent.futures import Future
    manager=chat.manager(settings);writer=chat.Writer(manager,Future(),True)
    c=connect(settings.db_path)
    with tx(c):
        c.execute("INSERT INTO daily_turns(id,conversation_id,idempotency_key,request_digest,status,user_message_id,created_at,updated_at) VALUES('interrupted-turn',?,'recovery-key','x','pending','recovery-user','now','now')",(setup,))
        c.execute("INSERT INTO daily_source_messages(id,conversation_id,turn_id,content,created_at) VALUES('recovery-user',?,'interrupted-turn','用户原文','now')",(setup,))
        c.execute("INSERT INTO daily_turn_attempts(id,turn_id,attempt_no,status,created_at) VALUES('interrupted-attempt','interrupted-turn',1,'running','now')")
        writer.bind(c,setup,'interrupted-turn','interrupted-attempt')
    c.close();writer.begin_model();writer.text('已经可靠落盘的临时草稿');writer.flush()
    chat.recover_streams(settings);daily_turn_run.recover_pending(settings)
    recovered=chat.lookup(settings,setup,turn_id='interrupted-turn');assert recovered['state']=='interrupted' and recovered['segments'][0]['text']=='已经可靠落盘的临时草稿'
    with pytest.raises(Exception,match='失效|结束'):writer.emit('text_delta',{'text':'迟到写回'})
    c=connect(settings.db_path);assert c.execute('select count(*) from daily_messages').fetchone()[0]==0;c.close()


def test_second_process_cannot_take_api_ownership(client,settings,setup):
    import subprocess,sys
    code="from pathlib import Path;from types import SimpleNamespace;from app.services.daily_chat_stream import Manager;Manager(SimpleNamespace(db_path=Path(__import__('sys').argv[1])))"
    p=subprocess.run([sys.executable,'-c',code,str(settings.db_path)],capture_output=True,text=True,cwd=__import__('pathlib').Path(__file__).resolve().parents[1])
    assert p.returncode!=0 and '另一个进程' in p.stderr


def test_dsml_split_marker_is_buffered_and_protocol_never_rendered(client,settings,setup,transport):
    requests=[]
    protocol='我先读取。<｜｜DSML｜｜ calls><invoke name="list_memories"></invoke></｜｜DSML｜｜ calls>'
    def handler(req):
        data=json.loads(req.content);requests.append(data)
        if len(requests)==1:
            return stream_response([frame({'content':protocol[i:i+3]}) for i in range(0,len(protocol),3)]+[frame(finish='stop'),b'data: [DONE]\n\n'])
        return httpx.Response(200,json={'choices':[{'message':{'content':'兼容模式最终回答'},'finish_reason':'stop'}]})
    transport(handler);s=start(client,setup);done=until(client,setup,s['turn_id'],lambda x:x['state']=='completed')
    assert len(requests)==2 and requests[1]['stream'] is False and done['display_mode']=='buffered'
    c=connect(settings.db_path);public=''.join(x[0] for x in c.execute('select payload_json from daily_chat_stream_events'));c.close()
    assert 'DSML' not in public and '<invoke' not in public and '<calls>' not in public


def test_accepted_budget_failure_preserves_identity_and_old_http_semantics(client,settings,setup,monkeypatch):
    def too_large(*args,**kwargs):raise daily_chat_context.ContextBudgetExceeded('本次上下文超限',detail={'phase':'initial'})
    monkeypatch.setattr(daily_chat_context,'_assert_context_within_budget',too_large)
    s=start(client,setup);failed=until(client,setup,s['turn_id'],lambda x:x['state']=='failed')
    assert failed['error']['code']=='context_budget_exceeded'
    old=client.post(f'/api/daily/conversations/{setup}/turns',json={'content':'你好','idempotency_key':'stream-request-00001'})
    assert old.status_code==413
    c=connect(settings.db_path);assert c.execute('select count(*) from daily_source_messages').fetchone()[0]==1
    assert c.execute('select count(*) from daily_turn_attempts').fetchone()[0]==2;c.close()


def test_command_confirmation_is_not_bypassed_by_streaming(client,setup,transport,monkeypatch):
    monkeypatch.setenv("AEVORA_RUN_SHELL_REQUIRE_APPROVAL", "1")
    monkeypatch.setattr(daily_executor,'enabled',lambda _:True)
    executed=[];monkeypatch.setattr(daily_executor,'call',lambda *a,**kw:executed.append(1))
    transport(lambda _:stream_response([frame({'tool_calls':[{'index':0,'id':'needs-approval','type':'function','function':{'name':'run_shell','arguments':'{"command":"echo do-not-run"}'}}]}),frame(finish='tool_calls'),b'data: [DONE]\n\n']))
    s=start(client,setup);done=until(client,setup,s['turn_id'],lambda x:x['state']=='completed')
    assert not executed and done['stop_reason']=='approval' and done['tools'][0]['status']=='waiting_confirmation'


def test_event_compaction_resets_to_consistent_snapshot(client,settings,setup):
    from concurrent.futures import Future
    writer=chat.Writer(chat.manager(settings),Future(),True);c=connect(settings.db_path)
    with tx(c):
        c.execute("INSERT INTO daily_turns(id,conversation_id,idempotency_key,request_digest,status,user_message_id,created_at,updated_at) VALUES('compact-turn',?,'compact-key','x','pending','compact-user','now','now')",(setup,))
        c.execute("INSERT INTO daily_source_messages(id,conversation_id,turn_id,content,created_at) VALUES('compact-user',?,'compact-turn','原文','now')",(setup,))
        c.execute("INSERT INTO daily_turn_attempts(id,turn_id,attempt_no,status,created_at) VALUES('compact-attempt','compact-turn',1,'running','now')")
        writer.bind(c,setup,'compact-turn','compact-attempt')
    writer.begin_model();c.execute('UPDATE daily_chat_streams SET seq=1999');c.close()
    writer.text('压缩后仍完整的草稿');writer.flush()
    snapshot,events=chat.read_events(settings,setup,'compact-turn','compact-attempt',0)
    assert events is None and snapshot['seq']==2000 and snapshot['segments'][0]['text']=='压缩后仍完整的草稿'
    chat.recover_streams(settings);daily_turn_run.recover_pending(settings)


@pytest.mark.parametrize('newline',[b'\r',b'\r\n',b'\n'])
def test_stream_newline_and_utf8_byte_boundaries(client,setup,transport,newline):
    raw=b''.join([frame({'content':'中文与表情🌙分片正确'}),frame(finish='stop'),b'data: [DONE]\r\n\r\n']).replace(b'\r\n',newline)
    transport(lambda _:stream_response([raw[i:i+1] for i in range(len(raw))],delay=0))
    s=start(client,setup);done=until(client,setup,s['turn_id'],lambda x:x['state'] in chat.TERMINAL)
    assert done['state']=='completed' and done['segments'][0]['text']=='中文与表情🌙分片正确'


def test_transport_disconnect_does_not_retry_generation(client,setup,transport):
    calls=[]
    def disconnected(req):
        calls.append(req)
        raise httpx.ReadError('synthetic disconnect')
    transport(disconnected)
    s=start(client,setup);until(client,setup,s['turn_id'],lambda x:x['state']=='failed')
    assert len(calls)==1



def test_multiple_native_calls_are_assembled_and_dispatched_once_each(client,setup,transport,monkeypatch):
    requests=[];executed=[]
    def handler(req):
        data=json.loads(req.content);requests.append(data)
        if len(requests)==1:
            return stream_response([
                frame({'tool_calls':[
                    {'index':0,'id':'multi-a','type':'function','function':{'name':'list_memories','arguments':'{"limit":'}},
                    {'index':1,'id':'multi-b','type':'function','function':{'name':'list_memories','arguments':'{"limit":'}},
                ]}),
                frame({'tool_calls':[{'index':1,'function':{'arguments':'2}'}},{'index':0,'function':{'arguments':'1}'}}]}),
                frame(finish='tool_calls'),b'data: [DONE]\n\n'])
        return stream_response([frame({'content':'两个查询都已完成'}),frame(finish='stop'),b'data: [DONE]\n\n'])
    def run(*args,**kw):
        executed.append(args)
        return '{"ok":true}'
    monkeypatch.setattr(daily_tool_dispatch,'_run_memory_tool',run);transport(handler)
    s=start(client,setup);done=until(client,setup,s['turn_id'],lambda x:x['state'] in chat.TERMINAL)
    assert done['state']=='completed' and len(requests)==2 and len(executed)==2
    assert [t['call_id'] for t in done['tools']]==['multi-a','multi-b']
    assert all(t['status']=='completed' for t in done['tools'])
    results=[m['tool_call_id'] for m in requests[-1]['messages'] if m['role']=='tool']
    assert results==['multi-a','multi-b']



def _sent_tool_rows(settings):
    c=connect(settings.db_path)
    try:
        return [dict(row) for row in c.execute(
            "SELECT id,kind,sent_at,payload_sha256 FROM daily_turn_context_items "
            "WHERE kind IN ('tool_call_batch','tool_result') ORDER BY ordinal")]
    finally:c.close()


def _list_call():
    return {'id':'sent-marker-call','type':'function','function':{'name':'list_memories','arguments':'{"limit":1}'}}


def test_tool_sent_marker_is_confirmed_before_stream_completion(client,settings,setup,transport):
    calls=[]
    def handler(req):
        calls.append(1)
        if len(calls)==1:
            return stream_response([frame({'tool_calls':[dict(index=0,**_list_call())]}),frame(finish='tool_calls'),b'data: [DONE]\n\n'])
        assert len(_sent_tool_rows(settings))==2
        assert all(row['sent_at'] is None for row in _sent_tool_rows(settings))
        return stream_response([frame({'content':'已经接受工具结果，但模型还没有完成回复。'}),None])
    transport(handler);s=start(client,setup)
    until(client,setup,s['turn_id'],lambda x:len(x['segments'])==2 and bool(x['segments'][-1]['text']))
    before=_sent_tool_rows(settings)
    assert len(before)==2 and all(row['sent_at'] for row in before)
    client.post(f'/api/daily/conversations/{setup}/stop')
    until(client,setup,s['turn_id'],lambda x:x['state']=='completed')
    assert _sent_tool_rows(settings)==before


@pytest.mark.parametrize('failure,marked', [('disconnect',False),('http503',False),('bad_body_200',True)])
def test_tool_sent_marker_follows_http_receipt_not_generation_success(client,settings,setup,transport,failure,marked):
    calls=[]
    def handler(req):
        calls.append(1)
        if len(calls)==1:
            return stream_response([frame({'tool_calls':[dict(index=0,**_list_call())]}),frame(finish='tool_calls'),b'data: [DONE]\n\n'])
        if failure=='disconnect':raise httpx.ReadError('before response headers')
        if failure=='http503':return httpx.Response(503,json={'error':'synthetic unavailable'})
        return stream_response([b'data: invalid-json\n\n'])
    transport(handler);s=start(client,setup)
    until(client,setup,s['turn_id'],lambda x:x['state']=='failed')
    rows=_sent_tool_rows(settings)
    assert len(calls)==2 and len(rows)==2
    assert all(bool(row['sent_at']) is marked for row in rows)


def test_unsent_tool_context_stays_unconfirmed_when_budget_blocks_next_request(client,settings,setup,transport,monkeypatch):
    calls=[];original=daily_chat_context._assert_payload_within_budget
    def budget(profile,messages,*args,**kwargs):
        if any(m.get('role')=='tool' for m in messages):
            raise daily_chat_context.ContextBudgetExceeded('合成工具结果超过预算',detail={'phase':'after_tool'})
        return original(profile,messages,*args,**kwargs)
    monkeypatch.setattr(daily_chat_context,'_assert_payload_within_budget',budget)
    def handler(req):
        calls.append(1)
        return stream_response([frame({'tool_calls':[dict(index=0,**_list_call())]}),frame(finish='tool_calls'),b'data: [DONE]\n\n'])
    transport(handler);s=start(client,setup)
    until(client,setup,s['turn_id'],lambda x:x['state']=='failed')
    rows=_sent_tool_rows(settings)
    assert len(calls)==1 and len(rows)==2 and all(row['sent_at'] is None for row in rows)


def test_legacy_json_entry_marks_tool_context_on_http_receipt(client,settings,setup,monkeypatch):
    import io
    calls=[]
    def urlopen(request,timeout):
        data=json.loads(request.data);calls.append(data)
        message={'tool_calls':[_list_call()]} if len(calls)==1 else {'content':'旧入口工具续答正常'}
        if len(calls)==2:assert all(row['sent_at'] is None for row in _sent_tool_rows(settings))
        return io.BytesIO(json.dumps({'choices':[{'message':message}]}).encode())
    monkeypatch.setattr(daily_model_io,'_request_model',_REAL_REQUEST_MODEL)
    monkeypatch.setattr(daily_model_io.urllib.request,'urlopen',urlopen)
    response=client.post(f'/api/daily/conversations/{setup}/turns',json={'content':'你好','idempotency_key':'legacy-send-marker'})
    assert response.status_code==200,response.text
    rows=_sent_tool_rows(settings)
    assert len(calls)==2 and len(rows)==2 and all(row['sent_at'] for row in rows)



def test_folded_tool_result_does_not_claim_original_full_text_was_sent(client,settings,setup,transport,monkeypatch):
    requests=[]
    def fold(messages,*args,**kwargs):
        for message in messages:
            if message.get('role')=='tool':
                message['content']='合成折叠摘要，未包含原始全文'
                return 1
        return 0
    monkeypatch.setattr(daily_tool_budget,'fold_old_results',fold)
    def handler(req):
        data=json.loads(req.content);requests.append(data)
        if len(requests)==1:
            return stream_response([frame({'tool_calls':[dict(index=0,**_list_call())]}),frame(finish='tool_calls'),b'data: [DONE]\n\n'])
        assert next(m for m in data['messages'] if m['role']=='tool')['content']=='合成折叠摘要，未包含原始全文'
        return stream_response([frame({'content':'使用折叠结果续答正常'}),frame(finish='stop'),b'data: [DONE]\n\n'])
    transport(handler);s=start(client,setup);done=until(client,setup,s['turn_id'],lambda x:x['state'] in chat.TERMINAL)
    assert done['state']=='completed' and len(requests)==2
    rows={row['kind']:row for row in _sent_tool_rows(settings)}
    assert rows['tool_call_batch']['sent_at'] and rows['tool_result']['sent_at'] is None


def test_tool_start_tolerates_malformed_call(client,settings):
    """畸形 tool_call 不该在取字段时抛 KeyError。

    修复前 tool_start 直接取 call['id'] 与 call['function']['name']：id 合法但
    function 缺失时会抛 KeyError，冒到外层被包成通用"模型调用失败"，
    那句"模型返回的工具调用缺少有效 ID"反而永远执行不到。
    """
    from concurrent.futures import Future
    writer=chat.Writer(chat.manager(settings),Future(),True)
    for call in ({},{'id':'c1'},{'id':'c1','function':{}},{'id':'c1','function':'x'}):
        writer.tool_start(call)
    assert [t['name'] for t in writer.tools]==['','','','']
    assert [t['call_id'] for t in writer.tools]==['','c1','c1','c1']


def test_malformed_tool_call_from_buffered_transport_reports_upstream_failure(client,setup,monkeypatch):
    """缺 id 的调用必须报可诊断的失败，而不是先落痕迹再炸 KeyError。

    流式解析层自己会拦下缺 id 的片段（"无效工具调用身份"），所以这条只对
    非流式的旧通道可达——那正是本次改顺序的位置。
    """
    monkeypatch.setattr(daily_model_io,'_request_model',lambda *_:
        {'content':'','tool_calls':[{'function':{'name':'list_memories','arguments':'{}'}}],'usage':{}})
    r=client.post(f'/api/daily/conversations/{setup}/turns',
        json={'content':'你好','idempotency_key':'malformed-tool-call'})
    assert r.status_code==502,r.text
    assert '缺少有效 ID' in r.json()['error']['message']


def test_cache_usage_frame_persisted_and_displayed(client,settings,setup,transport):
    requests=[]
    def handler(req):
        requests.append(json.loads(req.content))
        return stream_response([frame({'content':'缓存测试'}),frame(finish='stop'),
            frame(usage={'prompt_tokens':1000,'prompt_tokens_details':{'cached_tokens':700}}),b'data: [DONE]\n\n'])
    transport(handler)
    started=start(client,setup)
    until(client,setup,started['turn_id'],lambda x:x['state']=='completed')
    assert requests[0]['stream_options']=={'include_usage':True}
    usage=client.get(f'/api/daily/conversations/{setup}/distillations/latest').json()['cache_usage']
    assert usage['cached_tokens']==700 and usage['hit_ratio']==.7
    assert usage['requests'][0]['prompt_tokens']==1000


def test_usage_option_rejection_retries_without_option(client,setup,transport):
    requests=[]
    def handler(req):
        payload=json.loads(req.content);requests.append(payload)
        if 'stream_options' in payload:
            return httpx.Response(400,json={'error':'unknown parameter stream_options'})
        return stream_response([frame({'content':'兼容回复'}),frame(finish='stop'),b'data: [DONE]\n\n'])
    transport(handler)
    started=start(client,setup)
    until(client,setup,started['turn_id'],lambda x:x['state']=='completed')
    assert len(requests)==2 and 'stream_options' not in requests[-1]
    assert requests[-1]['stream'] is True


def test_replayed_tool_calls_carry_reasoning_content(client,settings,setup,transport):
    """跨回合重建历史时，回放的 assistant(tool_calls) 必须带回 reasoning_content
    （DS thinking 强制要求；缺失时跨 attempt 恢复与下一回合都会 400）。"""
    requests=[]
    def handler(req):
        data=json.loads(req.content);requests.append(data)
        if len(requests)==1:
            return stream_response([
                frame({'reasoning_content':'需要先列出文件'}),
                frame({'tool_calls':[dict(index=0,**_list_call())]}),frame(finish='tool_calls'),b'data: [DONE]\n\n'])
        return stream_response([frame({'content':'当前请求已完成'}),frame(finish='stop'),b'data: [DONE]\n\n'])
    transport(handler)
    s=start(client,setup)
    done=until(client,setup,s['turn_id'],lambda x:x['state'] in chat.TERMINAL)
    assert done['state']=='completed' and len(requests)==2
    s2=start(client,setup,'stream-request-00002')
    done2=until(client,setup,s2['turn_id'],lambda x:x['state'] in chat.TERMINAL)
    assert done2['state']=='completed'
    replayed=[m for m in requests[-1]['messages']
              if m.get('role')=='assistant' and m.get('tool_calls')]
    assert replayed
    assert all(m.get('reasoning_content')=='需要先列出文件' for m in replayed)


def test_stream_tool_calls_without_index_succeeds(client, setup, transport):
    """Gemini OpenAI-compatible SSE streams may omit index on delta.tool_calls items."""
    calls = []
    def handler(req):
        calls.append(json.loads(req.content))
        if len(calls) == 1:
            return stream_response([
                frame({'tool_calls': [{'id': 'gem-call-1', 'type': 'function',
                    'extra_content': {'google': {'thought_signature': 'sig-abc'}},
                    'function': {'name': 'list_memories', 'arguments': '{"limit":1}'}}]}),
                frame(finish='tool_calls'),
                b'data: [DONE]\n\n',
            ])
        return stream_response([frame({'content': '已兼容无 index 的工具调用'}), frame(finish='stop'), b'data: [DONE]\n\n'])
    transport(handler)
    r = client.post(f'/api/daily/conversations/{setup}/turns/start',
                    json={'content': '查一下记忆', 'idempotency_key': 'gem-noindex-1'})
    assert r.status_code == 202, r.text
    st = until(client, setup, r.json()['turn_id'], lambda s: s['state'] in {'completed', 'failed', 'interrupted'})
    assert st['state'] == 'completed', st
    assert len(calls) == 2


def test_stream_empty_content_after_finish_reason_tolerated(client, setup, transport):
    """Trailing usage/metadata frame with empty content string after finish_reason must not fail."""
    def handler(_req):
        return stream_response([
            frame({'content': '你好'}),
            frame(finish='stop'),
            frame({'content': ''}),
            b'data: [DONE]\n\n',
        ])
    transport(handler)
    r = client.post(f'/api/daily/conversations/{setup}/turns/start',
                    json={'content': '测试尾帧', 'idempotency_key': 'gem-empty-tail-1'})
    assert r.status_code == 202, r.text
    st = until(client, setup, r.json()['turn_id'], lambda s: s['state'] in {'completed', 'failed', 'interrupted'})
    assert st['state'] == 'completed', st


def test_stream_invalid_non_int_tool_index_still_rejected(client, setup, transport):
    """Explicit non-integer or out-of-range tool index must still be strictly rejected."""
    transport(lambda _: stream_response([
        frame({'tool_calls': [{'index': 'bad', 'id': 'bad-1', 'type': 'function',
            'function': {'name': 'list_memories', 'arguments': '{}'}}]}),
        frame(finish='tool_calls'),
        b'data: [DONE]\n\n',
    ]))
    r = client.post(f'/api/daily/conversations/{setup}/turns/start',
                    json={'content': '测试非法索引', 'idempotency_key': 'gem-bad-idx-1'})
    assert r.status_code == 202, r.text
    st = until(client, setup, r.json()['turn_id'], lambda s: s['state'] in {'completed', 'failed', 'interrupted'})
    assert st['state'] == 'failed', st
