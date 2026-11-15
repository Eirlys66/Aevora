"""Owner memory browser. GETs are read-only projections of existing records.

No application creation, recovery, model calls or status repair on reads. Relations
without a frozen revision are explicitly current associations, never old evidence.
"""
from __future__ import annotations

import json
import hashlib
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
import sqlite3
from contextlib import contextmanager

from ..config import Settings
from ..errors import Conflict, InvalidRequest, NotFound
from . import daily_memories

# Fixed identifiers only; no user input is interpolated as SQL identifiers.
SPECS = {
    'batch': ('daily_distillations', None, None),
    'memory': ('daily_memories', 'daily_memory_revisions', 'memory_id'),
    'card': ('daily_emotion_cards', 'daily_emotion_card_revisions', 'card_id'),
    'topic': ('daily_topics', 'daily_topic_digest_revisions', 'topic_id'),
    'cognition': ('daily_self_awareness', 'daily_self_awareness_revisions', 'self_awareness_id'),
    'core': ('daily_core_memories', 'daily_core_memory_revisions', 'core_memory_id'),
    'material': ('daily_material_pool', None, None),
    'run': ('daily_topic_synthesis_runs', None, None),
}
LABELS = {'batch': '整理批次', 'memory': '批次记忆', 'card': '心语卡', 'topic': '主题摘要',
          'cognition': '认知', 'core': '核心记忆', 'material': '材料与归属', 'run': '主题处理记录'}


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


def listing(settings, persona, kind, *, offset=0, limit=25, query='', conversation=None, status='', since='', until=''):
    if kind not in SPECS:
        raise NotFound('没有这个记忆阶段')
    with reading(settings) as conn:
        _persona(conn, persona)
        table = SPECS[kind][0]
        title = 'e.name' if kind == 'topic' else ('c.title' if kind == 'batch' else ('m.title' if kind == 'material' else ("'主题处理记录'" if kind == 'run' else 'e.title')))
        joins = ' LEFT JOIN daily_conversations c ON c.id=e.conversation_id' if kind == 'batch' else (' LEFT JOIN daily_memories m ON m.id=e.memory_id' if kind == 'material' else '')
        where, args = ['e.persona_id=?'], [persona]
        if kind in ('memory', 'card', 'cognition', 'core'):
            where.append("e.status NOT IN ('deleted','delete_pending')")
        if query:
            where.append(f"{title} LIKE ? ESCAPE '\\'")
            args.append('%' + query.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_') + '%')
        if conversation:
            if conn.execute('SELECT 1 FROM daily_conversations WHERE id=? AND persona_id=?', (conversation, persona)).fetchone() is None:
                raise NotFound('会话不属于当前人格')
            if kind == 'batch':
                where.append('e.conversation_id=?'); args.append(conversation)
            elif kind == 'memory':
                where.append('EXISTS(SELECT 1 FROM daily_distillations d WHERE d.t1_memory_id=e.id AND d.conversation_id=?)'); args.append(conversation)
            else:
                raise InvalidRequest('会话筛选仅适用于整理批次和批次记忆')
        stamp = 'e.started_at' if kind == 'run' else ('e.registered_at' if kind == 'material' else 'e.created_at')
        if status:
            where.append('e.state=?' if kind == 'material' else 'e.status=?')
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
        sql = f' FROM {table} e{joins} WHERE ' + ' AND '.join(where)
        total = conn.execute('SELECT COUNT(*)' + sql, args).fetchone()[0]
        rows = conn.execute(f'SELECT e.*, {title} AS display_title{sql} ORDER BY {stamp} DESC,e.id DESC LIMIT ? OFFSET ?', (*args, limit, offset)).fetchall()
        items = [{'kind': kind, 'id': r['id'], 'title': r['display_title'] or LABELS[kind],
                  'status': r['status'] if 'status' in r.keys() else r['state'],
                  'created_at': r['started_at'] if kind == 'run' else (r['registered_at'] if kind == 'material' else r['created_at']),
                  'revision_id': r['current_revision_id'] if 'current_revision_id' in r.keys() else None}
                 for r in rows]
        return {'items': items, 'total': total, 'offset': offset, 'has_more': offset + len(items) < total}


def overview(settings, persona):
    with reading(settings) as conn:
        _persona(conn, persona)
        counts = {}
        for kind, (table, _, _) in SPECS.items():
            where = " AND status NOT IN ('deleted','delete_pending')" if kind in ('memory', 'card', 'cognition', 'core') else ''
            counts[kind] = conn.execute(f'SELECT COUNT(*) FROM {table} WHERE persona_id=?{where}', (persona,)).fetchone()[0]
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
        rows = conn.execute(f"SELECT id,title,revision_no,state,created_at FROM {table} WHERE {parent}=? AND persona_id=? AND state IN ('current','superseded') ORDER BY revision_no DESC LIMIT 31 OFFSET ?", (ident, persona, offset)).fetchall()
        return {'items': [dict(r) for r in rows[:30]], 'has_more': len(rows) > 30}


def detail(settings, persona, kind, ident, *, revision=None, link_offset=0, expected_sha256=None):
    with reading(settings) as conn:
        _persona(conn, persona)
        if kind in ('user', 'assistant'):
            return _message(conn, persona, kind, ident, expected_sha256)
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
                body = daily_memories._read_revision_file(settings, row)
                result.update(body=body, revision_id=row['id'], revision_no=row['revision_no'], title=row['title'],
                              revision_state=row['state'], edit_body=body.removeprefix(f"# {row['title']}\n\n").rstrip('\n'))
                result['editable'] = selected == current and head.get('status') == 'active' and kind in ('memory', 'card', 'cognition', 'core', 'topic')
                if selected != current:
                    result['notes'].append('正在查看历史版本；编辑请先回到当前版本。')
            elif revision:
                raise NotFound('该记录尚无正式版本')
        if result['revision_id']:
            actor = None
            if kind in ('memory', 'card'):
                field = 'memory_revision_id' if kind == 'memory' else 'card_revision_id'
                actor = conn.execute(f"SELECT 1 FROM daily_memory_events WHERE persona_id=? AND {field}=? AND json_extract(payload,'$.edit_actor')='owner' LIMIT 1", (persona, result['revision_id'])).fetchone()
            elif kind == 'cognition':
                actor = conn.execute("SELECT 1 FROM daily_self_awareness_events WHERE persona_id=? AND revision_id=? AND json_extract(payload,'$.edit_actor')='owner' LIMIT 1", (persona, result['revision_id'])).fetchone()
            elif kind == 'core':
                actor = conn.execute("SELECT 1 FROM daily_core_memory_events WHERE persona_id=? AND json_extract(payload,'$.revision_id')=? AND json_extract(payload,'$.edit_actor')='owner' LIMIT 1", (persona, result['revision_id'])).fetchone()
            elif kind == 'topic':
                actor = row['model_role'] == 'owner'
            if actor:
                result['notes'].append('本版为人工修订，保留原版本及来源；未自动重写下游。')
        if kind == 'batch':
            result['title'] = '整理批次 · ' + head['created_at']
            result['body'] = head.get('result_body') or ''
            result['notes'] += [f"处理 {head['message_count']} 条消息；触发方式：" + {'existing_auto':'对话积累触发','idle_auto':'空闲触发','manual':'手动整理','recovery':'恢复处理'}.get(head['trigger_source'], '未记录'),
                                '这里显示批次当时暂存的产物；正式记忆的后续修订见关联批次记忆。']
            if head.get('error_code'): result['notes'].append('错误：' + head['error_code'])
            if head.get('t1_memory_id'): links.append(_link('memory', head['t1_memory_id'], '查看批次记忆', '当前产物（可能已有修订）'))
            scope = _json(head.get('scope_json'), {})
            source_messages = scope.get('messages') if isinstance(scope, dict) else None
            if not isinstance(source_messages, list):
                result['notes'].append('批次来源记录缺失或损坏，无法确认历史输入。')
                source_messages = []
            for item in source_messages:
                if not isinstance(item, dict) or not item.get('message_id'):
                    result['notes'].append('部分来源记录不完整，未补造来源。')
                    continue
                if item.get('kind') in ('user', 'assistant'):
                    link = _link(item['kind'], item['message_id'], '原始用户消息' if item['kind'] == 'user' else '原始助手回复', '批次冻结来源')
                    link['expected_sha256'] = item.get('content_sha256'); links.append(link)
                    if not link['expected_sha256']:
                        result['notes'].append('旧来源未保存正文哈希，只能查看保留原文，无法核实当时输入。')
            result['notes'].append('来源消息按批次保存的哈希核验；不把当前正文当作已核实的历史输入。')
        elif kind in ('memory', 'card') and result['revision_id']:
            for source in daily_memories._revision_sources(conn, kind, result['revision_id']):
                links.append(_link(source['kind'], source['id'], '用户原话' if source['kind'] == 'user' else '助手回复', '本版直接来源'))
            if kind == 'memory':
                if head.get('memory_kind') != 'batch':
                    result['notes'].append('这是独立创建的一般记忆，不是对话批次整理的产物。')
                for row in conn.execute('SELECT id,revision_id FROM daily_material_pool WHERE memory_id=? AND persona_id=? ORDER BY registered_at DESC LIMIT 501', (ident, persona)):
                    links.append(_link('material', row['id'], '材料与归属', '该版本的材料' if row['revision_id'] == result['revision_id'] else '其他版本的材料'))
                for row in conn.execute('SELECT id FROM daily_distillations WHERE t1_memory_id=? AND persona_id=? ORDER BY created_at DESC LIMIT 501', (ident, persona)):
                    links.append(_link('batch', row['id'], '来源整理批次', '批次关联'))
                for row in conn.execute('SELECT card_id FROM daily_memory_emotion_cards WHERE memory_id=? AND persona_id=? LIMIT 501', (ident, persona)):
                    links.append(_link('card', row[0], '关联心语卡', '当前关联，非历史版本快照'))
                for row in conn.execute('SELECT DISTINCT self_awareness_id FROM daily_self_awareness_t2_sources WHERE memory_id=? AND persona_id=? LIMIT 501', (ident, persona)):
                    links.append(_link('cognition', row[0], '引用这份记忆的认知', '记忆级关联，未冻结T1版本'))
            else:
                for row in conn.execute('SELECT memory_id FROM daily_memory_emotion_cards WHERE card_id=? AND persona_id=? LIMIT 501', (ident, persona)):
                    links.append(_link('memory', row[0], '挂靠的批次记忆', '当前挂靠'))
                for row in conn.execute('SELECT topic_id FROM daily_topic_emotion_cards WHERE card_id=? AND persona_id=? LIMIT 501', (ident, persona)):
                    links.append(_link('topic', row[0], '挂靠的主题', '当前挂靠'))
        elif kind == 'topic':
            if result['revision_id']:
                for row in conn.execute('SELECT s.*,p.memory_id FROM daily_topic_digest_sources s JOIN daily_material_pool p ON p.id=s.material_id AND p.persona_id=s.persona_id WHERE s.revision_id=? AND s.persona_id=? ORDER BY s.created_at,s.id LIMIT 501', (result['revision_id'], persona)):
                    relation = '沿革来源' if row['carried_from_revision_id'] else '本版直接来源'
                    links.append(_link('memory', row['memory_id'], '引用段落 ' + row['cited_paragraphs'], relation, row['material_revision_id']))
            for row in conn.execute('SELECT id,status FROM daily_topic_synthesis_runs WHERE topic_id=? AND persona_id=? ORDER BY started_at DESC,id DESC LIMIT 501', (ident, persona)):
                links.append(_link('run', row['id'], '主题处理记录 · ' + row['status'], '建档／更新过程'))
            result['notes'].append('主题摘要汇总相关材料，与一批对话生成的批次记忆不同。直接来源与沿革来源分开标记。')
        elif kind == 'material':
            result['title'] = '材料与归属'
            links.append(_link('memory', head['memory_id'], '材料对应的批次记忆版本', '冻结材料版本', head['revision_id']))
            for row in conn.execute('SELECT j.*,t.name FROM daily_material_judgements j LEFT JOIN daily_topics t ON t.id=j.topic_id AND t.persona_id=j.persona_id WHERE j.material_id=? AND j.persona_id=? ORDER BY j.decision_no DESC,j.id LIMIT 501', (ident, persona)):
                result['records'].append({'title': ('当前' if row['is_current'] else '历史') + '判定 · ' + {'assign':'归入已有主题','propose':'归入候选主题','defer':'暂缓','no_need':'无需长期整理','reject':'明确否决'}.get(row['judgement'],row['judgement']), 'text': f"段落 {row['paragraph_refs']}；{row['reason']}"})
                if row['topic_id']: links.append(_link('topic', row['topic_id'], row['name'], '归属目标'))
            for row in conn.execute('SELECT * FROM daily_material_dispositions WHERE material_id=? AND persona_id=? ORDER BY closed_at DESC LIMIT 501', (ident, persona)):
                result['records'].append({'title': '处理结果 · ' + {'absorbed':'已吸收','synthesized':'已综合','considered':'已考虑但未引用','no_change':'无需更新','released_expired':'到期释放','rejected':'已否决'}.get(row['outcome'],row['outcome']), 'text': row['reason']})
        elif kind == 'run':
            result['title'] = ('主题建档' if head['kind'] == 'create' else '主题更新') + ' · ' + head['started_at']
            result['body'] = head.get('artifact_body') or ''
            result['notes'] += [f"模型：{head['model_name'] or '未记录'}；内置提示词标记：{head['prompt_version'] or '未记录'}（不代表人工正文版本）",
                                f"结论：{head.get('artifact_decision') or '尚无结论'}；{head.get('reason') or ''}"]
            if head.get('error'): result['notes'].append('错误：' + head['error'])
            snapshot = _json(head.get('input_snapshot'), {})
            members = snapshot.get('materials', []) if isinstance(snapshot, dict) else []
            for member in members[:500] if isinstance(members, list) else []:
                if not isinstance(member, dict) or not member.get('memory_id') or not member.get('revision_id'):
                    continue
                # Ownership of each selected target is rechecked on traversal.
                links.append(_link('memory', member['memory_id'], '综合输入 · 段落 ' + str(member.get('paragraph_refs', member.get('paragraphs', []))), '本次冻结材料', member['revision_id']))
            links.append(_link('topic', head['topic_id'], '所属主题', '当前主题'))
            if head.get('base_revision_id'): links.append(_link('topic', head['topic_id'], '更新前的摘要版本', '本次冻结基准', head['base_revision_id']))
            if head.get('result_digest_revision_id'): links.append(_link('topic', head['topic_id'], '本次发布的摘要版本', '处理结果', head['result_digest_revision_id']))
            for row in conn.execute('SELECT i.*,p.memory_id FROM daily_topic_coverage_items i JOIN daily_topic_coverage_checks c ON c.id=i.check_id JOIN daily_material_pool p ON p.id=i.material_id WHERE c.run_id=? AND c.persona_id=? AND p.persona_id=? ORDER BY i.id LIMIT 501', (ident, persona, persona)):
                result['records'].append({'title': '覆盖检查 · ' + {'covered':'已有摘要已覆盖','new':'新增信息','unclear':'无法确定'}.get(row['verdict'],row['verdict']), 'text': row['reason'] + '；依据：' + row['basis']})
                links.append(_link('memory', row['memory_id'], '覆盖检查材料', '本次材料版本', row['revision_id']))
        elif kind == 'cognition' and result['revision_id']:
            for row in conn.execute('SELECT memory_id FROM daily_self_awareness_t2_sources WHERE revision_id=? AND persona_id=? ORDER BY source_no LIMIT 501', (result['revision_id'], persona)):
                links.append(_link('memory', row[0], '引用的记忆', '记忆级关联，历史T1版本未冻结'))
            for row in conn.execute('SELECT source_user_message_id FROM daily_self_awareness_chat_sources WHERE revision_id=? AND persona_id=? LIMIT 501', (result['revision_id'], persona)):
                links.append(_link('user', row[0], '用户原话', '本版对话来源'))
            for row in conn.execute('SELECT card_id,card_revision_id FROM daily_self_awareness_card_sources WHERE revision_id=? AND persona_id=? ORDER BY source_no LIMIT 501', (result['revision_id'], persona)):
                links.append(_link('card', row[0], '来源反思卡', '本版冻结卡片版本', row[1]))
            for row in conn.execute('SELECT core_memory_id FROM daily_core_memory_t3_links WHERE t3_id=? AND persona_id=? LIMIT 501', (ident, persona)):
                links.append(_link('core', row[0], '关联核心记忆', '当前关联'))
        elif kind == 'core':
            for row in conn.execute('SELECT t3_id FROM daily_core_memory_t3_links WHERE core_memory_id=? AND persona_id=? LIMIT 501', (ident, persona)):
                links.append(_link('cognition', row[0], '关联认知', '当前关联，非本版冻结来源'))
            result['notes'].append('常驻状态：' + {'resident':'常驻','pending_review':'等待常驻评估','nonresident':'按需读取'}.get(head['residency_state'], '未识别'))
        # Expose index status, not a second search or speculative usage claim.
        if kind in ('memory', 'topic'):
            source = 'batch' if kind == 'memory' else 'topic_digest'
            index_entity = ident
            if kind == 'topic':
                index_head = conn.execute('SELECT id FROM daily_topic_digests WHERE topic_id=? AND persona_id=?', (ident, persona)).fetchone()
                index_entity = index_head[0] if index_head else ''
            for row in conn.execute('SELECT status,target_revision_id,last_error FROM daily_recall_index_jobs WHERE source_kind=? AND entity_id=? AND persona_id=? ORDER BY created_at DESC LIMIT 10', (source, index_entity, persona)):
                result['records'].append({'title': '索引 · ' + {'pending':'等待构建','running':'构建中','retry':'等待重试','succeeded':'已就绪','superseded':'旧版本','failed':'失败'}.get(row['status'],row['status']), 'text': '版本 ' + row['target_revision_id'] + ('；' + row['last_error'] if row['last_error'] else '')})
            for usage in conn.execute(
                "SELECT DISTINCT m.id FROM daily_turn_context_items i JOIN daily_turns t ON t.id=i.turn_id "
                "JOIN daily_conversations c ON c.id=t.conversation_id JOIN daily_messages m ON m.id=t.assistant_message_id "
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
        if total >= 501:
            result['notes'].append('关联数量较多；各类关联最多读取501条，可从阶段列表继续查找。')
        result['history'] = revisions(settings, persona, kind, ident) if revision_table else {'items': [], 'has_more': False}
        return result


def _message(conn, persona, kind, ident, expected_sha256=None):
    table = 'daily_source_messages' if kind == 'user' else 'daily_messages'
    row = conn.execute(f'SELECT m.* FROM {table} m JOIN daily_conversations c ON c.id=m.conversation_id WHERE m.id=? AND c.persona_id=?', (ident, persona)).fetchone()
    if row is None: raise NotFound('来源消息不存在或不属于当前人格')
    if expected_sha256 and hashlib.sha256(row['content'].encode()).hexdigest() != expected_sha256:
        raise Conflict('来源正文与批次冻结的哈希不一致；保留现场，不展示为已核实的历史输入')
    return {'kind': kind, 'id': ident, 'title': '用户原话' if kind == 'user' else '助手回复', 'status': 'saved',
            'body': row['content'], 'edit_body': '', 'editable': False, 'revision_id': None,
            'notes': ['原始来源保留原文，不直接覆写。'] + (['已核对批次冻结的正文哈希。'] if expected_sha256 else []), 'links': [], 'records': [],
            'conversation_id': row['conversation_id'], 'history': {'items': [], 'has_more': False}}
