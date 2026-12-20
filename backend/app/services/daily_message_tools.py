"""Read durable tool evidence for a saved reply; never replay an operation."""
import hashlib
import json
import sqlite3

from ..errors import NotFound


def _payload(row):
    text = row['payload_json']
    if hashlib.sha256(text.encode('utf-8')).hexdigest() != row['payload_sha256']:
        raise ValueError('tool record integrity')
    value = json.loads(text)
    if not isinstance(value, dict):
        raise ValueError('tool payload shape')
    return value


def _result(raw, *, limit=20000):
    text = str(raw or '')
    if text.startswith('UNTRUSTED_EXTERNAL_DATA') and '\n' in text:
        text = text.split('\n', 1)[1]
    try:
        value = json.loads(text)
    except ValueError:
        return text[:limit], False, (limit is not None and len(text) > limit)
    failed = isinstance(value, dict) and (
        value.get('ok') is False or value.get('isError') is True or bool(value.get('error')))
    truncated = isinstance(value, dict) and bool(value.get('truncated'))
    if isinstance(value, dict) and value.get('ok') is True and 'result' in value:
        value = value['result']
    if isinstance(value, dict) and isinstance(value.get('content'), list):
        blocks = value['content']
        # Render remote text as text, never HTML or executable embedded content.
        parts = [str(b['text']) for b in blocks if isinstance(b, dict) and b.get('type') == 'text' and isinstance(b.get('text'), str)]
        if parts:
            text = '\n\n'.join(parts)
        else:
            text = '工具返回了非文本内容。'
    elif isinstance(value, str):
        text = value
    else:
        text = json.dumps(value, ensure_ascii=False, indent=2)
    return text[:limit], failed, truncated or (limit is not None and len(text) > limit)


def get_message_tools(settings, conversation_id, message_id, *, offset=0, limit=10):
    conn = sqlite3.connect(settings.db_path.resolve().as_uri() + '?mode=ro', uri=True)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute('PRAGMA query_only=ON')
        conn.execute('BEGIN')
        message = conn.execute(
            "SELECT t.id AS turn_id FROM daily_visible_replies m JOIN daily_turns t ON t.id=m.turn_id "
            "WHERE m.id=? AND m.conversation_id=? AND t.conversation_id=? AND m.role='assistant' "
            "AND t.status='completed' AND t.assistant_message_id=m.id AND NOT EXISTS (SELECT 1 FROM daily_hidden_messages h WHERE h.turn_id=t.id)",
            (message_id, conversation_id, conversation_id),
        ).fetchone()
        if message is None:
            raise NotFound('这条回复不存在或不属于当前会话')
        turn_id = message['turn_id']
        total = conn.execute(
            "SELECT COALESCE(SUM(CASE WHEN json_valid(payload_json) THEN "
            "COALESCE(json_array_length(payload_json,'$.tool_calls'),0) ELSE 0 END),0) "
            "FROM daily_turn_context_items WHERE turn_id=? AND kind='tool_call_batch'",
            (turn_id,),
        ).fetchone()[0]
        corrupt = conn.execute(
            "SELECT 1 FROM daily_turn_context_items WHERE turn_id=? AND kind='tool_call_batch' "
            "AND NOT json_valid(payload_json) LIMIT 1", (turn_id,),
        ).fetchone() is not None
        rows = conn.execute(
            "SELECT i.*,a.attempt_no,a.status AS attempt_status,CAST(c.key AS INTEGER) AS call_no "
            "FROM daily_turn_context_items i JOIN daily_turn_attempts a ON a.id=i.attempt_id AND a.turn_id=i.turn_id "
            "JOIN json_each(CASE WHEN json_valid(i.payload_json) THEN i.payload_json ELSE '{}' END,'$.tool_calls') c "
            "WHERE i.turn_id=? AND i.kind='tool_call_batch' "
            "ORDER BY a.attempt_no,i.ordinal,CAST(c.key AS INTEGER) LIMIT ? OFFSET ?",
            (turn_id, limit, offset),
        ).fetchall()
        items = []
        for row in rows:
            try:
                call = _payload(row)['tool_calls'][row['call_no']]
                ident, function = call['id'], call['function']
                args = function.get('arguments') or '{}'
                try:
                    args_text = json.dumps(json.loads(args), ensure_ascii=False, indent=2)
                except ValueError:
                    args_text = str(args)  # malformed arguments are still execution evidence
                result = conn.execute(
                    "SELECT * FROM daily_turn_context_items WHERE turn_id=? AND attempt_id=? "
                    "AND kind='tool_result' AND call_id=? ORDER BY ordinal LIMIT 1",
                    (turn_id, row['attempt_id'], ident),
                ).fetchone()
                text, failed, truncated, status = '', False, False, 'unknown'
                delivered = False
                if result is not None:
                    payload = _payload(result)
                    text, failed, truncated = _result(payload.get('content'))
                    execution = payload.get('execution') or {}
                    status = 'unknown' if execution.get('status') in {'unknown','running','pending'} else ('failed' if failed else 'completed')
                    delivered = bool(result['sent_at'])
                items.append({
                    'id': row['id'] + ':' + str(row['call_no']), 'call_id': ident,
                    'name': str(function['name'])[:120], 'status': status,
                    'attempt_no': row['attempt_no'], 'attempt_status': row['attempt_status'],
                    'arguments': args_text[:10000], 'arguments_truncated': len(args_text) > 10000,
                    'result': text, 'truncated': truncated, 'delivered': delivered,
                })
            except (ValueError, KeyError, TypeError, IndexError):
                corrupt = True
        return {'message_id': message_id, 'turn_id': turn_id,
                'state': 'partial' if corrupt else ('available' if total else 'empty'),
                'items': items, 'total': total, 'offset': offset,
                'next_offset': offset + len(rows), 'has_more': offset + len(rows) < total}
    finally:
        conn.close()
