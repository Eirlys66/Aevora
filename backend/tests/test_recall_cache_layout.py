"""Dynamic recall must preserve the prefix formed by stable settings and history."""

from app.services import daily_chat_context
from app.services import daily_distillation
from app.services import daily_private_letters
from app.services import daily_recall_engine
from app.services import token_count
from copy import deepcopy
import json

import pytest

from app.db import connect
from app.services import daily_turn_context, chatgpt_model
from test_daily_context import _persona_and_conversation, _patch_model_with_capture, _send


PERSONA = {'ai_persona': '固定人格', 'user_persona': '固定用户资料'}
STAMP = {'role': 'system', 'content': '<message_time source="system" next_message_role="user" sent_at="2026-11-27T14:00:00+08:00" timezone="Asia/Shanghai" />'}


def history():
    return [
        {'role': 'user', 'content': '以前的问题'},
        {'role': 'assistant', 'content': '以前的回答'},
        dict(STAMP),
        {'role': 'user', 'content': '当前问题'},
    ]


def test_changed_or_absent_recall_preserves_all_earlier_history_prefix():
    old = [{'role': role, 'content': f'历史 {i} ' + '长历史' * 200}
           for i in range(20) for role in ('user', 'assistant')]
    raw = old + [dict(STAMP), {'role': 'user', 'content': '当前问题'}]
    before = deepcopy(raw)
    requests = [daily_chat_context._openai_messages(PERSONA, raw, memory_tools=True,
        resident_context='T4', direct_context='最新整理组', external_tool_context='工具指南',
        recall_context=context) for context in ('浮现A 精准A 原文A', '浮现B 精准B 原文B', '')]
    assert requests[0][:1 + len(old)] == requests[1][:1 + len(old)] == requests[2][:1 + len(old)]
    for request in requests:
        assert request[-2:] == [STAMP, raw[-1]]
        assert '最新整理组' in request[0]['content']
        assert 'T4' in request[0]['content']
        assert '浮现A' not in request[0]['content']
    assert requests[0][-3] == {'role': 'system', 'content': '浮现A 精准A 原文A'}
    assert raw == before


@pytest.mark.parametrize('with_time', [False, True])
def test_tool_continuation_keeps_call_pair_and_response_protocol_fields(with_time):
    rows = history()
    if not with_time:
        rows.pop(2)
    native = {'type': 'reasoning', 'id': 'r1', 'summary': [], 'encrypted_content': 'opaque'}
    call = {'id': 'c1', 'type': 'function', 'function': {'name': 'list_memories', 'arguments': '{}'}}
    rows += [
        {'role': 'assistant', 'content': '先查一下', 'tool_calls': [call],
         '_response_items': [native], '_response_scope': 'scope'},
        {'role': 'tool', 'tool_call_id': 'c1', 'content': '结果'},
    ]
    result = daily_chat_context._openai_messages(PERSONA, rows, recall_context='本轮背景')
    assert result[-1] == rows[-1]
    assert result[-2] == rows[-2]
    daily_turn_context.assert_calls_paired(result)
    user_index = next(i for i,m in enumerate(result) if m.get('content') == '当前问题')
    assert result[user_index - (2 if with_time else 1)]['content'] == '本轮背景'
    assert sum(m.get('content') == '本轮背景' for m in result) == 1


def test_multimodal_current_user_and_empty_history_are_supported():
    blocks = [{'type': 'text', 'text': '看这张图'}, {'type': 'image_url', 'image_url': {'url': 'data:image/png;base64,AAAA'}}]
    rows = history()[:-1] + [{'role': 'user', 'content': blocks}]
    result = daily_chat_context._openai_messages(PERSONA, rows, recall_context='图片相关记忆')
    assert result[-1]['content'] == blocks and result[-2] == STAMP
    assert result[-3]['content'] == '图片相关记忆'
    assert daily_chat_context._openai_messages(PERSONA, [], recall_context='背景')[-1] == {'role': 'system', 'content': '背景'}


def test_replay_folding_uses_explicit_history_mapping_and_counts_all_context(monkeypatch):
    rows = history()
    for i in range(8):
        rows += [{'role': 'assistant', 'content': '', 'tool_calls': [{'id': f'c{i}', 'type': 'function',
            'function': {'name': 'read_memory', 'arguments': '{}'}}]},
            {'role': 'tool', 'tool_call_id': f'c{i}', 'content': '长结果' * 400}]
    original = deepcopy(rows)
    monkeypatch.setattr(token_count, 'count_payload_tokens', lambda *a, **k: 2000)
    profile = {'max_input_tokens': 100, '_replay_tool_ids': {f'c{i}' for i in range(8)}}
    folded = daily_chat_context._fold_replayed_turn(profile, PERSONA, rows, '本轮参考', '指南', [], None,
                                       direct_context='直注', resident_context='T4')
    assert folded == 3 and len(rows) == len(original)
    assert rows[:4] == original[:4]
    assert all(m.get('content') not in ('本轮参考', '直注', '指南') for m in rows)
    daily_turn_context.assert_calls_paired(rows)
    assert sum('[已折叠，完整结果在数据库]' in str(m.get('content')) for m in rows) == 3


def test_budget_helpers_use_exact_final_layout_and_charge_direct_context(settings, monkeypatch):
    rows = history()
    captured = []
    def meter(messages, tools=None, settings=None):
        captured.append(deepcopy(messages))
        return 500
    monkeypatch.setattr(daily_chat_context, '_payload_tokens', meter)
    options = dict(recall_context='本轮参考', direct_context='直注', resident_context='T4', external_tool_context='指南')
    expected = daily_chat_context._openai_messages(PERSONA, rows, memory_tools=True, **options)
    assert daily_chat_context._first_request_tokens(PERSONA, rows, settings=settings, tools=[], **options) == 500
    daily_chat_context._assert_context_within_budget({'max_input_tokens': 100000}, PERSONA, rows, '本轮参考',
        direct_context='直注', resident_context='T4', external_tool_context='指南', settings=settings, tools=[])
    assert captured == [expected, expected]
    monkeypatch.setattr(daily_chat_context, 'get_chat_profile', lambda *a: {'max_input_tokens': 100000})
    daily_chat_context._recall_max_chars(settings, PERSONA, rows, '本轮参考', '指南', direct_context='直注', resident_context='T4', tools=[])
    assert captured[-1] == expected


def test_responses_adapter_preserves_late_background_position():
    messages = daily_chat_context._openai_messages(PERSONA, history(), recall_context='本轮参考', direct_context='直注')
    payload = chatgpt_model.request_payload({'model': 'test', 'account_id': 'synthetic'}, messages)
    items = payload['input']
    assert [m['role'] for m in items] == ['developer', 'user', 'assistant', 'developer', 'developer', 'user']
    assert '本轮参考' in json.dumps(items[-3], ensure_ascii=False)
    assert '<message_time' in json.dumps(items[-2], ensure_ascii=False)


def test_actual_chat_request_splits_direct_from_dynamic_and_does_not_write_background_to_t0(client, settings, monkeypatch):
    persona, conv = _persona_and_conversation(client)
    seen = _patch_model_with_capture(client, monkeypatch)
    monkeypatch.setattr(daily_distillation, 'select_atomic_memories_for_injection', lambda *a, **k: {
        'injected':[{'atomic_memory_id':'atom_mock','domain_name':'日常','content':'固定直注记忆'}],
        'evicted_budget':[], 'unindexed_blocked':[]})
    monkeypatch.setattr(daily_private_letters, 'build_context_block', lambda *a: '私密信封目录')
    budgets = []
    async def prepare(*a, **kwargs):
        budgets.append(kwargs)
        return {'context': '浮现与精确召回及回捞', 'injected': [], 'reserved': [], 'scores': {}, 'engine': 'v2'}
    monkeypatch.setattr(daily_recall_engine, 'prepare', prepare)
    result = _send(client, conv['id'], '当前问题', 'cache-layout-actual-0001')
    assert result.status_code == 200, result.text
    request = seen[-1]
    assert '固定直注记忆' in request[0]['content']
    assert '私密信封目录' not in request[0]['content']
    assert '浮现与精确召回及回捞' not in request[0]['content']
    assert '私密信封目录' in request[-3]['content']
    assert '浮现与精确召回及回捞' in request[-3]['content']
    assert request[-2]['content'].startswith('<message_time ')
    assert request[-1]['content'] == '当前问题'
    c = connect(settings.db_path)
    assert c.execute('SELECT content FROM daily_source_messages').fetchone()[0] == '当前问题'
    assert c.execute('SELECT content FROM daily_messages WHERE role=\'assistant\'').fetchone()[0] == '回答'
    c.close()


# Real application entry with an in-process, synthetic streaming HTTP transport.
from test_daily_stream import setup, transport, start, until, stream_response, frame


def test_stream_wire_payload_places_background_after_history_without_internal_keys(client, setup, transport, monkeypatch):
    requests = []
    async def prepare(*args, **kwargs):
        return {'context': '流式本轮召回', 'injected': [], 'reserved': [], 'scores': {}, 'engine': 'v2'}
    monkeypatch.setattr(daily_recall_engine, 'prepare', prepare)
    def handler(req):
        payload = json.loads(req.content)
        requests.append(payload)
        return stream_response([frame({'content': '流式回答'}), frame(finish='stop'), b'data: [DONE]\n\n'])
    transport(handler)
    turn = start(client, setup, 'cache-layout-stream-01')
    done = until(client, setup, turn['turn_id'], lambda x: x['state'] == 'completed')
    assert done['turn_status'] == 'completed' and len(requests) == 1
    messages = requests[0]['messages']
    assert '流式本轮召回' not in messages[0]['content']
    assert '流式本轮召回' in messages[-3]['content']
    assert messages[-2]['content'].startswith('<message_time ')
    assert messages[-1] == {'role': 'user', 'content': '你好'}
    assert not any(key.startswith('_') for message in messages for key in message)
