"""Read-only host diagnostics behind a small peer-authenticated socket.

No caller-supplied command, path, environment, service mutation or credentials.
"""
from __future__ import annotations
import json
import os
from pathlib import Path
import re
import shutil
import socket
import socketserver
import struct
import subprocess
import threading
from .store import now

AGENT_SOCKET = '/run/aevora-inspection.sock'
SERVICES = ('aevora-api.service', 'aevora-worker.service', 'aevora-codex.service',
            'ssh.service', 'nginx.service', 'tailscaled.service', 'cron.service')
PROPERTIES = ('Id', 'LoadState', 'ActiveState', 'SubState', 'MainPID', 'Result',
              'ExecMainStartTimestamp', 'NRestarts', 'MemoryCurrent')


def redact(text):
    text=re.sub(r'(?i)\b(Bearer|Basic)\s+[^\s\"\'<>]+', r'\1 [redacted]', str(text))
    text=re.sub(r'(?i)((?:access_token|refresh_token|id_token|api[_-]?key|authorization|password|secret|token|cookie|content|prompt|body)[\"\']?\s*[:=]\s*)(?:\"(?:\\.|[^\"\\])*\"|\'(?:\\.|[^\'\\])*\'|[^\s,;]+)', r'\1[redacted]', text)
    text=re.sub(r'\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\b|\bsk-[A-Za-z0-9_-]+', '[redacted]', text)
    text=re.sub(r'(https?://)[^\s/@]+:[^\s/@]+@', r'\1[redacted]@', text)
    return ''.join(c for c in text if c in '\n\t' or ord(c)>=32)[:16000]


def command(argv):
    try:
        result=subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True,
            timeout=5, env={'PATH':'/usr/bin:/bin','LANG':'C.UTF-8','SYSTEMD_PAGER':'cat','SYSTEMD_COLORS':'0'})
    except (OSError, subprocess.TimeoutExpired):
        raise ValueError('服务器检查暂不可用或超时；没有执行修改。') from None
    missing_unit=(argv[:2]==['/usr/bin/systemctl','show'] and result.returncode==1 and result.stdout)
    if result.returncode and not missing_unit:
        raise ValueError('服务器检查无法读取该信息；没有执行修改。')
    return result.stdout[:262144].decode('utf-8', errors='replace')


class Inspection:
    def __init__(self, config): self.config=config

    def inspect(self, request):
        if not isinstance(request,dict) or set(request)-{'action','service'}:
            raise ValueError('只接受固定的只读检查操作。')
        action=request.get('action');service=request.get('service')
        if action not in ('overview','storage','processes','services','logs'):
            raise ValueError('未开放此维护操作。')
        if service is not None and (action not in ('services','logs') or service not in SERVICES):
            raise ValueError('服务不在只读检查范围。')
        result={'action':action,'checked_at':now(),'read_only':True}
        if action=='overview':
            memory={}
            for line in Path('/proc/meminfo').read_text().splitlines():
                key,_,value=line.partition(':')
                if key in ('MemTotal','MemAvailable','SwapTotal','SwapFree'):memory[key]=value.strip()
            result.update(load_average=os.getloadavg(),memory=memory,cpu_count=os.cpu_count())
        elif action=='storage':
            result['filesystems']=[]
            for path in ('/',str(self.config.work),str(self.config.state)):
                used=shutil.disk_usage(path)
                result['filesystems'].append({'path':path,'total':used.total,'used':used.used,'free':used.free})
        elif action=='processes':
            # comm excludes argv/environment, which can carry credentials or private text.
            result['processes']='\n'.join(command(['/usr/bin/ps','-eo','pid,comm,pcpu,pmem','--sort=-pcpu']).splitlines()[:21])
        elif action=='services':
            text=command(['/usr/bin/systemctl','show',*(SERVICES if service is None else (service,)),
                          '--no-pager','--property='+','.join(PROPERTIES)])
            result['services']=[dict(line.split('=',1) for line in block.splitlines() if '=' in line and line.split('=',1)[0] in PROPERTIES)
                                for block in text.strip().split('\n\n')]
        else:
            if service is None:raise ValueError('读取日志需要指定允许的服务。')
            text=command(['/usr/bin/journalctl','--no-pager','-u',service,'-n','50','-o','json'])
            lines=[];budget=14000
            for raw in text.splitlines():
                try:row=json.loads(raw)
                except ValueError:continue
                if not isinstance(row,dict):continue
                message=row.get('MESSAGE','')
                if not isinstance(message,str):continue
                entry={'time':str(row.get('__REALTIME_TIMESTAMP',''))[:24],
                       'priority':str(row.get('PRIORITY',''))[:4],'message':redact(message)[:1000]}
                size=len(json.dumps(entry,ensure_ascii=False))
                if size>budget:break
                budget-=size;lines.append(entry)
            result.update(service=service,logs=lines,limited=True)
        return result


class InspectionServer(socketserver.ThreadingUnixStreamServer):
    daemon_threads=True
    block_on_close=False

    def __init__(self, config):
        self.config=config;self.inspection=Inspection(config)
        self.slots=threading.BoundedSemaphore(2)
        super().__init__(str(config.inspection_socket),InspectionHandler)
        os.chmod(config.inspection_socket,0o600)


class InspectionHandler(socketserver.StreamRequestHandler):
    def handle(self):
        self.connection.settimeout(8)
        _,uid,_=struct.unpack('3i',self.connection.getsockopt(socket.SOL_SOCKET,socket.SO_PEERCRED,12))
        if uid!=self.server.config.api_uid:return
        if not self.server.slots.acquire(blocking=False):
            self.wfile.write(b'{"ok":false,"error":"inspection busy"}\n');return
        try:
            line=self.rfile.readline(1025)
            if len(line)>1024:raise ValueError('检查请求过大。')
            result={'ok':True,'result':self.server.inspection.inspect(json.loads(line))}
        except (ValueError, OSError):result={'ok':False,'error':'只读检查请求无效或信息暂不可用；没有执行修改。'}
        finally:self.server.slots.release()
        self.wfile.write((json.dumps(result,ensure_ascii=False)+'\n').encode())
