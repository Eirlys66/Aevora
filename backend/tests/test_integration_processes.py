"""RS-O03: real loopback API/Worker processes; synthetic instance/provider only.

No replacement Worker loop or in-process model patch is used. Provider gates make
lease loss deterministic while the production worker is blocked in HTTP.
"""
from contextlib import closing
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import socket
import signal
import subprocess
import sys
import threading
import time

import httpx
import pytest

from app.db import connect, tx
from app.services import daily_recall_index as index, worker_heartbeat
from cleanup_fixtures import seed_atomic
from memory_fixtures import _seed_turns

BACKEND = Path(__file__).parents[1]


def eventually(check, timeout=25):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = check()
        if value:
            return value
        time.sleep(.05)
    raise AssertionError(f"condition not reached: {check}")


class Instance:
    def __init__(self, settings, root):
        self.settings = replace(settings, root=root, db_path=root/'data/aevora.db',
            projects_dir=root/'projects', artifacts_dir=root/'artifacts',
            daily_media_dir=root/'media', frontend_dist=root/'no-frontend')
        self.processes = []
        self.evidence = []
        self.calls = []
        self.gate = threading.Event()
        self.entered = threading.Event()
        self.block_embedding = False
        self.fail_embedding = False
        self.expire_distill = False
        instance = self

        class Provider(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_GET(self):
                self.reply({'data':[{'id':name,'context_window':256000}
                    for name in ('acceptance-embedding','acceptance-atomic')]})

            def reply(self, body, status=200):
                raw = json.dumps(body).encode()
                self.send_response(status)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
                instance.calls.append(body)
                if body['model'] == 'acceptance-embedding':
                    if instance.block_embedding:
                        instance.block_embedding = False
                        instance.entered.set()
                        if not instance.gate.wait(30):
                            self.reply({'error':'gate timed out'},500)
                            return
                        if instance.fail_embedding:
                            self.reply({'error':'synthetic upstream failure'},503)
                            return
                    self.reply({'data':[{'index':i,'embedding':[1.,0.,0.]}
                        for i,_ in enumerate(body['input'])]})
                else:
                    assert body['model'] == 'acceptance-atomic'
                    source = json.loads(body['messages'][1]['content'])['messages'][0]
                    if instance.expire_distill:
                        with closing(connect(instance.settings.db_path)) as conn, tx(conn):
                            conn.execute("UPDATE daily_conversations SET distill_expires_at='2000-01-01T00:00:00Z' WHERE distill_status='running'")
                    content = json.dumps({'items':[{'domain':'life','content':'进程验收的合成原子记忆。',
                        'sources':[{'kind':source['role'],'message_id':source['message_id']}],
                        'event_date_precision':'unknown','epistemic_status':'reported'}]})
                    self.reply({'choices':[{'message':{'content':content},'finish_reason':'stop'}]})

        self.provider = ThreadingHTTPServer(('127.0.0.1',0),Provider)
        self.provider.daemon_threads = True
        self.thread = threading.Thread(target=self.provider.serve_forever,daemon=True)
        self.thread.start()
        # Allowlist the environment; do not inherit service credentials/config.
        self.env = {key:os.environ[key] for key in ('PATH','LANG','LC_ALL') if key in os.environ}
        self.env.update(AEVORA_ROOT=str(root), AEVORA_DB_PATH=str(self.settings.db_path),
            AEVORA_PROJECTS_DIR=str(self.settings.projects_dir),
            AEVORA_ARTIFACTS_DIR=str(self.settings.artifacts_dir),
            AEVORA_DAILY_MEDIA_DIR=str(self.settings.daily_media_dir),
            AEVORA_FRONTEND_DIST=str(self.settings.frontend_dist),
            AEVORA_API_TOKEN='synthetic-process-acceptance', AEVORA_EXEC_ENABLED='0',
            AEVORA_SANDBOX_EXECUTOR_ENABLED='0', AEVORA_RECALL_INDEX='1',
            AEVORA_RECALL_INDEX_INTERVAL='1', AEVORA_DISTILL_IDLE='1',
            AEVORA_DISTILL_IDLE_SCAN_SECONDS='5', AEVORA_COGNITION_REVIEW='0',
            AEVORA_NIGHTLY_CONSOLIDATION='0', PYTHONDONTWRITEBYTECODE='1')
        with socket.socket() as sock:
            sock.bind(('127.0.0.1',0))
            self.port = sock.getsockname()[1]
        self.api = httpx.Client(base_url=f'http://127.0.0.1:{self.port}',
            headers={'Authorization':'Bearer synthetic-process-acceptance'},timeout=30)

    def start(self, label, args):
        log = open(self.settings.root/f'{label}-{len(self.processes)}.log','w')
        process = subprocess.Popen([sys.executable,*args],cwd=BACKEND,env=self.env,
            stdin=subprocess.DEVNULL,stdout=log,stderr=subprocess.STDOUT)
        self.processes.append((process,log))
        self.evidence.append({'label':label,'pid':process.pid,'args':args})
        return process

    def start_api(self):
        process = self.start('api',['-m','uvicorn','app.main:app','--host','127.0.0.1',
            '--port',str(self.port),'--log-level','warning'])
        def ready():
            assert process.poll() is None, 'test API exited during startup'
            try:
                return self.api.get('/api/access').status_code == 200
            except httpx.TransportError:
                return False
        eventually(ready)
        return process

    def worker(self, once=False):
        return self.start('worker',['-m','worker.main','--log-level','WARNING',
            *(['--index-once'] if once else ['--poll-seconds','0.1'])])

    def stop(self, process, *, api=False):
        process.terminate()
        # Uvicorn re-raises captured signals after its lifespan has shut down.
        assert process.wait(timeout=20) in ((0, -signal.SIGTERM) if api else (0,))
        self.evidence.append({'pid':process.pid,'exit':process.returncode,'signal':'SIGTERM'})

    def wait(self, process):
        assert process.wait(timeout=25) == 0
        self.evidence.append({'pid':process.pid,'exit':process.returncode})

    def sql(self, sql, args=()):
        with closing(connect(self.settings.db_path)) as conn:
            return [dict(row) for row in conn.execute(sql,args)]

    def configure(self, role, model):
        response = self.api.put(f'/api/daily/model-profiles/{role}',json={
            'base_url':f'http://127.0.0.1:{self.provider.server_port}/v1','model':model,
            'max_input_tokens':120000,'hard_input_tokens':180000})
        assert response.status_code == 200, response.text

    def close(self):
        self.gate.set()
        for process,log in reversed(self.processes):
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=20)
                except subprocess.TimeoutExpired:
                    process.kill(); process.wait(timeout=5)
            log.close()
        (self.settings.root/'process-evidence.json').write_text(json.dumps({
            'processes':self.evidence,'returncodes':[p.returncode for p,_ in self.processes],
            'models':[body['model'] for body in self.calls]},indent=2))
        self.api.close()
        self.provider.shutdown(); self.provider.server_close(); self.thread.join(timeout=5)


@pytest.fixture
def instance(settings, tmp_path):
    run = Instance(settings,tmp_path)
    try:
        run.start_api()
        yield run
    finally:
        run.close()


def test_api_worker_stop_restart_and_atomic_staged_recovery(instance):
    run = instance
    run.configure('memory_processing','acceptance-atomic')
    persona = run.api.post('/api/daily/personas',json={'label':'进程验收人格'}).json()['id']
    conversation = run.api.post('/api/daily/conversations',json={'persona_id':persona}).json()['id']
    _seed_turns(run.settings,conversation,3)
    response = run.api.patch(f'/api/daily/conversations/{conversation}',json={'distill_mode':'manual'})
    assert response.status_code == 200
    run.expire_distill = True
    response = run.api.post(f'/api/daily/conversations/{conversation}/distillations',json={'intent':'manual'})
    assert response.status_code == 409, response.text
    staged = run.sql('SELECT * FROM daily_distillations')[0]
    assert staged['status'] == 'staged' and staged['staged_items_json']
    assert run.sql('SELECT * FROM daily_atomic_memories') == []
    assert len(run.calls) == 1
    run.expire_distill = False
    response = run.api.patch(f'/api/daily/conversations/{conversation}',json={
        'distill_mode':'idle','distill_idle_minutes':10,'distill_idle_min_messages':5})
    assert response.status_code == 200, response.text
    with closing(connect(run.settings.db_path)) as conn, tx(conn):
        conn.execute("UPDATE daily_conversations SET distill_idle_anchor_at='2000-01-01T00:00:00Z' WHERE id=?",(conversation,))
    worker = run.worker()
    eventually(lambda: run.sql("SELECT * FROM daily_distillations WHERE status='succeeded'"))
    eventually(lambda: run.sql("SELECT * FROM daily_recall_index_jobs WHERE status='succeeded'"))
    assert run.sql('SELECT id FROM daily_distillations') == [{'id':staged['id']}]
    assert len(run.sql('SELECT * FROM daily_atomic_memories')) == 1
    assert len(run.calls) == 1, 'staged output was regenerated'
    run.stop(worker)
    assert not worker_heartbeat.read(run.settings)['running']
    # Queue new real work while stopped: API remains live, Worker cannot consume.
    case = seed_atomic(run.api,run.settings,persona=persona,content='重启后才处理的独立索引。')
    with closing(connect(run.settings.db_path)) as conn, tx(conn):
        job = index.enqueue_for_atomic_memory(conn,run.settings,case['atomic']['id'])
    assert run.api.get(f'/api/daily/conversations/{conversation}/messages').status_code == 200
    assert run.sql('SELECT status FROM daily_recall_index_jobs WHERE id=?',(job,))[0]['status'] == 'pending'
    restarted = run.worker()
    assert restarted.pid != worker.pid
    eventually(lambda: run.sql("SELECT * FROM daily_recall_index_jobs WHERE id=? AND status='succeeded'",(job,)))
    assert run.sql('SELECT * FROM daily_recall_passages WHERE entity_id=?',(case['atomic']['id'],))
    assert len(run.calls) == 1
    run.stop(restarted)
    api = run.processes[0][0]
    run.stop(api, api=True)
    restarted_api = run.start_api()
    assert restarted_api.pid != api.pid
    assert run.api.get(f'/api/daily/conversations/{conversation}/messages').status_code == 200
    assert len(run.calls) == 1
    # v133 disallows legacy T1, rather than recovering a fabricated old row.
    import sqlite3
    with pytest.raises(sqlite3.IntegrityError), closing(connect(run.settings.db_path)) as conn:
        conn.execute("UPDATE daily_distillations SET output_kind='legacy_t1' WHERE id=?",(staged['id'],))
    assert run.sql('SELECT output_kind FROM daily_distillations WHERE id=?',(staged['id'],)) == [{'output_kind':'atomic'}]


@pytest.mark.parametrize('takeover',[False,True],ids=['expired','replacement'])
@pytest.mark.parametrize('late_error',[False,True],ids=['publish','retry'])
def test_late_real_worker_cannot_publish_retry_or_clear_new_index(instance,takeover,late_error):
    run = instance
    run.configure('embedding','acceptance-embedding')
    case = seed_atomic(run.api,run.settings,content='只有新租约持有者能发布的合成索引。')
    with closing(connect(run.settings.db_path)) as conn, tx(conn):
        job = index.enqueue_for_atomic_memory(conn,run.settings,case['atomic']['id'])
    run.block_embedding = True
    run.fail_embedding = late_error
    old = run.worker(once=True)
    assert run.entered.wait(20), 'real Worker did not reach synthetic HTTP provider'
    claimed = run.sql('SELECT * FROM daily_recall_index_jobs WHERE id=?',(job,))[0]
    token = claimed['lease_token']
    with closing(connect(run.settings.db_path)) as conn, tx(conn):
        conn.execute("UPDATE daily_recall_index_jobs SET lease_until='2000-01-01T00:00:00Z' WHERE id=?",(job,))
    if takeover:
        replacement = run.worker(once=True)
        run.wait(replacement)
        assert run.sql('SELECT status FROM daily_recall_index_jobs WHERE id=?',(job,))[0]['status'] == 'succeeded'
        assert run.sql('SELECT * FROM daily_recall_fts WHERE entity_id=?',(case['atomic']['id'],))
    before = {table:run.sql(f'SELECT * FROM {table}') for table in (
        'daily_recall_index_jobs','daily_recall_passages','daily_recall_fts','daily_recall_passage_embeddings')}
    run.gate.set()
    run.wait(old)
    assert before == {table:run.sql(f'SELECT * FROM {table}') for table in before}
    # Exercise the cleanup/requeue entry points from another late process too.
    # In particular drop_revision must not delete the replacement's FTS rows.
    stale = run.settings.root/'stale-job.json'
    stale.write_text(json.dumps({**claimed,'_token':token}))
    probe = run.start('stale-lease-probe',['-c', '''
import json,sys
from app.config import get_settings
from app.services import daily_recall_index as index
s=get_settings();job=json.load(open(sys.argv[1]));token=job['_token']
assert index._finish(s,job['id'],token,'superseded','late',drop_revision=job['target_revision_id']) == 'lost'
assert index._defer(s,job['id'],token,job['attempts'],RuntimeError('late')) == 'lost'
assert index._requeue_model_changed(s,job,'replacement-model') == 'lost'
''',str(stale)])
    run.wait(probe)
    assert before == {table:run.sql(f'SELECT * FROM {table}') for table in before}
    if takeover:
        assert before['daily_recall_index_jobs'][0]['lease_token'] != token
