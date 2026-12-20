"""Synthetic atomic consumers and a projection with retired schema objects absent.

This is a B2 consumer fixture, not the B4 migration or a runtime reset tool.
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import tempfile
from pathlib import Path

from app.clock import utcnow_iso
from app.db import connect, tx
from app.ids import new_id
from app.services import daily_atomic_memories as atoms, daily_digest_store
from memory_fixtures import _seed_turns

OLD_TABLES = frozenset({
    'daily_material_pool', 'daily_material_judgements', 'daily_material_dispositions',
    'daily_topic_rounds', 'daily_topic_round_materials', 'daily_topic_synthesis_runs',
    'daily_topic_coverage_checks', 'daily_topic_coverage_items', 'daily_topic_manual_ops',
    'daily_topic_digest_sources', 'daily_memories', 'daily_memory_revisions',
    'daily_memory_sources', 'daily_memory_emotion_cards', 'daily_memory_embeddings',
    'daily_memory_recall_state', 'daily_self_awareness_t2_sources',
})
OLD_VIEW = 'daily_memory_catalog'


def without_legacy_tables(settings):
    """Current consumer tests now run the actual v133 target, not a projection."""
    assert settings.root.resolve().is_relative_to(Path(tempfile.gettempdir()).resolve())
    assert settings.root.name.startswith('aevora-test-')
    with sqlite3.connect(settings.db_path) as conn:
        names = {r[0] for r in conn.execute('SELECT name FROM sqlite_schema')}
        assert not (OLD_TABLES | {OLD_VIEW}) & names
        assert conn.execute('PRAGMA foreign_key_check').fetchall() == []
        assert conn.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'


def seed_atomic(client, settings, content='我记得一起规划周末出行。', *, persona=None, batch_id=None):
    persona = persona or client.post('/api/daily/personas', json={'label': '原子消费者测试'}).json()['id']
    conversation = client.post('/api/daily/conversations', json={'persona_id': persona}).json()['id']
    _seed_turns(settings, conversation, 1)
    now, batch = utcnow_iso(), batch_id or new_id('batch')
    c = connect(settings.db_path)
    try:
        messages = [dict(r) for r in c.execute('SELECT id,content FROM daily_source_messages WHERE conversation_id=?', (conversation,))]
        user = messages[0]['id']
        sha = hashlib.sha256(messages[0]['content'].encode()).hexdigest()
        domain = c.execute("SELECT id FROM daily_domains WHERE persona_id=? AND system_key='life'", (persona,)).fetchone()[0]
        with tx(c):
            c.execute("INSERT INTO daily_distillations (id,conversation_id,persona_id,status,retain_count,first_turn_seq,last_turn_seq,message_count,char_count,digest,scope_json,output_kind,operation_id,atomic_count,is_empty_ok,created_at,updated_at) VALUES (?,?,?,'succeeded',0,1,1,1,9,?,?,'atomic',?,1,0,?,?)",
                      (batch, conversation, persona, hashlib.sha256(batch.encode()).hexdigest(),
                       json.dumps({'messages': [{'kind': 'user', 'message_id': user, 'content_sha256': sha}]}), batch, now, now))
            created = atoms.insert_batch_atomic_memories_tx(c, settings, batch_id=batch, persona_id=persona,
                conversation_id=conversation, items=[{'content': content, 'domain_id': domain, 'event_date': None,
                'event_date_precision': 'unknown', 'epistemic_status': 'reported', 'cues': ['周末出行'],
                'entities': [], 'importance': .6, 'sources': [{'kind': 'user', 'message_id': user,
                'content_sha256': sha, 'turn_id': f'turn_{conversation}_1'}]}], enqueue_index=False)
    finally:
        c.close()
    atom = atoms.read_atomic_memory(settings, created[0]['id'], persona_id=persona)
    return {'p': persona, 'c': conversation, 'user': user, 'batch': batch, 'atomic': atom}


def seed_topic(settings, case, title='周末出行', *, ids=None, body='我和你讨论了周末出行的安排。'):
    topic, digest, revision = ids or (new_id('topic'), new_id('digest'), new_id('digestrev'))
    path = daily_digest_store._digest_path(case['p'], topic, revision)
    sha = daily_digest_store._write_digest_file(settings, path, body)
    c = connect(settings.db_path)
    try:
        now = utcnow_iso()
        with tx(c):
            c.execute("INSERT INTO daily_topics (id,persona_id,name,normalized_name,status,domain_id,created_at,updated_at) VALUES (?,?,?,?,'active',?,?,?)",
                      (topic,case['p'],title,title + topic,case['atomic']['domain_id'],now,now,))
            c.execute('INSERT INTO daily_topic_digests (id,persona_id,topic_id,created_at,updated_at) VALUES (?,?,?,?,?)',
                      (digest, case['p'], topic, now, now))
            c.execute("INSERT INTO daily_topic_digest_revisions (id,digest_id,persona_id,topic_id,revision_no,title,relative_path,sha256,body_chars,state,created_at) VALUES (?,?,?,?,1,?,?,?,?,'current',?)",
                      (revision, digest, case['p'], topic, title, path, sha, len(body), now))
            c.execute('UPDATE daily_topic_digests SET current_revision_id=? WHERE id=?', (revision, digest))
            c.execute("INSERT INTO daily_topic_digest_atomic_sources (id,digest_revision_id,persona_id,topic_id,atomic_memory_id,atomic_revision_id,disposition,created_at) VALUES (?,?,?,?,?,?,'cited',?)",
                      (new_id('atomsrc'), revision, case['p'], topic, case['atomic']['id'], case['atomic']['revision_id'], now))
    finally:
        c.close()
    return {'id': topic, 'digest_id': digest, 'revision_id': revision, 'body': body}


def seed_sourced_atomic(settings, persona, conversation, refs, *, content='只存在于原子正文的秘密词：月球基地。'):
    import hashlib
    from app.clock import utcnow_iso
    batch = new_id('batch')
    now = utcnow_iso()
    conn = connect(settings.db_path)
    try:
        domain = conn.execute("SELECT id FROM daily_domains WHERE persona_id=? AND system_key='life'", (persona,)).fetchone()[0]
        sources = []
        for ref in refs:
            table = 'daily_source_messages' if ref['kind']=='user' else 'daily_messages'
            row = conn.execute(f'SELECT content,turn_id FROM {table} WHERE id=?', (ref['id'],)).fetchone()
            sources.append({'kind':ref['kind'],'message_id':ref['id'],'content_sha256':hashlib.sha256(row['content'].encode()).hexdigest(),'turn_id':row['turn_id']})
        with tx(conn):
            conn.execute("INSERT INTO daily_distillations (id,conversation_id,persona_id,status,retain_count,first_turn_seq,last_turn_seq,message_count,char_count,digest,scope_json,output_kind,created_at,updated_at) VALUES (?,?,?,'succeeded',0,1,1,1,1,?,'{\"messages\":[]}','atomic',?,?)", (batch,conversation,persona,batch,now,now))
            atom = atoms.insert_batch_atomic_memories_tx(conn,settings,batch_id=batch,persona_id=persona,conversation_id=conversation,items=[{'content':content,'domain_id':domain,'event_date':None,'event_date_precision':'unknown','epistemic_status':'reported','cues':[],'entities':[],'importance':.6,'sources':sources}],enqueue_index=False)[0]
    finally:
        conn.close()
    return atoms.read_atomic_memory(settings,atom['id'],persona_id=persona)
