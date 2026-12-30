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
            if not store.valid_evidence(conn, payload['evidence']):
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
                mapping = {key:key for key in payload['evidence']}
                times = {key:store.seconds(s['created_at']) for key, s in payload['evidence'].items()}
                orders = {key:s['source_order'] for key,s in payload['evidence'].items()}
            candidate = copy.deepcopy(document)
            context = dict(digest=job['kind'] != 'message', consolidation=job['kind'] != 'message',
                           source_id=job['source_id'], source_ts=0, _source_times=times, _source_orders=orders,
                           _refs=frozen['refs'], _base_entries=frozen['document']['entries'],
                           user_name=frozen['user_name'], defer_budget=True)
            parsed = result['parsed']
            if job['kind'] != 'message':
                if not isinstance(parsed.get('profile_updates'), list):
                    raise InvalidRequest('本批缺少有效profile_updates；原子记忆可独立成功，近况等待补处理')
                parsed = {'updates':parsed['profile_updates'], 'state':None}
            changed = _apply_analysis(candidate, parsed, mapping, context)
            errors = candidate.pop('_analysis_errors', [])
            if errors and not changed:
                raise InvalidRequest('；'.join(errors)[:800])
            _check_budget(candidate)
            if changed:
                store.write(conn, row, candidate)
            _finish(conn, job, 'done', '')
            for key in payload.get('repair_keys', []):
                conn.execute("UPDATE daily_user_profile_jobs SET status='done',error='',updated_at=? "
                             "WHERE job_key=? AND status='failed' AND epoch=?", (utcnow_iso(), key, row['epoch']))
            event_payload = {'changed':changed, 'revision':row['revision'] + int(changed),
                             'prompt_versions':frozen['prompt_versions'], 'usage':result.get('usage', {})}
            if errors:
                event_payload['skipped_errors'] = errors[:10]
            _event(conn, job, event_payload)
            return True
    finally:
        conn.close()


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
