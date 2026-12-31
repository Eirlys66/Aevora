"""Profile side output rides the existing atomic call and its staged publication barrier."""
import json

from ..clock import utcnow_iso
from ..db import connect
from . import daily_user_profile_store as store
from .daily_user_profile_prompts import freeze

MAX_REPAIR_BATCH = 4
MAX_REPAIR_SCAN = 24


def _is_legacy_mixed(payload):
    return 'repair_evidence' not in payload and bool(payload.get('repair_keys'))


def prepare(settings):
    conn = connect(settings.db_path)
    try:
        conn.execute('BEGIN')
        row, document = store.read(conn)
        if not row['enabled']:
            return None
        # Bounded read-only scan so stale failed repairs cannot starve later valid ones.
        rows = conn.execute(
            "SELECT job_key, payload FROM daily_user_profile_jobs "
            "WHERE kind='digest' AND status='failed' AND epoch=? "
            "ORDER BY updated_at ASC, seq ASC LIMIT ?",
            (row['epoch'], MAX_REPAIR_SCAN),
        ).fetchall()
        loaded = [(r['job_key'], store.loads(r['payload'])) for r in rows]
        all_ids = {
            mid
            for _, old in loaded
            for mid in (old.get('evidence') or {})
        }
        live_sources = store.fetch_sources(conn, all_ids) if all_ids else {}

        repairs = []
        invalid_repair_keys = []
        for job_key, old in loaded:
            ev = old.get('evidence') or {}
            if not store.valid_evidence(conn, ev, cache=live_sources):
                invalid_repair_keys.append(job_key)
                continue
            if len(repairs) < MAX_REPAIR_BATCH:
                repairs.append({
                    'ref': f'R{len(repairs) + 1}',
                    'job_key': job_key,
                    'evidence': ev,
                    'legacy_mixed': _is_legacy_mixed(old),
                    'legacy_repair_keys': list(old.get('repair_keys') or []),
                })
                if len(repairs) == MAX_REPAIR_BATCH:
                    break

        frozen = freeze(conn, document, row, settings, digest=True)
        if repairs:
            # Deduplicate shared repair messages so overlapping legacy jobs do not repeat prose.
            unique_messages = {}
            tasks = []
            for item in repairs:
                tasks.append({'ref': item['ref'], 'message_ids': list(item['evidence'].keys())})
                for mid, msg in item['evidence'].items():
                    unique_messages.setdefault(mid, msg)
            repair_block = {'tasks': tasks, 'messages': list(unique_messages.values())}
            frozen['prompt'] += (
                '\n【之前未完成的近况维护，仅供近况校对，不重复生成原子记忆】\n'
                '以下每条待补修任务带有唯一编号（R1..R4）及关联 message_ids，共享消息已在 messages 中去重列出。'
                '请在顶层返回 profile_repairs 数组逐项确认：'
                '[{"ref":"R1","outcome":"updated|superseded|no_change|unresolved","sources":["message_..."],"reason":"简短依据"}]。'
                'outcome="updated" 时必须在 sources 中指明本任务实际写入的 message_id；'
                '仅确认本次列出的编号，空更新或未确认的任务不会自动标记完成。\n'
                + json.dumps(repair_block, ensure_ascii=False)
            )
        return {
            'frozen': frozen,
            'repairs': repairs,
            'invalid_repair_keys': invalid_repair_keys,
        }
    finally:
        if conn.in_transaction:
            conn.rollback()
        conn.close()


def capture(settings, prepared, messages, parsed):
    if prepared is None:
        return None
    conn = connect(settings.db_path)
    try:
        user_msgs = [m for m in messages if m.get('kind') == 'user']
        live = store.fetch_sources(conn, [m['message_id'] for m in user_msgs])
        own_evidence = {}
        for message in user_msgs:
            actual = live.get(message['message_id'])
            if (actual is not None
                    and actual['content'] == message.get('content')
                    and actual['created_at'] == message.get('created_at')):
                own_evidence[actual['id']] = actual

        # Keep inherited repair sources separate from this batch's own evidence to prevent snowball mixing.
        repair_evidence = {}
        repairs_meta = []
        for item in prepared['repairs']:
            entry = {
                'ref': item['ref'],
                'job_key': item['job_key'],
                'evidence_ids': list(item['evidence'].keys()),
            }
            if item.get('legacy_mixed'):
                entry['legacy_mixed'] = True
                entry['legacy_repair_keys'] = list(item.get('legacy_repair_keys') or [])
            repairs_meta.append(entry)
            for mid, msg in item['evidence'].items():
                if mid not in own_evidence:
                    repair_evidence.setdefault(mid, msg)

        return {
            'evidence': own_evidence,
            'repair_evidence': repair_evidence,
            'frozen': prepared['frozen'],
            'repairs': repairs_meta,
            'invalid_repair_keys': list(prepared.get('invalid_repair_keys') or []),
            'result': {
                'parsed': {
                    'profile_updates': parsed.get('profile_updates'),
                    'profile_repairs': parsed.get('profile_repairs'),
                },
                'usage': {},
            },
        }
    finally:
        conn.close()


def stage(conn, batch_id, captured):
    if captured is None:
        return
    row, _ = store.read(conn)
    if not row['enabled'] or row['epoch'] != captured['frozen']['epoch']:
        return
    payload = {
        key: value
        for key, value in captured.items()
        if key not in ('result', 'invalid_repair_keys')
    }
    stamp = utcnow_iso()
    conn.execute(
        "INSERT OR IGNORE INTO daily_user_profile_jobs"
        "(job_key,kind,batch_id,epoch,payload,result_json,status,created_at,updated_at) "
        "VALUES(?,'digest',?,?,?,?,'waiting',?,?)",
        ('digest:' + batch_id, batch_id, row['epoch'], store.dumps(payload),
         json.dumps(captured['result'], ensure_ascii=False), stamp, stamp),
    )
    # Mark confirmed-stale failed repairs skipped inside this existing write transaction.
    stale_keys = list(dict.fromkeys(captured.get('invalid_repair_keys') or []))
    if stale_keys:
        marks = ','.join('?' for _ in stale_keys)
        stale_rows = conn.execute(
            f"SELECT seq, job_key, payload FROM daily_user_profile_jobs "
            f"WHERE job_key IN ({marks}) AND status='failed' AND epoch=?",
            [*stale_keys, row['epoch']],
        ).fetchall()
        loaded = [(r['seq'], store.loads(r['payload'])) for r in stale_rows]
        check_ids = {mid for _, old in loaded for mid in (old.get('evidence') or {})}
        live_sources = store.fetch_sources(conn, check_ids) if check_ids else {}
        for seq, old in loaded:
            if not store.valid_evidence(conn, old.get('evidence') or {}, cache=live_sources):
                conn.execute(
                    "UPDATE daily_user_profile_jobs SET status='skipped', error='真实来源已变化', updated_at=? WHERE seq=?",
                    (stamp, seq),
                )
