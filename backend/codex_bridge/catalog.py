"""Cached account and catalog discovery. Never starts a model turn."""
import threading
import time
import re
from .auth_cache import sync_login
from .diagnostics import diagnostic
from .store import now

def reasoning_options(model):
    """Expose only the effort names advertised by this CLI's model catalog."""
    efforts=[]
    for option in model.get('supportedReasoningEfforts',[]):
        effort=option.get('reasoningEffort') if isinstance(option,dict) else None
        if isinstance(effort,str) and re.fullmatch(r'[a-z][a-z0-9_]{0,31}',effort) and effort not in efforts:
            efforts.append(effort)
    default=model.get('defaultReasoningEffort')
    return {'reasoning_efforts':efforts,'default_reasoning_effort':default if default in efforts else ''}

class Catalog:
    def __init__(self, config, factory):
        self.config=config;self.factory=factory;self.lock=threading.Lock()
        self.thread=None;self.closed=False;self.expires=0
        self.value={'account_state':'checking','logged_in':False,'models':[],'catalog_error':'','checked_at':None}

    def snapshot(self, refresh=False):
        with self.lock:
            if not self.closed and (refresh or time.monotonic()>self.expires) and not (self.thread and self.thread.is_alive()):
                self.expires=time.monotonic()+60
                self.thread=threading.Thread(target=self.load,daemon=True);self.thread.start()
            return dict(self.value,checking=bool(self.thread and self.thread.is_alive()))

    def load(self):
        rpc=None
        value={'account_state':'unknown','logged_in':False,'models':[],'catalog_error':'','checked_at':now()}
        try:
            sync_login(self.config)
            rpc=self.factory(self.config.command(),self.config.environment())
            def event(msg):
                if 'id' in msg and msg.get('method'):
                    rpc.send({'id':msg['id'],'error':{'code':-32601,'message':'discovery only'}})
            rpc.call('initialize',{'clientInfo':{'name':'aevora_workspace','version':'1.1.0'},'capabilities':{'experimentalApi':True}},event,timeout=5)
            rpc.send({'method':'initialized','params':{}})
            account=rpc.call('account/read',{'refreshToken':False},event,timeout=5)
            value['logged_in']=bool(account.get('account'))
            value['account_state']='connected' if value['logged_in'] else 'signed_out'
            cursor=None;seen=set();models=[]
            for _ in range(5):
                result=rpc.call('model/list',{'limit':100,'cursor':cursor,'includeHidden':False},event,timeout=5)
                for m in result.get('data',[]):
                    ident=m.get('model')
                    if isinstance(ident,str) and 0<len(ident)<=120 and ident not in seen and not m.get('hidden') and 'text' in m.get('inputModalities',['text']):
                        seen.add(ident);models.append({'id':ident,'name':str(m.get('displayName',ident))[:160],'is_default':bool(m.get('isDefault')),**reasoning_options(m)})
                cursor=result.get('nextCursor')
                if not cursor: break
            value['models']=models[:500]
        except Exception as exc:
            _,value['catalog_error']=diagnostic(exc,rpc.diagnostics() if rpc else '')
        finally:
            if rpc: rpc.close()
            with self.lock: self.value=value

    def close(self):
        with self.lock: self.closed=True;thread=self.thread
        if thread: thread.join(timeout=35)
