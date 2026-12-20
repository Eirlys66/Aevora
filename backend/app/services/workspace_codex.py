"""Aevora only forwards fixed operations to a separately isolated Codex service."""
from __future__ import annotations
import hashlib
import json
import socket
from ..errors import Conflict, ServiceUnavailable
from .common import db, load_task


def call(settings, op, *, task_id=None, **fields):
    path=settings.codex_socket
    if not path:
        raise ServiceUnavailable('Codex 工作区尚未连接；需要先配置独立 Codex 服务。')
    request={'op':op}
    if task_id:
        with db(settings) as conn:
            task=load_task(conn,task_id)
            if op=='start':
                request['task_context']={key:str(task[key] or '')[:2500] for key in ('title','goal','done_criteria')}
        namespace=hashlib.sha256(str(settings.db_path).encode()).hexdigest()[:20]
        request['task']=namespace+':'+task_id
    request.update(fields)
    try:
        with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as conn:
            conn.settimeout(8);conn.connect(path)
            conn.sendall((json.dumps(request,ensure_ascii=False)+'\n').encode())
            with conn.makefile('rb') as stream:
                line=stream.readline(2*1024*1024+1)
                if len(line)>2*1024*1024: raise ValueError('oversize')
                response=json.loads(line)
    except (OSError,ValueError):
        raise ServiceUnavailable('Codex 服务未连接，请检查工作区连接配置。') from None
    if not response.get('ok'):
        error=Conflict if response.get('code')=='conflict' else ServiceUnavailable
        raise error(response.get('error','Codex 暂不可用'))
    return response['result']
