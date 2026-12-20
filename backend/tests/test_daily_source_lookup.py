"""Atomic-scoped original-message lookup: lexical snippets, groups and read grants."""
from __future__ import annotations

from app.services import daily_chat_context
from app.services import daily_recall_engine

from app.services import daily_tool_dispatch
from app.services import daily_model_io
from app.services import daily_tool_definitions

import json
import uuid

import pytest

from app.db import connect, tx
from cleanup_fixtures import seed_sourced_atomic as _atomic
from app.errors import InvalidRequest, NotFound
from app.services import daily_atomic_memories, daily_source_lookup as lookup


def _seed(client, settings, pairs, *, persona=None, selected=None, title="来源记忆"):
    if persona is None:
        response = client.post('/api/daily/personas', json={'label': '原文检索测试'})
        assert response.status_code == 201, response.text
        persona = response.json()['id']
    response = client.post('/api/daily/conversations', json={'persona_id': persona})
    assert response.status_code == 201, response.text
    conversation = response.json()['id']
    sources = []
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            for seq, (user, assistant) in enumerate(pairs, 1):
                suffix = uuid.uuid4().hex
                turn, uid, aid = 'turn_' + suffix, 'dsrc_' + suffix, 'dmsg_' + suffix
                # Identical timestamps deliberately exercise sequence-based boundaries.
                now = '2026-11-18T01:00:00Z'
                conn.execute(
                    'INSERT INTO daily_turns (id,conversation_id,idempotency_key,request_digest,status,seq,'
                    'user_message_id,assistant_message_id,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)',
                    (turn, conversation, suffix, suffix, 'completed', seq, uid, None, now, now))
                conn.execute('INSERT INTO daily_source_messages (id,conversation_id,turn_id,content,created_at) '
                             'VALUES (?,?,?,?,?)', (uid, conversation, turn, user, now))
                conn.execute('INSERT INTO daily_messages (id,conversation_id,turn_id,content,created_at) '
                             'VALUES (?,?,?,?,?)', (aid, conversation, turn, assistant, now))
                conn.execute('UPDATE daily_turns SET assistant_message_id=? WHERE id=?', (aid, turn))
                sources.extend([{'kind': 'user', 'id': uid}, {'kind': 'assistant', 'id': aid}])
    finally:
        conn.close()
    refs = sources if selected is None else [sources[i] for i in selected]
    memory = _atomic(settings, persona, conversation, refs)

    return persona, conversation, memory, sources


def _read(settings, persona, memory, **kwargs):
    return daily_atomic_memories.read_atomic_source_messages(
        settings, memory['id'], persona, memory['revision_id'], **kwargs)


def test_question_search_returns_original_sentence_and_neighbors(client, settings):
    text = '无关开头。前置背景。因为后台频繁扣费，我们关闭自动整理。确认后再开启。无关结尾。'
    persona, _, memory, _ = _seed(client, settings, [(text, '收到。')])
    result = _read(settings, persona, memory, query='之前为什么关闭自动整理？', context_sentences=1)
    assert result['matched'] and result['search_method'] == 'local_lexical'
    assert len(result['messages']) == 1
    message = result['messages'][0]
    assert message['content'] == '前置背景。因为后台频繁扣费，我们关闭自动整理。确认后再开启。'
    assert text[message['char_start']:message['char_end']] == message['content']
    assert message['ref'] == 1 and message['role'] == 'user'
    assert message['body_truncated'] and message['matched_spans']


def test_search_excludes_t1_title_body_other_memories_and_index_keywords(client, settings, monkeypatch):
    persona, _, memory, _ = _seed(client, settings, [('小花园帖子发布正常。', '好的。')], title='月球基地')
    _seed(client, settings, [('月球基地只在另一份记忆的原文。', '收到。')], persona=persona)
    monkeypatch.setattr(lookup, '_keywords', lambda rows: [['月球基地'] for row in rows])
    for query in ('月球基地', '不存在的海底隧道'):
        result = _read(settings, persona, memory, query=query)
        assert result['matched'] is False and result['messages'] == []
        assert result['total_matches'] == 0 and not result['has_more']


def test_search_keeps_speakers_and_merges_overlapping_context(client, settings):
    persona, _, memory, _ = _seed(client, settings, [
        ('我们关闭自动整理。', '自动整理先保持关闭。'), ('好的。', '稍后再确认。')])
    result = _read(settings, persona, memory, query='自动整理', context_sentences=1)
    assert result['total_matches'] == 1
    assert [m['ref'] for m in result['messages']] == [1, 2, 3]
    assert [m['role'] for m in result['messages']] == ['user', 'assistant', 'user']
    assert len({(m['ref'], m['char_start'], m['char_end']) for m in result['messages']}) == 3


def test_keyword_groups_bridge_acknowledgements_without_replacing_refs(client, settings):
    persona, _, memory, _ = _seed(client, settings, [
        ('小花园工具缺失，先检查目录。', '好。'),
        ('是的。', '小花园工具缺失，目录需要核实。')])
    index = _read(settings, persona, memory)
    assert index['source_count'] == 4 and index['total_groups'] == 1
    group = index['sources'][0]
    assert group['source_refs'] == [1, 2, 3, 4] and group['ref'] == 1
    assert group['role'] == 'mixed' and '小花园' in group['keywords']
    assert 'content' not in group
    originals = _read(settings, persona, memory, source_refs=group['source_refs'])
    assert [m['content'] for m in originals['messages']] == [
        '小花园工具缺失，先检查目录。', '好。', '是的。', '小花园工具缺失，目录需要核实。']


def test_generic_words_and_meaningful_short_reply_do_not_bridge_topics(client, settings):
    persona, _, memory, _ = _seed(client, settings, [
        ('工具模型需要检查。', '工具模型已经确认。'),
        ('小花园目录缺失。', '不要执行。'), ('小花园目录缺失。', '好。')])
    index = _read(settings, persona, memory)
    assert index['sources'][0]['source_refs'] == [1]
    assert not any(3 in group['source_refs'] and 5 in group['source_refs'] for group in index['sources'])


def test_index_pagination_and_group_size_are_bounded(client, settings):
    persona, _, memory, _ = _seed(client, settings, [('小花园目录缺失。', '小花园目录缺失。')] * 2 + [('服务器容量告警。','服务器容量告警。')] * 2)
    first = _read(settings, persona, memory, limit=1)
    second = _read(settings, persona, memory, offset=1, limit=1)
    assert first['has_more'] and not second['has_more']
    assert first['sources'][0]['source_refs'] == list(range(1, 5))
    assert second['sources'][0]['source_refs'] == list(range(5, 9))


def test_missing_originals_break_context_even_with_adjacent_revision_refs(client, settings):
    persona, _, memory, _ = _seed(client, settings, [
        ('小花园目录需要检查。', '小花园目录缺失。'), ('好。', '确认。'),
        ('小花园目录需要检查。', '小花园目录缺失。')], selected=[0, 4])
    index = _read(settings, persona, memory)
    assert index['total_groups'] == 2
    found = _read(settings, persona, memory, query='小花园', context_sentences=3)
    assert found['total_matches'] == 2
    assert len({m['window'] for m in found['messages']}) == 2


def test_cross_conversation_sources_do_not_merge(client, settings):
    persona, first, memory, sources = _seed(client, settings, [('小花园目录缺失。', '好。')])
    _, second, _, other_sources = _seed(client, settings, [('小花园目录缺失。', '好。')], persona=persona)
    conn = connect(settings.db_path)
    try:
        with tx(conn):
            conn.execute('UPDATE daily_conversations SET title=? WHERE persona_id=?', ('同名窗口', persona))
    finally:
        conn.close()
    combined = _atomic(settings, persona, memory['conversation_id'], [sources[0], other_sources[0]])
    index = _read(settings, persona, combined)
    assert index['total_groups'] == 2
    expected = [first, second]
    search = _read(settings, persona, combined, query='小花园', context_sentences=0)
    full = _read(settings, persona, combined, source_refs=[1, 2])
    ui = daily_atomic_memories.list_atomic_sources_for_ui(settings, persona, combined['id'])
    for entries in (index['sources'], search['messages'], full['messages'], ui):
        assert [entry['conversation_id'] for entry in entries] == expected
        assert all('conversation_title' not in entry for entry in entries)


def test_historical_revision_and_persona_boundaries(client, settings):
    persona, _, memory, sources = _seed(client, settings, [('关闭自动整理。', '收到。')])
    revised = daily_atomic_memories.revise_atomic_memory(
        settings, persona, memory['id'], content='修订正文，保留冻结来源。',
        expected_revision_id=memory['revision_id'])
    assert _read(settings, persona, memory, query='自动整理')['matched']
    assert _read(settings, persona, revised, query='自动整理')['matched']
    assert revised['revision_id'] != memory['revision_id']
    other = client.post('/api/daily/personas', json={'label': '其他人格'}).json()['id']
    with pytest.raises(NotFound):
        _read(settings, other, memory, query='自动整理')
    with pytest.raises(NotFound):
        daily_atomic_memories.read_atomic_source_messages(settings, memory['id'], persona, 'mrev_missing', query='自动整理')


@pytest.mark.parametrize('kwargs', [
    {'query': ''}, {'query': ' '}, {'query': 1}, {'query': 'x' * 501},
    {'query': '整理', 'source_refs': [1]}, {'context_sentences': True},
    {'context_sentences': 4}, {'limit': 21}, {'offset': -1},
])
def test_invalid_arguments_remain_errors(client, settings, kwargs):
    persona, _, memory, _ = _seed(client, settings, [('原文。', '回复。')])
    with pytest.raises(InvalidRequest):
        _read(settings, persona, memory, **kwargs)


def test_long_unpunctuated_match_and_budget_keep_exact_original_offsets(client, settings):
    text = '甲' * 10000 + '小花园' + '乙' * 10000
    persona, _, memory, _ = _seed(client, settings, [(text, '收到。')])
    result = _read(settings, persona, memory, query='小花园', max_chars=100)
    assert result['context_truncated'] and result['budget_exhausted']
    assert sum(len(m['content']) for m in result['messages']) <= 100
    assert '小花园' in result['messages'][0]['content']
    for message in result['messages']:
        assert text[message['char_start']:message['char_end']] == message['content']
    exhausted = _read(settings, persona, memory, query='小花园', max_chars=0)
    assert exhausted['messages'] == [] and exhausted['budget_exhausted']
    too_small = _read(settings, persona, memory, query='小花园', max_chars=1)
    assert too_small['messages'] == [] and too_small['budget_exhausted']


def test_normalization_expansion_does_not_shift_original_snippet(client, settings):
    text = 'ﬃ' * 1000 + '小花园' + '乙' * 2000
    persona, _, memory, _ = _seed(client, settings, [(text, '收到。')])
    result = _read(settings, persona, memory, query='小花园', max_chars=80)
    message = result['messages'][0]
    assert '小花园' in message['content']
    assert text[message['char_start']:message['char_end']] == message['content']


def test_partial_search_pages_advance_by_returned_windows(client, settings):
    persona, _, memory, _ = _seed(client, settings, [
        ('小花园的第一份记录。', '无关。'), ('小花园的第二份记录。', '无关。'),
        ('小花园的第三份记录。', '无关。')])
    first = _read(settings, persona, memory, query='小花园', context_sentences=0, limit=3, max_chars=11)
    assert first['returned_windows'] == 1 and first['has_more']
    second = _read(settings, persona, memory, query='小花园', context_sentences=0,
                   offset=first['next_offset'], limit=3)
    assert first['messages'][0]['ref'] not in [m['ref'] for m in second['messages']]
    assert first['next_offset'] == 1 and second['next_offset'] == 3


def test_search_does_not_stop_at_keyword_sampling_limit(client, settings):
    persona, _, memory, _ = _seed(client, settings, [('甲' * 13000 + '小花园。', '收到。')])
    assert _read(settings, persona, memory)['sources'][0]['keywords_truncated']
    result = _read(settings, persona, memory, query='小花园')
    assert result['matched'] and any('小花园' in m['content'] for m in result['messages'])


def test_three_acknowledgements_are_not_bridged(client, settings):
    persona, _, memory, _ = _seed(client, settings, [
        ('小花园目录缺失。', '好。'), ('是的。', '等会。'), ('小花园目录缺失。', '好。')])
    assert not any(1 in group['source_refs'] and 5 in group['source_refs']
                   for group in _read(settings, persona, memory)['sources'])


def test_long_overlap_chain_can_page_to_all_original_messages(client, settings):
    persona, _, memory, _ = _seed(client, settings, [('小花园' + '甲' * 1000 + '。',
                                                     '小花园' + '乙' * 1000 + '。')] * 4)
    offset = 0
    refs = []
    for _ in range(5):
        page = _read(settings, persona, memory, query='小花园', offset=offset, max_chars=6000)
        refs.extend(message['ref'] for message in page['messages'])
        if not page['has_more']:
            break
        assert page['next_offset'] > offset
        offset = page['next_offset']
    else:
        pytest.fail('search pagination did not finish')
    assert sorted(refs) == list(range(1, 9))
    assert len(refs) == len(set(refs))


def test_local_lookup_does_not_call_models_or_change_stored_sources(client, settings, monkeypatch):
    persona, _, memory, _ = _seed(client, settings, [('小花园目录缺失。', '收到。')])
    def forbidden(*args, **kwargs):
        raise AssertionError('T0 lookup must not call a model or embeddings')
    monkeypatch.setattr(daily_model_io, '_request_model', forbidden)
    from app.services import daily_recall_shared as daily_recall
    monkeypatch.setattr(daily_recall, '_request_embeddings', forbidden)
    conn = connect(settings.db_path)
    before = '\n'.join(conn.iterdump())
    conn.close()
    _read(settings, persona, memory)
    _read(settings, persona, memory, query='小花园')
    conn = connect(settings.db_path)
    assert '\n'.join(conn.iterdump()) == before
    conn.close()


def test_search_tool_exposes_conversation_id_and_charges_only_visible_text(client, settings):
    persona, conversation, memory, _ = _seed(client, settings, [('前文。小花园目录缺失。后文。', '收到。')])
    budget = {'used': 59990}
    result = daily_tool_dispatch._execute_memory_tool(settings, persona, 'synthetic-turn', 1, 'read_memory_sources',
        {'memory_id': memory['id'], 'revision_id': memory['revision_id'],
         'query': '小花园', 'context_sentences': 0}, set(), {'used': 0}, memory_source_read_budget=budget)
    visible = sum(len(m['content']) for m in result['messages'])
    assert budget['used'] == 59990 + visible <= 60000
    assert result['messages']
    assert all('source_id' not in m and 'conversation_title' not in m
               and m['conversation_id'] == conversation for m in result['messages'])


@pytest.mark.parametrize('mode', ['search', 'index', 'no_match'])
def test_search_results_grant_only_returned_sources_after_send(client, settings, monkeypatch, mode):
    from app.services import daily_builtin_tools as builtin
    from test_daily_builtin_tools import _model, _result, _send
    from test_daily_toolset_batch2 import _call
    persona, conversation, memory, _ = _seed(client, settings, [('小花园目录缺失。', '收到。')])
    assert client.put('/api/daily/model-profiles/assistant_primary', json={
        'base_url': 'https://provider.invalid/v1', 'model': 'synthetic', 'api_key': 'synthetic'}).status_code == 200
    async def no_context(*args, **kwargs):
        return {'context': '', 'injected': [], 'reserved': [], 'scores': {}, 'engine': 'v2',
                'resident_context': '', 'residency_persona_context': ''}
    monkeypatch.setattr(daily_recall_engine, 'prepare', no_context)
    monkeypatch.setattr(daily_chat_context, '_persona_cognition', no_context)
    lookup_args = {
        'memory_id': memory['id'], 'revision_id': memory['revision_id'],
        'context_sentences': 0}
    if mode != 'index':
        lookup_args['query'] = '小花园' if mode == 'search' else '不存在的海底隧道'
    search = _call(builtin.CALL_TOOL, {'tool_name': 'read_memory_sources', 'arguments': lookup_args}) | {'id': 'lookup-search'}
    arguments = {'operation': 'create', 'title': '目录评论', 'body': '依据已读原文评论。',
                 'memory_sources': [{'memory_id': memory['id'], 'revision_id': memory['revision_id'], 'source_refs': [1]}]}
    def card(call_id, refs):
        args = json.loads(json.dumps(arguments))
        args['memory_sources'][0]['source_refs'] = refs
        return _call(builtin.CALL_TOOL, {'tool_name': 'save_emotion_card', 'arguments': args}) | {'id': call_id}
    seen = _model(monkeypatch, [[search, card('premature', [1])],
                                [card('unseen', [2]), card('after-search', [1])]])
    _send(client, conversation)
    assert _result(seen, 'lookup-search')['ok']
    assert not _result(seen, 'premature')['ok']
    assert not _result(seen, 'unseen')['ok']
    assert _result(seen, 'after-search')['ok'] is (mode == 'search')


def test_sources_discovery_exposes_search_without_adding_resident_definitions():
    from app.services import daily_builtin_tools as builtin
    catalog = builtin.catalog(daily_tool_definitions.MEMORY_TOOLS)
    described = builtin.describe(catalog, 'sources')
    definition = next(t['function'] for t in described['tools'] if t['function']['name'] == 'read_memory_sources')
    assert {'query', 'context_sentences', 'offset', 'limit'} <= definition['parameters']['properties'].keys()
    assert 'read_memory_sources' not in {t['function']['name'] for t in builtin.resident_tools(catalog)}


@pytest.fixture(autouse=True)
def no_retired_schema(client, settings):
    from cleanup_fixtures import without_legacy_tables
    without_legacy_tables(settings)
