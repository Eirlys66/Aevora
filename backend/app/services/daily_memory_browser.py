"""Owner memory browser. GETs are read-only projections of existing records.

No application creation, recovery, model calls or status repair on reads. Relations
without a frozen revision are explicitly current associations, never old evidence.
"""
from __future__ import annotations

from . import daily_memory_store

import json
import hashlib
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
import sqlite3
from contextlib import contextmanager

from ..config import Settings
from ..errors import Conflict, InvalidRequest, NotFound, ServiceUnavailable
from . import daily_emotion_cards, daily_self_awareness

# Fixed identifiers only; no user input is interpolated as SQL identifiers.
SPECS = {
    'batch': ('daily_distillations', None, None),
    'card': ('daily_emotion_cards', 'daily_emotion_card_revisions', 'card_id'),
    'topic': ('daily_topics', 'daily_topic_digest_revisions', 'topic_id'),
    'cognition': ('daily_self_awareness', 'daily_self_awareness_revisions', 'self_awareness_id'),
    'core': ('daily_core_memories', 'daily_core_memory_revisions', 'core_memory_id'),
}
LABELS = {'batch': '整理批次', 'card': '心语卡', 'topic': '主题摘要',
          'cognition': '认知', 'core': '核心记忆'}


@contextmanager
def reading(settings):
    conn = sqlite3.connect(settings.db_path.resolve().as_uri() + '?mode=ro', uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA query_only=ON')
    try:
        yield conn
    finally:
        conn.close()


def _persona(conn, persona):
    if conn.execute("SELECT 1 FROM daily_personas WHERE id=? AND status='active'", (persona,)).fetchone() is None:
        raise NotFound('人格不存在或已不可用')


def _head(conn, persona, kind, ident):
    if kind not in SPECS:
        raise NotFound('没有这个记忆阶段')
    table = SPECS[kind][0]
    row = conn.execute(f'SELECT * FROM {table} WHERE id=? AND persona_id=?', (ident, persona)).fetchone()
    if row is None or ('status' in row.keys() and row['status'] in ('deleted', 'delete_pending')):
        raise NotFound('记录不存在或不属于当前人格')
    return dict(row)


def listing(settings, persona, kind, *, offset=0, limit=25, query='', conversation=None, status='', since='', until='', domain_id=None):
    if kind not in SPECS:
        raise NotFound('没有这个记忆阶段')
    with reading(settings) as conn:
        _persona(conn, persona)
        table = SPECS[kind][0]
        title = 'e.name' if kind == 'topic' else ('e.conversation_id' if kind == 'batch' else 'e.title')
        where, args = ['e.persona_id=?'], [persona]
        if domain_id:
            if kind != 'topic':
                raise InvalidRequest('此域筛选仅适用于主题摘要')
            if not conn.execute('SELECT 1 FROM daily_domains WHERE id=? AND persona_id=?', (domain_id, persona)).fetchone():
                raise NotFound('域不属于当前人格')
            where.append('e.domain_id=?'); args.append(domain_id)
        if kind in ('card', 'cognition', 'core'):
            where.append("e.status NOT IN ('deleted','delete_pending')")
        if query:
            where.append(f"{title} LIKE ? ESCAPE '\\'")
            args.append('%' + query.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_') + '%')
        if conversation:
            if conn.execute('SELECT 1 FROM daily_conversations WHERE id=? AND persona_id=?', (conversation, persona)).fetchone() is None:
                raise NotFound('会话不属于当前人格')
            if kind == 'batch':
                where.append('e.conversation_id=?'); args.append(conversation)
            else:
                raise InvalidRequest('会话筛选仅适用于整理批次')
        stamp = 'e.created_at'
        if status:
            where.append('e.status=?')
            args.append(status)
        for day, end in [(since, False), (until, True)]:
            if not day:
                continue
            try:
                moment = datetime.strptime(day, '%Y-%m-%d').replace(tzinfo=ZoneInfo(settings.owner_timezone))
                if end:
                    moment += timedelta(days=1)
            except ValueError:
                raise InvalidRequest('创建日期格式无效') from None
            where.append(f"julianday({stamp}) {'<' if end else '>='} julianday(?)")
            args.append(moment.astimezone(timezone.utc).isoformat())
        sql = f' FROM {table} e WHERE ' + ' AND '.join(where)
        total = conn.execute('SELECT COUNT(*)' + sql, args).fetchone()[0]
        rows = conn.execute(f'SELECT e.*, {title} AS display_title{sql} ORDER BY {stamp} DESC,e.id DESC LIMIT ? OFFSET ?', (*args, limit, offset)).fetchall()
        items = [{'kind': kind, 'id': r['id'], 'title': r['display_title'] or LABELS[kind],
                  'status': r['status'] if 'status' in r.keys() else r['state'],
                  'created_at': r['created_at'],
                  'revision_id': r['current_revision_id'] if 'current_revision_id' in r.keys() else None}
                 for r in rows]
        return {'items': items, 'total': total, 'offset': offset, 'has_more': offset + len(items) < total}


def overview(settings, persona):
    with reading(settings) as conn:
        _persona(conn, persona)
        counts = {}
        for kind, (table, _, _) in SPECS.items():
            where = " AND status NOT IN ('deleted','delete_pending')" if kind in ('card', 'cognition', 'core') else ''
            counts[kind] = conn.execute(f'SELECT COUNT(*) FROM {table} WHERE persona_id=?{where}', (persona,)).fetchone()[0]
        counts['atomic'] = conn.execute(
            "SELECT COUNT(*) FROM daily_atomic_memories WHERE persona_id=? AND status<>'deleted'",
            (persona,),
        ).fetchone()[0]
        return {'counts': counts}


def _json(text, default=None):
    try:
        return json.loads(text) if text else default
    except (ValueError, TypeError):
        return default


def _link(kind, ident, label, relation, revision=None):
    return {'kind': kind, 'id': ident, 'title': label or LABELS.get(kind, '来源对话'),
            'relation': relation, 'revision_id': revision}


def revisions(settings, persona, kind, ident, *, offset=0):
    with reading(settings) as conn:
        _persona(conn, persona); _head(conn, persona, kind, ident)
        _, table, parent = SPECS[kind]
        if table is None:
            return {'items': [], 'has_more': False}
        rows = conn.execute(f"SELECT id,title,revision_no,state,created_at,edit_actor FROM {table} WHERE {parent}=? AND persona_id=? AND state IN ('current','superseded') ORDER BY revision_no DESC LIMIT 31 OFFSET ?", (ident, persona, offset)).fetchall()
        return {'items': [dict(r) for r in rows[:30]], 'has_more': len(rows) > 30}


def detail(settings, persona, kind, ident, *, revision=None, link_offset=0, expected_sha256=None, offset_chars=0):
    if kind == 'import_source':
        return _import_source_detail(settings, persona, ident, offset_chars)
    with reading(settings) as conn:
        _persona(conn, persona)
        if kind in ('user', 'assistant'):
            return _message(conn, persona, kind, ident, expected_sha256)
        if kind == 'atomic':
            return _atomic_detail(conn, persona, ident, revision)
        head = _head(conn, persona, kind, ident)
        result = {'kind': kind, 'id': ident, 'title': head.get('title', head.get('name', LABELS[kind])),
                  'status': head.get('status', head.get('state', '')), 'body': '', 'edit_body': '',
                  'revision_id': None, 'body_limit': settings.topic_digest_body_chars if kind == 'topic' else 100000, 'editable': False, 'notes': [], 'links': [], 'records': []}
        links = result['links']
        _, revision_table, parent = SPECS[kind]
        if revision_table:
            current = head.get('current_revision_id')
            if kind == 'topic':
                digest = conn.execute('SELECT current_revision_id FROM daily_topic_digests WHERE topic_id=? AND persona_id=?', (ident, persona)).fetchone()
                current = digest[0] if digest else None
            selected = revision or current
            if selected:
                row = conn.execute(f"SELECT * FROM {revision_table} WHERE id=? AND {parent}=? AND persona_id=? AND state IN ('current','superseded')", (selected, ident, persona)).fetchone()
                if row is None:
                    raise NotFound('该记录的正式版本不存在')
                # File validation is shared with existing read paths; no repairs.
                body = daily_memory_store._read_revision_file(settings, row)
                result['edit_actor'] = row['edit_actor']
                result.update(body=body, revision_id=row['id'], revision_no=row['revision_no'], title=row['title'],
                              revision_state=row['state'], edit_body=body.removeprefix(f"# {row['title']}\n\n").rstrip('\n'))
                if kind in ('card', 'cognition'):
                    result['body'] = result['edit_body'] = daily_memory_store.markdown_body(body, row['title'])
                result['editable'] = selected == current and head.get('status') == 'active' and kind in ('card', 'cognition', 'core', 'topic')
                if selected != current:
                    result['notes'].append('正在查看历史版本；编辑请先回到当前版本。')
            elif revision:
                raise NotFound('该记录尚无正式版本')
        if result['revision_id']:
            actor = None
            if kind == 'card':
                field = 'card_revision_id'
                actor = conn.execute(f"SELECT 1 FROM daily_memory_events WHERE persona_id=? AND {field}=? AND json_extract(payload,'$.edit_actor')='owner' LIMIT 1", (persona, result['revision_id'])).fetchone()
            elif kind == 'cognition':
                actor = conn.execute("SELECT 1 FROM daily_self_awareness_events WHERE persona_id=? AND revision_id=? AND json_extract(payload,'$.edit_actor')='owner' LIMIT 1", (persona, result['revision_id'])).fetchone()
            elif kind == 'core':
                actor = conn.execute("SELECT 1 FROM daily_core_memory_events WHERE persona_id=? AND json_extract(payload,'$.revision_id')=? AND json_extract(payload,'$.edit_actor')='owner' LIMIT 1", (persona, result['revision_id'])).fetchone()
            elif kind == 'topic':
                actor = row['model_role'] == 'owner'
            if actor and not result.get('edit_actor'):
                result['edit_actor'] = 'owner'
            if result.get('edit_actor') == 'owner':
                result['notes'].append('本版为人工修订，保留原版本及来源；未自动重写下游。')
            elif result.get('edit_actor') in ('assistant', 'nightly'):
                result['notes'].append('本版由' + {'assistant': '助手', 'nightly': '后台整理'}[result['edit_actor']] + '写入；保留版本与来源。')
        if kind == 'batch':
            result['title'] = '整理批次 · ' + head['created_at']
            result['conversation_id'] = head['conversation_id']
            result['notes'].append(f"处理 {head['message_count']} 条消息；触发方式：" + {'existing_auto':'对话积累触发','idle_auto':'空闲触发','manual':'手动整理','recovery':'恢复处理'}.get(head['trigger_source'], '未记录'))
            if head.get('error_code'):
                result['notes'].append('错误：' + head['error_code'])
            if head.get('output_kind') == 'atomic':
                _atomic_batch_outputs(conn, persona, head, result)
            else:
                result['notes'].append('旧版产物已停用；保留批次冻结原文供历史查看。')
            scope = _json(head.get('scope_json'), {})
            messages = scope.get('messages') if isinstance(scope, dict) else None
            if not isinstance(messages, list):
                result['notes'].append('批次来源记录缺失或损坏，无法确认历史输入。')
                messages = []
            for item in messages:
                if not isinstance(item, dict) or not item.get('message_id'):
                    result['notes'].append('部分来源记录不完整，未补造来源。')
                    continue
                if item.get('kind') in ('user', 'assistant'):
                    link = _link(item['kind'], item['message_id'], '原始用户消息' if item['kind'] == 'user' else '原始助手回复', '批次冻结来源')
                    link['expected_sha256'] = item.get('content_sha256')
                    links.append(link)
                    if not link['expected_sha256']:
                        result['notes'].append('旧来源未保存正文哈希，只能查看保留原文，无法核实当时输入。')
            result['notes'].append('来源消息按批次保存的哈希核验；不把当前正文当作已核实的历史输入。')
        elif kind == 'card' and result['revision_id']:
            for source in daily_emotion_cards._revision_sources(conn, 'card', result['revision_id']):
                links.append(_link(source['kind'], source['id'], '用户原话' if source['kind'] == 'user' else '助手回复', '本版直接来源'))
            for row in conn.execute('SELECT atomic_memory_id FROM daily_atomic_memory_emotion_cards WHERE card_id=? AND persona_id=? LIMIT 501', (ident, persona)):
                links.append(_link('atomic', row[0], '挂靠的原子记忆', '当前挂靠'))
            for row in conn.execute('SELECT topic_id FROM daily_topic_emotion_cards WHERE card_id=? AND persona_id=? LIMIT 501', (ident, persona)):
                links.append(_link('topic', row[0], '挂靠的主题', '当前挂靠'))
        elif kind == 'topic':
            if head.get('nightly_locked'):
                result['notes'].append('外部记忆主题：永久排除夜间整理，修订不会解除锁定。')
            if result['revision_id']:
                from . import daily_memory_imports
                for source in daily_memory_imports.file_sources(conn, persona, result['revision_id']):
                    links.append(_link('import_source', source['id'], source['file_path'], '冻结文件证据 · ' + source['source_time'] + ' · ' + source['source_label']))
                for row in conn.execute('SELECT atomic_memory_id,atomic_revision_id,disposition,carried_from_revision_id FROM daily_topic_digest_atomic_sources WHERE digest_revision_id=? AND persona_id=? ORDER BY created_at,id LIMIT 501', (result['revision_id'], persona)):
                    relation = '沿革来源' if row['carried_from_revision_id'] else '本版直接来源'
                    links.append(_link('atomic', row['atomic_memory_id'], '引用原子记忆' if row['disposition'] == 'cited' else '已覆盖原子记忆', relation, row['atomic_revision_id']))
            for row in conn.execute('SELECT id,status,base_digest_revision_id FROM daily_nightly_plan_items WHERE target_topic_id=? AND persona_id=? ORDER BY created_at DESC,id LIMIT 100', (ident, persona)):
                result['records'].append({'title': '夜间处理 · ' + row['status'], 'text': '计划 ' + row['id']})
                if row['base_digest_revision_id']:
                    links.append(_link('topic', ident, '夜间冻结的基准版本', '本次冻结基准', row['base_digest_revision_id']))
            result['notes'].append('主题摘要按原子来源保留直接引用与沿革来源。')
        elif kind == 'cognition' and result['revision_id']:
            for row in conn.execute('SELECT source_user_message_id FROM daily_self_awareness_chat_sources WHERE revision_id=? AND persona_id=? LIMIT 501', (result['revision_id'], persona)):
                links.append(_link('user', row[0], '用户原话', '本版对话来源'))
            cards, predecessors = daily_self_awareness.revision_sources(conn, persona, ident, result['revision_id'])
            for source in cards:
                links.append(_link('card', source['card_id'], source['title'], '本版冻结反思卡版本', source['card_revision_id']))
            for source in predecessors:
                links.append(_link('cognition', source['id'], source['title'], '合并／修订所用的冻结前身版本', source['revision_id']))
            for row in conn.execute('SELECT core_memory_id FROM daily_core_memory_t3_links WHERE t3_id=? AND persona_id=? LIMIT 501', (ident, persona)):
                links.append(_link('core', row[0], '关联核心记忆', '当前关联'))
        elif kind == 'core':
            for row in conn.execute('SELECT t3_id FROM daily_core_memory_t3_links WHERE core_memory_id=? AND persona_id=? LIMIT 501', (ident, persona)):
                links.append(_link('cognition', row[0], '关联认知', '当前关联，非本版冻结来源'))
            result['notes'].append('常驻状态：' + {'resident':'常驻','pending_review':'等待常驻评估','nonresident':'按需读取'}.get(head['residency_state'], '未识别'))
        # Expose index status, not a second search or speculative usage claim.
        if kind == 'topic':
            source = 'topic_digest'
            index_entity = ident
            if kind == 'topic':
                index_head = conn.execute('SELECT id FROM daily_topic_digests WHERE topic_id=? AND persona_id=?', (ident, persona)).fetchone()
                index_entity = index_head[0] if index_head else ''
            for row in conn.execute('SELECT status,target_revision_id,last_error FROM daily_recall_index_jobs WHERE source_kind=? AND entity_id=? AND persona_id=? ORDER BY created_at DESC LIMIT 10', (source, index_entity, persona)):
                result['records'].append({'title': '索引 · ' + {'pending':'等待构建','running':'构建中','retry':'等待重试','succeeded':'已就绪','superseded':'旧版本','failed':'失败'}.get(row['status'],row['status']), 'text': '版本 ' + row['target_revision_id'] + ('；' + row['last_error'] if row['last_error'] else '')})
            for usage in conn.execute(
                "SELECT DISTINCT m.id FROM daily_turn_context_items i JOIN daily_turns t ON t.id=i.turn_id "
                "JOIN daily_conversations c ON c.id=t.conversation_id JOIN daily_visible_replies m ON m.id=t.assistant_message_id "
                "WHERE i.kind='recalled_memory' AND i.source_kind=? AND i.entity_id=? AND i.revision_id=? "
                "AND c.persona_id=? AND t.status='completed' AND i.attempt_id=(SELECT a.id FROM daily_turn_attempts a "
                "WHERE a.turn_id=t.id AND a.status='completed' ORDER BY a.attempt_no DESC LIMIT 1) "
                "ORDER BY m.created_at DESC,m.id DESC LIMIT 501",
                (source, index_entity, result['revision_id'], persona)):
                links.append(_link('assistant', usage['id'], '保存过本版召回快照的回复', '查看回复及当时召回证据；不等同完整上下文'))
            result['notes'].append('索引就绪不等于实际被召回；关联回复仅依据现存成功尝试的快照，打开后核对送出确认。没有记录不能证明从未使用。')
        # Bounded neighbourhood. No unbounded recursive graph expansion.
        total = len(links)
        result['links'] = links[link_offset:link_offset + 50]
        result['link_total'] = total
        result['links_has_more'] = link_offset + 50 < total
        result['records_truncated'] = len(result['records']) > 100
        result['records'] = result['records'][:100]
        if total >= 501 and not (kind == 'batch' and head.get('output_kind') == 'atomic'):
            result['notes'].append('关联数量较多；各类关联最多读取501条，可从阶段列表继续查找。')
        result['history'] = revisions(settings, persona, kind, ident) if revision_table else {'items': [], 'has_more': False}
        return result


def _atomic_batch_outputs(conn, persona, head, result):
    """Project frozen batch outputs, never substitute a later manual revision."""
    result['notes'].append('这是原子记忆批次，可生成多条或合法生成 0 条；正文展示本批初始版本，不随后续修订改写。已删除条目不再展示正文。')
    if head['status'] != 'succeeded':
        items = _json(head.get('staged_items_json'), None)
        if isinstance(items, list):
            result['notes'].append(f'暂存 {len(items)} 条，尚未正式提交；不代表已保存为原子记忆。')
            result['body'] = '\n\n'.join(
                f"### 暂存条目 {index + 1}\n\n{item['content']}"
                for index, item in enumerate(items)
                if isinstance(item, dict) and isinstance(item.get('content'), str)
            )
        else:
            result['notes'].append('尚无可读取的暂存产物。')
        return

    rows = conn.execute(
        "SELECT a.id,a.item_ordinal,a.status,a.current_revision_id,"
        "r.id AS initial_revision_id,r.content,r.content_sha256 "
        "FROM daily_atomic_memories a LEFT JOIN daily_atomic_memory_revisions r "
        "ON r.atomic_memory_id=a.id AND r.persona_id=a.persona_id AND r.revision_no=1 "
        "AND r.state IN ('current','superseded') "
        "WHERE a.batch_id=? AND a.persona_id=? ORDER BY a.item_ordinal,a.id",
        (head['id'], persona),
    ).fetchall()
    count = head.get('atomic_count')
    if count == 0 and head.get('is_empty_ok') and not rows:
        result['body'] = '本批整理成功，合法产出 0 条原子记忆。'
        result['notes'].append('本批没有可保存的记忆条目，来源仍按已整理推进；这不是整理失败。')
        return
    result['notes'].append(f"本批正式产出：{count if count is not None else '未记录'} 条；现存关联 {len(rows)} 条，其中已删除 {sum(row['status'] == 'deleted' for row in rows)} 条。")
    if count != len(rows) or (not rows and not head.get('is_empty_ok')):
        result['notes'].append('产出计数与关联记录不完整或不一致；不将缺失产物解释为合法 0 条，不在读取时修复。')
    bodies = []
    for row in rows:
        number = row['item_ordinal'] + 1 if row['item_ordinal'] is not None else '（序号未记录）'
        if row['status'] == 'deleted':
            bodies.append(f'### 原子记忆 {number}\n\n该条目已删除。')
            continue
        if not row['initial_revision_id'] or hashlib.sha256(row['content'].encode()).hexdigest() != row['content_sha256']:
            bodies.append(f'### 原子记忆 {number}\n\n初始版本缺失或正文校验失败，无法核实当时产物。')
            continue
        bodies.append(f"### 原子记忆 {number} · 初始版本\n\n{row['content']}")
        relation = '本批原始产物；后续已有修订' if row['current_revision_id'] != row['initial_revision_id'] else '本批原始产物'
        result['links'].append(_link('atomic', row['id'], f'原子记忆 {number} · 查看初始版本', relation, row['initial_revision_id']))
    result['body'] = '\n\n'.join(bodies)


def _atomic_detail(conn, persona, ident, revision=None):
    """原子记忆详情：正文直接取自 revision 的 content 列（不走摘要文件）。"""
    row = conn.execute(
        "SELECT id, persona_id, domain_id, current_revision_id, spoken_at, topic_id, "
        "triage_status, absorbed_in_revision, created_at, updated_at "
        "FROM daily_atomic_memories WHERE id=? AND persona_id=? AND status<>'deleted'",
        (ident, persona),
    ).fetchone()
    if row is None:
        raise NotFound('原子记忆不存在或不属于当前人格')
    current = str(row['current_revision_id']) if row['current_revision_id'] else None
    selected = revision or current
    body = ''
    rev_row = None
    if selected:
        rev_row = conn.execute(
            "SELECT id, atomic_memory_id, revision_no, state, content, content_sha256, "
            "event_date, event_date_precision, epistemic_status, created_at "
            "FROM daily_atomic_memory_revisions "
            "WHERE id=? AND atomic_memory_id=? AND persona_id=? AND state IN ('current','superseded')",
            (selected, ident, persona),
        ).fetchone()
        if rev_row is None:
            raise NotFound('该原子记忆的版本不存在')
        body = rev_row['content']
        if hashlib.sha256(body.encode()).hexdigest() != rev_row['content_sha256']:
            raise ServiceUnavailable('原子记忆正文校验失败；已保留现场')
    result = {
        'kind': 'atomic', 'id': ident, 'title': '原子记忆', 'status': 'saved',
        'body': body, 'edit_body': body, 'revision_id': selected, 'editable': False,
        'notes': [], 'links': [], 'records': [],
    }
    if rev_row:
        result.update(revision_no=rev_row['revision_no'], revision_state=rev_row['state'])
    if selected != current:
        result['notes'].append('正在查看历史版本；编辑请先回到当前版本。')
    result['records'].append({
        'title': '处置状态 · ' + {'pending': '待分配', 'assigned': '已归入主题',
                                  'standalone': '独立保留'}.get(row['triage_status'], row['triage_status']),
        'text': '说话时间 ' + str(row['spoken_at'] or '未知'),
    })
    # 关联所属主题（若有）。
    if row['topic_id']:
        topic = conn.execute(
            "SELECT name FROM daily_topics WHERE id=? AND persona_id=?", (row['topic_id'], persona)
        ).fetchone()
        if topic:
            result['links'].append(_link('topic', row['topic_id'], topic['name'], '归属主题'))
    if selected:
        for source in conn.execute(
            'SELECT source_user_message_id,source_assistant_message_id,source_content_sha256 '
            'FROM daily_atomic_memory_sources WHERE atomic_memory_id=? AND revision_id=? AND persona_id=? ORDER BY ordinal',
            (ident,selected,persona)):
            source_kind = 'user' if source['source_user_message_id'] else 'assistant'
            source_id = source['source_user_message_id'] or source['source_assistant_message_id']
            link = _link(source_kind, source_id, '用户原话' if source_kind=='user' else '助手回复', '本版冻结来源')
            link['expected_sha256'] = source['source_content_sha256']
            result['links'].append(link)
    result['history'] = {'items': [], 'has_more': False}
    return result


def _message(conn, persona, kind, ident, expected_sha256=None):
    table = 'daily_visible_inputs' if kind == 'user' else 'daily_visible_replies'
    row = conn.execute(f'SELECT m.* FROM {table} m JOIN daily_conversations c ON c.id=m.conversation_id WHERE m.id=? AND c.persona_id=?', (ident, persona)).fetchone()
    if row is None: raise NotFound('来源消息不存在或不属于当前人格')
    if expected_sha256 and hashlib.sha256(row['content'].encode()).hexdigest() != expected_sha256:
        raise Conflict('来源正文与批次冻结的哈希不一致；保留现场，不展示为已核实的历史输入')
    return {'kind': kind, 'id': ident, 'title': '用户原话' if kind == 'user' else '助手回复', 'status': 'saved',
            'body': row['content'], 'edit_body': '', 'editable': False, 'revision_id': None,
            'notes': ['原始来源保留原文，不直接覆写。'] + (['已核对批次冻结的正文哈希。'] if expected_sha256 else []), 'links': [], 'records': [],
            'conversation_id': row['conversation_id'], 'history': {'items': [], 'has_more': False}}


def _import_source_detail(settings, persona, ident, offset_chars):
    from . import daily_memory_imports
    source = daily_memory_imports.read_evidence(settings, persona, ident, offset_chars=offset_chars)
    return {'kind': 'import_source', 'id': ident, 'title': source['path'], 'status': 'saved',
            'body': source['body'], 'edit_body': source['body'], 'editable': False,
            'revision_id': None, 'notes': [f"原记忆时间：{source['source_time']}；来源：{source['source_label']}",
            '冻结原文件 SHA-256：' + source['sha256'], f"字符 {offset_chars}–{source['next_offset_chars']} / {source['body_chars']}（只读证据）"],
            'links': [], 'records': [], 'history': {'items': [], 'has_more': False},
            'source_offset_chars': offset_chars, 'source_next_offset_chars': source['next_offset_chars'],
            'source_has_more': source['truncated']}
