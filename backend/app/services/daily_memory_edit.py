"""Owner text corrections. Keep evidence and past downstream products intact."""
from __future__ import annotations

import hashlib
import json

from ..clock import utcnow_iso
from ..db import connect, tx
from ..errors import Conflict, InvalidRequest, NotFound
from ..ids import canonical_digest, new_id
from . import daily_memory_browser as browser
from . import daily_memories, daily_self_awareness, daily_core_memories, daily_recall_index


def revise(settings, persona, kind, ident, title, body, expected, key):
    if kind not in ('memory', 'card', 'cognition', 'core', 'topic'):
        raise InvalidRequest('该阶段是历史处理记录，不能直接改写；请修订正式产物')
    with browser.reading(settings) as conn:
        browser._persona(conn, persona)
        head = browser._head(conn, persona, kind, ident)
        if head.get('status') != 'active':
            raise Conflict('当前条目不可编辑；归档或不一致的记录保持原状')
        if kind == 'topic':
            return _topic_revision(settings, persona, ident, title, body, expected, key)
        _, table, parent = browser.SPECS[kind]
        if conn.execute(f'SELECT 1 FROM {table} WHERE id=? AND {parent}=? AND persona_id=?', (expected, ident, persona)).fetchone() is None:
            raise NotFound('基准版本不存在或不属于当前记录')
        if kind in ('memory', 'card'):
            refs = daily_memories._revision_sources(conn, kind, expected)
            extra = {}
            if kind == 'card':
                extra['card_type'] = head['card_type']
                extra['memory_ids'] = [r[0] for r in conn.execute('SELECT memory_id FROM daily_memory_emotion_cards WHERE card_id=? AND persona_id=?', (ident, persona))]
                topic = conn.execute('SELECT topic_id FROM daily_topic_emotion_cards WHERE card_id=? AND persona_id=?', (ident, persona)).fetchone()
                extra['topic_id'] = topic[0] if topic else None
            result = daily_memories._save_revision(
                settings, kind, persona, title, body, refs, key,
                entity_id=ident, expected_revision_id=expected, edit_actor='owner', **extra)
        elif kind == 'cognition':
            memories = [r[0] for r in conn.execute('SELECT memory_id FROM daily_self_awareness_t2_sources WHERE revision_id=? AND persona_id=? ORDER BY source_no', (expected, persona))]
            chat = conn.execute('SELECT source_user_message_id FROM daily_self_awareness_chat_sources WHERE revision_id=? AND persona_id=?', (expected, persona)).fetchone()
            cards = [r[0] for r in conn.execute('SELECT card_id FROM daily_self_awareness_card_sources WHERE revision_id=? AND persona_id=? ORDER BY source_no', (expected, persona))]
            result = daily_self_awareness._save_revision(
                settings, persona, title, body, key, entity_id=ident, expected_revision_id=expected,
                source_memory_ids=memories, origin=head['origin'],
                chat_source_user_message_id=chat[0] if chat else None,
                card_source_ids=cards, preserve_card_revisions=head['origin'] == 'reflection', edit_actor='owner')
        else:
            result = daily_core_memories._save_revision(
                settings, persona, title, body, key, [], entity_id=ident,
                expected_revision_id=expected, edit_actor='owner')
            # The legacy T4 service returns the current head on replay. Return
            # this request's own receipt even if a later revision now exists.
            own = conn.execute('SELECT id FROM daily_core_memory_revisions WHERE persona_id=? AND core_memory_id=? AND idempotency_key=?', (persona, ident, key)).fetchone()
            if own is None:
                raise Conflict('无法核对本次核心记忆修订结果')
            result = {'revision_id': own[0]}
    return {'id': ident, 'revision_id': result['revision_id']}


def _topic_revision(settings, persona, ident, title, body, expected, key):
    title = ' '.join(title.split())
    body = body.strip()
    if not title or len(title) > 200 or not body or len(body) > settings.topic_digest_body_chars:
        raise InvalidRequest(f'摘要标题须为1至200字；正文须为1至{settings.topic_digest_body_chars}字')
    digest = canonical_digest({'persona': persona, 'topic': ident, 'title': title,
                              'body': body, 'expected': expected, 'key': key})
    revision_id = 'digestrev_' + hashlib.sha256(f'{persona}|{ident}|{key}'.encode()).hexdigest()[:32]
    sha = hashlib.sha256(body.encode()).hexdigest()
    path = f'personas/{persona}/topic-digests/{ident}/revisions/{revision_id}-{sha}.md'

    def check(conn):
        browser._persona(conn, persona)
        browser._head(conn, persona, 'topic', ident)
        prior = conn.execute('SELECT id,sha256,title FROM daily_topic_digest_revisions WHERE id=? AND topic_id=? AND persona_id=?', (revision_id, ident, persona)).fetchone()
        if prior:
            receipt = conn.execute("SELECT payload FROM daily_memory_events WHERE persona_id=? AND type='daily.topic.digest.owner_revised' AND json_extract(payload,'$.revision_id')=?", (persona, revision_id)).fetchone()
            if not receipt or json.loads(receipt[0]).get('request_digest') != digest:
                raise Conflict('同一保存标识不能用于不同的摘要修改')
            return None
        head = conn.execute('SELECT * FROM daily_topic_digests WHERE topic_id=? AND persona_id=?', (ident, persona)).fetchone()
        if not head or head['current_revision_id'] != expected:
            raise Conflict('主题摘要已变化，请重新读取并核对后保存')
        if conn.execute("SELECT 1 FROM daily_topic_synthesis_runs WHERE topic_id=? AND persona_id=? AND status IN ('running','synthesizing') AND lease_until>?", (ident, persona, utcnow_iso())).fetchone():
            raise Conflict('该主题正在生成摘要，请等本次生成结束再编辑')
        return dict(head)

    with browser.reading(settings) as conn:
        if check(conn) is None:
            return {'id': ident, 'revision_id': revision_id}
    # Unique content path is immutable even if another request reuses a key.
    # A failed DB commit may leave an unreferenced file; never remove old files.
    daily_memories._atomic_write(daily_memories._memory_root(settings), path, body, sha)
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            head = check(conn)
            if head is None:
                return {'id': ident, 'revision_id': revision_id}
            now = utcnow_iso()
            number = conn.execute('SELECT COALESCE(MAX(revision_no),0)+1 FROM daily_topic_digest_revisions WHERE digest_id=?', (head['id'],)).fetchone()[0]
            conn.execute("UPDATE daily_topic_digest_revisions SET state='superseded' WHERE id=? AND state='current'", (expected,))
            conn.execute("INSERT INTO daily_topic_digest_revisions (id,digest_id,persona_id,topic_id,revision_no,title,relative_path,sha256,body_chars,state,model_role,prompt_version,created_at) VALUES (?,?,?,?,?,?,?,?,?,'current','owner','',?)", (revision_id, head['id'], persona, ident, number, title, path, sha, len(body), now))
            sources = conn.execute('SELECT * FROM daily_topic_digest_sources WHERE revision_id=? AND persona_id=?', (expected, persona)).fetchall()
            for source in sources:
                conn.execute('INSERT INTO daily_topic_digest_sources (id,revision_id,persona_id,topic_id,material_id,material_revision_id,judgement_id,disposition_id,carried_from_revision_id,cited_paragraphs,created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)', (new_id('digsrc'), revision_id, persona, ident, source['material_id'], source['material_revision_id'], source['judgement_id'], source['disposition_id'], expected, source['cited_paragraphs'], now))
            conn.execute('UPDATE daily_topic_digests SET current_revision_id=?,updated_at=? WHERE id=? AND current_revision_id=?', (revision_id, now, head['id'], expected))
            conn.execute('UPDATE daily_topics SET updated_at=? WHERE id=? AND persona_id=?', (now, ident, persona))
            daily_recall_index.enqueue_for_digest(conn, settings, persona_id=persona, topic_id=ident, digest_id=head['id'], revision_id=revision_id, body_sha256=sha)
            daily_memories._event(conn, persona_id=persona, event_type='daily.topic.digest.owner_revised', payload={'topic_id': ident, 'revision_id': revision_id, 'previous_revision_id': expected, 'edit_actor': 'owner', 'request_digest': digest})
    finally:
        conn.close()
    return {'id': ident, 'revision_id': revision_id}
