"""Publish new, permanently nightly-locked topics from verified external files."""
from __future__ import annotations

import hashlib
import re
import sqlite3

from ..clock import utcnow_iso
from ..db import connect, tx
from ..errors import Conflict, InvalidRequest, NotFound
from ..ids import canonical_digest, new_id
from . import daily_domains, daily_memory_events, daily_memory_store as store, daily_recall_index
from . import daily_memory_import_files as files

SOURCE_FIELDS = ('file_path', 'sha256', 'snapshot_path', 'offset_chars', 'excerpt', 'source_time', 'source_label')


def _text(value, label, limit):
    if not isinstance(value, str) or not value.strip() or len(value.strip()) > limit:
        raise InvalidRequest(f'{label}不能为空且须不超过{limit}字符')
    return value.strip()


def annotation(source):
    return f"【{source['source_time']}。来源于{source['source_label']}】"


def file_sources(conn, persona, revision):
    return [dict(row) for row in conn.execute(
        'SELECT id,file_path,sha256,offset_chars,excerpt,source_time,source_label,carried_from_revision_id,created_at '
        'FROM daily_topic_digest_file_sources WHERE persona_id=? AND digest_revision_id=? ORDER BY id',
        (persona, revision))]


def carry_sources(conn, persona, previous, revision, now):
    for source in conn.execute('SELECT * FROM daily_topic_digest_file_sources WHERE persona_id=? AND digest_revision_id=?',
                               (persona, previous)).fetchall():
        conn.execute(
            'INSERT INTO daily_topic_digest_file_sources '
            '(id,digest_revision_id,persona_id,file_path,sha256,snapshot_path,offset_chars,excerpt,source_time,source_label,carried_from_revision_id,created_at) '
            'VALUES (?,?,?,?,?,?,?,?,?,?,?,?)',
            (new_id('filesrc'), revision, persona, *(source[field] for field in SOURCE_FIELDS), previous, now))


def check_annotations(conn, persona, previous, body):
    sources = file_sources(conn, persona, previous)
    for source in sources:
        if annotation(source) not in body:
            raise InvalidRequest('导入主题修订必须保留各原记忆时间与来源标注：' + annotation(source))


def _prepare_sources(settings, persona, evidence):
    if not isinstance(evidence, list) or not 1 <= len(evidence) <= 8:
        raise InvalidRequest('导入主题必须提供1至8条真实文件证据')
    prepared, loaded, seen = [], {}, set()
    for source in evidence:
        if not isinstance(source, dict) or set(source) != {'path', 'sha256', 'offset_chars', 'excerpt', 'source_time', 'source_label'}:
            raise InvalidRequest('文件证据字段无效')
        path = _text(source['path'], '证据路径', 1024)
        expected = source['sha256']
        if not isinstance(expected, str) or not re.fullmatch('[a-f0-9]{64}', expected):
            raise InvalidRequest('文件证据须提供读取结果中的 SHA-256')
        offset = source['offset_chars']
        files.page_range(offset, 1)
        # Preserve exact excerpt including whitespace; no normalization for hashes/offsets.
        excerpt = source['excerpt']
        if not isinstance(excerpt, str) or not excerpt.strip() or len(excerpt) > 2000:
            raise InvalidRequest('每条证据摘录须为1至2000字符')
        moment = _text(source['source_time'], '原记忆时间', 80)
        label = _text(source['source_label'], '原记忆来源', 100)
        if any(c in moment + label for c in ('\n', '\r', '【', '】')):
            raise InvalidRequest('时间与来源须为单行原始标注')
        if path not in loaded:
            loaded[path] = files.load_file(settings, persona, path)
        text, sha, _ = loaded[path]
        if sha != expected:
            raise Conflict('证据文件已变化，请重新读取后再导入')
        if text[offset:offset + len(excerpt)] != excerpt:
            raise InvalidRequest('证据摘录与文件指定位置不符')
        if moment not in text or label not in text:
            raise InvalidRequest('原记忆时间和来源必须能在证据文件中核实，不能使用当前对话时间补造')
        identity = (path, sha, offset, excerpt)
        if identity in seen:
            raise InvalidRequest('同一次导入不能重复引用同一条文件证据')
        seen.add(identity)
        snapshot = f'personas/{persona}/import-evidence/{sha}.txt'
        prepared.append({'file_path': path, 'sha256': sha, 'snapshot_path': snapshot,
                         'offset_chars': offset, 'excerpt': excerpt, 'source_time': moment, 'source_label': label})
    # Evidence copies are immutable and written before the publishing transaction.
    for path, (text, sha, _) in loaded.items():
        store._atomic_write(store._memory_root(settings), f'personas/{persona}/import-evidence/{sha}.txt', text, sha)
    return prepared


def _receipt(conn, persona, key, digest):
    prior = conn.execute('SELECT * FROM daily_imported_topic_receipts WHERE persona_id=? AND idempotency_key=?', (persona, key)).fetchone()
    if prior:
        if prior['request_digest'] != digest:
            raise Conflict('同一导入标识不能用于不同请求')
        return {'topic_id': prior['topic_id'], 'revision_id': prior['revision_id'],
                'nightly_locked': True, 'imported_at': prior['imported_at'], 'edit_actor': 'assistant'}
    return None


def _check_target(conn, persona, domain, normalized):
    if not conn.execute("SELECT 1 FROM daily_personas WHERE id=? AND status='active'", (persona,)).fetchone():
        raise NotFound('人格不存在或已不可用')
    if not conn.execute("SELECT 1 FROM daily_domains WHERE id=? AND persona_id=? AND status='active' AND (system_key IS NULL OR system_key!='private')", (domain, persona)).fetchone():
        raise InvalidRequest('请选择当前人格的活跃普通域；私密信箱不属于主题导入范围')
    if conn.execute('SELECT 1 FROM daily_topics WHERE persona_id=? AND normalized_name=?', (persona, normalized)).fetchone():
        raise Conflict('同名主题已存在（含归档），导入仅允许新建；请核对名称')
    proposed = conn.execute("SELECT proposed_title FROM daily_nightly_plan_items WHERE persona_id=? AND proposed_title IS NOT NULL AND action='create_topic' AND status IN ('planned','running','artifact_ready')", (persona,))
    if any(daily_domains.normalize_name(row[0]) == normalized for row in proposed):
        raise Conflict('夜间计划已占用该主题名称，请等待本轮完成')


def create_topic(settings, persona, *, name, domain_id, body, evidence, idempotency_key):
    files.require_persona(settings, persona)
    name = ' '.join(_text(name, '主题名', 200).split())
    body = _text(body, '摘要正文', settings.topic_digest_body_chars)
    domain = _text(domain_id, '归属域', 128)
    key = _text(idempotency_key, '导入幂等标识', 128)
    if len(key) < 8:
        raise InvalidRequest('导入幂等标识须为8至128字符')
    request = canonical_digest({'name': name, 'domain': domain, 'body': body, 'evidence': evidence})
    normalized = daily_domains.normalize_name(name)
    conn = connect(settings.db_path)
    try:
        prior = _receipt(conn, persona, key, request)
        if prior:
            return prior
        _check_target(conn, persona, domain, normalized)
    finally:
        conn.close()
    sources = _prepare_sources(settings, persona, evidence)
    markers = list(dict.fromkeys(annotation(source) for source in sources))
    body = '\n'.join(marker for marker in markers if marker not in body) + '\n\n' + body
    body = body.strip()
    if len(body) > settings.topic_digest_body_chars:
        raise InvalidRequest('添加原记忆时间与来源后摘要超出正文上限，请缩短正文')
    topic, digest_id, revision = new_id('topic'), new_id('digest'), new_id('digestrev')
    sha = hashlib.sha256(body.encode()).hexdigest()
    path = f'personas/{persona}/topic-digests/{topic}/revisions/{revision}-{sha}.md'
    store._atomic_write(store._memory_root(settings), path, body, sha)
    now = utcnow_iso()
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            prior = _receipt(conn, persona, key, request)
            if prior:
                return prior
            _check_target(conn, persona, domain, normalized)
            conn.execute("INSERT INTO daily_topics(id,persona_id,domain_id,name,normalized_name,status,origin,nightly_locked,created_at,updated_at) VALUES (?,?,?,?,?,'active','model',1,?,?)", (topic, persona, domain, name, normalized, now, now))
            conn.execute("INSERT INTO daily_topic_digests(id,persona_id,topic_id,current_revision_id,status,created_at,updated_at) VALUES (?,?,?,?,'ok',?,?)", (digest_id, persona, topic, revision, now, now))
            conn.execute("INSERT INTO daily_topic_digest_revisions(id,digest_id,persona_id,topic_id,revision_no,title,relative_path,sha256,body_chars,state,model_role,prompt_version,created_at,edit_actor) VALUES (?,?,?,?,1,?,?,?,?,'current','assistant','memory_import_v1',?,'assistant')", (revision, digest_id, persona, topic, name, path, sha, len(body), now))
            for source in sources:
                conn.execute('INSERT INTO daily_topic_digest_file_sources(id,digest_revision_id,persona_id,file_path,sha256,snapshot_path,offset_chars,excerpt,source_time,source_label,created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)', (new_id('filesrc'), revision, persona, *(source[field] for field in SOURCE_FIELDS), now))
            conn.execute('INSERT INTO daily_imported_topic_receipts VALUES (?,?,?,?,?,?)', (persona, key, request, topic, revision, now))
            daily_recall_index.enqueue_for_digest(conn, settings, persona_id=persona, topic_id=topic, digest_id=digest_id, revision_id=revision, body_sha256=sha)
            daily_memory_events._event(conn, persona_id=persona, event_type='daily.topic.digest.imported', payload={'topic_id': topic, 'revision_id': revision, 'edit_actor': 'assistant', 'source_count': len(sources)})
    except sqlite3.IntegrityError:
        raise Conflict('主题名或导入标识已被其他请求占用，请重新查看目录') from None
    finally:
        conn.close()
    return {'topic_id': topic, 'revision_id': revision, 'nightly_locked': True, 'imported_at': now, 'edit_actor': 'assistant'}


def read_evidence(settings, persona, source_id, *, offset_chars=0, limit_chars=8000, budget=None):
    files.page_range(offset_chars, limit_chars)
    files.require_persona(settings, persona)
    conn = connect(settings.db_path)
    try:
        source = conn.execute('SELECT s.* FROM daily_topic_digest_file_sources s JOIN daily_topic_digest_revisions r ON r.id=s.digest_revision_id AND r.persona_id=s.persona_id WHERE s.id=? AND s.persona_id=?', (source_id, persona)).fetchone()
        if not source:
            raise NotFound('导入证据不存在或不属于当前人格')
    finally:
        conn.close()
    text = store._read_revision_file(settings, {'relative_path': source['snapshot_path'], 'sha256': source['sha256']})
    shown = text[offset_chars:offset_chars + limit_chars]
    files.charge_read(budget, len(shown))
    return {'id': source_id, 'path': source['file_path'], 'sha256': source['sha256'],
            'source_time': source['source_time'], 'source_label': source['source_label'],
            'body': shown, 'offset_chars': offset_chars, 'next_offset_chars': offset_chars + len(shown),
            'truncated': offset_chars + len(shown) < len(text), 'body_chars': len(text)}
