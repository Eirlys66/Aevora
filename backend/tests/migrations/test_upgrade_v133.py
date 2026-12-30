"""v133 target/import contract on synthetic copies only; no providers or runtime data."""
from contextlib import closing
import hashlib
import importlib.util
import json
from pathlib import Path
import shutil
import sqlite3

import pytest

from app.db import SCHEMA_PATH, SCHEMA_VERSION, connect, init_db
from app.services import daily_self_awareness as cognition
from cleanup_fixtures import seed_atomic, seed_topic

ROOT=Path(__file__).parents[3]
spec=importlib.util.spec_from_file_location('memory_upgrade133',ROOT/'scripts/migrations/memory_v133.py')
m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)


@pytest.fixture
def old(client, settings, tmp_path, task):
    one=seed_atomic(client,settings)
    two=seed_atomic(client,settings,content='另一个人格的原子记忆。')
    seed_topic(settings,one);seed_topic(settings,two)
    for case in (one,two):
        t3=cognition.create_chat_self_awareness(settings,case['p'],'认识','有出处的认识',case['user'],'source-'+case['p'])
        from app.services import daily_core_memories
        daily_core_memories.create_core_memory(settings,case['p'],'核心','我认为这些有出处的认识构成了稳定的自我理解。',[t3['id']],'core-'+case['p'])
    external=tmp_path/'external';external.mkdir()
    (external/'workspace.bin').write_bytes(bytes(range(256)))
    asset=external/'asset.bin';asset.write_bytes(b'original attachment')
    extracted=external/'asset.txt';extracted.write_text('extracted content')
    result_root=settings.db_path.parent/'tool_results';result_root.mkdir(exist_ok=True)
    (result_root/'old-execution.json').write_text('{"retired_tool":"original result"}')
    with closing(connect(settings.db_path)) as conn:
        turn=conn.execute('SELECT id FROM daily_turns WHERE conversation_id=?',(one['c'],)).fetchone()[0]
        conn.execute("INSERT INTO messages(id,task_id,role,author,content,created_at) VALUES ('workspace-message',?,'user','owner','工作区原话','now')",(task['id'],))
        conn.execute("INSERT INTO daily_assets(id,persona_id,conversation_id,kind,origin,mime_type,size_bytes,sha256,storage_relpath,extracted_relpath,created_at) VALUES ('asset',?,?,'file','user_upload','application/octet-stream',?,?,?,?,'now')",(one['p'],one['c'],asset.stat().st_size,m._file_hash(asset),'asset.bin','asset.txt'))
        conn.execute("INSERT INTO daily_message_assets(id,turn_id,source_message_id,asset_id,ordinal,created_at) VALUES ('attachment',?,?,'asset',0,'now')",(turn,one['user']))
        conn.execute("INSERT INTO daily_turn_attempts(id,turn_id,attempt_no,status,created_at) VALUES ('historical-attempt',?,1,'completed','now')",(turn,))
        conn.execute("INSERT INTO daily_turn_context_items(id,turn_id,attempt_id,ordinal,kind,payload_json,payload_sha256,trust_class,material_role,source_kind,entity_id,created_at) VALUES ('historical-context',?,'historical-attempt',0,'tool_result','{\"old_tool\":\"原始证据\"}','hash','tool_data','execution_state','batch','old-memory','now')",(turn,))
        conn.execute("INSERT INTO daily_chat_display_segments(id,conversation_id,turn_id,attempt_id,ordinal,model_request_id,kind,body,status,context_item_id,created_at,updated_at) VALUES ('display',?,?,'historical-attempt',1,'old-model-request','thinking','原思考展示','completed','historical-context','now','now')",(one['c'],turn))
        conn.execute("INSERT INTO daily_chat_streams(attempt_id,turn_id,owner_token,state,seq,created_at,updated_at) VALUES ('historical-attempt',?,'old-owner','completed',1,'now','now')",(turn,))
        conn.execute("INSERT INTO daily_chat_stream_events(attempt_id,seq,type,payload_json,created_at) VALUES ('historical-attempt',1,'done','{\"original\":true}','now')")
        conn.execute("INSERT INTO daily_tool_segments(id,turn_id,attempt_id,segment_no,status,owner_token,created_at,updated_at) VALUES ('old-segment',?,'historical-attempt',1,'completed','old-owner','now','now')",(turn,))
        conn.execute("INSERT INTO daily_tool_executions(id,turn_id,attempt_id,segment_id,persona_id,tool_name,args_json,args_sha256,status,result_ref,created_at) VALUES ('old-execution',?,'historical-attempt','old-segment',?,'retired_tool','{}','args','succeeded','tool_results/old-execution.json','now')",(turn,one['p']))
        for case in (one,two):
            conn.execute("INSERT INTO daily_worldbook_blocks(id,persona_id,title,content,sort_order,created_at,updated_at) VALUES (?,?,?,'世界书原文',1,'now','now')",('worldbook-'+case['p'],case['p'],'世界书'))
            conn.execute("INSERT INTO daily_nightly_runs(id,persona_id,run_date,status,created_at,updated_at) VALUES (?,?,?,'completed','now','now')",('nightly-'+case['p'],case['p'],'2025-01-01'))
        conn.execute('UPDATE daily_conversations SET distill_auto_paused=1,distill_auto_error=?,distill_idle_anchor_at=? WHERE id=?',('old','2026-01-01T00:00:00Z',one['c']))
        for case in (one,two):
            conn.execute("INSERT INTO daily_private_letters(id,persona_id,body,idempotency_key,created_at,updated_at) VALUES (?,?,?,'letter','now','now')",('letter-'+case['p'],case['p'],'独立信件正文'))
            conn.execute("INSERT INTO daily_cognition_review_state(persona_id,next_due_at,updated_at) VALUES (?,?,'now')",(case['p'],'2025-01-01T00:00:00Z'))
        conn.execute("INSERT INTO daily_memory_prompts(key,current_body,current_revision,current_saved_at,previous_body,previous_revision,previous_saved_at,last_request_id,last_request_digest) VALUES ('retired_custom','原提示词',2,'now','上一版',1,'before','r','d')")
        conn.execute("INSERT INTO starcore_notifications(dedupe_key,category,kind,persona_id,conversation_id,source_kind,source_id,title,body,created_at,updated_at) VALUES ('old-product','action','t1_paused',?,?,'batch',?,'旧产物','提示','now','now')",(one['p'],one['c'],one['batch']))
        conn.execute("INSERT INTO starcore_notifications(dedupe_key,category,kind,persona_id,conversation_id,source_kind,source_id,title,body,created_at,updated_at) VALUES ('reply','reply','reply',?,?,'message','m1','回复','正文','now','now')",(one['p'],one['c']))
        # Export current data into the frozen v132 schema. Only historical
        # required round timestamps are synthesized; all current rows are copied.
        data=tmp_path/'data';data.mkdir();source=data/'source.db'
        out=sqlite3.connect(source,isolation_level=None)
        ref=m.reference_schema(m.SOURCE_SCHEMA)
        try:
            out.execute('PRAGMA foreign_keys=ON');out.execute('BEGIN')
            objects=list(ref.execute('SELECT type,name,tbl_name,sql FROM sqlite_schema WHERE sql IS NOT NULL'))
            shadows={r[1] for r in ref.execute('PRAGMA table_list') if r[2]=='shadow'}
            for typ,name,table,sql in objects:
                if typ=='table' and name not in shadows and not name.startswith('sqlite_'):out.execute(sql)
            out.execute('PRAGMA defer_foreign_keys=ON')
            for table in m.tables(conn):
                # 目标库是冻结的 v132 schema：后续版本新增的表直接跳过，
                # 新增的列按目标表实际列集合过滤（如 v136 的 turn_kind）。
                target_cols={r[1] for r in out.execute(f'PRAGMA table_info({m.q(table)})')}
                if not target_cols:continue
                for record in m.rows(conn,table):
                    # v143 新增的 self_awareness 索引任务不属于冻结 v132 的 source_kind 集合，导出旧库时跳过。
                    if table=='daily_recall_index_jobs' and record.get('source_kind')=='self_awareness':continue
                    if table=='meta' and record['key']=='schema_version':record['value']='132'
                    if table=='daily_topics':record.update(round_started_at='now',round_expires_at='later')
                    names=[n for n in record if n in target_cols]
                    out.execute(f'INSERT INTO {m.q(table)} ({",".join(map(m.q,names))}) VALUES ({",".join("?" for _ in names)})',[record[n] for n in names])
            # Legacy products and zero-success/staged ranges are all explicit reset targets.
            out.execute("INSERT INTO daily_memories(id,persona_id,title,status,created_at,updated_at) VALUES ('old-memory',?,'旧标题','active','now','now')",(one['p'],))
            for ident,status,kind in [('legacy-staged','staged','legacy_t1'),('zero-range','succeeded','atomic')]:
                out.execute("INSERT INTO daily_distillations(id,conversation_id,persona_id,status,retain_count,first_turn_seq,last_turn_seq,message_count,char_count,digest,scope_json,output_kind,result_body,is_empty_ok,created_at,updated_at) VALUES (?,?,?,?,0,2,2,1,1,?,'{}',?,'旧暂存',1,'now','now')",(ident,one['c'],one['p'],status,ident,kind))
            out.execute("INSERT INTO daily_recall_index_jobs(id,persona_id,source_kind,entity_id,target_revision_id,body_sha256,parser_version,generation,status,next_retry_at,created_at,updated_at) VALUES ('legacy-retry',?,'batch','old-memory','old-revision',?,'v1',1,'retry','2099-01-01','now','now')",(one['p'],'a'*64))
            for typ,name,table,sql in objects:
                if typ!='table' and table not in shadows:out.execute(sql)
            out.commit();m.healthy(out)
            out.execute('PRAGMA journal_mode=WAL')
        finally:out.close();ref.close()
    shutil.copytree(settings.db_path.parent/'memories',data/'memories')
    shutil.copytree(settings.db_path.parent/'tool_results',data/'tool_results')
    (data/'model_profiles.json').write_text('{"synthetic":"preserved"}')
    (data/'unreferenced-file').write_bytes(b'never garbage collect')
    return {'source':source,'destination':data/'new.db','backup':tmp_path/'backup',
            'personas':[one['p']],'letters':'preserve','preserve':[external,settings.projects_dir,settings.artifacts_dir,settings.daily_media_dir], 'one':one,'two':two}


def preview(old, **overrides):
    return m.preview(**({k:v for k,v in old.items() if k not in {'one','two'}} | overrides))


def apply(old,plan,**kwargs):
    return m.apply(old['backup']/'plan.json',plan['plan_sha256'],**kwargs)


def source_dump(old):
    with closing(m.open_ro(old['source'])) as conn:
        return list(conn.iterdump())


def test_target_exact_schema_and_retained_data(old):
    before=source_dump(old);plan=preview(old)
    assert plan['tables']['daily_distillations']['retained_count']==1
    assert {'legacy-staged','zero-range',old['one']['batch']}=={key[0] for key in plan['tables']['daily_distillations']['delete_keys']}
    assert plan['tables']['daily_private_letters']['retained_count']==2
    assert all('source_hash' in entry for entry in plan['tables'].values())
    receipt=apply(old,plan)
    assert receipt['plan_sha256']==plan['plan_sha256']
    assert source_dump(old)==before
    with closing(sqlite3.connect(old['destination'])) as conn, closing(m.reference_schema(m.TARGET_SCHEMA)) as fresh:
        assert m.schema_signature(conn)==m.schema_signature(fresh)
        assert m.digest(m.schema_signature(conn))==plan['target_schema']
        m.healthy(conn)
        assert conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()==('133',)
        assert conn.execute('SELECT COUNT(*) FROM daily_atomic_memories WHERE persona_id=?',(old['one']['p'],)).fetchone()==(0,)
        assert conn.execute('SELECT COUNT(*) FROM daily_atomic_memories WHERE persona_id=?',(old['two']['p'],)).fetchone()==(1,)
        assert conn.execute('SELECT distill_auto_paused,distill_auto_error,distill_idle_anchor_at,distill_mode FROM daily_conversations WHERE id=?',(old['one']['c'],)).fetchone()==(0,None,None,'retain')
        assert conn.execute("SELECT closed_at FROM starcore_notifications WHERE dedupe_key='old-product'").fetchone()[0]
        assert conn.execute("SELECT closed_at FROM starcore_notifications WHERE dedupe_key='reply'").fetchone()==(None,)
        assert conn.execute('SELECT COUNT(*) FROM daily_cognition_review_state WHERE persona_id=?',(old['one']['p'],)).fetchone()==(0,)
        assert conn.execute('SELECT COUNT(*) FROM daily_cognition_review_state WHERE persona_id=?',(old['two']['p'],)).fetchone()==(1,)
        for table in m.PRESERVE_TABLES-{'meta','daily_conversations','starcore_notifications'}:
            assert m.row_hash(m.rows(conn,table))==plan['tables'][table]['source_hash']
    with pytest.raises(RuntimeError,match='schema'):
        init_db(old['destination'])
    from test_upgrade_v134 import upgrade as next_upgrade
    from test_upgrade_v135 import mod as upgrade135
    from test_upgrade_v136 import mod as upgrade136
    from test_upgrade_v137 import mod as upgrade137
    next_upgrade.upgrade(old['destination'])
    upgrade135.upgrade(old['destination'])
    upgrade136.upgrade(old['destination'])
    upgrade137.upgrade(old['destination'])
    from test_upgrade_v138 import mod as upgrade138
    upgrade138.upgrade(old['destination'])
    from test_upgrade_v139 import mod as upgrade139
    upgrade139.upgrade(old['destination'])
    from test_upgrade_v140 import mod as upgrade140
    upgrade140.upgrade(old['destination'])
    from test_upgrade_v141 import mod as upgrade141
    upgrade141.upgrade(old['destination'])
    from test_upgrade_v142 import mod as upgrade142
    upgrade142.upgrade(old['destination'])
    from test_upgrade_v143 import mod as upgrade143
    upgrade143.upgrade(old['destination'])
    from test_upgrade_v144 import mod as upgrade144
    upgrade144.upgrade(old['destination'])
    from migration_fixtures import load_upgrade as _lu145; _lu145(145).upgrade(old['destination']); _lu145(146).upgrade(old['destination']); _lu145(147).upgrade(old['destination']); _lu145(148).upgrade(old['destination']); _lu145(149).upgrade(old['destination']); _lu145(150).upgrade(old['destination']); _lu145(151).upgrade(old['destination']); _lu145(152).upgrade(old['destination']); _lu145(153).upgrade(old['destination']); _lu145(154).upgrade(old['destination']); _lu145(155).upgrade(old['destination']); _lu145(156).upgrade(old['destination'])
    init_db(old['destination'])
    with closing(connect(old['destination'])) as conn:
        assert conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0] == SCHEMA_VERSION
    # Recover DB and every file from the bundle, without relying on originals.
    with closing(m.open_ro(old['backup']/'snapshot.db')) as conn: assert list(conn.iterdump())==before
    for path,entry in plan['files'].items():
        assert Path(path).read_bytes()==(old['backup']/'files'/entry['sha256']).read_bytes()
    assert (old['source'].parent/'unreferenced-file').read_bytes()==b'never garbage collect'


def test_legacy_staged_reset_then_real_api_and_worker(old,settings):
    """Bridge migration removal to actual process behavior, not import alone."""
    from dataclasses import replace
    from test_integration_processes import Instance, eventually
    from app.services import daily_recall_index as index

    before = source_dump(old)
    plan = preview(old)
    assert ['legacy-staged'] in plan['tables']['daily_distillations']['delete_keys']
    apply(old,plan)
    # Keep the preservation-only string sentinel in the source bundle. Run a
    # separate copy with its own valid synthetic profiles and original media.
    profiles = old['source'].parent/'model_profiles.json'
    assert json.loads(profiles.read_text()) == {'synthetic':'preserved'}
    runtime = old['source'].parent.parent/'runtime'
    runtime.mkdir()
    run = Instance(settings,runtime)
    run.settings.ensure_dirs()
    with closing(m.open_ro(old['destination'])) as source, closing(sqlite3.connect(run.settings.db_path)) as target:
        source.backup(target)
    shutil.copytree(old['source'].parent/'memories',run.settings.db_path.parent/'memories')
    shutil.copytree(old['source'].parent/'tool_results',run.settings.db_path.parent/'tool_results')
    run.settings = replace(run.settings,daily_media_dir=old['preserve'][0])
    run.env['AEVORA_DAILY_MEDIA_DIR'] = str(old['preserve'][0])
    try:
        from test_upgrade_v134 import upgrade as next_upgrade
        from test_upgrade_v135 import mod as upgrade135
        from test_upgrade_v136 import mod as upgrade136
        from test_upgrade_v137 import mod as upgrade137
        next_upgrade.upgrade(run.settings.db_path)
        upgrade135.upgrade(run.settings.db_path)
        upgrade136.upgrade(run.settings.db_path)
        upgrade137.upgrade(run.settings.db_path)
        from test_upgrade_v138 import mod as upgrade138
        upgrade138.upgrade(run.settings.db_path)
        from test_upgrade_v139 import mod as upgrade139
        upgrade139.upgrade(run.settings.db_path)
        from test_upgrade_v140 import mod as upgrade140
        upgrade140.upgrade(run.settings.db_path)
        from test_upgrade_v141 import mod as upgrade141
        upgrade141.upgrade(run.settings.db_path)
        from test_upgrade_v142 import mod as upgrade142
        upgrade142.upgrade(run.settings.db_path)
        from test_upgrade_v143 import mod as upgrade143
        upgrade143.upgrade(run.settings.db_path)
        from test_upgrade_v144 import mod as upgrade144
        upgrade144.upgrade(run.settings.db_path)
        from migration_fixtures import load_upgrade as _lu145; _lu145(145).upgrade(run.settings.db_path); _lu145(146).upgrade(run.settings.db_path); _lu145(147).upgrade(run.settings.db_path); _lu145(148).upgrade(run.settings.db_path); _lu145(149).upgrade(run.settings.db_path); _lu145(150).upgrade(run.settings.db_path); _lu145(151).upgrade(run.settings.db_path); _lu145(152).upgrade(run.settings.db_path); _lu145(153).upgrade(run.settings.db_path); _lu145(154).upgrade(run.settings.db_path); _lu145(155).upgrade(run.settings.db_path); _lu145(156).upgrade(run.settings.db_path)
        run.start_api()
        run.configure('memory_processing','acceptance-atomic')
        assert run.sql("SELECT * FROM daily_distillations WHERE id='legacy-staged'") == []
        response = run.api.patch(f"/api/daily/conversations/{old['one']['c']}",json={'distill_mode':'manual'})
        assert response.status_code == 200, response.text
        response = run.api.post(f"/api/daily/conversations/{old['one']['c']}/distillations",
            json={'intent':'manual'})
        assert response.status_code == 200, response.text
        result = response.json()
        assert result['output_kind'] == 'atomic' and result['batch_id'] != 'legacy-staged'
        assert result['atomic_count'] == 1 and len(run.calls) == 1
        atom = run.sql('SELECT * FROM daily_atomic_memories WHERE batch_id=?',(result['batch_id'],))[0]
        with closing(connect(run.settings.db_path)) as conn:
            job = index.enqueue_for_atomic_memory(conn,run.settings,atom['id'])
        worker = run.worker()
        eventually(lambda: run.sql("SELECT * FROM daily_recall_index_jobs WHERE id=? AND status='succeeded'",(job,)))
        run.stop(worker)
        assert len(run.calls) == 1
        assert run.sql("SELECT * FROM daily_distillations WHERE id='legacy-staged'") == []
        assert run.sql('SELECT content FROM daily_atomic_memory_revisions WHERE id=?',
            (atom['current_revision_id'],)) == [{'content':'进程验收的合成原子记忆。'}]
    finally:
        run.close()
    assert source_dump(old) == before
    assert json.loads(profiles.read_text()) == {'synthetic':'preserved'}


def test_explicit_letter_clear_only_target(old):
    plan=preview(old,letters='clear');apply(old,plan)
    assert plan['letters']=='clear'
    with closing(sqlite3.connect(old['destination'])) as conn:
        assert conn.execute('SELECT persona_id,body FROM daily_private_letters').fetchall()==[(old['two']['p'],'独立信件正文')]


@pytest.mark.parametrize('change',['source','files','identity','target_exists','plan','backup','file_backup'])
def test_stale_or_corrupt_plan_refused(old,change):
    plan=preview(old)
    if change=='source':
        with sqlite3.connect(old['source']) as conn:conn.execute("UPDATE daily_personas SET label='changed'")
    elif change=='files':(old['source'].parent/'unreferenced-file').write_text('changed')
    elif change=='identity':
        swap=old['source'].with_suffix('.swap');shutil.copyfile(old['source'],swap);swap.replace(old['source'])
    elif change=='target_exists':old['destination'].write_text('do not overwrite')
    elif change=='plan':
        path=old['backup']/'plan.json';value=json.loads(path.read_text());value['letters']='clear';path.write_text(json.dumps(value))
    elif change=='backup':(old['backup']/'snapshot.db').write_bytes(b'broken')
    else:
        sha=next(iter(plan['files'].values()))['sha256'];(old['backup']/'files'/sha).write_bytes(b'broken')
    with pytest.raises((RuntimeError,sqlite3.DatabaseError)):apply(old,plan)
    if change!='target_exists':assert not old['destination'].exists()


def test_transaction_failure_rolls_back_without_publishing(old):
    before=source_dump(old);plan=preview(old)
    def fail(conn):
        assert conn.in_transaction and conn.execute('PRAGMA foreign_keys').fetchone()==(1,)
        raise RuntimeError('synthetic before commit')
    with pytest.raises(RuntimeError,match='synthetic'):apply(old,plan,failpoint=fail)
    assert not old['destination'].exists() and not list(old['source'].parent.glob('.v133-*'))
    assert source_dump(old)==before
    apply(old,plan)  # clean retry after failed unpublished conversion
    with pytest.raises(RuntimeError,match='already exists'):apply(old,plan)


def test_non_target_legacy_content_requires_explicit_scope(old):
    with sqlite3.connect(old['source']) as conn:
        conn.execute("INSERT INTO daily_memories(id,persona_id,title,status,created_at,updated_at) VALUES ('other-old',?,'不能隐式清','active','now','now')",(old['two']['p'],))
    with pytest.raises(RuntimeError,match='non-target legacy'):preview(old)
    assert not old['backup'].exists()


def seed_legacy_coverage(source, persona, item='legacy-coverage-item'):
    """One complete retired coverage chain; the check is the only persona carrier.

    daily_topic_coverage_items has no persona_id, so this reproduces the shape the
    import must attribute through check_id rather than dropping blindly.
    """
    body='旧链路材料正文：'+item
    relative='legacy/'+item+'.md'
    path=Path(source).parent/'memories'/relative
    path.parent.mkdir(parents=True,exist_ok=True);path.write_text(body)
    sha=hashlib.sha256(body.encode()).hexdigest()
    row=dict(memory='legacy-memory-'+item,revision='legacy-revision-'+item,
             material='legacy-material-'+item,judgement='legacy-judgement-'+item,
             run='legacy-run-'+item,check='legacy-check-'+item)
    conn=sqlite3.connect(source)
    try:
        conn.execute('PRAGMA foreign_keys=ON')
        topic=conn.execute('SELECT id FROM daily_topics WHERE persona_id=? LIMIT 1',(persona,)).fetchone()[0]
        base=conn.execute('SELECT current_revision_id FROM daily_topic_digests WHERE persona_id=? LIMIT 1',(persona,)).fetchone()[0]
        conn.execute('BEGIN');conn.execute('PRAGMA defer_foreign_keys=ON')
        conn.execute("INSERT INTO daily_memories(id,persona_id,title,status,current_revision_id,created_at,updated_at) VALUES (?,?,'旧记忆','active',?,'now','now')",(row['memory'],persona,row['revision']))
        conn.execute("INSERT INTO daily_memory_revisions(id,memory_id,persona_id,revision_no,title,relative_path,sha256,body_chars,source_digest,request_digest,idempotency_key,state,created_at) VALUES (?,?,?,1,'旧记忆',?,?,?,?,?,?,'current','now')",(row['revision'],row['memory'],persona,relative,sha,len(body),'source-'+item,'request-'+item,'idem-'+item))
        conn.execute("INSERT INTO daily_material_pool(id,persona_id,memory_id,revision_id,body_sha256,registered_at,updated_at) VALUES (?,?,?,?,?,'now','now')",(row['material'],persona,row['memory'],row['revision'],sha))
        conn.execute("INSERT INTO daily_material_judgements(id,persona_id,material_id,topic_id,decision_no,judgement,paragraph_refs,created_at,last_checked_at) VALUES (?,?,?,?,1,'assign','[]','now','now')",(row['judgement'],persona,row['material'],topic))
        conn.execute("INSERT INTO daily_topic_synthesis_runs(id,persona_id,topic_id,round_no,attempt_no,input_digest,input_snapshot,status,token,lease_until,started_at) VALUES (?,?,?,1,1,?,'{}','published','token','2000-01-01','now')",(row['run'],persona,topic,'d'*64))
        conn.execute("INSERT INTO daily_topic_coverage_checks(id,persona_id,topic_id,run_id,base_revision_id,base_sha256,input_digest,created_at) VALUES (?,?,?,?,?,?,?,'now')",(row['check'],persona,topic,row['run'],base,'a'*64,'c'*64))
        conn.execute("INSERT INTO daily_topic_coverage_items(id,check_id,material_id,revision_id,judgement_id,verdict,basis,cited_paragraphs,reason,created_at) VALUES (?,?,?,?,?,'covered','依据原文','[]','','now')",(item,row['check'],row['material'],row['revision'],row['judgement']))
        conn.commit()
    finally:conn.close()
    return row


def test_coverage_items_of_target_persona_are_attributed_and_cleared(old):
    seed_legacy_coverage(old['source'],old['one']['p'])
    before=source_dump(old);plan=preview(old)
    assert plan['tables']['daily_topic_coverage_items']['source_count']==1
    assert plan['tables']['daily_topic_coverage_items']['retained_count']==0
    apply(old,plan)
    assert source_dump(old)==before
    with closing(sqlite3.connect(old['destination'])) as conn:
        assert not {'daily_topic_coverage_items','daily_topic_coverage_checks','daily_material_pool'} & set(m.tables(conn))
        assert conn.execute('SELECT COUNT(*) FROM daily_personas').fetchone()==(2,)


def test_coverage_items_of_non_target_persona_are_refused_not_dropped(old):
    seed_legacy_coverage(old['source'],old['two']['p'])
    before=source_dump(old)
    with pytest.raises(RuntimeError,match='non-target legacy'):preview(old)
    assert not old['backup'].exists() and not old['destination'].exists()
    assert source_dump(old)==before


def test_unattributable_coverage_item_aborts_instead_of_skipping():
    conn=sqlite3.connect(':memory:')
    conn.execute('CREATE TABLE daily_topic_coverage_checks(id TEXT PRIMARY KEY, persona_id TEXT NOT NULL)')
    conn.execute("INSERT INTO daily_topic_coverage_checks VALUES ('known','persona-a')")
    assert m.legacy_owner(conn,'daily_topic_coverage_items',{'id':'item','check_id':'known'})=='persona-a'
    secret = 'SYNTHETIC_MEMORY_BODY_MUST_NOT_APPEAR'
    cases = [
        ('daily_topic_coverage_items', {'id':'orphan','check_id':'absent'}, 'parent check missing or without persona_id'),
        ('daily_topic_coverage_items', {'id':'no-check'}, 'missing check_id'),
        ('daily_memories', {'id':'no-column'}, 'missing persona_id'),
        ('daily_memories', {'id':'null-persona','persona_id':None}, 'empty persona_id'),
    ]
    for table, row, reason in cases:
        row.update(content=secret, result_body=secret, title=secret, private_metadata=secret)
        with pytest.raises(RuntimeError,match='unresolved legacy owner') as exc:
            m.legacy_owner(conn,table,row)
        assert str(exc.value) == f"unresolved legacy owner: table={table} id={row['id']} reason={reason}"
        assert secret not in str(exc.value)
        assert 'private_metadata' not in str(exc.value)
    conn.close()


@pytest.mark.parametrize('change',['version','schema','persona','active','link','missing'])
def test_identity_scope_activity_and_file_guards(old,change):
    if change=='version':
        with sqlite3.connect(old['source']) as conn:conn.execute("UPDATE meta SET value='131' WHERE key='schema_version'")
    elif change=='schema':
        with sqlite3.connect(old['source']) as conn:conn.execute('DROP TRIGGER trg_daily_memory_event_immutable_update')
    elif change=='active':
        with sqlite3.connect(old['source']) as conn:conn.execute("UPDATE daily_recall_index_jobs SET status='running',lease_until='2000-01-01' WHERE id='legacy-retry'")
    elif change=='link':(old['source'].parent/'bad-link').symlink_to(old['source'].parent/'unreferenced-file')
    elif change=='missing':next((old['source'].parent/'memories').rglob('*.md')).unlink()
    with pytest.raises(RuntimeError):preview(old,**({'personas':['absent']} if change=='persona' else {}))
    assert not old['destination'].exists()


@pytest.mark.parametrize('table,assignment',[
    ('daily_turns', "status='pending'"),
    ('daily_turn_attempts', "status='running'"),
    ('daily_distillations', "status='running'"),
    ('daily_conversations', "distill_owner='synthetic-owner'"),
    ('daily_nightly_runs', "status='planning'"),
    ('daily_tool_executions', "status='running'"),
    ('daily_chat_streams', "state='generating'"),
    ('daily_tool_segments', "status='running'"),
])
def test_active_chat_and_memory_processing_refused_without_touching_source(old,table,assignment):
    # Existing synthetic historical rows include MC-A10-shaped tool segments.
    # Guard refusal is required even if a parent turn has already completed.
    with sqlite3.connect(old['source']) as conn:
        assert conn.execute(f'UPDATE {m.q(table)} SET {assignment}').rowcount > 0
    before = source_dump(old)
    with pytest.raises(RuntimeError,match='active processing: '+table):
        preview(old)
    assert source_dump(old) == before
    assert not old['destination'].exists()
    assert not old['backup'].exists()


def test_old_target_and_index_kinds_rejected_by_real_constraints(old):
    plan=preview(old);apply(old,plan)
    with closing(sqlite3.connect(old['destination'])) as conn:
        for table,column,value in [('daily_distillations','output_kind','legacy_t1'),('daily_topics','status','candidate'),('daily_recall_index_jobs','source_kind','batch')]:
            if not conn.execute(f'SELECT 1 FROM {table} LIMIT 1').fetchone():continue
            with pytest.raises(sqlite3.IntegrityError):conn.execute(f'UPDATE {table} SET {column}=?',(value,))
        with pytest.raises(sqlite3.IntegrityError,match='immutable'):
            conn.execute("UPDATE daily_self_awareness_revisions SET title='tamper'")
        # T3 chat gate still applies, even after conversion.
        revision=conn.execute('SELECT id FROM daily_self_awareness_revisions LIMIT 1').fetchone()[0]
        conn.execute("UPDATE daily_self_awareness_revisions SET state='superseded' WHERE id=?",(revision,))
        conn.execute('DELETE FROM daily_self_awareness_chat_sources WHERE revision_id=?',(revision,))
        with pytest.raises(sqlite3.IntegrityError,match='conversation source'):
            conn.execute("UPDATE daily_self_awareness_revisions SET state='current' WHERE id=?",(revision,))


def test_committed_wal_is_included_in_consistent_backup(old):
    with closing(sqlite3.connect(old['source'])) as conn:
        conn.execute('PRAGMA journal_mode=WAL')
        conn.execute("UPDATE daily_personas SET label='committed WAL' WHERE id=?",(old['one']['p'],));conn.commit()
        assert Path(str(old['source'])+'-wal').exists()
        plan=preview(old);apply(old,plan)
        with closing(m.open_ro(old['destination'])) as converted:
            assert converted.execute('SELECT label FROM daily_personas WHERE id=?',(old['one']['p'],)).fetchone()==('committed WAL',)


@pytest.mark.parametrize('change',['source','files'])
def test_late_change_before_publication_is_refused(old,change):
    plan=preview(old)
    def concurrent(_conn):
        if change=='source':
            with sqlite3.connect(old['source']) as other:other.execute("UPDATE daily_personas SET label='late writer'")
        else:(old['source'].parent/'unreferenced-file').write_text('late file writer')
    with pytest.raises(RuntimeError,match='changed during import'):apply(old,plan,failpoint=concurrent)
    assert not old['destination'].exists()


def test_schema_comparison_keeps_literals_checks_partial_indexes_and_triggers():
    with closing(m.reference_schema(m.TARGET_SCHEMA)) as one, closing(m.reference_schema(m.TARGET_SCHEMA)) as two:
        signature=m.schema_signature(one)
        two.execute('DROP INDEX idx_daily_distillations_active_digest')
        two.execute("CREATE UNIQUE INDEX idx_daily_distillations_active_digest ON daily_distillations (conversation_id,digest) WHERE status='running'")
        assert m.schema_signature(two)!=signature
        two.execute('DROP TRIGGER trg_daily_memory_event_immutable_update')
        two.execute("CREATE TRIGGER trg_daily_memory_event_immutable_update BEFORE UPDATE ON daily_memory_events BEGIN SELECT RAISE(ABORT,'different -- literal'); END")
        assert m.schema_signature(two)!=signature


def test_converted_database_starts_and_reset_t0_is_eligible(old,settings,monkeypatch):
    from dataclasses import replace
    from fastapi.testclient import TestClient
    from app import main
    from app.api.deps import settings_dep
    from app.services import daily_distillation as distill, daily_memory_history, notifications
    plan=preview(old);apply(old,plan)
    target=replace(settings,db_path=old['destination'])
    from test_upgrade_v134 import upgrade as next_upgrade
    from test_upgrade_v135 import mod as upgrade135
    from test_upgrade_v136 import mod as upgrade136
    from test_upgrade_v137 import mod as upgrade137
    next_upgrade.upgrade(target.db_path)
    upgrade135.upgrade(target.db_path)
    upgrade136.upgrade(target.db_path)
    upgrade137.upgrade(target.db_path)
    from test_upgrade_v138 import mod as upgrade138
    upgrade138.upgrade(target.db_path)
    from test_upgrade_v139 import mod as upgrade139
    upgrade139.upgrade(target.db_path)
    from test_upgrade_v140 import mod as upgrade140
    upgrade140.upgrade(target.db_path)
    from test_upgrade_v141 import mod as upgrade141
    upgrade141.upgrade(target.db_path)
    from test_upgrade_v142 import mod as upgrade142
    upgrade142.upgrade(target.db_path)
    from test_upgrade_v143 import mod as upgrade143
    upgrade143.upgrade(target.db_path)
    from test_upgrade_v144 import mod as upgrade144
    upgrade144.upgrade(target.db_path)
    from migration_fixtures import load_upgrade as _lu145; _lu145(145).upgrade(target.db_path); _lu145(146).upgrade(target.db_path); _lu145(147).upgrade(target.db_path); _lu145(148).upgrade(target.db_path); _lu145(149).upgrade(target.db_path); _lu145(150).upgrade(target.db_path); _lu145(151).upgrade(target.db_path); _lu145(152).upgrade(target.db_path); _lu145(153).upgrade(target.db_path); _lu145(154).upgrade(target.db_path); _lu145(155).upgrade(target.db_path); _lu145(156).upgrade(target.db_path)
    with closing(connect(target.db_path)) as conn:
        state=distill.pending_state(conn,old['one']['c'],0)
        assert len(state['undistilled'])>0
    # Synthetic profile was backed up; no provider configuration or model request.
    monkeypatch.setattr(main,'get_settings',lambda:target)
    monkeypatch.setattr('app.model_profiles.validate_saved_profiles',lambda _:None)
    app=main.create_app();app.dependency_overrides[settings_dep]=lambda:target
    with TestClient(app,headers={'Authorization':f'Bearer {target.api_token}'}) as client:
        for route in ('/api/starcore/counts',f"/api/daily/conversations/{old['one']['c']}/messages",f"/api/daily/personas/{old['one']['p']}/memory-center"):
            response=client.get(route)
            assert response.status_code==200,(route,response.text)
    notifications.reconcile(target)


@pytest.mark.parametrize('empty',[True,False])
def test_reset_then_manual_distillation_index_and_recall(old,settings,monkeypatch,empty):
    from dataclasses import replace
    from app import model_profiles
    from app.services import daily_distillation as distill, daily_recall_index as index, daily_recall_retrieval as recall
    plan=preview(old);apply(old,plan)
    target=replace(settings,db_path=old['destination'])
    from test_upgrade_v134 import upgrade as next_upgrade
    from test_upgrade_v135 import mod as upgrade135
    from test_upgrade_v136 import mod as upgrade136
    from test_upgrade_v137 import mod as upgrade137
    next_upgrade.upgrade(target.db_path)
    upgrade135.upgrade(target.db_path)
    upgrade136.upgrade(target.db_path)
    upgrade137.upgrade(target.db_path)
    from test_upgrade_v138 import mod as upgrade138
    upgrade138.upgrade(target.db_path)
    from test_upgrade_v139 import mod as upgrade139
    upgrade139.upgrade(target.db_path)
    from test_upgrade_v140 import mod as upgrade140
    upgrade140.upgrade(target.db_path)
    from test_upgrade_v141 import mod as upgrade141
    upgrade141.upgrade(target.db_path)
    from test_upgrade_v142 import mod as upgrade142
    upgrade142.upgrade(target.db_path)
    from test_upgrade_v143 import mod as upgrade143
    upgrade143.upgrade(target.db_path)
    from test_upgrade_v144 import mod as upgrade144
    upgrade144.upgrade(target.db_path)
    from migration_fixtures import load_upgrade as _lu145; _lu145(145).upgrade(target.db_path); _lu145(146).upgrade(target.db_path); _lu145(147).upgrade(target.db_path); _lu145(148).upgrade(target.db_path); _lu145(149).upgrade(target.db_path); _lu145(150).upgrade(target.db_path); _lu145(151).upgrade(target.db_path); _lu145(152).upgrade(target.db_path); _lu145(153).upgrade(target.db_path); _lu145(154).upgrade(target.db_path); _lu145(155).upgrade(target.db_path); _lu145(156).upgrade(target.db_path)
    # Save synthetic profiles through the same model config writer as the API.
    with closing(connect(target.db_path)) as conn:
        conn.execute("UPDATE daily_conversations SET distill_mode='manual' WHERE id=?",(old['one']['c'],))
    profiles={role:{'base_url':'https://provider.invalid/v1','model':'synthetic','api_key':'test',
                    'max_input_tokens':200000,'hard_input_tokens':200000}
              for role in ('assistant_primary','memory_processing')}
    (target.db_path.parent/'model_profiles.json').write_text(json.dumps(profiles))
    requests=[]
    def request(_profile,messages):
        requests.append(messages)
        source=json.loads(messages[1]['content'])['messages'][0]
        items=[] if empty else [{'content':'我会提前核对周末出行安排。','domain':'life',
            'sources':[{'kind':source['role'],'message_id':source['message_id']}],
            'event_date_precision':'unknown','epistemic_status':'reported'}]
        return {'content':json.dumps({'items':items})}
    outcome=distill.run_distillation(target,old['one']['c'],request_model=request,intent='manual')
    assert outcome['atomic_count']==(0 if empty else 1) and len(requests)==1
    with closing(connect(target.db_path)) as conn:
        assert not distill.pending_state(conn,old['one']['c'],0)['undistilled']
    jobs=index.claim_jobs(target)
    if empty:
        assert not jobs
    else:
        assert jobs and all(job['source_kind']=='atomic_memory' for job in jobs)
        assert all(index.run_job(target,job)=='succeeded' for job in jobs)
        result=recall.retrieve(target,persona_id=old['one']['p'],query='周末出行')
        assert result['keyword'] and all(hit['source']['source_kind']=='atomic_memory' for hit in result['keyword'])


def test_notification_scope_uses_kind_and_explicit_persona(old):
    # IDs are unique per table, not globally. A retained topic can share an ID
    # with a reset batch; NULL-owner notifications still need a typed source.
    ident=old['one']['batch']
    with sqlite3.connect(old['source']) as conn:
        conn.execute("INSERT INTO daily_topics(id,persona_id,name,normalized_name,status,round_started_at,round_expires_at,created_at,updated_at) VALUES (?,?,'别人人格主题','other-topic','active','now','later','now','now')",(ident,old['two']['p']))
        for key,persona in [('other',old['two']['p']),('null-owner',None)]:
            conn.execute("INSERT INTO starcore_notifications(dedupe_key,category,kind,persona_id,source_kind,source_id,title,body,created_at,updated_at) VALUES (?,'action','topic_blocked',?,'topic',?,'保留','内容','now','now')",(key,persona,ident))
    plan=preview(old);apply(old,plan)
    with closing(sqlite3.connect(old['destination'])) as conn:
        assert conn.execute("SELECT closed_at FROM starcore_notifications WHERE dedupe_key IN ('other','null-owner')").fetchall()==[(None,),(None,)]


def test_target_default_partial_uniqueness_and_index_source_gate(old):
    plan=preview(old);apply(old,plan)
    with closing(sqlite3.connect(old['destination'])) as conn:
        conn.execute('PRAGMA foreign_keys=ON')
        row=m.rows(conn,'daily_distillations')[0]
        row.pop('output_kind');row.update(id='new-failed',status='failed')
        names=list(row)
        insert=f'INSERT INTO daily_distillations ({",".join(map(m.q,names))}) VALUES ({",".join("?" for _ in names)})'
        conn.execute(insert,[row[k] for k in names])
        assert conn.execute("SELECT output_kind FROM daily_distillations WHERE id='new-failed'").fetchone()==('atomic',)
        row.update(id='duplicate-success',status='succeeded')
        with pytest.raises(sqlite3.IntegrityError,match='UNIQUE'):conn.execute(insert,[row[k] for k in names])
        with pytest.raises(sqlite3.IntegrityError,match='CHECK'):
            conn.execute("INSERT INTO daily_recall_index_jobs(id,persona_id,source_kind,entity_id,target_revision_id,body_sha256,parser_version,generation,created_at,updated_at) VALUES ('rejected',?,'batch','old','old',?,'v1',1,'now','now')",(old['two']['p'],'a'*64))
        with pytest.raises(sqlite3.IntegrityError,match='FOREIGN KEY'):
            conn.execute("INSERT INTO daily_memory_events(persona_id,card_id,type,created_at) VALUES (?,'not-a-card','bad','now')",(old['two']['p'],))


def test_backup_restores_a_separate_database_and_files(old):
    import os
    plan=preview(old)
    restored=old['backup'].parent/'restored';restored.mkdir()
    with closing(m.open_ro(old['backup']/'snapshot.db')) as snapshot, closing(sqlite3.connect(restored/'source.db')) as recovered:
        snapshot.backup(recovered);m.healthy(recovered)
        assert list(recovered.iterdump())==source_dump(old)
    for no,entry in enumerate(plan['files'].values()):
        dest=restored/str(no)
        shutil.copyfile(old['backup']/'files'/entry['sha256'],dest)
        os.chmod(dest,entry['mode'])
        assert m._file_hash(dest)==entry['sha256']
        assert dest.stat().st_mode & 0o777==entry['mode']


def test_preview_target_drift_and_cli_repetition_refused(old,monkeypatch):
    import subprocess
    import sys
    plan=preview(old)
    changed=old['backup']/'changed-target.sql'
    changed.write_text(m.TARGET_SCHEMA.read_text()+"\nCREATE INDEX drift ON daily_topics(name);\n")
    with monkeypatch.context() as patch:
        patch.setattr(m,'TARGET_SCHEMA',changed)
        with pytest.raises(RuntimeError,match='target schema changed'):apply(old,plan)
    # Actual standalone CLI imports frozen migration files without app startup.
    command=[sys.executable,str(ROOT/'scripts/upgrade_v133.py'),'apply','--plan',str(old['backup']/'plan.json'),'--confirm-plan',plan['plan_sha256']]
    result=subprocess.run(command,capture_output=True,text=True)
    assert result.returncode==0,result.stderr
    again=subprocess.run(command,capture_output=True,text=True)
    assert again.returncode!=0 and 'already exists' in again.stderr


def test_published_database_survives_receipt_failure_with_recovery_marker(old,monkeypatch):
    plan=preview(old)
    original=m.write_json
    def fail_receipt(path,value):
        if path.name=='receipt.json':raise OSError('synthetic receipt failure')
        return original(path,value)
    monkeypatch.setattr(m,'write_json',fail_receipt)
    with pytest.raises(OSError,match='receipt failure'):apply(old,plan)
    prepared=json.loads((old['backup']/'prepared.json').read_text())
    assert prepared['database_sha256']==m._file_hash(old['destination'])
    with closing(m.open_ro(old['destination'])) as conn:m.healthy(conn)
    with pytest.raises(RuntimeError,match='already exists'):apply(old,plan)


def test_published_upgrade_chain_is_a_valid_source_layout(old):
    from historical_schema_fixtures import read_historical_schema
    import sys
    published=old['source'].parent/'published.db'
    base = read_historical_schema(125)
    with sqlite3.connect(published) as conn:
        conn.executescript(base)
        conn.execute("INSERT INTO meta VALUES ('schema_version','125','now')")
    for version in range(126,133):
        spec=importlib.util.spec_from_file_location('published_source_'+str(version),ROOT/f'scripts/upgrade_v{version}.py')
        module=importlib.util.module_from_spec(spec);sys.modules[spec.name]=module;spec.loader.exec_module(module)
        module.upgrade(published)
    with closing(sqlite3.connect(published)) as out, closing(m.open_ro(old['source'])) as source:
        # Physical column positions differ after ADD COLUMN. Copy by field name.
        assert m.schema_signature(out)!=m.schema_signature(source)
        assert m.source_signature(out)==m.source_signature(source)
        out.execute('PRAGMA foreign_keys=ON');out.execute('BEGIN');out.execute('PRAGMA defer_foreign_keys=ON')
        out.execute('DELETE FROM meta')
        for table in m.tables(source):
            for record in m.rows(source,table):
                names=list(record)
                out.execute(f'INSERT INTO {m.q(table)} ({",".join(map(m.q,names))}) VALUES ({",".join("?" for _ in names)})',[record[n] for n in names])
        out.commit();m.healthy(out)
    plan=preview(old,source=published)
    apply(old,plan)
    with closing(m.open_ro(old['destination'])) as out, closing(m.reference_schema(m.TARGET_SCHEMA)) as fresh:
        assert m.schema_signature(out)==m.schema_signature(fresh)
    # Source normalization must retain semantic constraints and predicates.
    with sqlite3.connect(published) as source:
        source.execute('DROP INDEX idx_daily_distillations_active_digest')
        source.execute("CREATE UNIQUE INDEX idx_daily_distillations_active_digest ON daily_distillations(conversation_id,digest) WHERE status='running'")
        with pytest.raises(RuntimeError,match='source schema differs'):m.assert_source(source)
