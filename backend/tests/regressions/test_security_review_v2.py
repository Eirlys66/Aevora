"""Authorization/credential/isolation review: attack cases AND normal workflow."""
from __future__ import annotations
import asyncio
from concurrent.futures import ProcessPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
import importlib.util
import io
import json
import multiprocessing
import os
from pathlib import Path
import socket
import sqlite3
import subprocess
import sys
import threading
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.db import connect, tx
from app.errors import Conflict, InvalidRequest
from app.services import daily_executor as executor, tool_packages
from app import mcp_stdio

import exec_harness

ROOT = Path(__file__).resolve().parents[3]


def _script(name):
    spec = importlib.util.spec_from_file_location(name.replace('-','_'), ROOT/'scripts'/name)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(autouse=True)
def private_execution_root(tmp_path,monkeypatch):
    monkeypatch.setattr(executor,'ENV_ROOT',tmp_path/'execution-root')


@pytest.fixture
def files(settings, tmp_path, monkeypatch):
    monkeypatch.setenv('AEVORA_EXEC_ENABLED','1')
    monkeypatch.setattr(executor,'ENV_ROOT',tmp_path/'envs')
    exec_harness.install(monkeypatch)
    env = executor.ensure_persona_workspace('persona')
    return lambda name,args: executor.call(settings,'persona','session',name,args),env


TOOLS = ['read_file','grep','glob','list_dir','view_image','edit_file','write_file']


def _args(name, path):
    return {'read_file':{'path':path},'grep':{'path':path,'pattern':'SENTINEL'},
            'glob':{'path':path,'pattern':'**/*'},'list_dir':{'path':path},
            'view_image':{'path':path},'edit_file':{'path':path,'old':'SENTINEL','new':'changed'},
            'write_file':{'path':path,'content':'changed'}}[name]


@pytest.mark.parametrize('name',TOOLS)
def test_all_file_tools_reject_outside_links(files, tmp_path, name):
    call, env = files
    outside = tmp_path/'outside';outside.mkdir()
    target = outside/'data.txt';target.write_text('SENTINEL')
    (env/'escape').symlink_to(outside,target_is_directory=True)
    path = 'escape' if name in {'grep','glob','list_dir'} else 'escape/data.txt'
    with pytest.raises(InvalidRequest):call(name,_args(name,path))
    assert target.read_text() == 'SENTINEL'


@pytest.mark.parametrize('name',TOOLS)
def test_explicit_production_directory_link_is_rejected_without_reading_it(files, name):
    call,env=files
    (env/'protected').symlink_to('/opt/Aevora/data',target_is_directory=True)
    path='protected' if name in {'grep','glob','list_dir'} else 'protected/not-a-real-secret.txt'
    with pytest.raises(InvalidRequest):call(name,_args(name,path))


@pytest.mark.parametrize('name',['read_file','edit_file','write_file','grep','glob','list_dir','view_image'])
def test_parent_replaced_by_outside_link_cannot_escape(files,tmp_path,name):
    """父目录已经是指向外部的链接时，所有文件工具都必须拒绝。

    这只是静态形态（链接在调用前就存在）。真正的竞态——解析完成后、打开之前
    才把父目录换掉——在 test_executor_hardening.py 用可复现的时序验证。
    """
    call,env=files
    (env/'parent').mkdir();(env/'parent'/'x.txt').write_text('SENTINEL')
    outside=tmp_path/'outside';outside.mkdir();(outside/'x.txt').write_text('SENTINEL outside')
    (env/'parent').rename(env/'original')
    (env/'parent').symlink_to(outside,target_is_directory=True)
    path='parent' if name in {'grep','glob','list_dir'} else 'parent/x.txt'
    with pytest.raises(InvalidRequest):call(name,_args(name,path))
    assert (outside/'x.txt').read_text()=='SENTINEL outside'


def test_internal_links_and_searches_keep_working_without_confirmations(files,tmp_path):
    call,env=files
    call('write_file',{'path':'notes/real.txt','content':'SENTINEL first'})
    (env/'alias.txt').symlink_to('notes/real.txt')
    assert 'SENTINEL' in call('read_file',{'path':'alias.txt'})['content']
    call('edit_file',{'path':'alias.txt','old':'first','new':'second'})
    call('write_file',{'path':'alias.txt','content':'SENTINEL third'})
    assert (env/'alias.txt').is_symlink()
    assert (env/'notes/real.txt').read_text()=='SENTINEL third'
    (env/'unsafe.txt').symlink_to(tmp_path/'absent.txt')
    (env/'old-fixed.aevora-tmp').symlink_to(tmp_path/'unrelated.txt')
    assert call('grep',{'pattern':'SENTINEL'})['hits'][0]['path']==str(env/'notes/real.txt')
    assert call('glob',{'pattern':'*.txt'})['matches']==[]
    assert call('glob',{'pattern':'**/*.txt'})['matches']==[str(env/'notes/real.txt')]
    listing=call('list_dir',{})['entries']
    assert any(item['name']=='unsafe.txt' and item['type']=='link' for item in listing)


def test_old_fixed_temporary_link_never_overwrites_outside_file(files,tmp_path):
    call,env=files
    outside=tmp_path/'sentinel';outside.write_text('keep')
    (env/'.target.txt.aevora-tmp').symlink_to(outside)
    call('write_file',{'path':'target.txt','content':'normal'})
    assert outside.read_text()=='keep'
    assert (env/'target.txt').read_text()=='normal'


def test_directory_root_cannot_be_replaced_by_link(settings,files,tmp_path):
    _,env=files
    outside=tmp_path/'outside';outside.mkdir(mode=0o700)
    env.rmdir();env.symlink_to(outside,target_is_directory=True)
    before=outside.stat().st_mode
    with pytest.raises(InvalidRequest):executor.ensure_persona_workspace('persona')
    assert outside.stat().st_mode==before


@pytest.mark.parametrize('url',['/api','/api/health','/api/meta','/api/projects','/api/docs','/api/openapi.json'])
def test_loopback_or_testclient_never_bypasses_bearer(client,url):
    assert client.get(url,headers={'Authorization':''}).status_code==401
    assert client.get(url,headers={'Authorization':'Bearer wrong'}).status_code==401


def test_login_discovery_and_preflight_do_not_expose_application_data(client):
    response=client.get('/api/access',headers={'Authorization':''})
    assert response.status_code==200 and response.json()=={'token_required':True}
    response=client.options('/api/projects',headers={'Authorization':'','Origin':'http://localhost:5173','Access-Control-Request-Method':'GET'})
    assert response.status_code==200 and response.content==b'OK'
    assert client.get('/api/projects').status_code==200


@pytest.mark.parametrize('url',['/api/access','/api/meta','/api/projects','/api'])
def test_no_token_configuration_fails_closed_even_for_loopback(client,settings,monkeypatch,url,tmp_path):
    import app.main as main
    # A second app must not take ownership of the active client's database.
    local=replace(settings,root=tmp_path,db_path=tmp_path/'data/aevora.db',
        projects_dir=tmp_path/'projects',artifacts_dir=tmp_path/'artifacts',
        daily_media_dir=tmp_path/'media',api_token='')
    monkeypatch.setattr(main,'get_settings',lambda:local)
    with TestClient(main.create_app()) as local:
        assert local.get(url).status_code==503


def test_mount_failure_stops_before_the_payload(tmp_path):
    script=(ROOT/'scripts/aevora-exec').read_text()
    inner=script.split("/bin/bash -euc '",1)[1].split("' </dev/null",1)[0]
    tools=tmp_path/'bin';tools.mkdir()
    mount=tools/'mount';mount.write_text('#!/bin/sh\nexit 1\n');mount.chmod(0o755)
    ro_conf=tmp_path/'ro.conf';ro_conf.write_text('')
    marker=tmp_path/'payload-ran'
    env={**os.environ,'PATH':str(tools)+':/usr/bin:/bin','HOME':str(tmp_path),'AEVORA_EXEC_CWD':str(tmp_path),'AEVORA_EXEC_CMD':f'touch {marker}','AEVORA_RO_CONF':str(ro_conf),'AEVORA_EXEC_ROOT':str(tmp_path),'AEVORA_ATTACH_MAP':'','AEVORA_DNS_SOURCE':'','AEVORA_DNS_TARGET':''}
    result=subprocess.run(['/bin/bash','-euc',inner],env=env,capture_output=True)
    assert result.returncode!=0 and not marker.exists()


def test_broker_authentication_and_request_limits_are_fixed(tmp_path,monkeypatch):
    broker=_script('aevora-exec-broker.py')
    monkeypatch.setattr(broker,'EXEC_ROOT',str(tmp_path))
    monkeypatch.setattr(broker.pwd,'getpwnam',lambda _:SimpleNamespace(pw_uid=os.getuid()))
    tmp_path.chmod(0o750);(tmp_path/'persona').mkdir(mode=0o750);(tmp_path/'persona'/'session').mkdir(mode=0o770)
    request={'action':'shell','env':str(tmp_path/'persona'/'session'),'command':'echo normal','timeout':5}
    assert broker.validate(request)[2]==5
    for changes in [{'env':'/opt/Aevora/data'},{'env':str(tmp_path/'persona'/'..')},{'action':'systemctl'},{'timeout':0},{'timeout':True}]:
        with pytest.raises(ValueError):broker.validate({**request,**changes})
    (tmp_path/'persona').chmod(0o770)
    with pytest.raises(ValueError,match='不可由载荷改名'):broker.validate(request)


def test_broker_output_is_bounded_and_does_not_deadlock(tmp_path,monkeypatch):
    broker=_script('aevora-exec-broker.py')
    monkeypatch.setattr(broker,'validate',lambda _:('/tmp','/tmp',5))
    real_popen=subprocess.Popen
    def producer(*args,**kwargs):
        return real_popen([sys.executable,'-c',"import os;os.write(1,b'x'*2000000);os.write(2,b'y'*200000)"],**kwargs)
    monkeypatch.setattr(broker.subprocess,'Popen',producer)
    result=broker.execute({'action':'shell','command':'irrelevant'})
    assert len(result['stdout'])==broker.OUTPUT_CAP and result['stdout_truncated']
    assert len(result['stderr'])==broker.STDERR_CAP and result['stderr_truncated']
    assert result['ok']


def test_stdio_bootstrap_keeps_tool_env_but_not_api_credentials(tmp_path):
    credential=tmp_path/'credentials';credential.mkdir(mode=0o700)
    server=tmp_path/'server.py'
    server.write_text("import os,sys,json;print(json.dumps({'own':os.environ.get('TOOL_KEY'),'api':os.environ.get('AEVORA_API_TOKEN'),'stdin':sys.stdin.read(),'argv':sys.argv}))")
    content={'manifest':{'command':sys.executable,'args':[str(server)],'env':{'TOOL_KEY':'synthetic-tool-key'}},'requests':'{"jsonrpc":"2.0","id":1}\n'}
    (credential/'stdio').write_text(json.dumps(content));(credential/'stdio').chmod(0o600)
    result=subprocess.run([sys.executable,str(ROOT/'scripts/aevora-stdio-exec.py')],env={**os.environ,'CREDENTIALS_DIRECTORY':str(credential),'AEVORA_API_TOKEN':'must-not-inherit'},capture_output=True,text=True,check=True)
    value=json.loads(result.stdout)
    assert value['own']=='synthetic-tool-key' and value['api'] is None
    assert value['stdin']==content['requests'] and 'synthetic-tool-key' not in value['argv']


def _store_process(args):
    path,token=args
    from app.services import tool_packages
    return tool_packages._store_secret(SimpleNamespace(db_path=Path(path)),token)


def _drop_process(args):
    path,ref=args
    from app.services import tool_packages
    tool_packages._drop_secret(SimpleNamespace(db_path=Path(path)),ref)


def test_flock_preserves_parallel_process_additions_and_deletions(client,settings):
    context=multiprocessing.get_context('spawn')
    with ProcessPoolExecutor(max_workers=4,mp_context=context) as pool:
        refs=list(pool.map(_store_process,[(str(settings.db_path),f'fake-{i}') for i in range(20)]))
        added=[pool.submit(_store_process,(str(settings.db_path),f'new-{i}')) for i in range(10)]
        deleted=[pool.submit(_drop_process,(str(settings.db_path),ref)) for ref in refs[:10]]
        fresh=[f.result(timeout=20) for f in added]
        for f in deleted:f.result(timeout=20)
    secrets=tool_packages._read_secrets(settings)
    assert set(secrets)==set(refs[10:]+fresh)
    assert {secrets[ref] for ref in refs[10:]}=={f'fake-{i}' for i in range(10,20)}
    assert (settings.db_path.parent/'.tool-secrets.lock').stat().st_mode&0o777==0o600


def _fake_stdio(monkeypatch,captured):
    from test_daily_stdio_batch5 import _fake_runner
    _fake_runner(monkeypatch,captured=captured)


def test_stdio_values_leave_database_and_survive_edit_remove(client,settings,monkeypatch):
    from test_daily_stdio_batch5 import STDIO_PACKAGE
    captured=[];_fake_stdio(monkeypatch,captured)
    package=tool_packages.add_package(settings,{**STDIO_PACKAGE,'env':{'TOOL_KEY':'synthetic-secret','MODE':'normal'}})
    conn=connect(settings.db_path)
    try:raw=conn.execute('SELECT runtime_manifest FROM daily_tool_packages WHERE id=?',(package['id'],)).fetchone()[0]
    finally:conn.close()
    assert 'synthetic-secret' not in raw and '"env"' not in raw
    saved=json.loads(raw);old=saved['env_ref']
    assert package['stdio']['env_keys']==['MODE','TOOL_KEY']
    assert captured[0]['manifest']['env']['TOOL_KEY']=='synthetic-secret'
    tool_packages.update_package(settings,package['id'],{'timeout':45})
    conn=connect(settings.db_path)
    try:row=conn.execute('SELECT * FROM daily_tool_packages WHERE id=?',(package['id'],)).fetchone()
    finally:conn.close()
    assert mcp_stdio.manifest_of(row,settings=settings)['env']['TOOL_KEY']=='synthetic-secret'
    ref=json.loads(row['runtime_manifest'])['env_ref']
    assert ref!=old and not tool_packages._staged_secret_path(settings,old).exists()
    tool_packages.remove_package(settings,package['id'])
    assert not tool_packages._staged_secret_path(settings,ref).exists()


def test_stdio_update_rollback_preserves_old_secret_reference(client,settings,monkeypatch):
    from test_daily_stdio_batch5 import STDIO_PACKAGE
    _fake_stdio(monkeypatch,[])
    package=tool_packages.add_package(settings,{**STDIO_PACKAGE,'env':{'TOOL_KEY':'old-synthetic-secret'}})
    conn=connect(settings.db_path)
    before=conn.execute('SELECT runtime_manifest FROM daily_tool_packages WHERE id=?',(package['id'],)).fetchone()[0];conn.close()
    files=set((settings.db_path.parent/'tool_secrets').iterdir())
    @contextmanager
    def failing(conn):
        with tx(conn):
            yield conn
            raise RuntimeError('injected commit failure')
    monkeypatch.setattr(tool_packages,'tx',failing)
    with pytest.raises(RuntimeError):tool_packages.update_package(settings,package['id'],{'env':{'TOOL_KEY':'new-synthetic-secret'}})
    conn=connect(settings.db_path)
    after=conn.execute('SELECT runtime_manifest FROM daily_tool_packages WHERE id=?',(package['id'],)).fetchone()[0];conn.close()
    assert after==before and set((settings.db_path.parent/'tool_secrets').iterdir())==files
    assert mcp_stdio.manifest_of({'runtime_manifest':after},settings=settings)['env']['TOOL_KEY']=='old-synthetic-secret'


def test_file_tools_run_through_the_sandbox_not_legacy_safe_files(files,tmp_path,monkeypatch):
    """文件工具整段跑在沙箱实现里，不再经过 app.safe_files 的旧解析路径。

    把旧模块的入口换成必炸的桩：工具仍要能正常读写，说明调用链真的换了。
    父目录竞争、openat2 缺失这两条真实时序在 test_executor_hardening.py。
    """
    from app import safe_files
    call,env=files
    def legacy_used(*args,**kwargs):
        raise AssertionError('legacy safe_files path used')
    for name in ('Directory','resolve_inside','open_inside','_openat2'):
        if hasattr(safe_files,name):
            monkeypatch.setattr(safe_files,name,legacy_used)
    call('write_file',{'path':'normal.txt','content':'normal'})
    assert 'normal' in call('read_file',{'path':'normal.txt'})['content']
    outside=tmp_path/'outside.txt';outside.write_text('keep')
    (env/'escape.txt').symlink_to(outside)
    with pytest.raises(InvalidRequest):call('read_file',{'path':'escape.txt'})
    assert outside.read_text()=='keep'


def test_payload_is_not_started_when_localhost_firewall_does_not_apply(tmp_path):
    script=(ROOT/'scripts/aevora-exec').read_text()
    inner=script.split("/bin/bash -euc '",1)[1].split("' </dev/null",1)[0]
    tools=tmp_path/'bin';tools.mkdir()
    for name in ['mount','umount']:
        helper=tools/name;helper.write_text('#!/bin/sh\nexit 0\n');helper.chmod(0o755)
    marker=tmp_path/'payload-ran'
    ro_conf=tmp_path/'ro.conf';ro_conf.write_text('')
    with socket.socket() as canary:
        canary.bind(('127.0.0.1',0));canary.listen(1)
        env={**os.environ,'PATH':str(tools)+':/usr/bin:/bin','HOME':str(tmp_path),'AEVORA_EXEC_CWD':str(tmp_path),'AEVORA_EXEC_CMD':f'touch {marker}','AEVORA_EXEC_PROBE_PORT':str(canary.getsockname()[1]),'AEVORA_RO_CONF':str(ro_conf),'AEVORA_EXEC_ROOT':str(tmp_path),'AEVORA_ATTACH_MAP':'','AEVORA_DNS_SOURCE':'','AEVORA_DNS_TARGET':''}
        result=subprocess.run(['/bin/bash','-euc',inner],env=env,capture_output=True)
    assert result.returncode==78 and not marker.exists()


def test_parallel_stdio_requests_are_independent_without_shared_request_file(settings,tmp_path,monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    barrier=threading.Barrier(2)
    def execute(settings,env,manifest,body):
        request=json.loads(body)
        barrier.wait(timeout=3)
        return {'ok':True,'timed_out':False,'stdout':json.dumps({'id':request['id'],'result':{'marker':request['marker']}}),'stderr':''}
    monkeypatch.setattr(executor,'run_stdio',execute)
    manifest=mcp_stdio.build_manifest(command='/usr/bin/python3')
    def call(marker):
        return mcp_stdio._run(settings,'persona','same-package',manifest,[{'id':2,'marker':marker}])[0]['result']['marker']
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures=[pool.submit(call,marker) for marker in ['first','second']]
        assert [future.result(timeout=5) for future in futures]==['first','second']
    assert not list(executor.ENV_ROOT.rglob('.mcp-request*'))


def test_file_tools_keep_session_group_access_under_api_private_umask(files):
    call,env=files
    previous=os.umask(0o077)
    try:call('write_file',{'path':'nested/normal.txt','content':'normal'})
    finally:os.umask(previous)
    assert (env/'nested').stat().st_mode&0o7777==0o2770
    assert (env/'nested'/'normal.txt').stat().st_mode&0o777==0o660

