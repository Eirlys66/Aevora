"""Fold invalid memory tool evidence for replay; durable T0 records stay intact."""
from __future__ import annotations

import json
from typing import Any

READS = frozenset({
    'list_memories', 'read_memory', 'list_memory_revisions', 'read_memory_sources',
    'list_memory_emotion_cards', 'read_memory_emotion_card', 'list_emotion_card_revisions',
    'list_topic_digests', 'read_topic_digest', 'list_topic_digest_revisions', 'read_topic_digest_sources',
    'list_topic_emotion_cards', 'read_topic_emotion_card', 'list_self_awareness', 'read_self_awareness',
    'list_core_memories', 'read_core_memory', 'read_self_awareness_t2',
})
WRITES = frozenset({'save_emotion_card', 'save_cognition', 'save_core_memory',
                    'merge_core_memories', 'delete_core_memory'})
NOTE = {'unavailable': True, 'note': '这份历史记忆工具内容已失效或无法复核；如有需要，请重新读取当前记忆。'}


def _object(raw):
    try:
        value = json.loads(raw) if isinstance(raw, str) else raw
        return value if isinstance(value, dict) else {}
    except (ValueError, TypeError):
        return {}


def _call(name, raw):
    args = _object(raw)
    if name == 'call_internal_tool':
        return str(args.get('tool_name') or ''), _object(args.get('arguments')), True
    return name, args, False


def _result(raw):
    value = _object(raw)
    for _ in range(3):
        if isinstance(value.get('result'), dict):
            value = value['result']
        else:
            break
    return value


def _current(conn, persona, kind, ident, revision=None):
    if not ident:
        return False
    if kind == 'atomic':
        if not str(ident).startswith('atom_'):
            return False
        row = conn.execute("SELECT m.current_revision_id FROM daily_atomic_memories m "
                           "JOIN daily_domains d ON d.id=m.domain_id AND d.persona_id=m.persona_id "
                           "WHERE m.id=? AND m.persona_id=? AND m.status='active' "
                           "AND COALESCE(d.system_key,'')<>'private'", (ident, persona)).fetchone()
    elif kind == 'topic':
        row = conn.execute("SELECT d.current_revision_id FROM daily_topic_digests d JOIN daily_topics t "
                           "ON t.id=d.topic_id AND t.persona_id=d.persona_id "
                           "WHERE t.id=? AND t.persona_id=? AND t.status='active' AND d.status='ok'",
                           (ident, persona)).fetchone()
    else:
        table = {'card': 'daily_emotion_cards', 'cognition': 'daily_self_awareness', 'core': 'daily_core_memories'}[kind]
        row = conn.execute(f"SELECT current_revision_id FROM {table} WHERE id=? AND persona_id=? "
                           "AND status IN ('active','archived','inactive')", (ident, persona)).fetchone()
    if not (row and row[0] and (not revision or row[0] == revision)):
        return False
    if kind == 'card':
        atoms = conn.execute('SELECT atomic_memory_id FROM daily_atomic_memory_emotion_cards WHERE card_id=? AND persona_id=?', (ident,persona)).fetchall()
        topics = conn.execute('SELECT topic_id FROM daily_topic_emotion_cards WHERE card_id=? AND persona_id=?', (ident,persona)).fetchall()
        return (len(atoms)+len(topics)==1 and
                (bool(atoms) and _current(conn,persona,'atomic',atoms[0][0]) or
                 bool(topics) and _current(conn,persona,'topic',topics[0][0])))
    return True


def _valid(conn, persona, name, args, result):
    if name == 'read_self_awareness_t2' or not result:
        return False
    revision = result.get('revision_id') or args.get('revision_id')
    if name in {'read_memory', 'list_memory_revisions', 'read_memory_sources', 'list_memory_emotion_cards',
                'read_memory_emotion_card', 'list_emotion_card_revisions'}:
        if not _current(conn, persona, 'atomic', args.get('memory_id') or result.get('memory_id'),
                        revision if name in {'read_memory', 'read_memory_sources'} else None):
            return False
    if name in {'read_topic_digest', 'list_topic_digest_revisions', 'read_topic_digest_sources',
                'list_topic_emotion_cards', 'read_topic_emotion_card'}:
        if not _current(conn, persona, 'topic', args.get('topic_id') or result.get('topic_id'),
                        revision if 'digest' in name else None):
            return False
    if name in {'read_memory_emotion_card', 'read_topic_emotion_card', 'list_emotion_card_revisions', 'save_emotion_card'}:
        card = args.get('card_id') or result.get('card_id')
        if not _current(conn, persona, 'card', card, result.get('revision_id')):
            return False
        if name == 'list_emotion_card_revisions':
            revisions = result.get('revisions')
            if not isinstance(revisions, list) or any(
                not isinstance(r, dict) or not conn.execute(
                    "SELECT 1 FROM daily_emotion_card_revisions WHERE id=? AND card_id=? "
                    "AND persona_id=? AND state IN ('current','superseded')",
                    (r.get('revision_id'), card, persona)).fetchone()
                for r in revisions
            ):
                return False
        atom = conn.execute('SELECT atomic_memory_id FROM daily_atomic_memory_emotion_cards WHERE card_id=? AND persona_id=?',
                            (card, persona)).fetchone()
        topic = conn.execute('SELECT topic_id FROM daily_topic_emotion_cards WHERE card_id=? AND persona_id=?',
                             (card, persona)).fetchone()
        if atom and _current(conn, persona, 'atomic', atom[0]):
            return not args.get('memory_id') or args['memory_id'] == atom[0]
        return bool(topic and _current(conn, persona, 'topic', topic[0])
                    and (not args.get('topic_id') or args['topic_id'] == topic[0]))
    if name in {'read_self_awareness', 'save_cognition'}:
        return _current(conn, persona, 'cognition', args.get('self_awareness_id') or result.get('id') or result.get('self_awareness_id'), revision)
    if name in {'read_core_memory', 'save_core_memory', 'merge_core_memories', 'delete_core_memory'}:
        return _current(conn, persona, 'core', result.get('id') or args.get('core_memory_id') or args.get('target_id'), revision)
    for field, kind in (('memories', 'atomic'), ('self_awareness', 'cognition'), ('core_memories', 'core'), ('cards', 'card'), ('items', 'card' if name=='list_memory_emotion_cards' else 'topic')):
        entries = result.get(field)
        if isinstance(entries, list):
            return all(isinstance(e, dict) and _current(conn, persona, kind, e.get('id') or e.get('topic_id') or e.get('card_id'), e.get('revision_id') or e.get('current_revision_id'))
                       for e in entries)
    return True


def fold_rows(conn, persona_id: str, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    calls = {}
    results = {str(r['payload'].get('tool_call_id') or ''): r['payload'].get('content')
               for r in rows if r['kind'] == 'tool_result'}
    for row in rows:
        if row['kind'] != 'tool_call_batch':
            continue
        payload = row['payload']
        descriptors = [(str(c.get('id') or ''), c.get('function') or {}) for c in payload.get('tool_calls') or []]
        descriptors.extend((str(c.get('call_id') or ''), c) for c in payload.get('response_items') or []
                           if isinstance(c, dict) and c.get('type') == 'function_call')
        for call_id, function in descriptors:
            name, args, wrapped = _call(str(function.get('name') or ''), function.get('arguments'))
            if name in READS | WRITES:
                calls[call_id] = (name, wrapped, _valid(conn, persona_id, name, args, _result(results.get(call_id))))
    if not calls or all(c[2] for c in calls.values()):
        return rows

    def arguments(raw, info):
        name, wrapped, _ = info
        value = {'tool_name': name, 'arguments': {'historical_unavailable': True}} if wrapped else {'historical_unavailable': True}
        return json.dumps(value, ensure_ascii=False)

    folded = []
    for row in rows:
        payload = row['payload']
        if row['kind'] == 'tool_call_batch':
            changed = False
            rewritten = []
            for call in payload.get('tool_calls') or []:
                info = calls.get(str(call.get('id') or ''))
                if info and not info[2]:
                    function = call.get('function') or {}
                    call = {**call, 'function': {**function, 'arguments': arguments(function.get('arguments'), info)}}
                    changed = True
                rewritten.append(call)
            native = []
            for item in payload.get('response_items') or []:
                if isinstance(item, dict) and item.get('type') in {'function_call', 'function_call_output'}:
                    info = calls.get(str(item.get('call_id') or ''))
                    if info and not info[2]:
                        item = {**item, **({'arguments': arguments(item.get('arguments'), info)}
                                         if item['type'] == 'function_call' else {'output': json.dumps(NOTE, ensure_ascii=False)})}
                        changed = True
                native.append(item)
            if changed:
                payload = {**payload, 'tool_calls': rewritten,
                           **({'response_items': native} if 'response_items' in payload else {})}
                row = {**row, 'payload': payload}
        elif row['kind'] == 'tool_result':
            info = calls.get(str(payload.get('tool_call_id') or ''))
            if info and not info[2]:
                row = {**row, 'payload': {**payload, 'content': json.dumps({'ok': True, 'result': NOTE}, ensure_ascii=False)}}
        folded.append(row)
    return folded
