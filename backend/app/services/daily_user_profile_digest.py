"""Profile side output rides the existing atomic call and its staged publication barrier."""
import copy
import json

from ..clock import utcnow_iso
from ..db import connect
from . import daily_user_profile_store as store
from .daily_user_profile_prompts import freeze


def prepare(settings):
    conn = connect(settings.db_path)
    try:
        conn.execute('BEGIN')
        row, document = store.read(conn)
        if not row['enabled']:
            return None
        # A later atomic call can repair failed side output without a separate model call.
        repairs = []
        for r in conn.execute("SELECT job_key,payload FROM daily_user_profile_jobs WHERE kind='digest' "
                              "AND status='failed' AND epoch=? ORDER BY seq LIMIT 4", (row['epoch'],)):
            old = store.loads(r['payload'])
            if store.valid_evidence(conn, old['evidence']):
                repairs.append({'job_key':r['job_key'], 'evidence':old['evidence']})
        frozen = freeze(conn, document, row, settings, digest=True)
        if repairs:
            frozen['prompt'] += '\n【之前未完成的近况维护，仅供近况校对，不重复生成原子记忆】\n' + json.dumps(
                [list(item['evidence'].values()) for item in repairs], ensure_ascii=False)
        return {'frozen':frozen, 'repairs':repairs}
    finally:
        if conn.in_transaction:
            conn.rollback()
        conn.close()


def capture(settings, prepared, messages, parsed):
    if prepared is None:
        return None
    conn = connect(settings.db_path)
    try:
        evidence = {}
        for message in messages:
            if message.get('kind') != 'user':
                continue
            actual = store.source(conn, message['message_id'])
            if actual is not None and actual['content'] == message.get('content') and actual['created_at'] == message.get('created_at'):
                evidence[actual['id']] = actual
        for repair in prepared['repairs']:
            evidence = {**repair['evidence'], **evidence}
        return {'evidence':evidence, 'frozen':prepared['frozen'],
                'repair_keys':[item['job_key'] for item in prepared['repairs']],
                'result':{'parsed':{'profile_updates':parsed.get('profile_updates')}, 'usage':{}}}
    finally:
        conn.close()


def stage(conn, batch_id, captured):
    if captured is None:
        return
    row, _ = store.read(conn)
    if not row['enabled'] or row['epoch'] != captured['frozen']['epoch']:
        return
    payload = {key:value for key,value in captured.items() if key != 'result'}
    # Same transaction as staged_items_json. Resuming preserves the side result too.
    stamp = utcnow_iso()
    conn.execute("INSERT OR IGNORE INTO daily_user_profile_jobs(job_key,kind,batch_id,epoch,payload,result_json,status,created_at,updated_at) "
                 "VALUES(?,'digest',?,?,?,?,'waiting',?,?)",
                 ('digest:'+batch_id, batch_id, row['epoch'], store.dumps(payload),
                  json.dumps(captured['result'], ensure_ascii=False), stamp, stamp))
