"""Loading is persistent convenience, while grants and schemas remain authoritative."""

from app.services import daily_external_tools
from app.services import daily_recall_engine
import json

from app.services import daily_model_io
from app.db import connect
from app.services import daily_tool_loading, daily_toolset, tool_packages
from test_daily_toolset_batch2 import _seed, TOOL_READ, TOOL_WRITE, _call, _body


def conversation(client, persona):
    return client.post('/api/daily/conversations', json={'persona_id': persona['id']}).json()['id']


def test_selection_restores_only_in_same_conversation_and_current_grants(client, settings, monkeypatch):
    persona, package = _seed(client, settings, monkeypatch, tools=[TOOL_READ, TOOL_WRITE],
                             allowed=['read_board', 'write_post'], fixed=False)
    conv = conversation(client, persona)
    other = conversation(client, persona)
    daily_tool_loading.remember(settings, persona['id'], conv,
        {package['id']: ('read_board', 'write_post')})
    restored = daily_external_tools._load_toolset(settings, conv, '', persona['id'])
    assert {b.tool_name for b in restored.bindings.values()} == {'read_board', 'write_post'}
    # Choices remain conversation-local, but same-persona authority is enough
    # for whole-package exposure in a fresh conversation.
    assert daily_tool_loading.restore(settings, persona['id'], other) == {}
    assert {b.tool_name for b in daily_external_tools._load_toolset(settings, other, '', persona['id']).bindings.values()} == {'read_board', 'write_post'}
    tool_packages.set_persona_package(settings, persona['id'], package['id'],
        enabled=True, fixed_injection=False, allowed_tools=['write_post'])
    assert {b.tool_name for b in daily_external_tools._load_toolset(settings, conv, '', persona['id']).bindings.values()} == {'write_post'}


def test_qualified_call_resolves_without_load_but_checks_schema_and_grants(client, settings, monkeypatch):
    persona, package = _seed(client, settings, monkeypatch, tools=[TOOL_READ, TOOL_WRITE],
                             allowed=['write_post'], fixed=False)
    calls = []
    monkeypatch.setattr(tool_packages, 'call_tool', lambda *a, **kw: (calls.append(a[3:5]) or {'done': True}, False))
    toolset = daily_toolset.build_toolset(settings, persona['id'])
    loaded = {}
    def invoke(name, arguments):
        return _body(daily_external_tools._run_external_tool(settings, persona['id'], 'unused', 'unused',
            _call('call_package_tool', {'package_id': package['id'], 'tool_name': name,
                                       'arguments': arguments}), toolset=toolset, loaded=loaded))
    assert invoke('read_board', {})['ok'] is False  # no authority, no remote call
    assert calls == []
    bad = invoke('write_post', {'title': 5})
    assert bad['ok'] is False and '参数' in bad['error'] and calls == []
    result = invoke('write_post', {'title': '合成标题'})
    assert result['done'] is True and len(calls) == 1
    assert loaded[package['id']] == ('write_post',)


def test_loads_append_and_receipts_survive_guide_rebuild(client, settings, monkeypatch):
    from dataclasses import replace
    real_load = daily_external_tools._load_toolset
    guide_loads = []
    def load_with_new_guide(*args, **kwargs):
        toolset = real_load(*args, **kwargs)
        guide_loads.append(1)
        return replace(toolset, guides=toolset.guides + f"\n合成指南阶段{len(guide_loads)}")
    monkeypatch.setattr(daily_external_tools, '_load_toolset', load_with_new_guide)
    async def recall(*args, **kwargs):
        return {'context': '本轮召回位置测试', 'injected': [], 'reserved': [], 'scores': {}, 'engine': 'v2'}
    monkeypatch.setattr(daily_recall_engine, 'prepare', recall)
    persona, package = _seed(client, settings, monkeypatch, tools=[TOOL_READ, TOOL_WRITE],
                             allowed=['read_board', 'write_post'], fixed=False)
    conv = conversation(client, persona)
    assert client.put('/api/daily/model-profiles/assistant_primary', json={
        'base_url': 'https://provider.invalid/v1', 'model': 'synthetic', 'api_key': 'synthetic',
    }).status_code == 200
    seen = []
    def model(profile, messages, tools=None):
        receipt = daily_model_io._MODEL_HTTP_RECEIPT.get()
        if receipt:
            receipt.set()  # synthetic provider HTTP acceptance
        seen.append((messages, tools))
        if len(seen) <= 2:
            target = 'read_board' if len(seen) == 1 else 'write_post'
            return {'content': '', 'tool_calls': [_call('load_tool_package', {
                'package_id': package['id'], 'tool_names': [target]}) | {'id': 'load-' + target}]}
        return {'content': '已加载。', 'tool_calls': []}
    monkeypatch.setattr(daily_model_io, '_request_model', model)
    response = client.post(f'/api/daily/conversations/{conv}/turns', json={
        'content': '合成工具加载测试', 'idempotency_key': 'load-append'})
    assert response.status_code == 200, response.text
    assert len(guide_loads) >= 3
    for request, _ in seen:
        assert '本轮召回位置测试' not in request[0]['content']
        reference = [i for i,m in enumerate(request) if '本轮召回位置测试' in str(m.get('content'))]
        assert len(reference) == 1
        assert request[reference[0] + 1]['content'].startswith('<message_time ')
        assert request[reference[0] + 2]['content'] == '合成工具加载测试'
    assert {t['function']['name'] for t in seen[-1][1]} >= {'read_board', 'write_post'}
    # The first load's durable receipt must be in the next outbound payload.
    assert any(m.get('tool_call_id') == 'load-read_board' for m in seen[1][0])
    final_calls = [c['id'] for m in seen[-1][0] for c in m.get('tool_calls', [])]
    assert final_calls.count('load-read_board') == final_calls.count('load-write_post') == 1
    restored = daily_external_tools._load_toolset(settings, conv, '', persona['id'])
    assert {b.tool_name for b in restored.bindings.values()} == {'read_board', 'write_post'}
    conn = connect(settings.db_path)
    rows = conn.execute('SELECT sent_at FROM daily_turn_context_items WHERE turn_id=?',
                        (response.json()['turn']['id'],)).fetchall()
    conn.close()
    assert len(rows) == 4 and all(row['sent_at'] for row in rows)


def test_qualified_destructive_call_still_requires_exact_confirmation(client, settings, monkeypatch):
    from test_daily_tool_batch3 import _chat
    package_id = []
    def model(profile, messages, tools=None):
        return {'content': '', 'tool_calls': [_call('call_package_tool', {
            'package_id': package_id[0], 'tool_name': 'delete_post',
            'arguments': {'post_id': '42'}})]}
    persona, package, conv = _chat(client, settings, monkeypatch, model)
    package_id.append(package['id'])
    tool_packages.set_persona_package(settings, persona['id'], package['id'],
        enabled=True, fixed_injection=False, allowed_tools=['delete_post'])
    def forbidden(*args, **kwargs):
        raise AssertionError('no remote destructive call without confirmation')
    monkeypatch.setattr(tool_packages, 'call_tool', forbidden)
    result = client.post(f"/api/daily/conversations/{conv['id']}/turns", json={
        'content': '合成删除请求', 'idempotency_key': 'qualified-destructive'})
    assert result.status_code == 200, result.text
    conn = connect(settings.db_path)
    approval = conn.execute('SELECT status FROM daily_tool_approvals WHERE turn_id=?',
                            (result.json()['turn']['id'],)).fetchone()
    conn.close()
    assert approval['status'] == 'pending'


def test_bad_destructive_arguments_do_not_interrupt_for_confirmation(client, settings, monkeypatch):
    from test_daily_tool_batch3 import _chat
    package_id, seen = [], []
    def model(profile, messages, tools=None):
        seen.append(messages)
        if len(seen) == 1:
            return {'content': '', 'tool_calls': [_call('call_package_tool', {
                'package_id': package_id[0], 'tool_name': 'delete_post', 'arguments': {'post_id': 42}})]}
        return {'content': '参数有误，未执行。', 'tool_calls': []}
    persona, package, conv = _chat(client, settings, monkeypatch, model)
    package_id.append(package['id'])
    def forbidden(*args, **kwargs):
        raise AssertionError('bad arguments must never reach remote')
    monkeypatch.setattr(tool_packages, 'call_tool', forbidden)
    result = client.post(f"/api/daily/conversations/{conv['id']}/turns", json={
        'content': '合成错误参数测试', 'idempotency_key': 'bad-destructive'})
    assert result.status_code == 200, result.text
    conn = connect(settings.db_path)
    assert conn.execute('SELECT COUNT(*) FROM daily_tool_approvals').fetchone()[0] == 0
    conn.close()
    assert any('参数不符合' in m.get('content', '') for m in seen[-1] if m.get('role') == 'tool')
