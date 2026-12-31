"""Global ordered durable maintenance queue. Every publication fences token/epoch/version."""
from __future__ import annotations

import copy
from datetime import timedelta
import json

from . import daily_persona_activity as activity_gate
from ..clock import iso_utc, utcnow, utcnow_iso
from ..db import connect, tx
from ..errors import Conflict, InvalidRequest, NotFound
from ..ids import new_id
from ..model_profiles import get_chat_profile
from . import daily_user_profile_store as store
from . import daily_user_profile_prompts as prompts
from .daily_user_profile_updates import _apply_analysis, _check_budget

LEASE_SECONDS = 300
MAX_ATTEMPTS = 3


def _owned(conn, job):
    return conn.execute("SELECT * FROM daily_user_profile_jobs WHERE seq=? AND status='running' "
                        "AND lease_token=? AND lease_until>?", (job['seq'], job['lease_token'], utcnow_iso())).fetchone()


def claim(settings):
    # Missing configuration neither consumes attempts nor interferes with chats.
    try:
        profile = get_chat_profile(settings, 'user_profile')
    except InvalidRequest:
        profile = None
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            row, document = store.read(conn)
            if not row['enabled']:
                return None
            now = utcnow_iso()
            conn.execute("UPDATE daily_user_profile_jobs SET status=CASE WHEN attempts<3 OR result_json IS NOT NULL "
                         "THEN 'queued' ELSE 'failed' END,lease_token=NULL,lease_until=NULL,error='维护中断，等待恢复',updated_at=? "
                         "WHERE status='running' AND lease_until<=?", (now, now))
            conn.execute("UPDATE daily_user_profile_jobs SET status='skipped',error='开关或资料版本世代已变化',updated_at=? "
                         "WHERE epoch!=? AND status IN ('queued','waiting')", (now, row['epoch']))
            if conn.execute("SELECT 1 FROM daily_user_profile_jobs WHERE status='running'").fetchone():
                return None
            _release_digest_barriers(conn)
            job = conn.execute(
                f"""SELECT j.*, {activity_gate.PROFILE_OWNER} AS activity_owner FROM daily_user_profile_jobs j WHERE status='queued'
                    AND NOT EXISTS (SELECT 1 FROM meta WHERE key='persona_paused:' || {activity_gate.PROFILE_OWNER})
                    ORDER BY seq LIMIT 1"""
            ).fetchone()
            if job is None:
                return None
            job = dict(job)
            if job["kind"] == "message" and conn.execute(
                "SELECT 1 FROM daily_turns t JOIN daily_turn_attempts a ON a.turn_id=t.id AND a.attempt_no=t.attempt_count "
                "JOIN daily_message_actions x ON x.attempt_id=a.id WHERE t.user_message_id=? "
                "AND t.status='pending' AND x.action='edit_resend'", (job["source_id"],)).fetchone():
                return None
            if profile is None and not job['result_json']:
                return None
            payload = store.loads(job['payload'])
            if not store.valid_evidence(conn, payload['evidence']):
                conn.execute("UPDATE daily_user_profile_jobs SET status='skipped',error='真实来源已变化',updated_at=? WHERE seq=?", (now, job['seq']))
                return None
            # 已保存的结果必须沿用生成时的标签映射，禁止将旧 U 编号套用到新窗口。
            if job['kind'] == 'message' and not job['result_json']:
                actual = payload['evidence'][job['source_id']]
                labeled, transcript = prompts.message_material(conn, actual)
                payload.update(labeled=labeled, transcript=transcript)
                payload['evidence'] = {s['id']: s for s in labeled.values()}
            if not job['result_json']:
                payload['frozen'] = prompts.freeze(conn, document, row, settings, digest=job['kind'] != 'message')
            job.update(lease_token=new_id('profile_lease'), payload=payload,
                       attempts=job['attempts'] + (0 if job['result_json'] else 1))
            conn.execute("UPDATE daily_user_profile_jobs SET status='running',lease_token=?,lease_until=?,attempts=?,payload=?,updated_at=? WHERE seq=?",
                         (job['lease_token'], iso_utc(utcnow()+timedelta(seconds=LEASE_SECONDS)), job['attempts'],
                          store.dumps(payload), now, job['seq']))
            job['profile'] = profile
            return job
    finally:
        conn.close()


def _release_digest_barriers(conn):
    conn.execute("UPDATE daily_user_profile_jobs SET status='queued' WHERE status='waiting' AND batch_id IN "
                 "(SELECT id FROM daily_distillations WHERE status='succeeded')")
    conn.execute("UPDATE daily_user_profile_jobs SET status='skipped',error='原子批次已终止' WHERE status='waiting' "
                 "AND batch_id IN (SELECT id FROM daily_distillations WHERE status='failed' AND staged_items_json IS NULL)")


def save_result(settings, job, result):
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            if not _owned(conn, job):
                return False
            conn.execute('UPDATE daily_user_profile_jobs SET result_json=?,updated_at=? WHERE seq=?',
                         (json.dumps(result, ensure_ascii=False), utcnow_iso(), job['seq']))
            return True
    finally:
        conn.close()


def apply_result(settings, job, result):
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            if not _owned(conn, job):
                return False
            row, document = store.read(conn)
            payload = job['payload']
            frozen = payload['frozen']
            if not row['enabled'] or row['epoch'] != job['epoch']:
                _finish(conn, job, 'skipped', '功能已停用或人工资料已改变')
                return False
            repair_evidence = payload.get('repair_evidence') or {}
            live_sources = store.fetch_sources(
                conn, [*payload['evidence'].keys(), *repair_evidence.keys()],
            )
            if not store.valid_evidence(conn, payload['evidence'], cache=live_sources):
                _finish(conn, job, 'skipped', '真实来源正文或时间已变化')
                return False
            if row['revision'] != frozen['revision']:
                _finish(conn, job, 'queued' if job['kind'] != 'digest' and job['attempts'] < MAX_ATTEMPTS else 'failed',
                        '近况已更新，需按当前版本重新复核', clear_result=True)
                return False
            if job['kind'] == 'message':
                labeled = payload['labeled']
                actual = payload['evidence'][job['source_id']]
                if prompts.message_material(conn, actual) != (labeled, payload['transcript']):
                    status = 'queued' if job['attempts'] < MAX_ATTEMPTS else 'failed'
                    _finish(conn, job, status, '近期对话已变化，需重新核对', clear_result=True)
                    return False
                mapping = {label: s['id'] for label, s in labeled.items()}
                times = {label: store.seconds(s['created_at']) for label, s in labeled.items()}
                orders = {label:s['source_order'] for label,s in labeled.items()}
            else:
                # Only still-valid repair sources may back updates in this digest job.
                combined_evidence = {
                    k: v for k, v in repair_evidence.items() if live_sources.get(k) == v
                }
                combined_evidence.update(payload['evidence'])
                mapping = {key: key for key in combined_evidence}
                times = {key: store.seconds(s['created_at']) for key, s in combined_evidence.items()}
                orders = {key: s['source_order'] for key, s in combined_evidence.items()}
            candidate = copy.deepcopy(document)
            context = dict(digest=job['kind'] != 'message', consolidation=job['kind'] != 'message',
                           source_id=job['source_id'], source_ts=0, _source_times=times, _source_orders=orders,
                           _refs=frozen['refs'], _base_entries=frozen['document']['entries'],
                           user_name=frozen['user_name'], defer_budget=True)
            parsed = result['parsed']
            raw_repairs = parsed.get('profile_repairs') if isinstance(parsed, dict) else None
            if job['kind'] != 'message':
                if not isinstance(parsed.get('profile_updates'), list):
                    raise InvalidRequest('本批缺少有效profile_updates；原子记忆可独立成功，近况等待补处理')
                parsed = {'updates':parsed['profile_updates'], 'state':None}
            changed = _apply_analysis(candidate, parsed, mapping, context)
            errors = candidate.pop('_analysis_errors', [])
            applied_sources = set(candidate.pop('_applied_sources', []))
            if errors and not changed:
                raise InvalidRequest('；'.join(errors)[:800])
            _check_budget(candidate)
            if changed:
                store.write(conn, row, candidate)
            partial_error = f'部分写入（已跳过 {len(errors)} 项）：' + '；'.join(errors)[:750] if errors else ''
            _finish(conn, job, 'done', partial_error)
            repair_summary = _reconcile_repairs(
                conn, row['epoch'], payload, raw_repairs, applied_sources, live_sources=live_sources,
            )
            outcome = 'partial' if errors else ('updated' if changed else 'noop')
            event_payload = {'changed':changed, 'outcome':outcome, 'revision':row['revision'] + int(changed),
                             'prompt_versions':frozen['prompt_versions'], 'usage':result.get('usage', {})}
            if errors:
                event_payload['skipped_errors'] = errors[:10]
            if repair_summary['resolved']:
                event_payload['resolved_repair_keys'] = repair_summary['resolved']
            if repair_summary['unresolved']:
                event_payload['unresolved_repair_keys'] = repair_summary['unresolved']
            if repair_summary['skipped']:
                event_payload['skipped_repair_keys'] = repair_summary['skipped']
            if repair_summary['ignored_refs']:
                event_payload['ignored_repair_refs'] = repair_summary['ignored_refs']
            _event(conn, job, event_payload)
            return True
    finally:
        conn.close()




_REPAIR_OUTCOMES = frozenset({'updated', 'superseded', 'no_change', 'unresolved'})


def _load_repair_specs(payload):
    """Normalize repair metadata across current ('repairs') and legacy payloads."""
    if payload.get('repairs'):
        return list(payload['repairs'])
    if payload.get('repair_map'):
        return [
            {'ref': ref, **info}
            for ref, info in payload['repair_map'].items()
        ]
    return [
        {'ref': f'R{i}', 'job_key': k, 'evidence_ids': []}
        for i, k in enumerate(payload.get('repair_keys') or [], 1)
    ]


def _parse_repair_decisions(raw_repairs, specs):
    by_key = {item['job_key']: item['ref'] for item in specs}
    valid_refs = {item['ref'] for item in specs}
    decisions = {}
    ignored_refs = []
    if not isinstance(raw_repairs, list):
        return decisions, ignored_refs
    for entry in raw_repairs:
        if not isinstance(entry, dict):
            continue
        ref = str(entry.get('ref') or entry.get('job_key') or '').strip()
        ref = by_key.get(ref, ref)
        if ref not in valid_refs:
            if ref:
                ignored_refs.append(ref[:80])
            continue
        outcome = str(entry.get('outcome') or '').strip().casefold()
        if outcome not in _REPAIR_OUTCOMES:
            continue
        raw_reason = entry.get('reason')
        reason = raw_reason.strip() if isinstance(raw_reason, str) else ''
        raw_sources = entry.get('sources')
        if isinstance(raw_sources, str):
            raw_sources = [raw_sources.strip()]
        cited = [s.strip() for s in (raw_sources or []) if isinstance(s, str) and s.strip()] if isinstance(raw_sources, list) else []
        decisions[ref] = (outcome, reason, set(cited))
    return decisions, ignored_refs


def _can_close_repair(info, decision, applied_sources, shared_cited_counts, inherited_ids):
    if decision is None:
        return False
    outcome, reason, cited = decision
    if outcome in ('superseded', 'no_change'):
        return 2 <= len(reason) <= 120
    if outcome != 'updated':
        return False
    ev_ids = set(info.get('evidence_ids') or [])
    if not cited or not ev_ids or not (cited <= ev_ids) or not (cited <= applied_sources):
        return False
    # If multiple repair tasks in this batch reference any of the same cited sources,
    # require a specific per-item reason rather than allowing blind bulk closure.
    if any(shared_cited_counts[mid] > 1 for mid in cited) and not (2 <= len(reason) <= 120):
        return False
    # Legacy mixed-evidence guard: inherited older repair sources alone cannot close a
    # later failed digest job that also holds exclusive unverified messages of its own.
    if info.get('legacy_mixed'):
        exclusive_ids = ev_ids - inherited_ids
        if exclusive_ids and not (cited & exclusive_ids):
            return False
    return True


def _reconcile_repairs(conn, epoch, payload, raw_repairs, applied_sources, *, live_sources=None):
    """Resolve only explicitly confirmed repairs from this job's scope; rotate unresolved ones."""
    specs = _load_repair_specs(payload)
    if not specs:
        return {'resolved': [], 'unresolved': [], 'skipped': [], 'ignored_refs': []}

    decisions, ignored_refs = _parse_repair_decisions(raw_repairs, specs)
    all_keys = {item['job_key'] for item in specs}
    for item in specs:
        all_keys.update(item.get('legacy_repair_keys') or [])
    marks = ','.join('?' for _ in all_keys)
    db_rows = {
        r['job_key']: dict(r)
        for r in conn.execute(
            f"SELECT seq, job_key, payload, status, epoch FROM daily_user_profile_jobs WHERE job_key IN ({marks})",
            list(all_keys),
        ).fetchall()
    }
    row_payloads = {jk: store.loads(r['payload']) for jk, r in db_rows.items()}
    # Reuse transaction-local live_sources and batch-fetch any extra IDs from DB rows.
    cache = dict(live_sources or {})
    missing_ids = {
        mid for pl in row_payloads.values() for mid in (pl.get('evidence') or {})
        if mid not in cache
    }
    if missing_ids:
        cache.update(store.fetch_sources(conn, missing_ids))

    # Count how many repair tasks in this batch share each cited source ID.
    shared_cited_counts = {}
    for item in specs:
        for mid in set(item.get('evidence_ids') or []):
            shared_cited_counts[mid] = shared_cited_counts.get(mid, 0) + 1

    stamp = utcnow_iso()
    resolved, unresolved, skipped = [], [], []
    for item in specs:
        job_key = item['job_key']
        row = db_rows.get(job_key)
        if row is None or row['status'] != 'failed' or row['epoch'] != epoch:
            continue
        old_ev = row_payloads[job_key].get('evidence') or {}
        if not store.valid_evidence(conn, old_ev, cache=cache):
            conn.execute(
                "UPDATE daily_user_profile_jobs SET status='skipped', error='真实来源已变化', updated_at=? WHERE seq=?",
                (stamp, row['seq']),
            )
            skipped.append(job_key)
            continue

        # Backfill evidence_ids for legacy repair_keys-only jobs if missing.
        effective_info = item if item.get('evidence_ids') else {**item, 'evidence_ids': list(old_ev.keys())}
        inherited_ids = set()
        if effective_info.get('legacy_mixed'):
            for lk in effective_info.get('legacy_repair_keys') or []:
                inherited_ids.update((row_payloads.get(lk) or {}).get('evidence') or {})

        if _can_close_repair(effective_info, decisions.get(item['ref']), applied_sources, shared_cited_counts, inherited_ids):
            conn.execute(
                "UPDATE daily_user_profile_jobs SET status='done', error='', updated_at=? WHERE seq=?",
                (stamp, row['seq']),
            )
            resolved.append(job_key)
        else:
            conn.execute(
                "UPDATE daily_user_profile_jobs SET updated_at=? WHERE seq=?",
                (stamp, row['seq']),
            )
            unresolved.append(job_key)

    return {'resolved': resolved, 'unresolved': unresolved, 'skipped': skipped, 'ignored_refs': ignored_refs}


def _finish(conn, job, status, error, *, clear_result=False):
    conn.execute("UPDATE daily_user_profile_jobs SET status=?,error=?,lease_token=NULL,lease_until=NULL,"
                 "result_json=CASE WHEN ? THEN NULL ELSE result_json END,updated_at=? WHERE seq=?",
                 (status, error, clear_result, utcnow_iso(), job['seq']))


def fail(settings, job, error):
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            if not _owned(conn, job):
                return
            status = 'queued' if job['kind'] != 'digest' and job['attempts'] < MAX_ATTEMPTS else 'failed'
            _finish(conn, job, status, error, clear_result=True)
    finally:
        conn.close()


def _event(conn, job, value):
    from .daily_conversations import _event as event
    evidence = job['payload']['evidence']
    if evidence:
        first = next(iter(evidence.values()))
        event(conn, first['conversation_id'], None, 'daily.user_profile.maintained',
              {'job_key':job['job_key'], 'kind':job['kind'], **value})


def retry(settings, seq):
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            row, _ = store.read(conn)
            job = conn.execute('SELECT * FROM daily_user_profile_jobs WHERE seq=?', (seq,)).fetchone()
            if job is None:
                raise NotFound('维护任务不存在')
            if not row['enabled']:
                raise Conflict('请先开启用户近况维护')
            if job['epoch'] != row['epoch']:
                raise Conflict('该任务属于旧的开关或人工资料世代，不能重放；需要时显式七日初始化')
            if job['kind'] == 'digest':
                raise Conflict('蒸馏附加校对无需单独重试，会在下次原子整理时自动补修')
            if job['status'] != 'failed':
                raise Conflict('仅失败任务可以重试')
            conn.execute("UPDATE daily_user_profile_jobs SET status='queued',attempts=0,error='',result_json=NULL,updated_at=? WHERE seq=?",
                         (utcnow_iso(), seq))
    finally:
        conn.close()


def record_call(settings, job, *, usage, status, duration_ms):
    """Account every issued call, including malformed output; no provider prose or keys."""
    from .daily_conversations import _event as event
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            if not _owned(conn, job):
                return
            evidence = job['payload']['evidence']
            if not evidence:
                return
            first = next(iter(evidence.values()))
            event(conn, first['conversation_id'], None, 'daily.user_profile.model_call', {
                'job_key':job['job_key'], 'attempt':job['attempts'], 'kind':job['kind'],
                'initialization_id':job.get('initialization_id'), 'status':status,
                'prompt_versions':job['payload']['frozen']['prompt_versions'],
                'duration_ms':duration_ms, 'usage':usage,
            })
    finally:
        conn.close()
