"""Durable chat presentation, independent of HTTP subscriptions.

One API process owns a database (flock). Every attempt has an opaque owner;
subscriptions never run models. Connections are opened/closed by their thread.
The existing turn/attempt states remain authoritative for memory consumers.
"""
from __future__ import annotations

import asyncio
from concurrent.futures import Future, ThreadPoolExecutor
from contextvars import ContextVar
import fcntl
import hashlib
import json
import os
import secrets
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any

from ..clock import utcnow_iso
from ..db import connect, tx
from ..errors import Conflict, NotFound, ServiceUnavailable
from . import daily_chat_display as display

CURRENT: ContextVar[Any] = ContextVar('daily_chat_writer', default=None)
TERMINAL = {'completed', 'failed', 'interrupted'}
FLUSH_SECONDS = .12
RETAIN_HOURS = 24
_MANAGERS: dict[str, Any] = {}
_LOCK = threading.RLock()


def current():
    return CURRENT.get()


def _identity(content, assets, topics):
    return hashlib.sha256(json.dumps([content.strip(), list(dict.fromkeys(assets or [])),
        list(dict.fromkeys(str(t).strip() for t in (topics or []) if str(t).strip()))], ensure_ascii=False).encode()).hexdigest()


def lookup(settings, conversation_id, *, turn_id=None, key=None):
    conn = connect(settings.db_path)
    try:
        if not conn.execute('SELECT 1 FROM daily_conversations WHERE id=?', (conversation_id,)).fetchone():
            raise NotFound('会话不存在')
        if key and not turn_id:
            action = conn.execute("SELECT a.turn_id FROM daily_message_actions x JOIN daily_turn_attempts a "
                "ON a.id=x.attempt_id JOIN daily_turns t ON t.id=a.turn_id AND t.attempt_count=a.attempt_no "
                "WHERE x.conversation_id=? AND x.request_id=?", (conversation_id, key)).fetchone()
            if action:
                turn_id = action[0]
        clause, value = ('t.id=?', turn_id) if turn_id else ('t.idempotency_key=?', key)
        row = conn.execute(f'SELECT t.*, s.attempt_id AS stream_attempt_id,s.state,s.seq AS stream_seq, '
            's.snapshot_json,s.error_json,s.cancel_requested,s.retained,s.owner_token '
            'FROM daily_turns t LEFT JOIN daily_chat_streams s ON s.attempt_id=('
            ' SELECT a.id FROM daily_turn_attempts a WHERE a.turn_id=t.id ORDER BY a.attempt_no DESC LIMIT 1) '
            f'WHERE t.conversation_id=? AND {clause}', (conversation_id, value)).fetchone()
        if row is None:
            raise NotFound('回合不存在')
        attempt = conn.execute('SELECT id FROM daily_turn_attempts WHERE turn_id=? ORDER BY attempt_no DESC LIMIT 1', (row['id'],)).fetchone()
        snapshot = json.loads(row['snapshot_json'] or '[]') if row['retained'] != 0 else []
        segments = snapshot.get('segments',[]) if isinstance(snapshot,dict) else snapshot
        tools = snapshot.get('tools',[]) if isinstance(snapshot,dict) else []
        mode = snapshot.get('display_mode','buffered') if isinstance(snapshot,dict) else 'buffered'
        seq = int(row['stream_seq'] or 0)
        minimum = conn.execute('SELECT MIN(seq) FROM daily_chat_stream_events WHERE attempt_id=?', (attempt['id'],)).fetchone()[0] if attempt else None
        paused = conn.execute("SELECT pause_reason FROM daily_tool_segments WHERE attempt_id=? AND status='paused' ORDER BY segment_no DESC LIMIT 1",(attempt['id'],)).fetchone() if attempt else None
        return {'turn_id':row['id'], 'conversation_id':conversation_id,
            'attempt_id':attempt['id'] if attempt else None, 'turn_status':row['status'],
            'state':row['state'] or ('preparing' if row['status']=='pending' else row['status']),
            'seq':seq, 'min_seq':minimum if minimum is not None else seq + 1,
            'segments':segments, 'tools':tools, 'display_mode':mode, 'retained':row['retained'] != 0,
            'cancel_requested':bool(row['cancel_requested']),
            'error':json.loads(row['error_json']) if row['error_json'] else None,
            'stop_reason':paused['pause_reason'] if paused else None,
            'presentation':display.page(conn,conversation_id,row['id'],attempt['id']) if attempt else {'items':[], 'has_more':False, 'next_after':0},
            'user_message_id':row['user_message_id'], 'assistant_message_id':row['assistant_message_id']}
    finally:
        conn.close()


def read_events(settings, conversation_id, turn_id, attempt_id, after):
    state = lookup(settings, conversation_id, turn_id=turn_id)
    if state['attempt_id'] != attempt_id or after > state['seq'] or after < state['min_seq'] - 1:
        return state, None  # explicit snapshot reset, never silently skip a gap
    conn = connect(settings.db_path)
    try:
        rows = conn.execute('SELECT seq,type,payload_json,model_request_id FROM daily_chat_stream_events '
            'WHERE attempt_id=? AND seq>? ORDER BY seq LIMIT 200', (attempt_id,after)).fetchall()
        return state, [{'turn_id':turn_id,'attempt_id':attempt_id,'seq':r['seq'],'type':r['type'],
            'model_request_id':r['model_request_id'],'payload':json.loads(r['payload_json'])} for r in rows]
    finally:
        conn.close()


class Writer:
    def __init__(self, manager, accepted, streaming):
        self.manager = manager
        self.settings = manager.settings
        self.accepted = accepted
        self.streaming = streaming
        self.display_mode = 'stream' if streaming else 'buffered'
        self.token = secrets.token_hex(16)
        self.turn_id = self.attempt_id = None
        self.conversation_id = None
        self.segments: list[dict] = []
        self.buffer = ''
        self.last_flush = time.monotonic()
        self.stop = threading.Event()
        self.model_id = None
        self.tool = None
        self.tools: list[dict] = []
        self.paused = None
        self.presentation = []
        self.dirty_display = set()
        self.thinking_buffer = ''
        self.pending_chunks = []
        self.display_kind = None
        self.current_display = None

    def bind(self, conn, conversation_id, turn_id, attempt_id):
        self.conversation_id, self.turn_id, self.attempt_id = conversation_id, turn_id, attempt_id
        cutoff = (datetime.now(timezone.utc)-timedelta(hours=RETAIN_HOURS)).strftime('%Y-%m-%dT%H:%M:%SZ')
        conn.execute("DELETE FROM daily_chat_stream_events WHERE attempt_id IN (SELECT attempt_id FROM daily_chat_streams WHERE state IN ('completed','failed','interrupted') AND updated_at<?)", (cutoff,))
        conn.execute("UPDATE daily_chat_streams SET snapshot_json='[]',retained=0 WHERE state IN ('completed','failed','interrupted') AND updated_at<?", (cutoff,))
        conn.execute("INSERT INTO daily_chat_streams(attempt_id,turn_id,owner_token,state,seq,snapshot_json,created_at,updated_at) VALUES(?,?,?,'preparing',0,'[]',?,?)", (attempt_id,turn_id,self.token,utcnow_iso(),utcnow_iso()))

    def require(self, conn):
        if not self.attempt_id:
            return
        row = conn.execute("SELECT 1 FROM daily_chat_streams s JOIN daily_turn_attempts a ON a.id=s.attempt_id WHERE s.attempt_id=? AND s.owner_token=? AND s.state NOT IN ('completed','failed','interrupted') AND a.status='running'", (self.attempt_id,self.token)).fetchone()
        if row is None:
            raise Conflict('聊天尝试已结束或执行身份失效')

    def accepted_now(self):
        if not self.accepted.done():
            self.accepted.set_result(lookup(self.settings,self.conversation_id,turn_id=self.turn_id))

    def _append(self, conn, kind, payload, *, state=None, final=False):
        if not final:
            self.require(conn)
        else:
            row=conn.execute('SELECT owner_token FROM daily_chat_streams WHERE attempt_id=?',(self.attempt_id,)).fetchone()
            if row is None or row['owner_token'] != self.token:
                raise Conflict('聊天执行身份已失效')
        changed = self._sync_display(conn)
        if changed:
            payload = {**payload, 'display_items': changed}
        seq = conn.execute('SELECT seq FROM daily_chat_streams WHERE attempt_id=?',(self.attempt_id,)).fetchone()[0]+1
        conn.execute('INSERT INTO daily_chat_stream_events(attempt_id,seq,type,model_request_id,payload_json,created_at) VALUES(?,?,?,?,?,?)',
            (self.attempt_id,seq,kind,self.model_id,json.dumps(payload,ensure_ascii=False),utcnow_iso()))
        conn.execute('UPDATE daily_chat_streams SET seq=?,snapshot_json=?,state=COALESCE(?,state),updated_at=? WHERE attempt_id=? AND owner_token=?',
            (seq,json.dumps({'segments':self.segments,'tools':self.tools,'display_mode':self.display_mode},ensure_ascii=False),state,utcnow_iso(),self.attempt_id,self.token))
        if seq % 1000 == 0:
            conn.execute('DELETE FROM daily_chat_stream_events WHERE attempt_id=? AND seq<?',(self.attempt_id,seq-1000))

    def emit(self, kind, payload, *, state=None):
        if not self.attempt_id:
            return
        if kind=='compatibility':self.display_mode='buffered'
        conn=connect(self.settings.db_path)
        try:
            with tx(conn):self._append(conn,kind,payload,state=state)
        finally:conn.close()

    def _display(self, kind, body='', **fields):
        stamp = utcnow_iso()
        item = dict(id='display_'+secrets.token_hex(12), conversation_id=self.conversation_id,
            turn_id=self.turn_id, attempt_id=self.attempt_id, ordinal=len(self.presentation)+1,
            model_request_id=self.model_id or 'final', kind=kind, body=body,
            status='generating', call_id=None, tool_name=None, arguments_preview='', result_preview='',
            message_id=None, answer_start=0, answer_end=None, created_at=stamp, updated_at=stamp, **fields)
        self.presentation.append(item)
        self.dirty_display.add(item['id'])
        return item

    def _touch(self, item):
        item['updated_at'] = utcnow_iso()
        self.dirty_display.add(item['id'])

    def _sync_display(self, conn):
        changed = []
        for item in self.presentation:
            if item['id'] not in self.dirty_display:
                continue
            keys = list(item)
            conn.execute('INSERT INTO daily_chat_display_segments ('+','.join(keys)+') VALUES ('+
                ','.join('?' for _ in keys)+') ON CONFLICT(id) DO UPDATE SET '+
                ','.join(k+'=excluded.'+k for k in keys if k not in {'id','created_at'}), [item[k] for k in keys])
            projected = item
            if item.get('message_id'):
                answer = conn.execute('SELECT content FROM daily_messages WHERE id=? AND turn_id=?',
                    (item['message_id'],self.turn_id)).fetchone()
                projected = {**item,'answer_content':answer['content'] if answer else ''}
            changed.append(display.skeleton(projected))
        self.dirty_display.clear()
        return changed

    def _append_display_text(self, kind, text):
        if not text:
            return
        if self.current_display is None or self.display_kind != kind:
            self.current_display = self._display(kind)
            self.display_kind = kind
        self.current_display['body'] += text
        self._touch(self.current_display)

    def thinking(self, text):
        if not isinstance(text, str) or not text:
            return
        self.thinking_buffer += text
        self.pending_chunks.append(('thinking',text))
        if len(self.buffer)+len(self.thinking_buffer)>2048 or time.monotonic()-self.last_flush>=FLUSH_SECONDS:
            self.flush()

    def _consume_pending(self):
        for kind,text in self.pending_chunks:
            self._append_display_text(kind,text)
            if kind=='public_process_text' and self.segments:
                self.segments[-1]['text']+=text
        self.pending_chunks=[]
        self.buffer=''
        self.thinking_buffer=''

    def begin_model(self):
        self.flush()
        self.current_display = None
        self.display_kind = None
        self.model_id='req_'+secrets.token_hex(8)
        self.segments.append({'model_request_id':self.model_id,'text':'','phase':'generating'})
        self.segments=self.segments[-12:]
        self.emit('model_start',{},state='generating')

    def text(self, text):
        self.buffer += text
        self.pending_chunks.append(('public_process_text',text))
        if len(self.buffer)+len(self.thinking_buffer)>2048 or time.monotonic()-self.last_flush>=FLUSH_SECONDS:
            self.flush()

    def flush(self):
        if self.pending_chunks:
            public=self.buffer
            self._consume_pending()
            # One transaction per flush even when thought/text fields interleave.
            self.emit('text_delta' if public else 'thinking_delta',{'text':public} if public else {})
        self.last_flush=time.monotonic()

    def end_model(self, response):
        if response.get('_reasoning_text') and not any(i['kind']=='thinking' and i['model_request_id']==self.model_id for i in self.presentation) and not self.thinking_buffer:
            self.thinking(response['_reasoning_text'])
        self.flush()
        texts = [i for i in self.presentation if i['model_request_id']==self.model_id and i['kind']=='public_process_text']
        if not texts and response['content']:
            texts = [self._display('public_process_text',response['content'])]
        if len(texts)==1:
            texts[0]['body'] = response['content']
        elif texts:
            # Streaming suppresses the DSML envelope and anything after its
            # start. Reconcile the public suffix without merging thought/text
            # boundaries. The transport also strips only outer whitespace.
            raw = ''.join(item['body'] for item in texts)
            leading = len(raw) - len(raw.lstrip())
            trailing = len(raw) - len(raw.rstrip())
            for item in texts:
                trim = min(leading, len(item['body']))
                item['body'] = item['body'][trim:]
                leading -= trim
            for item in reversed(texts):
                trim = min(trailing, len(item['body']))
                if trim:
                    item['body'] = item['body'][:-trim]
                trailing -= trim
            prefix = ''.join(item['body'] for item in texts)
            if response['content'].startswith(prefix):
                texts[-1]['body'] += response['content'][len(prefix):]
        for item in self.presentation:
            if item['model_request_id'] != self.model_id:
                continue
            item['status']='completed'
            if item['kind']=='public_process_text' and not response['tool_calls']:
                item['kind']='answer'
            self._touch(item)
        self.segments[-1].update(text=response['content'],phase='process' if response['tool_calls'] else 'answer')
        self.emit('model_end',{'segment':self.segments[-1]})

    def tool_start(self, call):
        self.flush()
        # 调用方已在落痕迹前校验 id 形态；这里对 function 再兜一层，
        # 避免"id 合法但 function 缺失/非对象"的畸形调用在取 name 时抛
        # KeyError，把整个回合打成通用模型错误。名称留空由后续未知工具分支处理。
        function = call.get('function') if isinstance(call, dict) else None
        name = function.get('name') if isinstance(function, dict) else None
        call_id = call.get('id') if isinstance(call, dict) else None
        self.tool={'call_id':str(call_id or ''), 'name':str(name or '')[:120], 'status':'running'}
        self.current_display = None
        self.display_kind = None
        self.active_tool_display = self._display('tool')
        self.active_tool_display.update(call_id=self.tool['call_id'],tool_name=self.tool['name'],status='running',
            arguments_preview=' '.join(str((function if isinstance(function,dict) else {}).get('arguments') or '').split())[:40])
        self.tools.append(dict(self.tool));self.tools=self.tools[-20:]
        self.emit('tool_status',self.tool,state='tool_running')

    def tool_result(self, messages, *, status=None):
        if (self.tool and messages and messages[-1].get('role')=='tool'
                and messages[-1].get('tool_call_id') == self.tool['call_id']):
            try:
                value=json.loads(messages[-1].get('content') or '{}')
                failed=isinstance(value,dict) and (value.get('ok') is False or value.get('isError') is True or bool(value.get('error')))
            except ValueError:failed=False
            if getattr(self,'active_tool_display',None):
                self.active_tool_display['result_preview']=' '.join(str(messages[-1].get('content') or '').split())[:120]
                self._touch(self.active_tool_display)
            self.tool_end(status or ('failed' if failed else 'completed'))

    def tool_end(self, status='completed'):
        if self.tool:
            if getattr(self,'active_tool_display',None):
                self.active_tool_display['status']=status
                self._touch(self.active_tool_display)
            self.tools[-1]={**self.tool,'status':status}
            self.emit('tool_status',self.tools[-1])
            self.tool=None

    def complete(self, conn, message_id):
        # In the SAME transaction as formal message and attempt completion.
        self._consume_pending()
        if message_id is None:
            for item in self.presentation:
                if item['status'] in {'generating','running'}:
                    item['status']='completed'
                    self._touch(item)
            self._append(conn,'completed',{'assistant_message_id':None,'stop_reason':self.paused},state='completed',final=True)
            return
        content = conn.execute('SELECT content FROM daily_messages WHERE id=?',(message_id,)).fetchone()[0]
        answers = [i for i in self.presentation if i['kind']=='answer']
        if self.paused or not answers:
            for item in answers:
                item.update(kind='public_process_text',status='interrupted')
                self._touch(item)
            answers=[self._display('answer')]
        raw=''.join(i['body'] for i in answers)
        trim=len(raw)-len(raw.lstrip()) if raw.strip()==content else 0
        position=0
        for idx,item in enumerate(answers):
            item.update(message_id=message_id,status='completed',answer_start=max(0,min(len(content),position-trim)),
                answer_end=None if idx==len(answers)-1 else max(0,min(len(content),position+len(item['body'])-trim)))
            position+=len(item['body'])
            item['body']=''
            self._touch(item)
        for item in self.presentation:
            if item['status'] in {'generating','running'}:
                item['status']='interrupted' if self.paused else 'unknown'
                self._touch(item)
        self._append(conn,'completed',{'assistant_message_id':message_id,'stop_reason':self.paused},state='completed',final=True)

    def fail(self, error):
        if not self.attempt_id:return
        # The orchestration may already have failed the attempt. Persist pending
        # bytes with the terminal transaction rather than requiring a running lease.
        self._consume_pending()
        for item in self.presentation:
            if item['status'] in {'generating','running'}:
                item['status']='interrupted' if self.stop.is_set() else 'failed'
                self._touch(item)
        public={'code':getattr(error,'code','chat_interrupted'), 'message':getattr(error,'message','回复中断；已保存的草稿与工具记录保留'),
            'detail':getattr(error,'detail',{})}
        conn=connect(self.settings.db_path)
        try:
            with tx(conn):
                row=conn.execute('SELECT state FROM daily_chat_streams WHERE attempt_id=? AND owner_token=?',(self.attempt_id,self.token)).fetchone()
                if row is None or row['state'] in TERMINAL:return
                if self.tool:
                    self.tools[-1]={**self.tool,'status':'interrupted' if self.stop.is_set() else 'failed'}
                # Cover errors outside the legacy orchestration's inner catches.
                from .daily_message_actions import fail_turn
                fail_turn(conn, self.turn_id, public["code"], utcnow_iso())
                conn.execute("UPDATE daily_turn_attempts SET status='failed',error_code=?,finished_at=? WHERE id=? AND status='running'",(public['code'],utcnow_iso(),self.attempt_id))
                conn.execute('UPDATE daily_chat_streams SET error_json=? WHERE attempt_id=?',(json.dumps(public,ensure_ascii=False),self.attempt_id))
                self._append(conn,'failed',public,state='interrupted' if self.stop.is_set() else 'failed',final=True)
        finally:conn.close()


class Manager:
    def __init__(self, settings):
        self.settings=settings
        self.lockfile=open(settings.db_path.parent/'.daily-chat.lock','a+b')
        os.chmod(self.lockfile.name,0o600)
        try:fcntl.flock(self.lockfile,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except OSError:
            self.lockfile.close()
            raise RuntimeError('同一数据库只支持一个聊天API进程；另一个进程仍持有执行权') from None
        self.pool=ThreadPoolExecutor(max_workers=4,thread_name_prefix='daily-chat')
        self.tasks={}
        self.lock=threading.RLock()
        self.closed=False

    def submit(self, conversation_id, content, key, *, streaming, **options):
        identity=(_identity(content,options.get('asset_ids'),options.get('topic_ids')), options.get('quote'), options.get('operation'))
        task_key=(conversation_id,key)
        with self.lock:
            if self.closed:raise ServiceUnavailable('服务正在关闭，请稍后重试')
            old=self.tasks.get(task_key)
            if old and not old['result'].done():
                if old['identity']!=identity:raise Conflict('相同请求标识不能更换内容、附件或主题')
                return old
            if sum(not t['result'].done() for t in self.tasks.values())>=4:
                raise ServiceUnavailable('聊天执行槽位暂满；请稍后用相同请求标识重试')
            accepted=Future();result=Future();writer=Writer(self,accepted,streaming)
            task={'accepted':accepted,'result':result,'writer':writer,'identity':identity,
                  'resume_approval_id': options.get('resume_approval_id')}
            self.tasks[task_key]=task
            self.pool.submit(self._run,task,conversation_id,content,key,options)
            return task

    def _run(self, task, conversation_id, content, key, options):
        from . import daily_turn_run
        writer=task['writer'];context=CURRENT.set(writer)
        try:
            result=asyncio.run(daily_turn_run._send_turn_on_thread(self.settings,conversation_id,content,key,**options))
            if not task['accepted'].done():
                task['accepted'].set_result(lookup(self.settings,conversation_id,turn_id=result['turn']['id']))
            task['result'].set_result(result)
        except BaseException as error:
            try:writer.fail(error)
            except Exception:daily_turn_run.log.exception('聊天流失败状态无法保存；attempt=%s',writer.attempt_id)
            if not task['accepted'].done():task['accepted'].set_exception(error)
            task['result'].set_exception(error)
        finally:
            CURRENT.reset(context)
            with self.lock:
                if self.tasks.get((conversation_id,key)) is task:self.tasks.pop((conversation_id,key),None)

    def cancel(self, conversation_id):
        found=False
        with self.lock:
            for (conv,_),task in self.tasks.items():
                if conv==conversation_id and not task['result'].done():
                    task['writer'].stop.set();found=True
        return found

    def close(self):
        with self.lock:
            self.closed=True
            for task in self.tasks.values():task['writer'].stop.set()
        self.pool.shutdown(wait=True,cancel_futures=False)
        fcntl.flock(self.lockfile,fcntl.LOCK_UN);self.lockfile.close()


def manager(settings):
    key=str(settings.db_path.resolve())
    with _LOCK:
        if key not in _MANAGERS:_MANAGERS[key]=Manager(settings)
        return _MANAGERS[key]


def startup(settings):
    key=str(settings.db_path.resolve())
    with _LOCK:
        if key in _MANAGERS:raise RuntimeError('该数据库已经有活动API生命周期')
        _MANAGERS[key]=Manager(settings)


def shutdown(settings):
    with _LOCK:m=_MANAGERS.pop(str(settings.db_path.resolve()),None)
    if m:m.close()


async def submit(settings, conversation_id, content, key, *, streaming, wait, **options):
    task=manager(settings).submit(conversation_id,content,key,streaming=streaming,**options)
    future=asyncio.wrap_future(task['result' if wait else 'accepted'])
    future.add_done_callback(lambda f: f.exception() if not f.cancelled() else None)
    return await asyncio.shield(future)


def recover_streams(settings):
    conn=connect(settings.db_path)
    try:
        with tx(conn):
            rows=conn.execute("SELECT attempt_id,turn_id,seq FROM daily_chat_streams WHERE state NOT IN ('completed','failed','interrupted')").fetchall()
            for row in rows:
                error={'code':'server_interrupted','message':'服务重启中断了本次回复；草稿与工具记录保留，不会自动重跑','detail':{}}
                conn.execute("UPDATE daily_chat_display_segments SET status='interrupted',updated_at=? WHERE attempt_id=? AND status IN ('generating','running')",(utcnow_iso(),row['attempt_id']))
                conn.execute("UPDATE daily_chat_streams SET state='interrupted',seq=seq+1,error_json=?,updated_at=? WHERE attempt_id=?",(json.dumps(error,ensure_ascii=False),utcnow_iso(),row['attempt_id']))
                conn.execute("INSERT INTO daily_chat_stream_events(attempt_id,seq,type,payload_json,created_at) VALUES(?,?,'failed',?,?)",(row['attempt_id'],row['seq']+1,json.dumps(error,ensure_ascii=False),utcnow_iso()))
    finally:conn.close()
