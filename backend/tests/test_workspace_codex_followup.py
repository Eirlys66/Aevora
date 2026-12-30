"""Regression coverage for controls, catalog changes and retained history."""
import json
import sqlite3
import sys
import time
import uuid
import pytest
from test_workspace_codex import config, bridge, TASK, start, wait
from codex_bridge.protocol import Rpc
from codex_bridge.server import Bridge
from codex_bridge.store import Store

OTHER='b'*20+':task_'+'2'*24

def eventually(read, predicate):
    until=time.monotonic()+6
    while time.monotonic()<until:
        value=read()
        if predicate(value): return value
        time.sleep(.02)
    pytest.fail('state not reached: '+repr(value))

def running(bridge, ident):
    return eventually(lambda:bridge.store.detail(TASK,ident),lambda r:r['status']=='running' and r['turn'])

def steer(bridge, ident, content='please continue',key='steer-key',task=TASK):
    return bridge.dispatch({'op':'steer','task':task,'run_id':ident,'content':content,'key':key})

def stop(bridge,ident):
    bridge.dispatch({'op':'stop','task':TASK,'run_id':ident});return wait(bridge,ident)

@pytest.mark.parametrize('content',['no-started','early-complete'])
def test_turn_start_reply_is_authoritative_without_started_notification(bridge,content):
    row=wait(bridge,start(bridge,content)['run_id'])
    assert row['status']=='completed' and row['turn']=='turn-test'


def test_steer_ack_idempotency_and_task_ownership(bridge):
    ident=start(bridge,'slow')['run_id'];running(bridge,ident)
    control=steer(bridge,ident)
    result=eventually(lambda:bridge.store.controls(ident),lambda rows:rows[0]['status']=='sent')
    assert result[0]['id']==control['id']
    assert steer(bridge,ident)['id']==control['id']
    assert len(bridge.store.controls(ident))==1
    with pytest.raises(ValueError,match='不一致'):steer(bridge,ident,'different')
    with pytest.raises(ValueError,match='不存在'):steer(bridge,ident,task=OTHER)
    row=stop(bridge,ident)
    assert row['controls'][0]['status']=='sent'
    with pytest.raises(ValueError,match='已结束'):steer(bridge,ident,key='new-steer-key')
    # A lost HTTP acknowledgement can still retrieve the same durable control after completion.
    assert steer(bridge,ident)['id']==control['id']


def test_rejected_or_unacknowledged_steer_never_claims_delivery(bridge):
    ident=start(bridge,'slow')['run_id'];running(bridge,ident)
    steer(bridge,ident,'reject')
    eventually(lambda:bridge.store.controls(ident),lambda rows:rows[0]['status']=='failed')
    steer(bridge,ident,'lost-ack',key='lost-ack-key')
    eventually(lambda:bridge.store.controls(ident),lambda rows:rows[-1]['status']=='sending')
    row=stop(bridge,ident)
    assert [c['status'] for c in row['controls']]==['failed','unknown']
    bridge.store.recover()
    assert [c['status'] for c in bridge.store.detail(TASK,ident)['controls']]==['failed','unknown']


def test_model_switch_only_affects_next_turn_and_default_resets_resume(bridge):
    info=eventually(lambda:bridge.dispatch({'op':'inspect'}),lambda r:r['account_state']=='connected')
    assert info['logged_in'] and [m['id'] for m in info['models']]==['qa-a','qa-b']
    with pytest.raises(ValueError,match='不在当前'):bridge.dispatch({'op':'select_model','model':'made-up'})
    bridge.dispatch({'op':'select_model','model':'qa-b'})
    ident=start(bridge,'slow')['run_id'];row=running(bridge,ident)
    assert row['model']==row['actual_model']=='qa-b'
    bridge.dispatch({'op':'select_model','model':'qa-a'})
    assert bridge.store.detail(TASK,ident)['actual_model']=='qa-b'
    stop(bridge,ident)
    row=wait(bridge,start(bridge)['run_id']);assert row['actual_model']=='qa-a'
    bridge.dispatch({'op':'select_model','model':'qa-b'})
    assert wait(bridge,start(bridge)['run_id'])['actual_model']=='qa-b'
    bridge.dispatch({'op':'select_model','model':''})
    row=wait(bridge,start(bridge)['run_id'])
    assert row['model']=='' and row['actual_model']=='qa-a'
    assert Store(bridge.config.state/'control').option('model','missing')==''


def test_quota_error_is_useful_but_never_exposes_protocol_details(bridge,caplog):
    row=wait(bridge,start(bridge,'quota')['run_id'])
    assert row['status']=='failed' and row['error_code']=='quota' and '额度' in row['error']
    assert 'SECRET_TOKEN' not in json.dumps(row) and 'SECRET_TOKEN' not in caplog.text
    assert row['phase']=='finished' and row['activity']


def test_pagination_preserves_all_rounds_and_older_tool_details(config):
    store=Store(config.state/'control')
    for n in range(47):
        store.reserve(TASK,'key-'+str(n),'round '+str(n),'run-'+str(n))
        store.update('run-'+str(n),status='completed',items=[{'id':'answer','type':'agentMessage','text':'answer'},
            {'id':'cmd','type':'commandExecution','text':'output','command':'pytest'}])
    cursor=None;ids=[]
    for expected in (20,20,7):
        page=store.history(TASK,cursor)
        assert len(page['runs'])==expected
        ids.extend(r['id'] for r in page['runs']);cursor=page['next_before']
    assert cursor is None and len(set(ids))==47
    assert store.detail(TASK,'run-0')['items'][1]['command']=='pytest'
    assert store.history(TASK)['runs'][0]['has_process']
    assert not store.history(TASK)['runs'][0]['detail_loaded']
    with pytest.raises(ValueError,match='不存在'):store.detail(OTHER,'run-0')
    with pytest.raises(ValueError,match='游标'):store.history(OTHER,'run-20')


def test_v1_private_history_migrates_without_changing_main_schema_or_old_records(config):
    root=config.state/'control';root.mkdir(exist_ok=True)
    path=root/'workspace.sqlite3'
    with sqlite3.connect(path) as db:
        db.executescript("""
        CREATE TABLE sessions(task TEXT PRIMARY KEY,thread TEXT,updated TEXT NOT NULL);
        CREATE TABLE runs(id TEXT PRIMARY KEY,task TEXT NOT NULL,key TEXT NOT NULL,content TEXT NOT NULL,status TEXT NOT NULL,turn TEXT,items TEXT NOT NULL DEFAULT '[]',error TEXT NOT NULL DEFAULT '',created TEXT NOT NULL,updated TEXT NOT NULL,UNIQUE(task,key));
        PRAGMA user_version=1;
        """)
        db.execute('INSERT INTO runs VALUES(?,?,?,?,?,?,?,?,?,?)',('old',TASK,'original','retain me','completed','turn-old','[]','','2026-11-01','2026-11-01'))
    store=Store(root);assert store.detail(TASK,'old')['content']=='retain me'
    with store.db() as db:assert db.execute('PRAGMA user_version').fetchone()[0]==3
    assert Store(root).detail(TASK,'old')['turn']=='turn-old'


def test_recovery_keeps_unknown_control_without_resending(config):
    store=Store(config.state/'control');store.reserve(TASK,'recover-key','slow','run')
    store.update('run',status='running',turn='old-turn')
    c=store.control(TASK,'run','control-key','do something')
    store.control_status(c['id'],'sending');store.recover()
    assert store.detail(TASK,'run')['status']=='interrupted'
    assert store.controls('run')[0]['status']=='unknown'


def test_exited_child_reports_send_failure_and_closes_all_pipes():
    rpc = Rpc([sys.executable, "-c", "pass"], {"PATH": "/usr/bin:/bin"})
    try:
        rpc.proc.wait(timeout=5)
        with pytest.raises(BrokenPipeError):
            rpc.send({"id": 1})
    finally:
        rpc.close()
    assert all(pipe.closed for pipe in (rpc.proc.stdin, rpc.proc.stdout, rpc.proc.stderr))


def test_stderr_drained_bounded_and_auth_diagnostic_redacted(config,tmp_path,caplog):
    script=tmp_path/'failed.py';script.write_text("import sys\nsys.stderr.write('x'*30000+' unauthorized SECRET_TOKEN')\nsys.stderr.flush()\n")
    value=Bridge(config,lambda argv,env:Rpc([sys.executable,str(script)],{'PATH':'/usr/bin:/bin'}))
    try:
        row=wait(value,start(value)['run_id'])
        assert row['status']=='failed' and row['error_code']=='auth'
        assert 'SECRET_TOKEN' not in json.dumps(row)+caplog.text
    finally:value.shutdown()


@pytest.mark.parametrize('malformed',[False,True])
def test_real_cli_catalog_and_account_do_not_trust_auth_file_existence(config,malformed):
    import dataclasses,shutil
    binary=shutil.which('codex')
    if not binary:pytest.skip('CLI unavailable')
    if malformed: (config.home/'auth.json').write_text('{}')
    value=Bridge(dataclasses.replace(config,binary=__import__('pathlib').Path(binary).resolve()))
    try:
        info=eventually(lambda:value.dispatch({'op':'inspect'}),lambda r:not r['checking'])
        assert not info['logged_in']
        if not malformed:
            assert info['account_state']=='signed_out'
            assert info['models'] and any(m['is_default'] for m in info['models'])
        else:
            assert info['account_state'] in ('unknown','signed_out')
        assert value.store.history(TASK)['runs']==[]
    finally:value.shutdown()


def test_supplement_total_size_is_bounded_for_http_history(config):
    store=Store(config.state/'control');store.reserve(TASK,'bounded-key','request','run')
    store.update('run',status='running',turn='turn')
    for n in range(7): store.control(TASK,'run','key-'+str(n),'x'*16000)
    with pytest.raises(ValueError,match='内容过长'):store.control(TASK,'run','key-next','x'*16000)
    assert len(json.dumps(store.history(TASK)).encode())<1500000


def test_late_stop_cannot_reopen_finished_writer(bridge,monkeypatch):
    import threading
    terminal_written=threading.Event();attempted=threading.Event();original=bridge.store.update
    def update(ident,**fields):
        original(ident,**fields)
        if fields.get('status')=='completed':
            terminal_written.set();assert attempted.wait(2);time.sleep(.1)
    monkeypatch.setattr(bridge.store,'update',update)
    ident=start(bridge)['run_id']
    def late_stop():
        assert terminal_written.wait(3);attempted.set()
        bridge.dispatch({'op':'stop','task':TASK,'run_id':ident})
    stopper=threading.Thread(target=late_stop);stopper.start();stopper.join(timeout=5)
    assert not stopper.is_alive()
    assert bridge.store.detail(TASK,ident)['status']=='completed'
    assert wait(bridge,start(bridge)['run_id'])['status']=='completed'
