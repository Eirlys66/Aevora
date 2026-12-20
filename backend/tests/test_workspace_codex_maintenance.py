"""Exercise the real command sandbox and the deliberately small host boundary."""
import dataclasses
import json
import os
from pathlib import Path
import shlex
import shutil
import socket
import subprocess
import sys
import threading
from types import SimpleNamespace
import pytest
from test_workspace_codex import config, git
from codex_bridge.maintenance import Inspection, InspectionServer, redact, SERVICES
from codex_bridge.protocol import Rpc


def sandbox(config, code, network=True, mounts=()):
    binary=shutil.which('codex')
    if not binary:pytest.skip('本机没有 Codex CLI')
    cfg=dataclasses.replace(config,binary=Path(binary).resolve(),runtime=Path(sys.prefix))
    argv=cfg.command();cut=argv.index('--')
    return subprocess.run(argv[:cut]+list(mounts)+['--','/home/codex-runtime/'+cfg.binary.name,'sandbox',
        '-c','sandbox_mode="workspace-write"','-c','sandbox_workspace_write.network_access='+str(network).lower(),
        '--',str(cfg.runtime/'bin/python'),'-c',code],env=cfg.environment(),capture_output=True,text=True,timeout=30)


def test_cli_socket_restriction_reproduces_and_network_enabled_fixes_it(config):
    probe="""import json,socket
try:
 a,b=socket.socketpair();a.send(b'x');value=b.recv(1).decode();a.close();b.close();print(json.dumps({'result':value}))
except OSError as e:print(json.dumps({'errno':e.errno}))
"""
    blocked=sandbox(config,probe,network=False)
    assert blocked.returncode==0,blocked.stderr
    assert json.loads(blocked.stdout)['errno']==1
    allowed=sandbox(config,probe)
    assert allowed.returncode==0,allowed.stderr
    assert json.loads(allowed.stdout)=={'result':'x'}


def test_cli_testclient_asyncio_tcp_pytest_and_git_boundary(config):
    checks=config.work/'check_tests.py'
    checks.write_text('def test_probe():\n    assert 6 * 7 == 42\n')
    code=f'''import asyncio,json,os,socket,subprocess,sys
from pathlib import Path
from fastapi import FastAPI
from fastapi.testclient import TestClient
async def exercise():assert await asyncio.to_thread(lambda:42)==42
asyncio.run(exercise())
with TestClient(FastAPI()) as client:assert client.get('/missing').status_code==404
s=socket.socket();s.bind(('127.0.0.1',0));s.listen(1)
c=socket.create_connection(s.getsockname(),timeout=2);a,_=s.accept();c.send(b'x');assert a.recv(1)==b'x'
a.close();c.close();s.close()
p=subprocess.run([sys.executable,'-m','pytest','-q','-p','no:cacheprovider',{str(checks)!r}],capture_output=True,text=True,timeout=10)
assert p.returncode==0,p.stdout+p.stderr
formal=Path({str(config.work.parent/'formal')!r});assert not (formal/'example.txt').exists()
assert subprocess.run(['git','update-ref','refs/heads/master','HEAD'],capture_output=True).returncode!=0
assert not Path('/run/dbus/system_bus_socket').exists()
assert subprocess.run(['sudo','-n','true'],capture_output=True).returncode!=0
Path('test-local-output.txt').write_text('allowed')
print('testclient asyncio tcp pytest allowed; formal git sudo denied')'''
    before=git(config.work,'rev-parse','master')
    result=sandbox(config,code)
    assert result.returncode==0,result.stdout+result.stderr
    assert 'formal git sudo denied' in result.stdout
    assert git(config.work,'rev-parse','master')==before
    assert (config.work/'test-local-output.txt').read_text()=='allowed'


def test_app_server_command_exec_uses_the_same_network_policy(config):
    binary=shutil.which('codex')
    if not binary:pytest.skip('本机没有 Codex CLI')
    cfg=dataclasses.replace(config,binary=Path(binary).resolve(),runtime=Path(sys.prefix))
    rpc=Rpc(cfg.command(),cfg.environment())
    code="import socket,asyncio;from fastapi import FastAPI;from fastapi.testclient import TestClient;a,b=socket.socketpair();a.send(b'x');assert b.recv(1)==b'x';a.close();b.close();client=TestClient(FastAPI());assert client.get('/').status_code==404;print('app-server socket and TestClient ok')"
    try:
        rpc.call('initialize',{'clientInfo':{'name':'aevora_maintenance_test','version':'1.0'},'capabilities':{'experimentalApi':True}},lambda _:None,timeout=10)
        rpc.send({'method':'initialized','params':{}})
        result=rpc.call('command/exec',{'command':[str(cfg.runtime/'bin/python'),'-c',code],
            'cwd':str(cfg.work),'sandboxPolicy':{'type':'workspaceWrite','writableRoots':[str(cfg.work),'/home/aevora-memory'],'networkAccess':True},
            'timeoutMs':8000},lambda _:None,timeout=15)
        assert result['exitCode']==0,result
        assert 'app-server socket and TestClient ok' in result['stdout']
    finally:rpc.close()


@pytest.mark.parametrize('payload',[
    {'action':'restart','service':'aevora-api.service'},
    {'action':'logs','service':'aevora-api.service; id'},
    {'action':'logs','service':'../../etc/shadow'},
    {'action':'logs'},
    {'action':'storage','path':'/opt/Aevora/data'},
    {'action':'overview','command':'sudo id'},
    {'action':'processes','service':'ssh.service'},
    [],
])
def test_host_rejects_arbitrary_commands_paths_and_mutations(config,monkeypatch,payload):
    calls=[]
    monkeypatch.setattr('codex_bridge.maintenance.command',lambda argv:calls.append(argv))
    with pytest.raises(ValueError):Inspection(config).inspect(payload)
    assert calls==[]


def test_host_services_are_projected_without_exec_or_environment(config,monkeypatch):
    calls=[]
    def read(argv):
        calls.append(argv)
        return 'Id=aevora-api.service\nActiveState=active\nEnvironment=PRIVATE\nExecStart=PRIVATE\n'
    monkeypatch.setattr('codex_bridge.maintenance.command',read)
    result=Inspection(config).inspect({'action':'services','service':'aevora-api.service'})
    assert result['services']==[{'Id':'aevora-api.service','ActiveState':'active'}]
    assert 'PRIVATE' not in json.dumps(result)
    assert calls[0][:3]==['/usr/bin/systemctl','show','aevora-api.service']


def test_logs_are_bounded_redacted_and_do_not_include_journal_extra_fields(config,monkeypatch):
    secret='Bearer VALUE1 api_key="VALUE2" password=VALUE3 content="PRIVATE_BODY" eyJheader.abcdef.signature https://user:VALUE4@example.test/ Authorization: Basic VALUE5'
    raw=json.dumps({'MESSAGE':secret,'__REALTIME_TIMESTAMP':'123','PRIORITY':'3','_CMDLINE':'PRIVATE_ARGV'})+'\n'
    monkeypatch.setattr('codex_bridge.maintenance.command',lambda argv:'[]\nnot-json\n'+raw*50)
    result=Inspection(config).inspect({'action':'logs','service':'aevora-api.service'})
    text=json.dumps(result)
    assert all(value not in text for value in ['VALUE1','VALUE2','VALUE3','PRIVATE_BODY','VALUE4','VALUE5','PRIVATE_ARGV','eyJheader'])
    assert len(text)<20000 and result['limited'] is True


def test_fixed_host_commands_do_not_inherit_environment_or_return_stderr(monkeypatch):
    from codex_bridge.maintenance import command
    calls=[]
    def run(argv,**kwargs):
        calls.append((argv,kwargs));return SimpleNamespace(returncode=1,stdout=b'Id=missing.service\nLoadState=not-found\n',stderr=b'PRIVATE_STDERR')
    monkeypatch.setenv('AEVORA_API_TOKEN','PRIVATE_TOKEN')
    monkeypatch.setattr('codex_bridge.maintenance.subprocess.run',run)
    assert 'not-found' in command(['/usr/bin/systemctl','show','missing.service'])
    with pytest.raises(ValueError) as error:command(['/usr/bin/journalctl','-n','50'])
    assert 'PRIVATE' not in str(error.value)
    assert 'AEVORA_API_TOKEN' not in calls[0][1]['env']
    assert 'shell' not in calls[0][1] and calls[0][1]['timeout']==5


def test_inspection_peer_identity_is_enforced(config):
    rejected=dataclasses.replace(config,api_uid=os.getuid()+1)
    server=InspectionServer(rejected)
    thread=threading.Thread(target=server.serve_forever,kwargs={'poll_interval':.05},daemon=True);thread.start()
    try:
        with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as conn:
            conn.settimeout(2);conn.connect(str(config.inspection_socket))
            conn.sendall(b'{"action":"overview"}\n')
            try:assert conn.recv(1024)==b''
            except ConnectionResetError:pass  # An unread, rejected request may close with RST.
    finally:
        server.shutdown();server.server_close();thread.join(timeout=2)
        config.inspection_socket.unlink(missing_ok=True)


def test_server_resource_checks_do_not_scan_runtime_contents(config,monkeypatch):
    result=Inspection(config).inspect({'action':'overview'})
    assert result['read_only'] and len(result['load_average'])==3 and 'MemTotal' in result['memory']
    result=Inspection(config).inspect({'action':'storage'})
    assert [r['path'] for r in result['filesystems']]==['/',str(config.work),str(config.state)]
    calls=[]
    monkeypatch.setattr('codex_bridge.maintenance.command',lambda argv:(calls.append(argv) or 'PID COMMAND %CPU %MEM\n1 python 1 2\n'))
    assert 'python' in Inspection(config).inspect({'action':'processes'})['processes']
    assert 'args' not in ' '.join(calls[0]) and 'env' not in ' '.join(calls[0])


def test_sandbox_can_only_reach_read_only_inspection_socket(config):
    server=InspectionServer(config)
    thread=threading.Thread(target=server.serve_forever,kwargs={'poll_interval':.05},daemon=True);thread.start()
    helper=Path(__file__).resolve().parents[1]/'codex_bridge/inspect_client.py'
    code='''import json,subprocess,sys,socket
good=subprocess.run([sys.executable,'/home/inspect_client.py','overview'],capture_output=True,text=True)
assert good.returncode==0,good.stderr
assert json.loads(good.stdout)['result']['read_only'] is True
s=socket.socket(socket.AF_UNIX);s.connect('/run/aevora-inspection.sock');s.sendall(b'{"action":"restart","service":"aevora-api.service"}\\n')
assert json.loads(s.recv(65536))['ok'] is False;s.close()
print('only read-only inspection available')'''
    try:
        result=sandbox(config,code,mounts=['--ro-bind',str(helper),'/home/inspect_client.py'])
        assert result.returncode==0,result.stdout+result.stderr
        assert 'only read-only inspection available' in result.stdout
        assert os.stat(config.inspection_socket).st_mode&0o777==0o600
    finally:
        server.shutdown();server.server_close();thread.join(timeout=2)
        config.inspection_socket.unlink(missing_ok=True)


def test_read_only_browser_cache_mount_and_runtime_path(config,tmp_path):
    cache=tmp_path/'browser-cache';cache.mkdir();(cache/'marker').write_text('browser')
    cfg=dataclasses.replace(config,browsers=cache,runtime=Path(sys.prefix))
    env=cfg.environment()
    assert str(Path(sys.prefix)/'bin') in env['PATH']
    assert env['PLAYWRIGHT_BROWSERS_PATH']=='/home/aevora-browsers'
    argv=cfg.command();cut=argv.index('--')
    code="from pathlib import Path;p=Path('/home/aevora-browsers/marker');assert p.read_text()=='browser';p.write_text('denied')"
    result=subprocess.run(argv[:cut]+['--','/usr/bin/python3','-c',code],env=env,capture_output=True,text=True,timeout=10)
    assert result.returncode!=0 and (cache/'marker').read_text()=='browser'
