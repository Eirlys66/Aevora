"""Read-only unified activity summaries from committed ledgers, with explicit read receipts.

No model calls, task recovery or body-file reads. Each response uses one SQLite
snapshot; retries and per-topic material dispositions are deduplicated here.
"""
import base64
from collections import Counter
from contextlib import closing
import json
from urllib.parse import quote, urlencode

from ..clock import utcnow_iso
from ..db import connect, tx
from ..errors import InvalidRequest, NotFound
from .notifications import _readonly
from .notification_activity_issues import atomic_issues, nightly_issues
from .notification_activity_wakes import get_turn_process, summarize_wake
from .notification_activity_extra import summarize_cognition, summarize_letter, summarize_user_profile
from .daily_background_settings import read as background_settings


_VALID_KINDS = frozenset({'atomic', 'nightly', 'wake', 'cognition', 'user_profile', 'letter'})

_SOURCES = """
WITH activities AS (
 SELECT 'atomic' kind, COALESCE(d.operation_id,d.id) source_id,
 d.conversation_id, d.persona_id, MIN(d.created_at) created_at, MAX(d.updated_at) updated_at
 FROM daily_distillations d JOIN daily_conversations c ON c.id=d.conversation_id
 JOIN daily_personas p ON p.id=d.persona_id
 WHERE p.status='active' AND c.archived_at IS NULL
 GROUP BY d.persona_id,d.conversation_id,COALESCE(d.operation_id,d.id)
 UNION ALL
 SELECT 'nightly',r.id,NULL,r.persona_id,r.created_at,r.updated_at
 FROM daily_nightly_runs r JOIN daily_personas p ON p.id=r.persona_id WHERE p.status='active'
 UNION ALL
 SELECT 'wake',w.idempotency_key,w.conversation_id,w.persona_id,w.created_at,w.updated_at
 FROM daily_autonomous_wake_claims w
 JOIN daily_conversations c ON c.id=w.conversation_id
 JOIN daily_personas p ON p.id=w.persona_id
 WHERE p.status='active' AND c.archived_at IS NULL
 UNION ALL
 SELECT 'cognition',cr.id,NULL,cr.persona_id,cr.created_at,COALESCE(cr.finished_at,cr.started_at,cr.created_at)
 FROM daily_cognition_review_runs cr JOIN daily_personas p ON p.id=cr.persona_id WHERE p.status='active'
 UNION ALL
 SELECT 'user_profile',pj.job_key,NULL,NULL,pj.created_at,pj.updated_at
 FROM daily_user_profile_jobs pj
 UNION ALL
 SELECT 'letter',pl.id,pl.conversation_id,pl.persona_id,pl.created_at,pl.updated_at
 FROM daily_private_letters pl JOIN daily_personas p ON p.id=pl.persona_id
 WHERE p.status='active' AND pl.status='active'
)
"""


def _encode(value):
    return base64.urlsafe_b64encode(json.dumps(value, separators=(',', ':')).encode()).decode().rstrip('=')


def _decode(value, size):
    try:
        parts = json.loads(base64.b64decode(value + '=' * (-len(value) % 4), altchars=b'-_', validate=True))
        if not isinstance(parts, list) or len(parts) != size or any(not isinstance(p, str) for p in parts):
            raise ValueError
        return parts
    except (ValueError, UnicodeError):
        raise InvalidRequest('动态标识或分页位置无效') from None


def _key(row):
    return _encode([row['kind'], row['conversation_id'] or '', row['source_id']])


def _atomic(conn, row):
    rows = conn.execute(
        'SELECT rowid AS ordinal,id,digest,status,last_turn_seq,message_count,remainder_messages,atomic_count,is_empty_ok,error_code,updated_at '
        'FROM daily_distillations WHERE conversation_id=? '
        'AND COALESCE(operation_id,id)=? ORDER BY rowid',
        (row['conversation_id'], row['source_id']),
    ).fetchall()
    logical = {}
    for batch in rows:
        prior = logical.get(batch['digest'])
        if prior is None or prior['status'] != 'succeeded':
            logical[batch['digest']] = batch
    batches = list(logical.values())
    states = Counter(b['status'] for b in batches)
    successful = [b for b in batches if b['status'] == 'succeeded']
    last = max(batches, key=lambda b: (b['last_turn_seq'], b['ordinal']))
    remaining = last['remainder_messages']
    if remaining is not None and last['status'] != 'succeeded':
        remaining += last['message_count']
    state = ('processing' if states['running'] or states['staged'] else 'failed' if states['failed']
             else 'partial' if remaining else 'completed' if remaining == 0 else 'recorded')
    unified = 'completed' if state == 'recorded' else state
    return {
        'state': state, 'unified_status': unified,
        'batches': {'total': len(batches), **{s: states[s] for s in ('succeeded', 'failed', 'running', 'staged')}},
        'message_count': sum(b['message_count'] for b in successful),
        'atomic_count': sum(b['atomic_count'] or 0 for b in successful),
        'unknown_output_batches': sum(b['atomic_count'] is None for b in successful),
        'empty_batches': sum(bool(b['is_empty_ok']) for b in successful),
        'remaining_messages': remaining, 'batch_id': last['id'],
        'needs_attention': state == 'failed',
        'issues': atomic_issues(conn, row, rows, batches),
    }


def _nightly(conn, row, *, enabled):
    run = conn.execute('SELECT id,persona_id,status,run_date,note,inspected_snapshot_json,fail_count,updated_at FROM daily_nightly_runs WHERE id=?', (row['source_id'],)).fetchone()
    items = conn.execute('SELECT status,result_topic_id,result_digest_revision_id,created_topic,error_code,updated_at FROM daily_nightly_plan_items WHERE run_id=? AND persona_id=? ORDER BY rowid',
                         (run['id'], run['persona_id'])).fetchall()
    states = Counter(i['status'] for i in items)
    published = [i for i in items if i['status'] == 'succeeded' and i['result_digest_revision_id']]
    outcomes = {}
    priority = {'considered': 0, 'covered': 1, 'absorbed': 2}
    for d in conn.execute('SELECT atomic_memory_id,atomic_revision_id,outcome FROM daily_atomic_topic_dispositions '
                          'WHERE run_id=? AND persona_id=?', (run['id'], run['persona_id'])):
        key = (d['atomic_memory_id'], d['atomic_revision_id'])
        if key not in outcomes or priority[d['outcome']] > priority[outcomes[key]]:
            outcomes[key] = d['outcome']
    material_counts = Counter(outcomes.values())
    snapshot = json.loads(run['inspected_snapshot_json'])
    inspected = set(snapshot.items())
    new_topics = {i['result_topic_id'] for i in published if i['created_topic'] == 1 and i['result_topic_id']}
    updated_topics = {i['result_topic_id'] for i in published if i['created_topic'] == 0 and i['result_topic_id']} - new_topics
    st = run['status']
    if st in {'planning', 'executing'}:
        unified = 'processing'
    elif st == 'failed':
        unified = 'failed'
    elif st == 'skipped':
        unified = 'skipped'
    elif states['failed'] > 0 or states['invalidated'] > 0:
        unified = 'partial'
    else:
        unified = 'completed'
    return {
        'state': st, 'unified_status': unified, 'run_date': run['run_date'],
        'skip_reason': run['note'] if run['note'] in {'zero_pending', 'below_initial_threshold'} else None,
        'plans': {'total': len(items), 'effective': len(items) - states['merged'],
                  **{s: states[s] for s in ('planned', 'running', 'artifact_ready', 'succeeded', 'no_change', 'failed', 'merged', 'invalidated')}},
        'digest_count': len({i['result_digest_revision_id'] for i in published}),
        'topic_count': len({i['result_topic_id'] for i in published if i['result_topic_id']}),
        'new_topics': len(new_topics),
        'updated_topics': len(updated_topics),
        'unknown_topic_items': sum(i['created_topic'] is None for i in published),
        'materials': {'total': len(outcomes), **{s: material_counts[s] for s in priority},
                      'inspected': len(inspected), 'without_disposition': len(inspected - outcomes.keys())},
        'needs_attention': unified in {'failed', 'partial'},
        'issues': nightly_issues(run, items, enabled=enabled),
    }


def _target_for(row, stats):
    kind = row['kind']
    pid = row['persona_id']
    cid = row['conversation_id']
    if kind in {'atomic', 'nightly'}:
        params = {'panel': 'memoryCenter', 'kind': 'batch' if kind == 'atomic' else 'topic'}
        if cid:
            params.update(conversation=cid, item=stats['batch_id'])
        return '/daily/' + quote(pid, safe='') + '?' + urlencode(params)
    if kind == 'wake':
        return stats.get('reply_target') or stats.get('conversation_target')
    if kind == 'cognition':
        return '/daily/' + quote(pid, safe='') + '?' + urlencode({'panel': 'memoryCenter'})
    if kind == 'letter':
        params = {'panel': 'mailbox'}
        if cid:
            params['conversation'] = cid
        return '/daily/' + quote(pid, safe='') + '?' + urlencode(params)
    return None


def feed(settings, *, before=None, limit=20, persona_id=None, kind=None, status=None, include_noop=False):
    clauses, args = [], []
    if before:
        stamp, b_kind, b_cid, b_source = _decode(before, 4)
        clauses.append("(a.created_at,a.kind,COALESCE(a.conversation_id,''),a.source_id)<(?,?,?,?)")
        args.extend([stamp, b_kind, b_cid, b_source])
    if persona_id == '__global__':
        clauses.append('a.persona_id IS NULL')
    elif persona_id:
        clauses.append('a.persona_id=?')
        args.append(persona_id)
    if kind:
        kinds = [k.strip() for k in kind.split(',') if k.strip()]
        if any(k not in _VALID_KINDS for k in kinds):
            raise InvalidRequest('不支持的活动类型筛选')
        if kinds:
            clauses.append('a.kind IN (' + ','.join('?' for _ in kinds) + ')')
            args.extend(kinds)

    where = ('WHERE ' + ' AND '.join(clauses)) if clauses else ''

    with closing(_readonly(settings)) as conn:
        conn.execute('BEGIN')
        nightly_enabled = background_settings(conn, settings)['nightly_consolidation_enabled']
        personas = [
            {'id': r['id'], 'label': r['label']}
            for r in conn.execute("SELECT id,label FROM daily_personas WHERE status='active' ORDER BY created_at ASC").fetchall()
        ]
        # Fetch extra rows when Python-side filtering (noop folding / unified_status) is active.
        fetch_cap = min(max(limit * 4, 80), 400) if (not include_noop or status) else limit + 1
        rows = conn.execute(
            _SOURCES + 'SELECT a.*,COALESCE(p.label, \'全局\') AS persona_name,c.title AS conversation_name '
            'FROM activities a LEFT JOIN daily_personas p ON p.id=a.persona_id '
            'LEFT JOIN daily_conversations c ON c.id=a.conversation_id ' + where +
            " ORDER BY a.created_at DESC,a.kind DESC,COALESCE(a.conversation_id,'') DESC,a.source_id DESC LIMIT ?",
            (*args, fetch_cap),
        ).fetchall()

        items = []
        folded_noop_count = 0
        has_more = False
        last_emitted = None

        for idx, row in enumerate(rows):
            row_d = dict(row)
            r_kind = row_d['kind']
            if r_kind == 'atomic':
                stats = _atomic(conn, row_d)
            elif r_kind == 'nightly':
                stats = _nightly(conn, row_d, enabled=nightly_enabled)
            elif r_kind == 'wake':
                stats = summarize_wake(conn, row_d)
            elif r_kind == 'cognition':
                stats = summarize_cognition(conn, row_d)
            elif r_kind == 'user_profile':
                stats = summarize_user_profile(conn, row_d)
            elif r_kind == 'letter':
                stats = summarize_letter(conn, row_d)
            else:
                continue

            if not include_noop and r_kind == 'user_profile' and stats.get('is_noop'):
                folded_noop_count += 1
                continue
            if status and stats.get('unified_status') != status:
                continue

            if len(items) >= limit:
                has_more = True
                break

            ident = _key(row_d)
            receipt = conn.execute('SELECT read_at FROM starcore_activity_reads WHERE activity_key=?', (ident,)).fetchone()
            row_d.update(
                id=ident,
                read_at=receipt['read_at'] if receipt else None,
                stats=stats,
                target=_target_for(row_d, stats),
                has_process=(r_kind == 'wake'),
            )
            items.append(row_d)
            last_emitted = row_d

        cursor = (
            _encode([last_emitted['created_at'], last_emitted['kind'], last_emitted['conversation_id'] or '', last_emitted['source_id']])
            if has_more and last_emitted
            else None
        )
        return {
            'items': items,
            'next_before': cursor,
            'folded_noop_count': folded_noop_count,
            'personas': personas,
        }


def activity_process(settings, activity_id: str):
    kind, cid, source = _decode(activity_id, 3)
    if kind != 'wake' or not cid:
        raise NotFound('该活动没有可展开的回合执行过程')
    with closing(_readonly(settings)) as conn:
        claim = conn.execute(
            'SELECT persona_id, turn_id FROM daily_autonomous_wake_claims WHERE conversation_id=? AND idempotency_key=?',
            (cid, source),
        ).fetchone()
        if not claim:
            raise NotFound('该次唤醒记录不存在或已不可用')
        persona_id = claim['persona_id']
        turn_id = claim['turn_id']
    return get_turn_process(
        settings,
        persona_id=persona_id,
        conversation_id=cid,
        turn_id=turn_id,
        claim_key=source,
    )


def mark_read(settings, ids):
    with closing(connect(settings.db_path)) as conn, tx(conn):
        for ident in ids:
            kind, cid, source = _decode(ident, 3)
            if kind == 'atomic':
                found = conn.execute(
                    "SELECT 1 FROM daily_distillations d JOIN daily_conversations c ON c.id=d.conversation_id "
                    "JOIN daily_personas p ON p.id=d.persona_id WHERE d.conversation_id=? AND COALESCE(d.operation_id,d.id)=? "
                    "AND c.archived_at IS NULL AND p.status='active' LIMIT 1", (cid, source),
                ).fetchone()
            elif kind == 'nightly' and not cid:
                found = conn.execute("SELECT 1 FROM daily_nightly_runs r JOIN daily_personas p ON p.id=r.persona_id "
                                     "WHERE r.id=? AND p.status='active'", (source,)).fetchone()
            elif kind == 'wake' and cid:
                found = conn.execute(
                    "SELECT 1 FROM daily_autonomous_wake_claims w JOIN daily_conversations c ON c.id=w.conversation_id "
                    "JOIN daily_personas p ON p.id=w.persona_id WHERE w.conversation_id=? AND w.idempotency_key=? "
                    "AND c.archived_at IS NULL AND p.status='active'", (cid, source),
                ).fetchone()
            elif kind == 'cognition' and not cid:
                found = conn.execute(
                    "SELECT 1 FROM daily_cognition_review_runs r JOIN daily_personas p ON p.id=r.persona_id "
                    "WHERE r.id=? AND p.status='active'", (source,),
                ).fetchone()
            elif kind == 'user_profile' and not cid:
                found = conn.execute("SELECT 1 FROM daily_user_profile_jobs WHERE job_key=?", (source,)).fetchone()
            elif kind == 'letter':
                found = conn.execute(
                    "SELECT 1 FROM daily_private_letters l JOIN daily_personas p ON p.id=l.persona_id "
                    "WHERE l.id=? AND l.status='active' AND p.status='active'", (source,),
                ).fetchone()
            else:
                found = None
            if not found:
                raise NotFound('动态不存在或来源已不可用')
            conn.execute('INSERT OR IGNORE INTO starcore_activity_reads(activity_key,read_at) VALUES (?,?)',
                         (_encode([kind, cid, source]), utcnow_iso()))
    return {'ok': True}
