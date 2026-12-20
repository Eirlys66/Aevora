"""Owner read/management projections for the shared recent user document."""
import json

from ..clock import utcnow_iso
from ..db import connect
from ..model_profiles import get_chat_profile
from ..errors import InvalidRequest, NotFound
from . import daily_user_profile_store as store
from . import daily_user_profile_policy as policy
from . import token_count, worker_heartbeat


def view(settings):
    conn = connect(settings.db_path)
    try:
        conn.execute('BEGIN')
        row, document = store.read(conn)
        now = store.seconds(utcnow_iso())
        preview, included = store.context(document, now=now)
        items = []
        for entry in document['entries'].values():
            if not entry.get('deleted'):
                items.append({**entry, 'status':policy.lifecycle(entry, now), 'included':bool(row['enabled']) and entry['key'] in included})
        counts = {record['status']:record['n'] for record in conn.execute(
            'SELECT status,COUNT(*) AS n FROM daily_user_profile_jobs GROUP BY status')}
        jobs = [dict(r) for r in conn.execute('SELECT seq,job_key,kind,epoch,status,attempts,error,created_at,updated_at,'
                                             'initialization_id FROM daily_user_profile_jobs ORDER BY seq DESC LIMIT 30')]
        progress = document.get('initialization')
        if progress:
            batches = [dict(r) for r in conn.execute('SELECT status,COUNT(*) AS n FROM daily_user_profile_jobs '
                                                    'WHERE initialization_id=? GROUP BY status', (progress['id'],))]
            progress = {**progress, 'batches':{r['status']:r['n'] for r in batches}}
    finally:
        if conn.in_transaction:
            conn.rollback()
        conn.close()
    try:
        profile = get_chat_profile(settings, 'user_profile')
        model = {'configured':True, 'model':profile['model'], 'role':'user_profile'}
    except InvalidRequest:
        model = {'configured':False, 'model':'', 'role':'user_profile'}
    heartbeat = worker_heartbeat.read(settings)
    return json.loads(store.dumps({
        'revision':row['revision'], 'epoch':row['epoch'], 'enabled':bool(row['enabled']),
        'updated_at':row['updated_at'], 'items':items, 'current_state':({**document['current_state'], 'included':bool(row['enabled']) and document['current_state'].get('expires_at', 0)>now and document['current_state'].get('phase')!='finished'} if document.get('current_state') else None),
        'preview':preview if row['enabled'] else '', 'preview_tokens':token_count.with_margin(token_count.estimate_tokens(preview, coefficients=(1.2, 0.6))) if row['enabled'] else 0,
        'queue':counts, 'jobs':jobs, 'initialization':progress, 'model':model,
        'worker':{'running':heartbeat['running'], 'enabled':heartbeat['loops'].get('user_profile', False)},
        'limits':{'active_entries':24, 'body_chars':160, 'context_tokens':2000},
    }))


def source_view(settings, message_id):
    conn = connect(settings.db_path)
    try:
        actual = store.source(conn, message_id)
        if actual is None:
            raise NotFound('用户原文不存在或已不可用')
        return actual
    finally:
        conn.close()
