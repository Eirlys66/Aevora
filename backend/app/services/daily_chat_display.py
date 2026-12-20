"""Owner-only, durable presentation. Never a model-history or memory source."""
import json

from ..db import connect
from ..errors import NotFound
from .daily_message_tools import _payload, _result


DDL = """
CREATE TABLE IF NOT EXISTS daily_chat_display_segments (
 id TEXT PRIMARY KEY,
 conversation_id TEXT NOT NULL REFERENCES daily_conversations(id) ON DELETE RESTRICT,
 turn_id TEXT NOT NULL REFERENCES daily_turns(id) ON DELETE RESTRICT,
 attempt_id TEXT NOT NULL REFERENCES daily_turn_attempts(id) ON DELETE RESTRICT,
 ordinal INTEGER NOT NULL CHECK(ordinal > 0),
 model_request_id TEXT NOT NULL,
 kind TEXT NOT NULL CHECK(kind IN ('thinking','public_process_text','answer','tool')),
 body TEXT NOT NULL DEFAULT '',
 status TEXT NOT NULL CHECK(status IN ('generating','running','completed','failed','interrupted','unknown','waiting_confirmation')),
 call_id TEXT,
 tool_name TEXT,
 arguments_preview TEXT NOT NULL DEFAULT '',
 result_preview TEXT NOT NULL DEFAULT '',
 context_item_id TEXT REFERENCES daily_turn_context_items(id) ON DELETE RESTRICT,
 message_id TEXT REFERENCES daily_messages(id) ON DELETE RESTRICT,
 answer_start INTEGER NOT NULL DEFAULT 0 CHECK(answer_start >= 0),
 answer_end INTEGER CHECK(answer_end IS NULL OR answer_end >= answer_start),
 created_at TEXT NOT NULL,
 updated_at TEXT NOT NULL,
 UNIQUE(attempt_id, ordinal),
 UNIQUE(attempt_id, id)
);
CREATE INDEX IF NOT EXISTS idx_chat_display_conversation ON daily_chat_display_segments(conversation_id,turn_id,attempt_id,ordinal);
"""


def page(conn, conversation_id, turn_id, attempt_id, *, after=0, limit=100):
    rows = conn.execute('SELECT d.*, m.content AS answer_content FROM daily_chat_display_segments d '
        'LEFT JOIN daily_messages m ON m.id=d.message_id AND m.turn_id=d.turn_id '
        'WHERE d.conversation_id=? AND d.turn_id=? AND d.attempt_id=? AND d.ordinal>? '
        'ORDER BY d.ordinal LIMIT ?', (conversation_id, turn_id, attempt_id, after, limit + 1)).fetchall()
    items = [skeleton(dict(r)) for r in rows[:limit]]
    return {'items': items, 'has_more': len(rows) > limit,
            'next_after': items[-1]['ordinal'] if items else after}


def skeleton(row):
    result = {k: row.get(k) for k in ('id','turn_id','attempt_id','ordinal','model_request_id','kind',
        'status','call_id','tool_name','arguments_preview','result_preview','message_id','updated_at')}
    result['length'] = len(row.get('body') or '')
    if row['kind'] == 'public_process_text' or (row['kind'] == 'answer' and not row.get('message_id')):
        result['text'] = row.get('body') or ''
    elif row['kind'] == 'answer' and row.get('message_id'):
        result['text'] = (row.get('answer_content') or '')[row.get('answer_start',0):row.get('answer_end')]
    return result


def scope(conn, conversation_id, turn_id, attempt_id):
    row = conn.execute('SELECT a.* FROM daily_turn_attempts a JOIN daily_turns t ON t.id=a.turn_id '
        'WHERE t.conversation_id=? AND t.id=? AND a.id=?', (conversation_id,turn_id,attempt_id)).fetchone()
    if not row:
        raise NotFound('该次处理记录不存在或不属于当前会话')
    return dict(row)


def read(settings, conversation_id, turn_id, attempt_id, *, after=0):
    conn = connect(settings.db_path)
    try:
        scope(conn,conversation_id,turn_id,attempt_id)
        return page(conn,conversation_id,turn_id,attempt_id,after=after)
    finally:
        conn.close()


def detail(settings, conversation_id, turn_id, attempt_id, segment_id, *, offset=0):
    conn = connect(settings.db_path)
    try:
        scope(conn,conversation_id,turn_id,attempt_id)
        row = conn.execute('SELECT * FROM daily_chat_display_segments WHERE id=? AND conversation_id=? '
            'AND turn_id=? AND attempt_id=?', (segment_id,conversation_id,turn_id,attempt_id)).fetchone()
        if not row:
            raise NotFound('过程段不存在')
        row = dict(row)
        if row['kind'] != 'tool':
            body = row['body']
            return {'text':body[offset:offset+16000], 'has_more':len(body)>offset+16000,
                'next_offset':offset+16000, 'status':row['status']}
        call = conn.execute('SELECT * FROM daily_turn_context_items WHERE id=? AND turn_id=? '
            'AND attempt_id=? AND kind=\'tool_call_batch\'',
            (row['context_item_id'],turn_id,attempt_id)).fetchone()
        if not call:
            return {'state':'unavailable','arguments':'','result':'','status':row['status'],'delivered':False}
        try:
            entry = next(c for c in _payload(call).get('tool_calls',[]) if c.get('id') == row['call_id'])
            args = str(entry['function'].get('arguments') or '{}')
            try:
                args = json.dumps(json.loads(args),ensure_ascii=False,indent=2)
            except ValueError:
                pass
            # Results belong to this exact invocation batch, even if call IDs repeat later.
            result = conn.execute('SELECT * FROM daily_turn_context_items WHERE turn_id=? AND attempt_id=? '
                'AND kind=\'tool_result\' AND call_id=? AND ordinal>? AND ordinal<COALESCE(('
                'SELECT MIN(ordinal) FROM daily_turn_context_items WHERE turn_id=? AND attempt_id=? '
                'AND kind=\'tool_call_batch\' AND ordinal>?),2147483647) ORDER BY ordinal LIMIT 1',
                (turn_id,attempt_id,row['call_id'],call['ordinal'],turn_id,attempt_id,call['ordinal'])).fetchone()
            text, failed, truncated, status = '', False, False, 'unknown'
            if result:
                payload = _payload(result)
                text,failed,truncated = _result(payload.get('content'),limit=None)
                execution = payload.get('execution') or {}
                if row['status'] in {'waiting_confirmation','interrupted'}:
                    status = row['status']
                elif execution.get('status') not in {'unknown','running','pending'}:
                    status = 'failed' if failed else 'completed'
            return {'state':'available' if result else 'partial','arguments':args,'result':text,
                'truncated':truncated,'status':status,'delivered':bool(result and result['sent_at'])}
        except (ValueError,KeyError,TypeError,StopIteration):
            return {'state':'partial','arguments':'','result':'','status':'unknown','delivered':False}
    finally:
        conn.close()


def attach_messages(conn, conversation_id, messages):
    turns = list({m['turn_id'] for m in messages})
    if not turns:
        return
    marks = ','.join('?' for _ in turns)
    attempts = conn.execute('SELECT a.*, t.assistant_message_id FROM daily_turn_attempts a '
        'JOIN daily_turns t ON t.id=a.turn_id WHERE t.conversation_id=? '
        f'AND a.turn_id IN ({marks}) AND EXISTS(SELECT 1 FROM daily_chat_display_segments d WHERE d.attempt_id=a.id) '
        "AND NOT (t.assistant_message_id IS NOT NULL AND a.status!='completed' AND EXISTS "
        "(SELECT 1 FROM daily_message_actions x WHERE x.attempt_id=a.id)) "
        'ORDER BY a.attempt_no', (conversation_id,*turns)).fetchall()
    # A single batch query for this loaded page; bodies of thinking/tool details stay server-side.
    data = conn.execute('SELECT * FROM (SELECT d.id,d.turn_id,d.attempt_id,d.ordinal,d.model_request_id,d.kind,'
        "CASE WHEN d.kind='thinking' THEN '' ELSE d.body END AS body,length(d.body) AS saved_length,"
        'd.status,d.call_id,d.tool_name,d.arguments_preview,d.result_preview,d.message_id,d.answer_start,d.answer_end,d.updated_at,'
        'm.content AS answer_content,ROW_NUMBER() OVER(PARTITION BY d.attempt_id ORDER BY d.ordinal) AS rn '
        'FROM daily_chat_display_segments d LEFT JOIN daily_messages m ON m.id=d.message_id AND m.turn_id=d.turn_id '
        f'WHERE d.conversation_id=? AND d.turn_id IN ({marks})) WHERE rn<=101 ORDER BY attempt_id,ordinal',
        (conversation_id,*turns)).fetchall()
    by_attempt = {}
    for r in data:
        item = dict(r)
        skel = skeleton(item)
        skel['length'] = item['saved_length']
        by_attempt.setdefault(item['attempt_id'],[]).append(skel)
    by_turn = {}
    for a in attempts:
        items = by_attempt.get(a['id'],[])
        by_turn.setdefault(a['turn_id'],[]).append({'attempt_id':a['id'],'attempt_no':a['attempt_no'],
            'status':a['status'],'items':items[:100],'has_more':len(items)>100,
            'next_after':items[min(len(items),100)-1]['ordinal'] if items else 0})
    for m in messages:
        groups = by_turn.get(m['turn_id'],[])
        if m['role'] == 'assistant':
            m['presentation_attempts'] = groups
        elif not any(a['assistant_message_id'] for a in attempts if a['turn_id'] == m['turn_id']):
            m['presentation_attempts'] = groups
