"""内部工具分派的共享状态、事务收尾、隔离与幂等契约。"""
import json

import pytest

from app.errors import Conflict, InvalidRequest, NotFound
from app.services import daily_tool_dispatch as dispatch
from app.services import daily_conversations as events
from app.services import daily_attachment_tools, daily_core_memories, daily_emotion_cards
from app.services import daily_private_letters, daily_self_awareness, daily_web_tools
from cleanup_fixtures import seed_atomic, seed_topic


@pytest.fixture
def case(client, settings):
    value = seed_atomic(client, settings)
    value['turn'] = f"turn_{value['c']}_1"
    value['topic'] = seed_topic(settings, value)
    value['card'] = daily_emotion_cards.create_emotion_card(
        settings, value['p'], '原子卡', '这是累计预算测试的正文。',
        [{'kind': 'user', 'id': value['user']}], 'dispatch-atomic-card',
        atomic_memory_id=value['atomic']['id'])
    value['topic_card'] = daily_emotion_cards.create_emotion_card(
        settings, value['p'], '主题卡', '这是另一个挂靠下的正文。',
        [{'kind': 'user', 'id': value['user']}], 'dispatch-topic-card', topic_id=value['topic']['id'])
    value['t3'] = daily_self_awareness.create_chat_self_awareness(
        settings, value['p'], '认知', '这是累计预算测试的认知正文。', value['user'], 'dispatch-t3')
    value['t4'] = daily_core_memories.create_core_memory(
        settings, value['p'], '核心', '我认为核对来源是稳定的判断基础。', [value['t3']['id']], 'dispatch-t4')
    return value


def execute(settings, case, name, args, *, budgets=None, grants=None, topics=None, sequence=1):
    budgets = budgets if budgets is not None else [{'used': 0} for _ in range(4)]
    return dispatch._execute_memory_tool(
        settings, case['p'], case['turn'], sequence, name, args,
        grants if grants is not None else set(), *budgets,
        topic_read_grants=topics, conversation_id=case['c'])


@pytest.mark.parametrize('family,cap,name', [
    (0, 12000, 'read_memory_emotion_card'),
    (1, 25000, 'read_self_awareness'),
    (2, 12000, 'read_core_memory'),
])
def test_shared_read_budgets_accumulate_to_cap_and_then_reject(settings, case, family, cap, name):
    args = {'read_memory_emotion_card': {'memory_id': case['atomic']['id'], 'card_id': case['card']['id']},
            'read_self_awareness': {'self_awareness_id': case['t3']['id']},
            'read_core_memory': {'core_memory_id': case['t4']['id']}}[name]
    budgets = [{'used': 0} for _ in range(4)]
    budgets[family]['used'] = cap - 2
    result = execute(settings, case, name, args, budgets=budgets)
    assert len(result['body']) == 2 and budgets[family]['used'] == cap
    assert all(budget['used'] == 0 for index, budget in enumerate(budgets) if index != family)
    with pytest.raises(InvalidRequest, match='上限'):
        execute(settings, case, name, args, budgets=budgets)
    assert budgets[family]['used'] == cap


def test_atomic_and_topic_cards_consume_the_same_budget(settings, case):
    budgets = [{'used': 11998}, {'used': 0}, {'used': 0}, {'used': 0}]
    execute(settings, case, 'read_memory_emotion_card', {
        'memory_id': case['atomic']['id'], 'card_id': case['card']['id'], 'limit_chars': 1}, budgets=budgets)
    second = execute(settings, case, 'read_topic_emotion_card', {
        'topic_id': case['topic']['id'], 'card_id': case['topic_card']['id'], 'limit_chars': 1}, budgets=budgets)
    assert budgets[0]['used'] == 12000 and second['turn_card_chars_remaining'] == 0
    with pytest.raises(InvalidRequest, match='上限'):
        execute(settings, case, 'read_topic_emotion_card', {
            'topic_id': case['topic']['id'], 'card_id': case['topic_card']['id']}, budgets=budgets)


@pytest.mark.parametrize('name,args', [
    ('list_memories', {'limit': 11}), ('list_self_awareness', {'offset': True}),
    ('list_core_memories', {'limit': 11}), ('read_core_memory', {'limit_chars': 5001}),
    ('read_self_awareness', {'offset_chars': -1}), ('read_memory', {'memory_id': 'memory_retired'}),
    ('list_topic_digests', {'limit': 6}), ('read_topic_digest', {'offset_chars': True}),
    ('read_topic_digest_sources', {}), ('list_topic_emotion_cards', {'limit': 6}),
    ('save_core_memory', {'title': 1}), ('merge_core_memories', {}), ('save_cognition', {}),
    ('save_emotion_card', {}), ('read_worldbook_section', {}), ('unknown_tool', {}),
])
def test_tool_families_reject_invalid_parameters_before_side_effects(settings, case, name, args):
    with pytest.raises((InvalidRequest, NotFound)):
        execute(settings, case, name, args)


@pytest.mark.parametrize('name', ['read_memory', 'read_self_awareness', 'read_core_memory', 'read_memory_emotion_card', 'read_topic_digest'])
def test_tool_reads_reject_another_personas_entities(client, settings, case, name):
    args = {'read_memory': {'memory_id': case['atomic']['id']},
            'read_self_awareness': {'self_awareness_id': case['t3']['id']},
            'read_core_memory': {'core_memory_id': case['t4']['id']},
            'read_memory_emotion_card': {'memory_id': case['atomic']['id'], 'card_id': case['card']['id']},
            'read_topic_digest': {'topic_id': case['topic']['id']}}[name]
    other = client.post('/api/daily/personas', json={'label': '其他人格'}).json()['id']
    with pytest.raises(NotFound):
        execute(settings, case | {'p': other}, name, args)


def test_atomic_card_write_requires_grant_replays_and_checks_revision(settings, case):
    atom = case['atomic']
    args = {'operation': 'create', 'title': '工具保存', 'body': '这是工具保存的正文。',
            'memory_sources': [{'memory_id': atom['id'], 'revision_id': atom['revision_id'], 'source_refs': [1]}]}
    grants = set()
    with pytest.raises(InvalidRequest, match='本轮已经读取'):
        execute(settings, case, 'save_emotion_card', args, grants=grants)
    source = execute(settings, case, 'read_memory_sources', {
        'memory_id': atom['id'], 'revision_id': atom['revision_id'], 'source_refs': [1]})
    grants.update((atom['id'], atom['revision_id'], item['ref']) for item in source['messages'])
    first = execute(settings, case, 'save_emotion_card', args, grants=grants)
    again = execute(settings, case, 'save_emotion_card', args, grants=grants)
    assert again['already_saved'] and again['card_id'] == first['card_id']
    daily_emotion_cards.revise_emotion_card(
        settings, first['card_id'], case['p'], '外部修订', '新版正文',
        [{'kind': 'user', 'id': case['user']}], 'dispatch-outside-revise', first['revision_id'])
    with pytest.raises(Conflict, match='版本已变化'):
        execute(settings, case, 'save_emotion_card', args | {
            'operation': 'revise', 'card_id': first['card_id'], 'expected_revision_id': first['revision_id']}, grants=grants)


def test_wrapper_keeps_topic_grant_identity_and_success_when_completion_event_fails(settings, case, monkeypatch):
    original = events._record_tool_event
    recorded = []

    def record(settings, conversation, turn, kind, payload):
        recorded.append(kind)
        if kind.endswith('.completed'):
            raise RuntimeError('synthetic completion event failure')
        return original(settings, conversation, turn, kind, payload)

    monkeypatch.setattr(events, '_record_tool_event', record)
    reads, topics, available = set(), set(), set()
    budgets = [{'used': 0} for _ in range(4)]

    def run(name, args):
        return json.loads(dispatch._run_memory_tool(
            settings, case['p'], case['c'], case['turn'], 1,
            {'id': 'dispatch-call', 'function': {'name': name, 'arguments': json.dumps(args)}},
            reads, topics, available, *budgets))

    assert run('read_topic_digest', {'topic_id': case['topic']['id']})['ok']
    assert topics == {case['topic']['id']}
    saved = run('save_emotion_card', {'operation': 'create', 'title': '主题评论', 'body': '主题正文',
                                     'topic_id': case['topic']['id']})
    assert saved['ok']
    assert daily_emotion_cards.read_emotion_card(settings, saved['result']['card_id'])['title'] == '主题评论'
    assert recorded == ['daily.memory_tool.started', 'daily.memory_tool.completed'] * 2
    assert reads == available == set()


def test_wrapper_source_grants_and_source_budget_are_updated_in_place(settings, case):
    reads, available = set(), set()
    budgets = [{'used': 0} for _ in range(4)]
    atom = case['atomic']
    args = {'memory_id': atom['id'], 'revision_id': atom['revision_id'], 'source_refs': [1]}
    call = {'id': 'sources', 'function': {'name': 'read_memory_sources', 'arguments': json.dumps(args)}}
    result = json.loads(dispatch._run_memory_tool(
        settings, case['p'], case['c'], case['turn'], 1, call, reads, set(), available, *budgets))
    assert result['ok']
    assert reads == {(atom['id'], atom['revision_id'], 1)} and available == set()
    assert budgets[3]['used'] == sum(len(message['content']) for message in result['result']['messages']) > 0
    assert 'source_id' not in result['result']['messages'][0]


def test_wrapper_start_failure_is_not_wrapped(settings, case, monkeypatch):
    def fail(*args):
        raise RuntimeError('synthetic start failure')
    monkeypatch.setattr(events, '_record_tool_event', fail)
    with pytest.raises(RuntimeError, match='synthetic start failure'):
        dispatch._run_memory_tool(settings, case['p'], case['c'], case['turn'], 1,
            {'id': 'start', 'function': {'name': 'list_memories', 'arguments': '{}'}},
            set(), set(), set(), *[{'used': 0} for _ in range(4)])


def test_forwarding_keeps_original_priority_and_execution_identity(settings, case, monkeypatch):
    monkeypatch.setattr(daily_web_tools, 'TOOL_NAMES', {'read_attachment'})
    monkeypatch.setattr(daily_private_letters, 'TOOL_NAMES', {'read_attachment', 'list_worldbook_sections'})
    monkeypatch.setattr(daily_web_tools, 'execute', lambda s, name, args: {'route': 'web'})
    assert execute(settings, case, 'read_attachment', {}) == {'route': 'web'}
    monkeypatch.setattr(daily_web_tools, 'TOOL_NAMES', set())
    monkeypatch.setattr(daily_attachment_tools, 'execute_read_attachment',
                        lambda s, persona, conversation, args: {'route': 'attachment', 'owner': (persona, conversation)})
    assert execute(settings, case, 'read_attachment', {}) == {'route': 'attachment', 'owner': (case['p'], case['c'])}
    monkeypatch.setattr(daily_private_letters, 'execute_tool',
                        lambda s, persona, name, args, **kw: {'route': 'letter', 'owner': (persona, kw['conversation_id'], kw['turn_id'])})
    assert execute(settings, case, 'list_worldbook_sections', {}) == {
        'route': 'letter', 'owner': (case['p'], case['c'], case['turn'])}


def test_core_tool_writes_replay_merge_conflict_and_delete(settings, case):
    args = {'title': '工具核心', 'body': '我认为明确核对会让我保持稳定。', 't3_ids': [case['t3']['id']]}
    first = execute(settings, case, 'save_core_memory', args, sequence=10)
    again = execute(settings, case, 'save_core_memory', args, sequence=10)
    assert again['id'] == first['id']
    listed = execute(settings, case, 'list_core_memories', {})
    assert first['id'] in {item['id'] for item in listed['core_memories']}
    merge = {'target_id': first['id'], 'source_ids': [case['t4']['id']],
             'title': '合并核心', 'body': '我把核对来源与保持稳定联系起来。',
             'expected_revision_id': 'stale-revision'}
    with pytest.raises(Conflict):
        execute(settings, case, 'merge_core_memories', merge, sequence=11)
    merge['expected_revision_id'] = first['revision_id']
    merged = execute(settings, case, 'merge_core_memories', merge, sequence=11)
    assert merged['revision_id'] != first['revision_id']
    execute(settings, case, 'delete_core_memory', {'core_memory_id': first['id']})
    assert first['id'] not in {item['id'] for item in execute(settings, case, 'list_core_memories', {})['core_memories']}


def test_cognition_tool_revision_conflict_and_turn_source_isolation(settings, case):
    first = execute(settings, case, 'save_cognition', {
        'operation': 'create', 'title': '初始认识', 'body': '我想核对事实。'}, sequence=10)
    args = {'operation': 'revise', 'self_awareness_id': first['self_awareness_id'],
            'title': '新版认识', 'body': '我决定先核对来源。', 'expected_revision_id': first['revision_id']}
    revised = execute(settings, case, 'save_cognition', args, sequence=11)
    assert revised['revision_no'] == 2
    with pytest.raises(Conflict):
        execute(settings, case, 'save_cognition', args, sequence=12)
    with pytest.raises(InvalidRequest, match='没有可追溯'):
        execute(settings, case | {'turn': 'unrelated-turn'}, 'save_cognition', {
            'operation': 'create', 'title': '拒绝', 'body': '没有来源。'})


def test_source_budget_accumulates_without_copy_and_refuses_exhausted_reads(settings, case):
    args = {'memory_id': case['atomic']['id'], 'revision_id': case['atomic']['revision_id'], 'source_refs': [1]}
    budgets = [{'used': 0} for _ in range(4)]
    first = execute(settings, case, 'read_memory_sources', args, budgets=budgets)
    amount = sum(len(item['content']) for item in first['messages'])
    second = execute(settings, case, 'read_memory_sources', args, budgets=budgets)
    assert budgets[3]['used'] == second['turn_source_chars_used'] == amount * 2
    assert second['turn_source_chars_remaining'] == 60000 - amount * 2
    budgets[3]['used'] = 60000
    with pytest.raises(InvalidRequest):
        execute(settings, case, 'read_memory_sources', args, budgets=budgets)
    assert budgets[3]['used'] == 60000


@pytest.mark.parametrize('arguments', ['invalid-json', '[]'])
def test_wrapper_invalid_json_records_failure_and_keeps_error_shape(settings, case, arguments):
    from app.db import connect
    result = json.loads(dispatch._run_memory_tool(
        settings, case['p'], case['c'], case['turn'], 1,
        {'id': 'bad-json', 'function': {'name': 'list_memories', 'arguments': arguments}},
        set(), set(), set(), *[{'used': 0} for _ in range(4)]))
    assert result['ok'] is False
    if arguments == '[]':
        assert result['error'] == '工具参数不是有效 JSON 对象'
        assert result['error_code'] == 'invalid_request'
    else:
        assert result['error'].startswith('工具参数 JSON 解析失败')
        assert result['error_code'] == 'JSONDecodeError'
    conn = connect(settings.db_path)
    try:
        kinds = [row[0] for row in conn.execute('SELECT type FROM daily_events WHERE turn_id=? ORDER BY seq', (case['turn'],))]
        assert kinds == ['daily.memory_tool.started', 'daily.memory_tool.failed']
    finally:
        conn.close()


def test_wrapper_unexpected_exception_surfaces_concrete_reason(settings, case, monkeypatch):
    from app.db import connect
    monkeypatch.setattr(
        dispatch, '_execute_memory_tool',
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError('boom inside digest search')),
    )
    result = json.loads(dispatch._run_memory_tool(
        settings, case['p'], case['c'], case['turn'], 1,
        {'id': 'boom-1', 'function': {'name': 'list_topic_digests', 'arguments': '{"query":"测试"}'}},
        set(), set(), set(), *[{'used': 0} for _ in range(4)]))
    assert result['ok'] is False
    assert result['error_code'] == 'RuntimeError'
    assert 'RuntimeError' in result['error']
    assert 'boom inside digest search' in result['error']
    conn = connect(settings.db_path)
    try:
        row = conn.execute(
            "SELECT payload FROM daily_events WHERE turn_id=? AND type='daily.memory_tool.failed' ORDER BY seq DESC LIMIT 1",
            (case['turn'],),
        ).fetchone()
        payload = json.loads(row[0])
        assert payload['error_code'] == 'RuntimeError'
        assert 'boom inside digest search' in payload['error_detail']
    finally:
        conn.close()


def test_search_digest_summaries_runs_safely_inside_running_event_loop(settings, case, monkeypatch):
    import asyncio
    from app.services import daily_digest_reads, daily_recall_rank, daily_recall_retrieval

    monkeypatch.setattr(daily_recall_retrieval, 'retrieve', lambda *a, **k: {'candidates': [], 'vector_mode': 'fts', 'stats': {}})

    async def fake_rank(*a, **k):
        return {'selected': [], 'mode': 'rerank', 'rerank_mode': 'none', 'stats': {}}

    monkeypatch.setattr(daily_recall_rank, 'rank', fake_rank)

    async def call_inside_loop():
        return daily_digest_reads.search_digest_summaries(
            settings, case['p'], '测试搜索', lambda *a, **k: {},
        )

    out = asyncio.run(call_inside_loop())
    assert out['mode'] == 'rerank'
    assert out['rerank_mode'] == 'none'
    assert out['items'] == []
