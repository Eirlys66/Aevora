"""Explicit seven-day frozen replay, bounded batches and durable per-batch checkpoints."""
from datetime import timedelta

from ..clock import iso_utc, utcnow, utcnow_iso
from ..db import connect, tx
from ..errors import Conflict
from ..ids import new_id
from . import daily_user_profile_store as store

BATCH_CHARS = 24000


def _check(row, document, expected_revision, request_id):
    previous = document.get('initialization') or {}
    if previous.get('request_id') == request_id:
        return previous
    if row['revision'] != expected_revision:
        raise Conflict('近况已更新，请刷新后重新确认初始化')
    if not row['enabled']:
        raise Conflict('请先配置模型并开启用户近况维护')
    return None


def _collect(conn, begin, end):
    ids = conn.execute("SELECT m.id FROM daily_visible_inputs m JOIN daily_turns t ON t.id=m.turn_id "
                       "WHERE t.turn_kind='user' AND m.content!='' AND m.created_at>=? AND m.created_at<=? "
                       "ORDER BY m.created_at,t.rowid", (iso_utc(begin), iso_utc(end))).fetchall()
    groups, group, used = [], {}, 0
    for record in ids:
        actual = store.source(conn, record['id'])
        if actual is None:
            continue
        if group and used + len(actual['content']) > BATCH_CHARS:
            groups.append(group)
            group, used = {}, 0
        group[actual['id']] = actual
        used += len(actual['content'])
    if group:
        groups.append(group)
    return groups


def start(settings, *, expected_revision, request_id):
    conn = connect(settings.db_path)
    try:
        # Read/freeze history without a write lock; publication rechecks owner state.
        conn.execute('BEGIN')
        row, document = store.read(conn)
        previous = _check(row, document, expected_revision, request_id)
        if previous:
            return previous
        end = utcnow()
        begin = end - timedelta(days=7)
        groups = _collect(conn, begin, end)
        payloads = [store.dumps({'evidence':group}) for group in groups]
        conn.rollback()
        with tx(conn):
            row, document = store.read(conn)
            previous = _check(row, document, expected_revision, request_id)
            if previous:
                return previous
            if conn.execute("SELECT 1 FROM daily_user_profile_jobs WHERE kind='initialize' AND status IN ('queued','running')").fetchone():
                raise Conflict('已有初始化正在进行，请先等待或处理失败项')
            init_id, stamp = new_id('profile_init'), utcnow_iso()
            for index, payload in enumerate(payloads):
                conn.execute("INSERT INTO daily_user_profile_jobs(job_key,kind,initialization_id,epoch,payload,created_at,updated_at) "
                             "VALUES(?,'initialize',?,?,?,?,?)",
                             (f'{init_id}:{index}', init_id, row['epoch'], payload, stamp, stamp))
            progress = {'id':init_id, 'request_id':request_id, 'window_start':iso_utc(begin),
                        'window_end':iso_utc(end), 'total_batches':len(groups), 'total_sources':sum(len(g) for g in groups)}
            document['initialization'] = progress
            store.write(conn, row, document)
            return progress
    finally:
        if conn.in_transaction:
            conn.rollback()
        conn.close()
