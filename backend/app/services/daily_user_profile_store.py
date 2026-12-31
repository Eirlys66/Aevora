"""Shared document, source identity and short transactions. No model calls."""
from __future__ import annotations

import copy
import hashlib
import json
import re
from datetime import datetime, timezone

from ..clock import iso_utc, utcnow_iso
from ..db import connect, tx
from ..errors import Conflict, InvalidRequest, NotFound
from ..ids import new_id
from . import daily_user_profile_policy as policy
from .daily_user_profile_updates import _check_budget

TIME_FIELDS = frozenset({'source_ts', 'event_at', 'expires_at', 'available_at', 'due_at',
                         'retired_at', 'updated_at', 'state_cleared_at'})


def seconds(value):
    if isinstance(value, (int, float)):
        return value
    parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
    return (parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)).timestamp()


def _times(value, encode):
    if isinstance(value, list):
        return [_times(item, encode) for item in value]
    if not isinstance(value, dict):
        return value
    result = {}
    for key, item in value.items():
        if key in TIME_FIELDS and item is not None:
            if encode and isinstance(item, (int, float)):
                item = iso_utc(datetime.fromtimestamp(item, timezone.utc))
            elif not encode and isinstance(item, str):
                item = seconds(item)
        result[key] = _times(item, encode)
    return result


def dumps(value):
    return json.dumps(_times(value, True), ensure_ascii=False, sort_keys=True)


def loads(value):
    return _times(json.loads(value), False)


def read(conn):
    row = conn.execute('SELECT * FROM daily_user_profile_document WHERE id=1').fetchone()
    if row is None:
        return {'revision': 1, 'epoch': 1, 'enabled': False, 'updated_at': None}, {'entries': {}, 'current_state': None}
    return dict(row), loads(row['payload'])


def write(conn, row, document, *, enabled=None, epoch=None):
    conn.execute(
        'INSERT INTO daily_user_profile_document(id,payload,revision,epoch,enabled,updated_at) VALUES(1,?,?,?,?,?) '
        'ON CONFLICT(id) DO UPDATE SET payload=excluded.payload,revision=excluded.revision,'
        'epoch=excluded.epoch,enabled=excluded.enabled,updated_at=excluded.updated_at',
        (dumps(document), row['revision'] + 1, epoch if epoch is not None else row['epoch'],
         int(row['enabled'] if enabled is None else enabled), utcnow_iso()))


def source(conn, message_id):
    row = conn.execute(
        "SELECT m.id,m.content,m.created_at,m.conversation_id,c.persona_id,t.rowid AS source_order FROM daily_visible_inputs m "
        "JOIN daily_turns t ON t.id=m.turn_id JOIN daily_conversations c ON c.id=m.conversation_id "
        "WHERE m.id=? AND t.turn_kind='user' AND m.origin='chat_input'", (message_id,)).fetchone()
    if row is None or not row['content'].strip():
        return None
    return {**dict(row), 'sha256': hashlib.sha256(row['content'].encode()).hexdigest()}


def fetch_sources(conn, message_ids):
    """Batch-fetch valid user sources within the current transaction (no cross-tx cache)."""
    ids = list(dict.fromkeys(str(mid) for mid in message_ids if mid))
    if not ids:
        return {}
    result = {}
    for offset in range(0, len(ids), 400):
        chunk = ids[offset:offset + 400]
        marks = ','.join('?' for _ in chunk)
        rows = conn.execute(
            f"SELECT m.id,m.content,m.created_at,m.conversation_id,c.persona_id,t.rowid AS source_order "
            f"FROM daily_visible_inputs m "
            f"JOIN daily_turns t ON t.id=m.turn_id JOIN daily_conversations c ON c.id=m.conversation_id "
            f"WHERE m.id IN ({marks}) AND t.turn_kind='user' AND m.origin='chat_input'",
            chunk,
        ).fetchall()
        for row in rows:
            if row['content'].strip():
                result[row['id']] = {**dict(row), 'sha256': hashlib.sha256(row['content'].encode()).hexdigest()}
    return result


def valid_evidence(conn, evidence, *, cache=None):
    if not evidence:
        return True
    actual = fetch_sources(conn, evidence.keys()) if cache is None else cache
    return all(actual.get(key) == value for key, value in evidence.items())


def enqueue_message(conn, message_id):
    row, _ = read(conn)
    if not row['enabled']:
        return
    actual = source(conn, message_id)
    if actual is None:
        return
    stamp = utcnow_iso()
    conn.execute(
        "INSERT OR IGNORE INTO daily_user_profile_jobs(job_key,kind,source_id,epoch,payload,created_at,updated_at) "
        "VALUES(?,'message',?,?,?,?,?)", ('message:' + message_id, message_id, row['epoch'],
                                        dumps({'evidence': {message_id: actual}}), stamp, stamp))


def context(document, *, now=None):
    body, ids = policy.render_context(document, now=now)
    return ('【共享用户近况】\n' + body if body else ''), sorted(ids)


def snapshot(conn, *, now=None):
    row, document = read(conn)
    body, ids = context(document, now=now) if row['enabled'] else ('', [])
    return {'revision': row['revision'], 'epoch': row['epoch'], 'context': body, 'entry_ids': ids}


def change(settings, *, expected_revision, request_id, op, value=None):
    """Owner edit: CAS, atomic budget check, tombstones, no model side effects."""
    digest = hashlib.sha256(dumps([expected_revision, op, value]).encode()).hexdigest()
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            row, document = read(conn)
            last = document.get('_last_manual', {})
            if last.get('request_id') == request_id:
                if last['digest'] != digest:
                    raise Conflict('同一请求标识不能用于不同修改')
                return
            if row['revision'] != expected_revision:
                raise Conflict('近况已被更新，请刷新核对；本地草稿仍保留')
            epoch, enabled = row['epoch'], row['enabled']
            if op == 'enabled':
                if not isinstance(value, bool):
                    raise InvalidRequest('开关必须是布尔值')
                if value != bool(enabled):
                    epoch += 1
                enabled = value
            elif op == 'clear':
                document = {'entries': {}, 'current_state': None}
                epoch += 1
            elif op == 'state':
                document['current_state'] = _manual_state(value)
                document['state_cleared_at'] = seconds(utcnow_iso())
                document['state_cleared_order'] = conn.execute('SELECT COALESCE(MAX(rowid),0) FROM daily_turns').fetchone()[0]
            elif op in ('save', 'delete'):
                changed_key = _manual_entry(document, op, value)
                owner_order = conn.execute('SELECT COALESCE(MAX(rowid),0) FROM daily_turns').fetchone()[0]
                document['entries'][changed_key]['source_order'] = owner_order
            else:
                raise InvalidRequest('未知近况操作')
            _check_budget(document)
            document['_last_manual'] = {'request_id': request_id, 'digest': digest}
            write(conn, row, document, enabled=enabled, epoch=epoch)
            if epoch != row['epoch']:
                conn.execute("UPDATE daily_user_profile_jobs SET status='skipped',error='资料已人工修改或开关已切换',"
                             "lease_token=NULL,lease_until=NULL,updated_at=? WHERE epoch!=? "
                             "AND status IN ('queued','running','waiting')", (utcnow_iso(), epoch))
    except ValueError as exc:
        raise InvalidRequest(str(exc)) from None
    finally:
        conn.close()


def _manual_entry(document, op, value):
    from .daily_user_profile_updates import _entry
    if not isinstance(value, dict):
        raise InvalidRequest('事项格式无效')
    key = new_id('recent') if value.get('key') is None else value['key']
    if not isinstance(key, str) or not re.fullmatch(r'[a-zA-Z0-9_.-]{1,100}', key):
        raise InvalidRequest('事项标识无效')
    old = document['entries'].get(key)
    now = seconds(utcnow_iso())
    if op == 'delete':
        if old is None:
            raise NotFound('事项不存在')
        document['entries'][key] = {**old, 'deleted': True, 'source_ts': now, 'updated_at': now}
        return key
    if old and old.get('deleted'):
        raise InvalidRequest('已删除事项不能覆盖，请另建事项')
    allowed = {'key','category','topic','content','next_step','kind','status','subcategory',
               'sustained','available_at','due_at','expires_at'}
    if value.keys() - allowed:
        raise InvalidRequest('事项包含不可编辑字段')
    _, _, content = _entry({**value, 'key': key, 'category': 'recent'})
    for field in ('kind', 'status', 'subcategory'):
        if field in value and not isinstance(value[field], str):
            raise InvalidRequest('事项类型、分组与状态必须是文本')
    if 'sustained' in value and not isinstance(value['sustained'], bool):
        raise InvalidRequest('持续状态标记必须是布尔值')
    item = policy.normalize({**(old or {}), **value, 'key': key, 'category': 'recent', 'content': content})
    if (not isinstance(item['kind'], str) or not isinstance(item['status'], str)
            or item['kind'] not in policy.KINDS or item['status'] not in policy.STATUSES):
        raise InvalidRequest('事项类型或状态无效')
    for field, limit in (('topic', 40), ('next_step', 80)):
        if not isinstance(item.get(field, ''), str) or len(item.get(field, '')) > limit:
            raise InvalidRequest(f'{field}不得超过{limit}字')
    for field in ('available_at','due_at','expires_at'):
        item[field] = policy.timestamp(item.get(field))
    item.update(sources=list(dict.fromkeys([*(old or {}).get('sources', []), 'manual'])),
                source_ts=now, updated_at=now, deleted=False)
    document['entries'][key] = item
    return key


def _manual_state(value):
    if value is None:
        return None
    if not isinstance(value, dict) or value.keys() - {'text','phase','ttl_minutes'}:
        raise InvalidRequest('此刻活动格式无效')
    text, phase, ttl = value.get('text'), value.get('phase', 'unknown'), value.get('ttl_minutes', 60)
    if not isinstance(text, str) or not text.strip() or len(text) > 160 or not isinstance(phase, str) or phase not in policy.PHASES:
        raise InvalidRequest('活动须有1–160字正文和有效阶段')
    if isinstance(ttl, bool) or not isinstance(ttl, int) or not 1 <= ttl <= 600:
        raise InvalidRequest('活动有效期为1–600分钟')
    now = seconds(utcnow_iso())
    return dict(text=text.strip(), phase=phase, event_at=now, updated_at=now,
                expires_at=now+ttl*60, sources=['manual'])
