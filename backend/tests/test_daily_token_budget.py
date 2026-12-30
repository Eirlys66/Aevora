"""阶段二：新配置、真实 payload 估算、模式边界、折叠及长工具链。"""
from __future__ import annotations

from app.services import daily_chat_context
from app.services import daily_external_tools
from app.services import daily_tool_loop
from app.services import daily_turn_context

from app.services import daily_conversations, daily_tool_dispatch
from app.services import daily_model_io
from app.services import daily_tool_definitions

import asyncio
import copy
import json
from types import SimpleNamespace

import pytest

from app.errors import InvalidRequest
from app.model_profiles import validate_token_limits
from app.services import daily_conversations, daily_distillation as dd, daily_tool_budget as tb, daily_toolset, token_count as tc


def test_estimator_and_media_payload(monkeypatch, tmp_path):
    monkeypatch.setattr(tc, 'calibration_path', lambda: tmp_path / 'calibration.json')
    assert tc.estimate_tokens('汉字') == 2
    # 阶段三 5：非中文初值 0.3 → 0.22，ceil(4×0.22) = 1。
    assert tc.estimate_tokens('abcd') == 1
    messages = [{'role': 'user', 'content': [{'type': 'image_url', 'image_url': {'url': 'data:image/png;base64,' + 'A' * 10000}}]}]
    before = copy.deepcopy(messages)
    assert 1024 < tc.count_payload_tokens(messages) < 1200
    assert messages == before
    assert tc.count_payload_tokens([{'role': 'tool', 'content': '正文', 'tool_call_id': 'x'*100}]) > tc.estimate_tokens('正文')
    assert tc.count_payload_tokens([], [{'type': 'function', 'function': {'name': 'x'*200}}]) > 40


def test_calibration_persists_clamps_and_invalidates_cache(monkeypatch, tmp_path):
    path = tmp_path / 'calibration.json'
    monkeypatch.setattr(tc, 'calibration_path', lambda: path)
    messages = [{'role': 'user', 'content': '字'*1000 + 'a'*1000}]
    before = tc.estimate_tokens('字'*1000)
    for _ in range(100):
        tc.calibrate(messages, None, 9000)
    assert tc.estimate_tokens('字'*1000) > before
    state = json.loads(path.read_text())
    assert 0.3 <= state['cjk'] <= 1.2 and 0.15 <= state['other'] <= 0.6
    assert state['samples'] == 100
    assert tc._state(path)['cjk'] == state['cjk']
    for _ in range(100):
        tc.calibrate(messages, None, 1)
    state = json.loads(path.read_text())
    assert state['cjk'] >= 0.3 and state['other'] >= 0.15
    assert tc.calibrate(messages, None, None) is None
    assert tc.with_margin(100) == 110


def test_token_configuration(client, settings):
    assert validate_token_limits({}) == (200000, 900000)
    for profile in ({'max_input_tokens': 100000}, {'hard_input_tokens': 10000},
                    {'max_input_tokens': True}, {'max_input_tokens': 200000.5}):
        with pytest.raises(InvalidRequest): validate_token_limits(profile)
    response = client.put('/api/daily/model-profiles/assistant_primary', json={
        'base_url':'https://config.invalid/v1', 'model':'m', 'api_key':'test',
        'max_input_tokens':100000, 'hard_input_tokens':900000})
    assert response.status_code == 422
    from app.model_profiles import _path
    _path(settings).write_text(json.dumps({'assistant_primary':{
        'base_url':'https://config.invalid/v1','model':'m',
        'max_input_tokens':100000,'hard_input_tokens':900000}}))
    from app.main import create_app
    with pytest.raises(InvalidRequest): create_app()


@pytest.mark.parametrize('mode', ['retain', 'idle', 'manual'])
def test_mode_specific_wall(mode, monkeypatch):
    profile = {'max_input_tokens': 200000, 'hard_input_tokens': 900000, '_distill_mode': mode}
    monkeypatch.setattr(daily_chat_context, '_payload_tokens', lambda *a: 160000)
    if mode == 'retain':
        with pytest.raises(dd.DistillationRequired): daily_chat_context._assert_payload_within_budget(profile, [], None, phase='test')
    else:
        daily_chat_context._assert_payload_within_budget(profile, [], None, phase='test')
        monkeypatch.setattr(daily_chat_context, '_payload_tokens', lambda *a: 820000)
        with pytest.raises(daily_chat_context.ContextBudgetExceeded): daily_chat_context._assert_payload_within_budget(profile, [], None, phase='test')


def test_fold_is_only_outgoing_copy_and_keeps_five():
    transcript = []
    for i in range(12):
        transcript.extend([{'role': 'assistant', 'content': None, 'tool_calls': [{'id': str(i), 'type':'function','function':{'name':'read','arguments':'{}'}}]},
                           {'role': 'tool', 'tool_call_id': str(i), 'content': '长'*2000}])
    database_snapshot = copy.deepcopy(transcript)
    outgoing = copy.deepcopy(transcript)
    assert tb.fold_old_results(outgoing, [], start=0, limit=1000) == 7
    daily_turn_context.assert_calls_paired(outgoing)
    assert len([m for m in outgoing if m['role']=='tool' and '已折叠' not in m['content']]) == 5
    assert transcript == database_snapshot


def test_loops_and_no_information():
    detector = tb.LoopDetector()
    call = {'function': {'name':'read', 'arguments':'{"b":2,"a":1}'}}
    assert detector.before_call(call) is False
    assert detector.before_call({'function':{'name':'read','arguments':'{"a":1,"b":2}'}}) is False
    assert detector.before_call(call) is True
    for _ in range(3):
        detector.result('same')
        assert detector.end_round() is False
    detector.result('same')
    assert detector.end_round() is True


def test_complete_batch_prefix():
    messages = [{'turn_id': str(i//2), 'kind': 'user' if i%2==0 else 'assistant', 'content':'字'*30000, 'tokens':18000} for i in range(6)]
    picked, rest, problem = dd.plan_prefix(messages, token_budget=60000, request_limit=192000, address='你')
    assert len(picked) == 2 and len(rest) == 4 and problem is None
    assert all(m['turn_id']=='0' for m in picked)


@pytest.mark.parametrize('mode', ['retain','idle','manual'])
def test_220_tool_calls_mode_simulation(mode, monkeypatch):
    state = {'calls':0, 'folded':False}
    events = []
    profile = {'base_url':'https://token-budget.invalid/v1', 'model':'long-'+mode,
               'max_input_tokens':110000, 'hard_input_tokens':900000, '_distill_mode':mode}
    def model(profile, messages, tools=None):
        state['folded'] |= any('已折叠，完整结果在数据库' in str(m.get('content')) for m in messages)
        if state['calls'] >= 220 or tools is None:
            return {'content':'工具链完成', 'tool_calls':[]}
        calls = []
        for index in range(state['calls'], min(220, state['calls'] + 3)):
            calls.append({'id':str(index), 'type':'function', 'function':{'name':'search_tool_packages', 'arguments':json.dumps({'query':str(index)})}})
        state['calls'] += len(calls)
        return {'content':'', 'tool_calls':calls}
    monkeypatch.setattr(daily_model_io, '_request_model', model)
    monkeypatch.setattr(daily_external_tools, '_run_external_tool', lambda *a, **k: daily_external_tools._truncate_external_result({'number':state['calls'], 'body':'字'*25000}))
    monkeypatch.setattr(daily_conversations, '_record_tool_event', lambda *a, **k: events.append(a))
    settings = SimpleNamespace(daily_media_image_estimated_tokens=1024, daily_media_max_request_bytes=40*1024*1024)
    persona = {'ai_persona':'准确', 'user_persona':'', 'prompt_enabled':False, 'system_prompt':''}
    toolset = daily_toolset.build_toolset(settings, 'p', packages=[])
    async def run():
        return await daily_tool_loop._reply_with_memory_tools(settings, profile, persona,
            [{'role':'user','content':'请连续查询不同的项目直到完成'}], 'c','p','t', initial_toolset=toolset)
    if mode == 'retain':
        with pytest.raises(dd.DistillationRequired): asyncio.run(run())
        assert 5 < state['calls'] < 220
    else:
        assert asyncio.run(run()) == '工具链完成'
        assert state['calls'] == 220
    assert state['folded'] is True
    print(json.dumps({"mode":mode, "requested_tool_calls":state["calls"],
        "target_calls":220, "folded":state["folded"],
        "outcome":"distillation_required" if mode == "retain" else "completed"}))

# Reuse the persisted pending turn fixture to exercise real segment rotation
# and the stop endpoint, rather than replacing the accounting layer with mocks.
from test_daily_tool_batch3 import turn_ctx


def test_provider_hard_wall_validation(monkeypatch):
    from app import model_profiles
    monkeypatch.setattr(model_profiles, 'fetch_provider_window', lambda p: 1_000_000)
    with pytest.raises(InvalidRequest):
        model_profiles.validate_provider_wall({'model':'m','base_url':'https://provider.invalid',
            'max_input_tokens':200000,'hard_input_tokens':984000}, 'assistant_primary')
    model_profiles.validate_provider_wall({'model':'m','base_url':'https://provider.invalid',
        'max_input_tokens':200000,'hard_input_tokens':900000}, 'assistant_primary')


def test_idle_segment_rollover_and_stop_survives_new_segment(turn_ctx, settings, client, monkeypatch):
    from app.services import daily_tool_segments as segments
    conn, persona_id = turn_ctx
    monkeypatch.setattr(segments, 'SEGMENT_ROUNDS', 2)
    state = {'requests':0, 'executed':0}
    profile = {'base_url':'https://rotation.invalid', 'model':'rotation',
        'max_input_tokens':200000, 'hard_input_tokens':900000, '_distill_mode':'idle'}
    def model(profile, messages, tools=None):
        state['requests'] += 1
        if state['requests'] > 8:
            return {'content':'完成', 'tool_calls':[]}
        return {'content':'', 'tool_calls':[{'id':str(state['requests']), 'type':'function',
            'function':{'name':'search_tool_packages', 'arguments':json.dumps({'query':str(state['requests'])})}}]}
    def execute(*args, **kwargs):
        state['executed'] += 1
        return json.dumps({'result':state['executed']})
    monkeypatch.setattr(daily_model_io, '_request_model', model)
    monkeypatch.setattr(daily_external_tools, '_run_external_tool', execute)
    toolset = daily_toolset.build_toolset(settings, persona_id, packages=[])
    persona = {'ai_persona':'准确','user_persona':'','prompt_enabled':False,'system_prompt':''}
    result = asyncio.run(daily_tool_loop._reply_with_memory_tools(settings, profile, persona,
        [{'role':'user','content':'查询不同项目'}], 'conv_seg', persona_id, 'turn_seg',
        initial_toolset=toolset, conn=conn, attempt_id='att_seg'))
    assert result == '完成' and state['executed'] == 8
    assert conn.execute('SELECT COUNT(*) FROM daily_tool_segments').fetchone()[0] >= 4
    assert conn.execute("SELECT COUNT(*) FROM daily_tool_segments WHERE status='paused'").fetchone()[0] == 0
    response = client.post('/api/daily/conversations/conv_seg/stop')
    assert response.status_code == 200 and response.json()['stop_requested']
    next_segment = segments.open_segment(conn, turn_id='turn_seg', attempt_id='att_seg', owner_token='next')
    conn.commit()
    updated = segments.charge(conn, next_segment, owner_token='next')
    assert updated['pause_reason'] == 'interrupted'
    daily_chat_context._emit_context_notice(conn, 'conv_seg', 'turn_seg', 'idle', 150000, 200000)
    daily_chat_context._emit_context_notice(conn, 'conv_seg', 'turn_seg', 'idle', 160000, 200000)
    assert conn.execute("SELECT COUNT(*) FROM daily_events WHERE type='daily.context.notice'").fetchone()[0] == 1
    daily_conversations._event(conn, 'conv_seg', 'turn_seg', 'daily.distillation.succeeded', {'batch_id':'test'})
    daily_chat_context._emit_context_notice(conn, 'conv_seg', 'turn_seg', 'idle', 150000, 200000)
    assert conn.execute("SELECT COUNT(*) FROM daily_events WHERE type='daily.context.notice'").fetchone()[0] == 2


def test_guide_separator_is_included_before_acceptance():
    packages = [{'id':f'p{i}','label':'包','instructions':'字'*1100,
                 'tools':[{'name':f'read{i}','input_schema':{'type':'object','properties':{}}}]} for i in range(7)]
    gap = daily_toolset.MAX_GUIDE_TOTAL_CHARS - sum(len(daily_toolset._guide_block(p)) for p in packages)
    packages[0]['summary'] = '摘'*(gap - 1)
    toolset = daily_toolset.build_toolset(None,'p',packages=packages,
        loaded_packages={p['id']:() for p in packages})
    assert len(toolset.guides) <= 8000
    assert any(item.reason == 'guide_budget' for item in toolset.skipped)


def test_retry_fold_includes_current_turn_and_preserves_other_turns():
    history = []
    for i in range(85):
        history.extend([{'role':'assistant','content':None,'tool_calls':[{'id':str(i),'type':'function','function':{'name':'read','arguments':'{}'}}]},
                        {'role':'tool','tool_call_id':str(i),'content':'字'*20000}])
    snapshot = copy.deepcopy(history)
    profile = {'max_input_tokens':200000, 'hard_input_tokens':900000, '_distill_mode':'manual',
               '_replay_tool_ids':{str(i) for i in range(5,85)}}
    persona = {'ai_persona':'准确','user_persona':'','prompt_enabled':False,'system_prompt':''}
    assert tc.with_margin(daily_chat_context._first_request_tokens(persona, history)) > 900000
    assert daily_chat_context._fold_replayed_turn(profile, persona, history, '', '', daily_tool_definitions.MEMORY_TOOLS, None) == 75
    assert all(len(m['content'])==20000 for m in history[:10] if m['role']=='tool')
    assert all('已折叠' not in m['content'] for m in snapshot if m['role']=='tool')
    daily_chat_context._assert_context_within_budget(profile, persona, history, '')


@pytest.mark.parametrize('mode', ['idle','manual'])
def test_memory_call_ordinals_survive_automatic_counter_rollover(mode, monkeypatch):
    state = {'requested':0}
    ordinals = []
    profile = {'base_url':'https://memory-ordinal.invalid', 'model':mode,
               'max_input_tokens':200000, 'hard_input_tokens':900000, '_distill_mode':mode}
    def model(profile, messages, tools=None):
        if state['requested'] >= 220:
            return {'content':'完成','tool_calls':[]}
        calls = [{'id':str(i),'type':'function','function':{'name':'read_memory','arguments':json.dumps({'memory_id':str(i)})}}
                 for i in range(state['requested'], min(220,state['requested']+3))]
        state['requested'] += len(calls)
        return {'content':'','tool_calls':calls}
    def memory(settings, persona, conversation, turn, ordinal, *args, **kwargs):
        ordinals.append(ordinal)
        return json.dumps({'new_information':ordinal})
    monkeypatch.setattr(daily_model_io, '_request_model', model)
    monkeypatch.setattr(daily_tool_dispatch, '_run_memory_tool', memory)
    monkeypatch.setattr(daily_conversations, '_record_tool_event', lambda *a, **k: None)
    persona={'ai_persona':'准确','user_persona':'','prompt_enabled':False,'system_prompt':''}
    settings=SimpleNamespace(daily_media_max_request_bytes=40*1024*1024)
    toolset=daily_toolset.build_toolset(settings,'p',packages=[])
    result=asyncio.run(daily_tool_loop._reply_with_memory_tools(settings,profile,persona,
        [{'role':'user','content':'查不同的记忆'}],'c','p','t',initial_toolset=toolset))
    assert result == '完成'
    assert ordinals == list(range(220))


def test_folded_outgoing_results_leave_database_originals_intact(turn_ctx, settings, monkeypatch):
    conn, persona_id = turn_ctx
    state = {'requested':0, 'saw_fold':False}
    def model(profile, messages, tools=None):
        state['saw_fold'] |= any('已折叠，完整结果在数据库' in str(m.get('content')) for m in messages)
        if state['requested'] == 12:
            return {'content':'完成','tool_calls':[]}
        index = state['requested']
        state['requested'] += 1
        return {'content':'','tool_calls':[{'id':str(index),'type':'function',
            'function':{'name':'search_tool_packages','arguments':json.dumps({'query':str(index)})}}]}
    monkeypatch.setattr(daily_model_io, '_request_model', model)
    monkeypatch.setattr(daily_external_tools, '_run_external_tool', lambda *a, **k: json.dumps({'index':state['requested'],'body':'字'*19000},ensure_ascii=False))
    profile={'base_url':'https://persist-fold.invalid','model':'persist',
             'max_input_tokens':110000,'hard_input_tokens':94000,'_distill_mode':'idle'}
    persona={'ai_persona':'准确','user_persona':'','prompt_enabled':False,'system_prompt':''}
    toolset=daily_toolset.build_toolset(settings,persona_id,packages=[])
    result=asyncio.run(daily_tool_loop._reply_with_memory_tools(settings,profile,persona,
        [{'role':'user','content':'查不同的项目'}],'conv_seg',persona_id,'turn_seg',
        initial_toolset=toolset,conn=conn,attempt_id='att_seg'))
    assert result == '完成' and state['saw_fold']
    payloads=[json.loads(row[0]) for row in conn.execute("SELECT payload_json FROM daily_turn_context_items WHERE kind='tool_result'")]
    assert len(payloads) == 12
    assert all(len(p['content']) > 19000 and '已折叠，完整结果在数据库' not in p['content'] for p in payloads)


def test_retained_tail_is_count_based(client, settings, monkeypatch):
    """前置修正 v2 A/G：保留端按配置条数（完整回合），token 只作兜底。

    60 回合（每回合问答 2 条，共 120 条）下 retain_count=10/20/40 的
    保留端分别为最后 10/20/40 条，待蒸范围为其余前段；配置数值真正
    决定保留量。
    """
    from app.db import connect
    from test_daily_distill_input import _persona_and_conversation, _seed_turn_with_items
    persona, conversation = _persona_and_conversation(client)
    for index in range(1, 61):
        _seed_turn_with_items(settings, conversation['id'], index, f'cnt-{index:03d}',
            f'问题{index}', f'回答{index}')
    conn = connect(settings.db_path)
    try:
        # The test seed helper omits seq; real sends always allocate it.
        for index in range(1, 61):
            conn.execute('UPDATE daily_turns SET seq=? WHERE id=?', (index, f't{index}'))
        conn.commit()
        for retain, kept in ((10, 10), (20, 20), (40, 40)):
            state = dd.pending_state(conn, conversation['id'], retain)
            assert len(state['retained']) == kept, (retain, len(state['retained']))
            assert len(state['pending']) == 120 - kept
            # 保留端恰好是尾部 kept 条（kept/2 个回合）：t(61-kept/2) .. t60。
            retained_turns = {item['turn_id'] for item in state['retained']}
            assert retained_turns == {f't{i}' for i in range(61 - kept // 2, 61)}
            lowest = min(int(item['turn_id'][1:]) for item in state['retained'])
            assert lowest == 61 - kept // 2
            assert not state['retain_compressed']
        # 未配置（0）时不保留任何原文（空闲/手动模式的执行口径）。
        state = dd.pending_state(conn, conversation['id'], 0)
        assert state['retained'] == [] and len(state['pending']) == 120
    finally:
        conn.close()


def test_retained_tail_falls_back_when_block_line_hit(client, settings, monkeypatch):
    """前置修正 v2 C/G：保留端自身顶到阻塞线时临时少保留，并留事件说明。"""
    from app.db import connect
    from test_daily_distill_input import _persona_and_conversation, _seed_turn_with_items
    persona, conversation = _persona_and_conversation(client)
    for index in range(1, 13):
        _seed_turn_with_items(settings, conversation['id'], index, f'fall-{index:03d}',
            '短问题', '短回答', tool_name='save_memory', tool_result='字'*10000)
    conn = connect(settings.db_path)
    try:
        for index in range(1, 13):
            conn.execute('UPDATE daily_turns SET seq=? WHERE id=?', (index, f't{index}'))
        conn.commit()
        # 把工作窗口压到 2000：12 个回合的工具记录（每条约 3000+ tokens）
        # 远超阻塞线 0.85×2000，按条数保留装不下 → 兜底生效。
        monkeypatch.setattr(dd, 'get_chat_profile',
                            lambda s, role=None: {'max_input_tokens': 2000})
        state = dd.pending_state(conn, conversation['id'], 40)
        assert state['retain_compressed'] is not None
        assert state['retain_compressed']['reason'] == 'retained_tail_at_block_line'
        compressed = state['retain_compressed']
        # 兜底只保证「压到只剩最后一回合」；若最后一回合自身成本已超阻塞线，
        # retained_tokens 允许仍高于阻塞线（此时只能靠蒸馏解决），关键是
        # 保留量已压到最小（下断言）且退回的回合进入待蒸范围。
        assert compressed['retained_messages'] == 2
        # 至少保留最后一个完整回合，不拆问答对。
        assert len(state['retained']) == 2
        assert len({item['turn_id'] for item in state['retained']}) == 1
        # 被退回的回合回到待蒸范围前端，顺序保持时间序。
        assert len(state['pending']) == 22
        assert state['pending'][0]['turn_id'] == 't1'
        assert state['pending'][-1]['turn_id'] == 't11'
        # 事件已记录，且与保留规模相同的重复调用不再追加。
        count = lambda: conn.execute(
            "SELECT COUNT(*) FROM daily_events WHERE type='daily.distillation.retain_compressed'"
        ).fetchone()[0]
        assert count() == 1
        dd.pending_state(conn, conversation['id'], 40)
        conn.commit()
        assert count() == 1
    finally:
        conn.close()
