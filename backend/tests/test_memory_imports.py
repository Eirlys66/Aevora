"""External memory imports: real isolated files/SQLite, no providers or runtime data."""
from contextlib import closing, contextmanager
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.db import connect
from app.errors import Conflict, InvalidRequest, NotFound, ServiceUnavailable
from app.services import daily_memory_import_files as files, daily_memory_imports as imports
from app.services import daily_memory_import_tools as tools, daily_memory_edit as editor
from app.services import daily_memory_browser as browser, daily_digest_reads as reads
from app.services import daily_builtin_tools as builtin, daily_tool_definitions as definitions
from app.services import daily_nightly_planning as planning, daily_nightly_execution as execution
from test_memory_browser import seed, correction, url


@pytest.fixture
def case(client, settings):
    persona = client.post('/api/daily/personas', json={'label': '导入验收'}).json()['id']
    root = settings.db_path.parent / 'memory_imports' / persona
    root.mkdir(parents=True)
    text = '【2026-11-03。来源于opereit】\n周末一起去河边散步。\n另一个主题：读了一本书。'
    (root / 'old.md').write_text(text, encoding='utf-8')
    with closing(connect(settings.db_path)) as conn:
        domain = conn.execute("SELECT id FROM daily_domains WHERE persona_id=? AND system_key='life'", (persona,)).fetchone()[0]
    return SimpleNamespace(persona=persona, root=root, text=text, domain=domain, settings=settings)


def payload(case, **overrides):
    return dict(name='旧时散步', domain_id=case.domain, body='我们曾一起到河边散步。',
                evidence=[dict(path='old.md', sha256=hashlib.sha256(case.text.encode()).hexdigest(),
                               offset_chars=0, excerpt=case.text[:42], source_time='2026-11-03', source_label='opereit')],
                idempotency_key='import-request-0001') | overrides


def make(case, **overrides):
    return imports.create_topic(case.settings, case.persona, **payload(case, **overrides))


def state(case):
    return SimpleNamespace(settings=case.settings, persona_id=case.persona, memory_source_read_budget={'used': 0})


def test_create_browse_and_frozen_source_survive_original_removal(client, case):
    before = (case.root / 'old.md').read_bytes()
    result = make(case)
    assert result['nightly_locked'] and result['edit_actor'] == 'assistant'
    detail = client.get(url(case.persona, 'topic', result['topic_id'])).json()
    assert '【2026-11-03。来源于opereit】' in detail['body']
    assert detail['edit_actor'] == 'assistant' and '永久排除' in ''.join(detail['notes'])
    source_link = next(link for link in detail['links'] if link['kind'] == 'import_source')
    assert (case.root / 'old.md').read_bytes() == before
    (case.root / 'old.md').unlink()
    source = client.get(url(case.persona, 'import_source', source_link['id'])).json()
    assert source['body'] == case.text and not source['editable'] and not source['revision_id']
    assert 'snapshot_path' not in json.dumps(source)
    assert imports.read_evidence(case.settings, case.persona, source_link['id'])['sha256'] == hashlib.sha256(before).hexdigest()
    assert make(case) == result  # durable replay without rereading moved source
    with closing(connect(case.settings.db_path)) as c:
        assert c.execute('SELECT COUNT(*) FROM daily_recall_index_jobs WHERE target_revision_id=?', (result['revision_id'],)).fetchone()[0] == 1
        assert c.execute('SELECT COUNT(*) FROM daily_topic_digest_atomic_sources WHERE digest_revision_id=?', (result['revision_id'],)).fetchone()[0] == 0
        assert not c.execute('PRAGMA foreign_key_check').fetchall()


def test_file_pages_and_shared_budget(case):
    (case.root / 'big.txt').write_text('2020 oper\n' + '记忆' * 6000)
    st = state(case)
    first = tools.execute(st, 'read_import_file', {'path': 'big.txt', 'limit_chars': 8000})
    second = tools.execute(st, 'read_import_file', {'path': 'big.txt', 'offset_chars': first['next_offset_chars'], 'expected_sha256': first['sha256']})
    assert first['truncated'] and not second['truncated']
    assert first['body'] + second['body'] == (case.root / 'big.txt').read_text()
    st.memory_source_read_budget['used'] = files.READ_BUDGET
    with pytest.raises(InvalidRequest, match='预算'):
        tools.execute(st, 'read_import_file', {'path': 'old.md'})
    (case.root / 'big.txt').write_text('changed')
    with pytest.raises(Conflict):
        files.read_file(case.settings, case.persona, 'big.txt', expected_sha256=first['sha256'])


@pytest.mark.parametrize('path', ['../outside.txt', '/etc/passwd', 'x/../../old.md', '.hidden.md', 'x//a.txt', 'x\\a.txt'])
def test_paths_refuse_traversal(case, path):
    with pytest.raises((InvalidRequest, NotFound)):
        files.read_file(case.settings, case.persona, path)


def test_links_fifo_and_directory_swap_are_safe(case, monkeypatch, tmp_path):
    outside = tmp_path / 'outside'; outside.mkdir()
    (outside / 'old.md').write_text('secret outside')
    (case.root / 'link.md').symlink_to(outside / 'old.md')
    (case.root / 'dir').symlink_to(outside, target_is_directory=True)
    os.link(outside / 'old.md', case.root / 'hard.md')
    os.mkfifo(case.root / 'pipe.txt')
    listing = files.list_files(case.settings, case.persona)
    assert [i['path'] for i in listing['items']] == ['old.md']
    for path in ('link.md', 'dir/old.md', 'hard.md', 'pipe.txt'):
        with pytest.raises(InvalidRequest):
            files.read_file(case.settings, case.persona, path)
    original = files.directory_fd
    @contextmanager
    def swapped(settings, persona, relative=''):
        with original(settings, persona, relative) as fd:
            moved = case.root.with_name(case.root.name + '-moved')
            case.root.rename(moved)
            case.root.symlink_to(outside, target_is_directory=True)
            yield fd
    monkeypatch.setattr(files, 'directory_fd', swapped)
    assert files.read_file(case.settings, case.persona, 'old.md')['body'] == case.text


@pytest.mark.parametrize('change', ['hash', 'excerpt', 'offset', 'date', 'source', 'none'])
def test_evidence_must_be_real_and_match(case, change):
    data = payload(case)
    source = data['evidence'][0]
    if change == 'hash': source['sha256'] = 'f' * 64
    if change == 'excerpt': source['excerpt'] = '编造的证据'
    if change == 'offset': source['offset_chars'] = 3
    if change == 'date': source['source_time'] = '2099-01-01'
    if change == 'source': source['source_label'] = 'unknown'
    if change == 'none': data['evidence'] = []
    with pytest.raises((InvalidRequest, Conflict)):
        imports.create_topic(case.settings, case.persona, **data)
    with closing(connect(case.settings.db_path)) as c:
        assert not c.execute('SELECT 1 FROM daily_topics WHERE persona_id=?', (case.persona,)).fetchone()


def test_concurrent_idempotency_name_collision_and_multiple_topics_per_file(case):
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(lambda _: make(case), range(2)))
    assert results[0] == results[1]
    with pytest.raises(Conflict): make(case, body='不同请求')
    with pytest.raises(Conflict): make(case, idempotency_key='different-key')
    second = make(case, name='旧时阅读', body='我们读过一本书。', idempotency_key='reading-import-key')
    assert second['topic_id'] != results[0]['topic_id']


def test_transaction_failure_cannot_publish_partial_topic(case, monkeypatch):
    from app.services import daily_recall_index
    monkeypatch.setattr(daily_recall_index, 'enqueue_for_digest', lambda *a, **k: (_ for _ in ()).throw(RuntimeError('injected rollback')))
    with pytest.raises(RuntimeError, match='injected'):
        make(case)
    with closing(connect(case.settings.db_path)) as c:
        for table in ('daily_topics', 'daily_topic_digests', 'daily_topic_digest_revisions', 'daily_topic_digest_file_sources', 'daily_imported_topic_receipts'):
            assert not c.execute(f'SELECT 1 FROM {table} WHERE persona_id=?', (case.persona,)).fetchone()
    assert (case.root / 'old.md').read_text() == case.text


def test_cross_persona_and_actor_spoofing(client, case):
    result = make(case)
    other = client.post('/api/daily/personas', json={'label': '另一人格'}).json()['id']
    with closing(connect(case.settings.db_path)) as c:
        source = imports.file_sources(c, case.persona, result['revision_id'])[0]
    with pytest.raises(NotFound): imports.read_evidence(case.settings, other, source['id'])
    assert client.get(url(other, 'import_source', source['id'])).status_code == 404
    with pytest.raises(NotFound): editor.revise(case.settings, other, 'topic', result['topic_id'], '越权', 'body', result['revision_id'], 'scope-key', edit_actor='assistant')
    with pytest.raises(InvalidRequest): tools.execute(state(case), 'revise_memory', {'edit_actor': 'owner'})
    with pytest.raises(InvalidRequest): tools.execute(state(case), 'create_imported_topic_digest', payload(case) | {'persona_id': other})


def test_revisions_keep_lock_sources_and_annotations(client, case):
    result = make(case)
    current = reads.read_digest(case.settings, case.persona, result['topic_id'])
    body = current['body'] + '\n补充修订。'
    args = dict(kind='topic', id=result['topic_id'], title='旧时散步', body=body, expected_revision_id=result['revision_id'], idempotency_key='revise-import-key')
    updated = tools.execute(state(case), 'revise_memory', args)
    assert updated['edit_actor'] == 'assistant'
    assert tools.execute(state(case), 'revise_memory', args) == updated
    with pytest.raises(Conflict): tools.execute(state(case), 'revise_memory', args | {'body': body + 'different'})
    with closing(connect(case.settings.db_path)) as c:
        sources = imports.file_sources(c, case.persona, updated['revision_id'])
        assert len(sources) == 1 and sources[0]['carried_from_revision_id'] == result['revision_id']
        assert c.execute('SELECT nightly_locked FROM daily_topics WHERE id=?', (result['topic_id'],)).fetchone()[0] == 1
        with pytest.raises(Exception, match='permanent'):
            c.execute('UPDATE daily_topics SET nightly_locked=0 WHERE id=?', (result['topic_id'],))
    with pytest.raises(InvalidRequest, match='标注'):
        editor.revise(case.settings, case.persona, 'topic', result['topic_id'], '标题', '丢失来源标记', updated['revision_id'], 'bad-revise-key')
    owner = editor.revise(case.settings, case.persona, 'topic', result['topic_id'], '标题', body, updated['revision_id'], 'owner-revise-key')
    assert browser.detail(case.settings, case.persona, 'topic', result['topic_id'])['edit_actor'] == owner['edit_actor'] == 'owner'
    assert reads.read_digest_source_groups(case.settings, case.persona, result['topic_id'], owner['revision_id'])['files']


@pytest.mark.parametrize('kind', ['card', 'cognition', 'core', 'topic'])
def test_general_revision_actors_and_source_preservation(client, settings, seed, kind):
    entity = seed['topic'] if kind == 'topic' else seed[kind]
    ident = 'browser_topic' if kind == 'topic' else entity['id']
    revision = 'browser_digest_rev' if kind == 'topic' else entity['revision_id']
    base = dict(kind=kind, id=ident, title='助手修订', body='我保留真实来源。', expected_revision_id=revision, idempotency_key='shared-owner-assistant-key')
    st = SimpleNamespace(settings=settings, persona_id=seed['p'], memory_source_read_budget={'used': 0})
    result = tools.execute(st, 'revise_memory', base)
    assert result['edit_actor'] == 'assistant'
    assert tools.execute(st, 'revise_memory', base) == result
    detail = browser.detail(settings, seed['p'], kind, ident)
    assert detail['edit_actor'] == 'assistant'
    assert browser.detail(settings, seed['p'], kind, ident, revision=revision)['body']
    assert detail['links']  # original evidence and attachments remain
    with pytest.raises(Conflict):
        tools.execute(st, 'revise_memory', base | {'idempotency_key': 'new-stale-key'})
    owner = editor.revise(settings, seed['p'], kind, ident, '主人修订', '我核对过了。', result['revision_id'], base['idempotency_key'])
    assert owner['edit_actor'] == 'owner'
    assert browser.detail(settings, seed['p'], kind, ident)['edit_actor'] == 'owner'


def test_nightly_target_and_old_plan_checks(case):
    result = make(case)
    with closing(connect(case.settings.db_path)) as c:
        with pytest.raises(InvalidRequest): planning._validate_topic_target(c, case.persona, result['topic_id'])
        with pytest.raises(execution.StaleReference): execution._verify_frozen(c, case.persona, [], result['topic_id'])
    # Exercise claim/reclaim/publish against legacy queued work targeting a locked topic.
    now = '2026-12-08T00:00:00Z'
    with closing(connect(case.settings.db_path)) as c:
        c.execute("INSERT INTO daily_nightly_runs(id,persona_id,run_date,status,created_at,updated_at) VALUES ('import-run',?,'2026-12-08','executing',?,?)", (case.persona, now, now))
        c.execute("INSERT INTO daily_nightly_plan_items(id,run_id,persona_id,domain_id,action,target_topic_id,status,created_at,updated_at) VALUES ('import-plan','import-run',?,?,'assign_existing',?,'planned',?,?)", (case.persona, case.domain, result['topic_id'], now, now))
    assert execution._claim(case.settings, 'import-plan')['status'] == 'invalidated'
    with closing(connect(case.settings.db_path)) as c: c.execute("UPDATE daily_nightly_plan_items SET status='artifact_ready' WHERE id='import-plan'")
    assert execution._reclaim(case.settings, 'import-plan')['status'] == 'invalidated'
    with closing(connect(case.settings.db_path)) as c: c.execute("UPDATE daily_nightly_plan_items SET status='artifact_ready' WHERE id='import-plan'")
    with pytest.raises(execution.StaleReference): execution.publish_artifact(case.settings, 'import-plan', run_id='import-run', persona_id=case.persona)


def test_catalog_formats_custom_root_and_source_integrity(case, tmp_path):
    available = definitions.builtin_catalog(case.settings)
    assert tools.TOOL_NAMES <= available.keys()
    assert {t['function']['name'] for t in builtin.describe(available, 'memory_imports')['tools']} == tools.TOOL_NAMES - {'revise_memory'}
    assert 'revise_memory' in {t['function']['name'] for t in builtin.describe(available, 'memory_management')['tools']}
    for suffix, body in [('.txt', '2020 oper text'), ('.json', '{"time":"2020","source":"oper","body":"内容"}')]:
        (case.root / ('format' + suffix)).write_text(body)
        assert files.read_file(case.settings, case.persona, 'format' + suffix)['body'] == body
    (case.root / 'bad.json').write_text('{bad')
    with pytest.raises(InvalidRequest): files.read_file(case.settings, case.persona, 'bad.json')
    external_root = tmp_path / 'custom'; (external_root / case.persona).mkdir(parents=True)
    (external_root / case.persona / 'custom.md').write_text('custom')
    assert files.list_files(replace(case.settings, memory_imports_root=external_root), case.persona)['items'][0]['path'] == 'custom.md'
    result = make(case)
    with closing(connect(case.settings.db_path)) as c:
        source = c.execute('SELECT * FROM daily_topic_digest_file_sources WHERE digest_revision_id=?', (result['revision_id'],)).fetchone()
    from app.services import daily_memory_store
    path = daily_memory_store._memory_root(case.settings) / source['snapshot_path']
    path.write_text('tampered')
    with pytest.raises(ServiceUnavailable, match='校验'):
        imports.read_evidence(case.settings, case.persona, source['id'])


def test_nightly_old_planned_work_reaches_terminal_without_models(case, monkeypatch):
    from test_daily_nightly_execution import _run, _plan_item
    result = make(case)
    with closing(connect(case.settings.db_path)) as c:
        _run(c, pid=case.persona)
        _plan_item(c, pid=case.persona, did=case.domain, tid=result['topic_id'], action='assign_existing')
    monkeypatch.setattr(execution, 'check_coverage_atomic', lambda *a, **k: pytest.fail('locked topic must not call model'))
    result = execution.execute_step2(case.settings, case.persona, 'run1')
    assert result['results'][0]['status'] == 'invalidated'
    with closing(connect(case.settings.db_path)) as c:
        assert c.execute("SELECT status FROM daily_nightly_plan_items WHERE id='item1'").fetchone()[0] == 'invalidated'


def test_imported_digest_builds_existing_recall_index(case):
    from app.services import daily_recall_index as index
    settings = replace(case.settings, recall_index_enabled=True)
    case.settings = settings
    result = make(case)
    summary = index.run_index_round(settings)
    assert summary['succeeded'] == 1, summary
    with closing(connect(settings.db_path)) as c:
        rows = c.execute("SELECT content FROM daily_recall_passages WHERE persona_id=? AND revision_id=? AND state='active'", (case.persona, result['revision_id'])).fetchall()
        assert rows and '散步' in ''.join(row[0] for row in rows)


def test_wrapped_tools_execute_through_real_chat_api(client, case, monkeypatch):
    from test_daily_builtin_tools import _model, _send, _result
    from test_daily_toolset_batch2 import _call as original_call
    def _call(ident, name, args):
        return original_call(name, args) | {'id': ident}
    from app.services import daily_chat_context
    from test_daily_time_usage import _empty_cognition
    conv = client.post('/api/daily/conversations', json={'persona_id': case.persona}).json()['id']
    assert client.put('/api/daily/model-profiles/assistant_primary', json={
        'base_url': 'https://provider.invalid/v1', 'model': 'test-model', 'api_key': 'synthetic'}).status_code == 200
    monkeypatch.setattr(daily_chat_context, '_persona_cognition', _empty_cognition)
    seen = _model(monkeypatch, [
        [_call('import-read', builtin.CALL_TOOL, {'tool_name': 'read_import_file', 'arguments': {'path': 'old.md'}})],
        [_call('import-write', builtin.CALL_TOOL, {'tool_name': 'create_imported_topic_digest', 'arguments': payload(case)})],
        [],
    ])
    _send(client, conv, 'wrapped-import-real-api')
    receipt = _result(seen, 'import-write')
    assert receipt['ok'] and receipt['result']['nightly_locked']
    assert _result(seen, 'import-read')['result']['body'] == case.text
    created = receipt['result']
    content = reads.read_digest(case.settings, case.persona, created['topic_id'])['body']
    seen = _model(monkeypatch, [[_call('import-revise', builtin.CALL_TOOL, {'tool_name': 'revise_memory', 'arguments': dict(kind='topic', id=created['topic_id'], expected_revision_id=created['revision_id'], title='散步新版', body=content+'\n修订', idempotency_key='wrapped-revise-import')})], []])
    _send(client, conv, 'wrapped-revise-real-api')
    assert _result(seen, 'import-revise')['result']['edit_actor'] == 'assistant'


def test_size_limit_and_bad_utf8(case):
    path = case.root / 'large.txt'
    with path.open('wb') as handle: handle.truncate(files.MAX_BYTES+1)
    with pytest.raises(InvalidRequest, match='8 MiB'):
        files.read_file(case.settings, case.persona, 'large.txt')
    (case.root / 'invalid.txt').write_bytes(b'\xff\xfe\x00')
    with pytest.raises(InvalidRequest, match='UTF-8'):
        files.read_file(case.settings, case.persona, 'invalid.txt')


def test_read_evidence_api_pages_are_read_only(client, case):
    make(case)
    with closing(connect(case.settings.db_path)) as c:
        source = c.execute('SELECT id FROM daily_topic_digest_file_sources WHERE persona_id=?', (case.persona,)).fetchone()[0]
        before = list(c.iterdump())
    response = client.get(url(case.persona, 'import_source', source), params={'offset_chars': 5})
    assert response.status_code == 200
    assert response.json()['body'] == case.text[5:]
    with closing(connect(case.settings.db_path)) as c: assert list(c.iterdump()) == before


def test_nightly_name_conversion_and_candidates_exclude_locked(case, monkeypatch):
    from test_daily_nightly_execution import _run, _atomic
    result = make(case)
    with closing(connect(case.settings.db_path)) as c:
        _run(c, pid=case.persona)
        for n in range(6): _atomic(c, pid=case.persona, did=case.domain, mid=f'm{n}', rev=f'r{n}')
    monkeypatch.setattr(planning, '_embed_text', lambda *args, **kw: None)
    inspected = planning.inspect_domain(case.settings, case.persona, 'run1', case.domain)
    assert result['topic_id'] not in json.dumps(inspected)
    with pytest.raises(InvalidRequest, match='锁定'):
        planning.save_domain_plan(case.settings, case.persona, 'run1', case.domain,
                                  new_topics=[{'title': '旧时散步', 'atomic_ids': ['m0']}])
    with closing(connect(case.settings.db_path)) as c:
        assert not c.execute('SELECT 1 FROM daily_nightly_plan_items WHERE target_topic_id=?', (result['topic_id'],)).fetchone()


def test_owner_cannot_relabel_assistant_receipt_with_a_crafted_key(case):
    from app.ids import canonical_digest
    created = make(case)
    text = reads.read_digest(case.settings, case.persona, created['topic_id'])['body']
    key = 'assistant-revision-key'
    assistant = editor.revise(case.settings, case.persona, 'topic', created['topic_id'], '标题', text, created['revision_id'], key, edit_actor='assistant')
    crafted_owner_key = 'assistant-' + canonical_digest({'key': key})
    with pytest.raises(Conflict, match='操作者'):
        editor.revise(case.settings, case.persona, 'topic', created['topic_id'], '标题', text, created['revision_id'], crafted_owner_key)
    assert browser.detail(case.settings, case.persona, 'topic', created['topic_id'])['revision_id'] == assistant['revision_id']


@pytest.mark.parametrize('actor', [None, 'nightly'])
def test_prepared_storage_does_not_invent_nightly_actor(case, actor):
    from app.db import tx
    from app.services import daily_memory_store as store, daily_self_awareness as cognition
    title, body = '有依据的认知', '我会认真核对信息。'
    prepared = store.prepare_revision(case.settings, case.persona, 't3', title, body)
    with closing(connect(case.settings.db_path)) as c:
        with tx(c):
            result = cognition._save_revision(case.settings, case.persona, title, body, 'prepared-actor-'+str(actor),
                        entity_id=None, expected_revision_id=None, _prepared=prepared, _conn=c, edit_actor=actor)
        row = c.execute('SELECT edit_actor FROM daily_self_awareness_revisions WHERE id=?', (result['revision_id'],)).fetchone()
        assert row[0] == (actor or 'assistant')


@pytest.mark.parametrize('atomic_count,ordinary_topic,eligible', [
    (1, False, False), (5, False, False),
    (6, False, True), (1, True, True),
])
def test_imported_topic_scheduler_threshold(case, monkeypatch, atomic_count, ordinary_topic, eligible):
    """Scheduler and planner must agree; locked imports do not satisfy first-topic eligibility."""
    from app.services import daily_nightly as scheduler
    from test_daily_nightly_execution import _atomic
    created = make(case)
    with closing(connect(case.settings.db_path)) as conn:
        for number in range(atomic_count):
            _atomic(conn, pid=case.persona, did=case.domain,
                    mid=f'scheduler_atom_{number}', rev=f'scheduler_rev_{number}')
        if ordinary_topic:
            conn.execute(
                "INSERT INTO daily_topics(id,persona_id,domain_id,name,normalized_name,status,created_at,updated_at) "
                "VALUES ('ordinary_topic',?,?,'普通主题','普通主题','active','now','now')",
                (case.persona, case.domain))
        assert scheduler._eligible_pending_count(conn, case.persona) == (atomic_count if eligible else 0)
    domain = next(d for d in planning.overview_card(case.settings, case.persona)['domains'] if d['id'] == case.domain)
    assert domain['eligible_for_consolidation'] is eligible
    if not eligible:
        # Exercise the real scheduling entry and assert neither model phase starts.
        invoked = []
        monkeypatch.setattr(scheduler, '_plan_step1', lambda *a, **k: invoked.append('planning'))
        monkeypatch.setattr(scheduler, '_execute_step2', lambda *a, **k: invoked.append('execution'))
        settings = replace(case.settings, nightly_consolidation_enabled=True)
        result = scheduler.run_nightly_round(settings, case.persona)
        decision = result['rounds'][0]['decision']
        assert decision['action'] == 'skipped' and decision['reason'] == 'below_initial_threshold'
        assert result['rounds'][0]['executed'] is None and not invoked
    with closing(connect(case.settings.db_path)) as conn:
        assert conn.execute('SELECT current_revision_id FROM daily_topic_digests WHERE topic_id=?',
                            (created['topic_id'],)).fetchone()[0] == created['revision_id']
