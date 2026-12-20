"""Synthetic stdio agent behind the real Unix bridge. Only disposable test data."""
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import threading

REPO=Path(__file__).resolve().parents[3]
sys.path.insert(0,str(REPO/'backend'))
from codex_bridge.isolation import Config
from codex_bridge.protocol import Rpc
from codex_bridge.server import Bridge,Server,Handler

root=Path(sys.argv[1]);formal=root/'formal';formal.mkdir()
def git(*args):subprocess.run(['git','-C',str(formal),*args],check=True,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
git('init','-b','master');git('config','user.name','QA');git('config','user.email','qa@example.invalid')
(formal/'README.md').write_text('synthetic baseline');git('add','README.md');git('commit','-m','baseline')
work=root/'code';git('worktree','add','-b','test',str(work))
fake=root/'agent.py'
fake.write_text(r'''
import json,sys,threading,time
lock=threading.Lock();generation=0;configured_effort=None
models=[{'model':'qa-a','displayName':'QA A','isDefault':True,'defaultReasoningEffort':'medium','supportedReasoningEfforts':[{'reasoningEffort':v} for v in ['low','medium','high','ultra']]},{'model':'qa-b','displayName':'QA B','isDefault':False,'defaultReasoningEffort':'low','supportedReasoningEfforts':[{'reasoningEffort':v} for v in ['low','high']]}]
def send(value):
 with lock:print(json.dumps(value),flush=True)
def note(method,params):send({'method':method,'params':params})
def finish(turn,g,fast=False):
 time.sleep(.04 if fast else 1.5)
 if generation!=g:return
 note('item/completed',{'threadId':'qa-thread','turnId':turn,'item':{'type':'agentMessage','id':'reply','text':'已检查测试代码。**这是工作区回复**，可以继续讨论。'}})
 note('turn/completed',{'threadId':'qa-thread','turn':{'id':turn,'status':'completed'}})
for raw in sys.stdin:
 m=json.loads(raw);p=m.get('params',{});method=m.get('method')
 if method=='initialize':send({'id':m['id'],'result':{}})
 elif method=='account/read':send({'id':m['id'],'result':{'account':{'type':'chatgpt'},'requiresOpenaiAuth':True}})
 elif method=='model/list':send({'id':m['id'],'result':{'data':models, 'nextCursor':None}})
 elif method in ('thread/start','thread/resume'):
  configured_effort=p['config'].get('model_reasoning_effort')
  send({'id':m['id'],'result':{'thread':{'id':'qa-thread'},'model':p.get('model','qa-a'),'reasoningEffort':configured_effort}})
 elif method=='turn/start':
  assert p['effort']==configured_effort
  generation+=1;turn='qa-turn';note('turn/started',{'threadId':'qa-thread','turn':{'id':turn}})
  send({'id':m['id'],'result':{'turn':{'id':turn}}})
  note('item/agentMessage/delta',{'threadId':'qa-thread','turnId':turn,'itemId':'reply','delta':'正在查看测试代码…'})
  note('item/reasoning/textDelta',{'threadId':'qa-thread','turnId':turn,'itemId':'reason','delta':'HIDDEN_REASONING'})
  note('item/completed',{'threadId':'qa-thread','turnId':turn,'item':{'type':'commandExecution','id':'command','status':'completed','command':'python -m pytest tests/test_example.py -q','aggregatedOutput':'1 passed\n<script>window.untrusted=1</script>','exitCode':0}})
  note('item/completed',{'threadId':'qa-thread','turnId':turn,'item':{'type':'fileChange','id':'change','status':'completed','changes':[{'path':'backend/example.py','kind':{'type':'update'},'diff':'+ changed line'}]}})
  if p['input'][0]['text']!='slow':threading.Thread(target=finish,args=(turn,generation,p['input'][0]['text'].startswith('history round')),daemon=True).start()
 elif method=='turn/steer':
  assert p['expectedTurnId']=='qa-turn'
  send({'id':m['id'],'result':{'turnId':'qa-turn'}})
 elif method=='turn/interrupt':
  generation+=1;send({'id':m['id'],'result':{}});note('turn/completed',{'threadId':'qa-thread','turn':{'id':'qa-turn','status':'interrupted'}})
''')
config=Config(work,root/'codex-state',Path('/usr/bin/true'),root/'bridge.sock',os.getuid()).prepare()
(config.home/'auth.json').write_text('{}')
bridge=Bridge(config,lambda argv,env:Rpc([sys.executable,'-u',str(fake)],{'PATH':'/usr/bin:/bin'}))
with Server(str(config.socket),Handler) as server:
    server.bridge=bridge
    def stop(*_):threading.Thread(target=server.shutdown,daemon=True).start()
    signal.signal(signal.SIGTERM,stop);signal.signal(signal.SIGINT,stop)
    print('ready',flush=True)
    try:server.serve_forever(poll_interval=.1)
    finally:bridge.shutdown()
