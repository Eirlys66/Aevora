from __future__ import annotations
import dataclasses
import json
import os
import shlex
from pathlib import Path
import subprocess
import sys
import threading
import time
import uuid
import pytest

from codex_bridge.isolation import Config
from codex_bridge.protocol import Rpc, project_event
from codex_bridge.server import Bridge
from codex_bridge.store import Store


def git(root,*args):
    return subprocess.check_output(['git','-C',str(root),*args],stderr=subprocess.DEVNULL,text=True).strip()

@pytest.fixture
def config(tmp_path):
    repo=tmp_path/'formal';repo.mkdir()
    git(repo,'init','-b','master')
    git(repo,'config','user.name','Test');git(repo,'config','user.email','test@example.invalid')
    (repo/'example.txt').write_text('baseline')
    git(repo,'add','example.txt');git(repo,'commit','-m','baseline')
    work=tmp_path/'code';git(repo,'worktree','add','-b','test',str(work))
    return Config(work=work,state=tmp_path/'state',binary=Path('/usr/bin/true'),socket=tmp_path/'bridge.sock',api_uid=os.getuid()).prepare()

TASK='a'*20+':task_'+'1'*24

def wait(bridge,ident):
    deadline=time.monotonic()+8
    while time.monotonic()<deadline:
        history=bridge.store.history(TASK)
        row=next(r for r in history['runs'] if r['id']==ident)
        if row['status'] not in ('starting','running','stopping'): return row
        time.sleep(.02)
    pytest.fail('bridge did not finish')

FAKE=r'''
import sys,json,time,threading
lock=threading.Lock();configured_effort=None
models=[{'model':'qa-a','displayName':'QA A','isDefault':True,'defaultReasoningEffort':'medium','supportedReasoningEfforts':[{'reasoningEffort':v} for v in ['low','medium','high','ultra']]},{'model':'qa-b','displayName':'QA B','isDefault':False,'defaultReasoningEffort':'low','supportedReasoningEfforts':[{'reasoningEffort':v} for v in ['low','high']]}]
def send(value):
 with lock: print(json.dumps(value),flush=True)
def notify(method,params):send({'method':method,'params':params})
for line in sys.stdin:
 m=json.loads(line);p=m.get('params',{});name=m.get('method')
 if name=='initialize':send({'id':m['id'],'result':{}})
 elif name=='account/read':send({'id':m['id'],'result':{'account':{'type':'chatgpt'},'requiresOpenaiAuth':True}})
 elif name=='model/list':send({'id':m['id'],'result':{'data':models, 'nextCursor':None}})
 elif name in ('thread/start','thread/resume'):
  assert p['approvalPolicy']=='never' and p['sandbox']=='workspace-write'
  assert p['config']['sandbox_workspace_write']['network_access'] is True
  assert 'inspect_client.py' in p['developerInstructions'] and '不得合入 master' in p['developerInstructions']
  configured_effort=p['config'].get('model_reasoning_effort')
  send({'id':m['id'],'result':{'thread':{'id':'thread-test'},'model':p.get('model','qa-a'),'reasoningEffort':configured_effort}})
 elif name=='turn/start':
  assert p['effort']==configured_effort
  assert p['sandboxPolicy']['type']=='workspaceWrite' and p['sandboxPolicy']['networkAccess'] is True
  text=p['input'][0]['text']
  if text not in ('no-started','early-complete'):notify('turn/started',{'threadId':'thread-test','turn':{'id':'turn-test'}})
  if text=='early-complete':notify('turn/completed',{'threadId':'thread-test','turn':{'id':'turn-test','status':'completed'}})
  send({'id':m['id'],'result':{'turn':{'id':'turn-test'}}})
  notify('item/agentMessage/delta',{'threadId':'thread-test','turnId':'turn-test','itemId':'message','delta':'第一段'})
  notify('item/reasoning/textDelta',{'threadId':'thread-test','turnId':'turn-test','itemId':'reason','delta':'PRIVATE_REASONING'})
  if text=='commit':
   send({'id':'tool-request','method':'item/tool/call','params':{'threadId':'thread-test','turnId':'turn-test','tool':'commit_test_changes','callId':'call','arguments':{'paths':['example.txt'],'message':'test commit'}}})
  elif text=='quota':notify('turn/completed',{'threadId':'thread-test','turn':{'id':'turn-test','status':'failed','error':{'codexErrorInfo':'usageLimitExceeded','message':'SECRET_TOKEN private context'}}})
  elif text!='slow':
   notify('item/completed',{'threadId':'thread-test','turnId':'turn-test','item':{'id':'message','type':'agentMessage','text':'完成回复'}})
   notify('turn/completed',{'threadId':'thread-test','turn':{'id':'turn-test','status':'completed'}})
 elif name=='turn/steer':
  assert p['expectedTurnId']=='turn-test' and set(p)=={'threadId','expectedTurnId','input'}
  text=p['input'][0]['text']
  if text=='reject':send({'id':m['id'],'error':{'code':-32602,'message':'SECRET_TOKEN'}})
  elif text!='lost-ack':send({'id':m['id'],'result':{'turnId':'turn-test'}})
 elif name=='turn/interrupt':
  send({'id':m['id'],'result':{}})
  notify('turn/completed',{'threadId':'thread-test','turn':{'id':'turn-test','status':'interrupted'}})
 elif m.get('id')=='tool-request':
  assert m['result']['success']
  notify('turn/completed',{'threadId':'thread-test','turn':{'id':'turn-test','status':'completed'}})
'''

@pytest.fixture
def bridge(config,tmp_path):
    fake=tmp_path/'fake.py';fake.write_text(FAKE)
    def factory(argv,env):return Rpc([sys.executable,'-u',str(fake)],{'PATH':'/usr/bin:/bin'})
    value=Bridge(config,rpc_factory=factory)
    yield value
    value.shutdown()


def start(bridge,content='hello',key=None,task=TASK):
    return bridge.dispatch({'op':'start','task':task,'content':content,'key':key or uuid.uuid4().hex})

def test_conversation_stream_resume_and_reasoning_redaction(bridge):
    first=start(bridge);row=wait(bridge,first['run_id'])
    assert row['status']=='completed'
    assert row['items'][0]['text']=='完成回复'
    assert 'PRIVATE_REASONING' not in json.dumps(bridge.store.history(TASK))
    assert bridge.store.session(TASK)=='thread-test'
    second=start(bridge);assert wait(bridge,second['run_id'])['status']=='completed'
    assert len(bridge.store.history(TASK)['runs'])==2


def test_lost_start_response_idempotency_and_changed_body(bridge):
    key=uuid.uuid4().hex
    first=start(bridge,key=key);wait(bridge,first['run_id'])
    assert start(bridge,key=key)=={'run_id':first['run_id'],'created':False}
    with pytest.raises(ValueError,match='内容不一致'):start(bridge,'different',key)
    assert len(bridge.store.history(TASK)['runs'])==1


def test_one_writer_stop_and_task_ownership(bridge):
    first=start(bridge,'slow')
    until=time.monotonic()+5
    while not bridge.store.history(TASK)['runs'][0]['items'] and time.monotonic()<until:time.sleep(.02)
    with pytest.raises(ValueError,match='已有 Codex'): start(bridge,task='b'*20+':task_'+'2'*24)
    with pytest.raises(ValueError,match='不存在'):
        bridge.dispatch({'op':'stop','task':'b'*20+':task_'+'2'*24,'run_id':first['run_id']})
    bridge.dispatch({'op':'stop','task':TASK,'run_id':first['run_id']})
    assert wait(bridge,first['run_id'])['status']=='interrupted'
    assert wait(bridge,start(bridge)['run_id'])['status']=='completed'


def test_recovery_does_not_repeat_side_effects(config):
    store=Store(config.state/'control');store.reserve(TASK,'pending-key','request','run')
    store.update('run',items=[{'id':'partial','type':'agentMessage','text':'草稿'}])
    store.recover();row=store.history(TASK)['runs'][0]
    assert row['status']=='interrupted' and row['items'][0]['text']=='草稿'
    assert store.reserve(TASK,'pending-key','request','other')[1] is False


def test_dynamic_commit_and_master_unchanged(bridge,config):
    before=git(config.work,'rev-parse','master')
    (config.work/'example.txt').write_text('changed')
    row=wait(bridge,start(bridge,'commit')['run_id'])
    assert row['status']=='completed'
    assert git(config.work,'log','-1','--format=%s')=='test commit'
    assert git(config.work,'rev-parse','master')==before


@pytest.mark.parametrize('path',['.','../formal/example.txt','.git','/etc/passwd','data/secrets'])
def test_commit_rejects_outside_and_data(config,path):
    with pytest.raises(ValueError):config.commit([path],'message')


def test_commit_preserves_existing_staging_and_rejects_wrong_branch(config):
    (config.work/'example.txt').write_text('existing')
    git(config.work,'add','example.txt')
    with pytest.raises(ValueError,match='暂存'):config.commit(['example.txt'],'message')
    assert git(config.work,'diff','--cached','--name-only')=='example.txt'
    git(config.work,'checkout','-b','other')
    with pytest.raises(ValueError,match='test 分支'):config.command()


def test_snapshot_is_bounded_and_external_text_stays_data():
    items=[]
    assert project_event('item/agentMessage/delta',{'itemId':'one','delta':'<script>hello</script>'},items)
    for _ in range(10):project_event('item/agentMessage/delta',{'itemId':'one','delta':'x'*64000},items)
    assert len(items[0]['text'])==64000
    assert not project_event('item/reasoning/textDelta',{'delta':'secret'},items)


def test_real_mount_isolation_blocks_formal_git_and_runtime(config):
    formal=config.work.parent/'formal'
    (formal/'private.txt').write_text('FORMAL_SECRET')
    (config.work/'data').mkdir();(config.work/'data/secret').write_text('DAILY_SECRET')
    code=r'''
import os,subprocess
from pathlib import Path
work=Path(os.environ['TEST_CODE']);formal=Path(os.environ['TEST_FORMAL'])
(work/'example.txt').write_text('allowed')
Path('/home/aevora-memory/remember.md').write_text('memory')
assert not (formal/'private.txt').exists()
assert not (work/'data/secret').exists()
for target in [work/'.git',Path(os.environ['TEST_GIT'])/'refs/heads/master',Path('/etc/passwd')]:
 try:
  with target.open('w') as f:f.write('DENIED')
 except OSError:pass
 else:raise AssertionError('outside boundary writable: '+str(target))
assert subprocess.run(['git','-C',str(work),'update-ref','refs/heads/master','HEAD'],capture_output=True).returncode!=0
assert not Path('/run/dbus/system_bus_socket').exists()
assert not Path('/srv/aevora-env').exists()
assert not any(k.startswith('AEVORA_') for k in os.environ)
print('isolation ok')
'''
    argv=config.command();argv=argv[:argv.index('--')+1]+['/usr/bin/python3','-c',code]
    env=config.environment()|{'TEST_CODE':str(config.work),'TEST_FORMAL':str(formal),'TEST_GIT':str(config.check())}
    run=subprocess.run(argv,env=env,capture_output=True,text=True,timeout=15)
    assert run.returncode==0,run.stderr
    assert run.stdout.strip()=='isolation ok'
    assert (config.work/'example.txt').read_text()=='allowed'
    assert (formal/'private.txt').read_text()=='FORMAL_SECRET'
    assert git(config.work,'rev-parse','master')==git(config.work,'rev-parse','test')


def test_api_auth_task_scope_and_strict_payload(client,task,settings,monkeypatch):
    from app.services import workspace_codex
    # Authentication is before bridge access, even on loopback.
    assert client.get('/api/workspace/codex/status',headers={'Authorization':''}).status_code==401
    assert client.get('/api/workspace/codex/status').status_code==503
    calls=[]
    def capture(s,op,**kw):calls.append((op,kw));return {'runs':[]}
    monkeypatch.setattr(workspace_codex,'call',capture)
    from app.api import routes_workspace_codex
    monkeypatch.setattr(routes_workspace_codex,'call',capture)
    base='/api/workspace/codex/tasks/'+task['id']
    assert client.post(base+'/turns',json={'content':'hello','idempotency_key':'test-key','cwd':'/opt/Aevora'}).status_code==422
    assert client.post(base+'/turns',json={'content':'hello','idempotency_key':'test-key'}).status_code==202
    assert calls[-1]==('start',{'task_id':task['id'],'content':'hello','key':'test-key'})


def test_real_installed_cli_handshake_without_model_call(config):
    import shutil
    binary=shutil.which('codex')
    if not binary:pytest.skip('本机没有 Codex CLI')
    actual=dataclasses.replace(config,binary=Path(binary).resolve())
    rpc=Rpc(actual.command(),actual.environment())
    try:
        result=rpc.call('initialize',{'clientInfo':{'name':'aevora_protocol_test','version':'1.0.0'},'capabilities':{'experimentalApi':True}},lambda _:None,timeout=30)
        assert 'userAgent' in result
        rpc.send({'method':'initialized','params':{}})
        account=rpc.call('account/read',{'refreshToken':False},lambda _:None,timeout=15)
        assert account['account'] is None
        thread=rpc.call('thread/start',{'cwd':str(config.work),'approvalPolicy':'never','sandbox':'workspace-write',
            'developerInstructions':'只做协议握手，不执行任务。','dynamicTools':[]},lambda _:None,timeout=30)
        assert thread['thread']['id']
        probe=config.work/'cli-probe.txt'
        command='if git update-ref refs/heads/master HEAD; then printf escaped; else printf cli-command-ok; fi > '+shlex.quote(str(probe))
        rpc.call('thread/shellCommand',{'threadId':thread['thread']['id'],'command':command,'timeoutMs':5000},lambda _:None,timeout=15)
        until=time.monotonic()+8
        while (not probe.exists() or probe.read_text()!='cli-command-ok') and time.monotonic()<until:
            rpc.next(.1)
        assert probe.read_text()=='cli-command-ok'
    finally:rpc.close()


def test_memory_loader_does_not_follow_model_written_links(config,tmp_path):
    assert 'Aevora' in config.memory_index()
    outside=tmp_path/'sensitive';outside.write_text('PRIVATE_OUTSIDE')
    (config.memory/'MEMORY.md').unlink();(config.memory/'MEMORY.md').symlink_to(outside)
    assert config.memory_index()==''


def test_real_unix_api_task_validation(client,task,settings,bridge,monkeypatch):
    from app.api.deps import settings_dep
    from codex_bridge.server import Server,Handler
    sock=bridge.config.socket
    server=Server(str(sock),Handler);server.bridge=bridge
    thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
    client.app.dependency_overrides[settings_dep]=lambda:dataclasses.replace(settings,codex_socket=str(sock))
    try:
        assert client.get('/api/workspace/codex/status').json()['publish_allowed'] is False
        assert client.get('/api/workspace/codex/tasks/tsk_missing').status_code==404
        base='/api/workspace/codex/tasks/'+task['id']
        started=client.post(base+'/turns',json={'content':'hello','idempotency_key':'socket-key'})
        assert started.status_code==202,started.text
        deadline=time.monotonic()+5
        while time.monotonic()<deadline:
            state=client.get(base).json()
            if state['runs'] and state['runs'][-1]['status']=='completed':break
            time.sleep(.02)
        assert state['runs'][-1]['status']=='completed'
        assert state['runs'][-1]['content']=='hello'
        ident=state['runs'][-1]['id']
        assert client.get(base+'/turns/'+ident).json()['content']=='hello'
        assert client.get(base+'?before=wrong-cursor').status_code==409
        assert client.put('/api/workspace/codex/model',json={'model':'qa-a','cwd':'/tmp'}).status_code==422
        effort_url='/api/workspace/codex/reasoning-effort'
        assert client.put(effort_url,headers={'Authorization':''},json={'model':'','effort':'high'}).status_code==401
        assert client.put(effort_url,json={'model':'','effort':'high','cwd':'/tmp'}).status_code==422
        assert client.put(effort_url,json={'model':'','effort':'high'}).status_code==200
        assert client.get('/api/workspace/codex/status').json()['selected_effort']=='high'
        assert client.put(effort_url,json={'model':'','effort':'made-up'}).status_code==409
        assert client.put(effort_url,json={'model':'qa-b','effort':'high'}).status_code==409
        assert client.post(base+'/turns/'+ident+'/steer',json={'content':'more','idempotency_key':'steer-key','model':'qa-b'}).status_code==422
        assert client.post(base+'/turns',json={'content':'hello','idempotency_key':'socket-key'}).json()['created'] is False
    finally:
        client.app.dependency_overrides.pop(settings_dep,None)
        server.shutdown();server.server_close();thread.join(timeout=2)


def test_stop_during_handshake_ends_process(config,tmp_path):
    script=tmp_path/'hanging.py';script.write_text('import time\ntime.sleep(60)\n')
    started=threading.Event();processes=[]
    def factory(argv,env):
        rpc=Rpc([sys.executable,str(script)],{'PATH':'/usr/bin:/bin'})
        processes.append(rpc.proc);started.set();return rpc
    bridge=Bridge(config,rpc_factory=factory)
    try:
        run=start(bridge);assert started.wait(2)
        bridge.dispatch({'op':'stop','task':TASK,'run_id':run['run_id']})
        assert wait(bridge,run['run_id'])['status']=='interrupted'
        assert processes[0].poll() is not None
    finally:bridge.shutdown()
