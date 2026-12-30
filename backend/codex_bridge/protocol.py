"""Small JSONL client for the pinned Codex app-server v2 protocol."""
from __future__ import annotations
from contextlib import suppress
import json
import queue
import subprocess
import threading
import time
from .diagnostics import RpcError

MAX_LINE = 4 * 1024 * 1024

class Rpc:
    def __init__(self, argv, env):
        self.proc = subprocess.Popen(argv, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.PIPE, start_new_session=True)
        self.queue = queue.Queue(maxsize=512)
        self.stderr = bytearray()
        self.stderr_reader = threading.Thread(target=self._read_stderr, daemon=True)
        self.stderr_reader.start()
        self.serial = 0
        self.write_lock = threading.Lock()
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()

    def _read_stderr(self):
        while True:
            chunk=self.proc.stderr.read1(1024)
            if not chunk: break
            self.stderr.extend(chunk)
            del self.stderr[:-16000]

    def diagnostics(self):
        if self.proc.poll() is not None: self.stderr_reader.join(timeout=.2)
        return bytes(self.stderr).decode('utf-8',errors='replace')

    def _read(self):
        try:
            while True:
                line = self.proc.stdout.readline(MAX_LINE+1)
                if not line:
                    break
                if len(line)>MAX_LINE:
                    raise RuntimeError('Codex 事件超过大小限制')
                self.queue.put(json.loads(line), timeout=10)
        except Exception:
            self.proc.terminate()
        finally:
            # A bounded queue must never stop process shutdown.
            try: self.queue.put(None, timeout=1)
            except queue.Full: pass

    def send(self, value):
        with self.write_lock:
            self.proc.stdin.write((json.dumps(value,ensure_ascii=False)+'\n').encode())
            self.proc.stdin.flush()

    def request(self, method, params):
        self.serial += 1
        self.send({'id':self.serial,'method':method,'params':params})
        return self.serial

    def call(self, method, params, event, timeout=60, cancelled=None):
        ident = self.request(method, params)
        until = time.monotonic()+timeout
        while time.monotonic()<until:
            if cancelled is not None and cancelled.is_set(): raise InterruptedError("已请求停止")
            msg = self.next(min(1,max(0.01,until-time.monotonic())))
            if msg is False: continue
            if msg.get('id')==ident and 'method' not in msg:
                if 'error' in msg:
                    raise RpcError(msg['error'])
                return msg.get('result',{})
            event(msg)
        raise TimeoutError('Codex 连接超时')

    def next(self, timeout=0.5):
        try: msg = self.queue.get(timeout=timeout)
        except queue.Empty:
            if self.proc.poll() is not None: raise EOFError('Codex 进程已退出')
            return False
        if msg is None: raise EOFError('Codex 连接已关闭')
        return msg

    def close(self):
        if self.proc.poll() is None:
            self.proc.terminate()
            try: self.proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.proc.kill(); self.proc.wait(timeout=5)
        self.reader.join(timeout=2)
        self.stderr_reader.join(timeout=2)
        # The child has exited. Closing buffered stdin can repeat a failed
        # send's EPIPE and prevent both reader pipes from being closed.
        with suppress(BrokenPipeError):
            self.proc.stdin.close()
        self.proc.stdout.close()
        self.proc.stderr.close()


def project_event(method, params, items):
    """Whitelist visible content only; never save raw protocol or reasoning."""
    ident = params.get('itemId')
    if method in ('item/started','item/completed'):
        item = params.get('item',{})
        kind = item.get('type'); ident = item.get('id')
        if not isinstance(ident,str) or kind not in ('agentMessage','commandExecution','fileChange','dynamicToolCall'):
            return False
        old = next((i for i in items if i['id']==ident),None)
        if old is None:
            old={'id':ident,'type':kind,'text':''}; items.append(old)
        old['status'] = str(item.get('status', 'completed' if method.endswith('completed') else 'inProgress'))
        if kind=='agentMessage':
            value=str(item.get('text',old['text']))
            if len(value)>64000: old['truncated']=True
            old['text']=value[-64000:]
        elif kind=='commandExecution':
            old['command']=str(item.get('command',''))[:4000]
            value=str(item.get('aggregatedOutput',old['text']) or '')
            if len(value)>16000: old['truncated']=True
            old['text']=value[-16000:]
            old['exit_code']=item.get('exitCode')
        elif kind=='fileChange':
            changes=item.get('changes',[])
            if len(changes)>10 or any(len(str(c.get('diff','')))>6000 for c in changes): old['truncated']=True
            old['changes']=[{'path':str(c.get('path',''))[:1000], 'kind':str(c.get('kind',{}))[:80],
                             'diff':str(c.get('diff',''))[:6000]} for c in item.get('changes',[])[:10]]
        else: old['text']='提交测试分支改动' if item.get('tool')=='commit_test_changes' else '工作区工具'
    elif method in ('item/agentMessage/delta','item/commandExecution/outputDelta'):
        kind='agentMessage' if 'agentMessage' in method else 'commandExecution'
        if not isinstance(ident,str): return False
        old=next((i for i in items if i['id']==ident),None)
        if old is None:
            old={'id':ident,'type':kind,'text':'','status':'inProgress'};items.append(old)
        cap=64000 if kind=='agentMessage' else 16000
        value=old['text']+str(params.get('delta',''))
        if len(value)>cap: old['truncated']=True
        old['text']=value[-cap:]
    else: return False
    # Bound snapshots independently of the size of the upstream event stream.
    if len(items)>60: items[-1]['truncated']=True
    del items[:-60]
    return True
