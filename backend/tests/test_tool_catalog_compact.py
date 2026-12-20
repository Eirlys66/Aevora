"""Compact metadata never replaces full validation, authority or visible failures."""

from app.services import daily_external_tools
import json

import pytest

from app.db import connect, tx
from app.errors import InvalidRequest, NotFound
from app.services import daily_conversations, daily_distillation, daily_toolset, tool_packages
from test_daily_toolset_batch2 import _seed, _call, _body, _clean_tool_store
from memory_fixtures import _seed_turns


def tool(name='publish'):
    return {'name':name, 'description':'Publish a test entry. ' + 'Detailed instructions. ' * 120 + 'END_OF_FULL_DESCRIPTION',
            'inputSchema':{'type':'object','properties':{
                'text':{'type':'string','maxLength':4},
                'tags':{'type':'array','items':{'type':'string'},'uniqueItems':True},
                'game_id':{'type':'string'}, 'at':{'type':'string'}},
                'required':['text'], 'dependentRequired':{'game_id':['at']},
                'additionalProperties':False}}


def seed(client, settings, monkeypatch, tools):
    return _seed(client, settings, monkeypatch, tools=tools,
                 allowed=[t['name'] for t in tools], fixed=False)


def turn(client, settings, persona):
    conv = client.post('/api/daily/conversations', json={'persona_id':persona['id']}).json()['id']
    _seed_turns(settings, conv, 1)
    conn = connect(settings.db_path)
    try:
        ident = conn.execute('SELECT id FROM daily_turns WHERE conversation_id=?',(conv,)).fetchone()[0]
    finally:
        conn.close()
    return conv, ident


def test_compact_view_and_full_schema_lookup_round_trip(client, settings, monkeypatch):
    raw = tool()
    persona, package = seed(client, settings, monkeypatch, [raw])
    built = daily_toolset.build_toolset(settings, persona['id'])
    binding = next(iter(built.bindings.values()))
    native = binding.function_tool()['function']
    assert 'maxLength' not in native['parameters']['properties']['text']
    assert native['parameters']['required'] == ['text']
    assert native['parameters']['properties']['text']['type'] == 'string'
    assert len(native['description']) < len(raw['description'])
    assert binding.input_schema == raw['inputSchema']
    full = daily_toolset.describe_schema(settings, persona['id'], binding.alias)
    assert full['description'] == raw['description']
    assert full['parameters'] == raw['inputSchema']
    assert full['schema_sha256'] == binding.schema_sha256
    assert full['executable'] is True
    loaded = daily_toolset.describe_load(settings, persona['id'], package['id'])
    assert loaded['tools'][0]['description'] == raw['description']
    preview = daily_toolset.search_packages(settings, persona['id'], '论坛')['packages'][0]['tools'][0]
    assert preview['description_preview'] and preview['description_truncated']


@pytest.mark.parametrize('bad', [
    {'text':'too long'}, {'text':'ok','tags':['x','x']}, {'text':'ok','game_id':'g'},
])
def test_compact_calls_enforce_full_local_constraints(client, settings, monkeypatch, bad):
    persona, _ = seed(client, settings, monkeypatch, [tool()])
    built = daily_toolset.build_toolset(settings, persona['id'])
    binding = next(iter(built.bindings.values()))
    calls=[]
    monkeypatch.setattr(tool_packages, 'call_tool', lambda *a, **k: (calls.append(a) or {'ok':True},False))
    result = _body(daily_external_tools._run_external_tool(settings, persona['id'], 'none', 'none',
                   _call(binding.alias,bad),toolset=built))
    assert result['ok'] is False
    assert not calls
    good = _body(daily_external_tools._run_external_tool(settings, persona['id'], 'none','none',
                 _call(binding.alias,{'text':'ok','tags':['x','y'],'game_id':'g','at':'tomorrow'}),toolset=built))
    assert good['ok'] is True
    assert len(calls) == 1


def test_twenty_nine_tools_remain_visible_without_full_schema_payload(client, settings, monkeypatch):
    tools = [tool(f'catalog_{i}') for i in range(29)]
    persona, _ = seed(client, settings, monkeypatch, tools)
    built = daily_toolset.build_toolset(settings, persona['id'])
    assert len(built.bindings) == 29
    assert not built.skipped
    assert built.budget['tools_chars'] <= built.budget['limit_chars']


def test_mixed_load_returns_warning_for_every_missing_or_unsupported_item(client, settings, monkeypatch):
    unsupported = {'name':'unsupported','inputSchema':{'type':'object','properties':{'x':{'$ref':'https://example.invalid/schema'}}}}
    persona, package = seed(client, settings, monkeypatch, [tool(), unsupported])
    built = daily_toolset.build_toolset(settings, persona['id'])
    conv, ident = turn(client, settings, persona)
    result = _body(daily_external_tools._run_external_tool(settings,persona['id'],conv,ident,
        _call('load_tool_package',{'package_id':package['id'],'tool_names':['publish','unsupported','missing']}),toolset=built))
    assert result['loaded'] == ['publish','unsupported']
    assert {w['code'] for w in result['warnings']} == {'schema_validation_skipped','tool_not_found'}
    assert 'unsupported' in str(result['warnings']) and 'missing' in str(result['warnings'])
    status = daily_distillation.latest_status(settings, conv)
    assert any('unsupported' in text for text in status['tool_warnings'])
    listed = tool_packages.list_packages(settings, persona['id'])
    assert not listed[0]['restricted_tools']
    assert any(r['name']=='unsupported' for r in listed[0]['validation_warnings'])


def test_catalog_failure_warns_without_disabling_chat_and_survives_event_window(client, settings, monkeypatch):
    persona, _ = seed(client, settings, monkeypatch, [tool()])
    conv, ident = turn(client, settings, persona)
    def fail(*a, **k):
        raise RuntimeError('SYNTHETIC_SECRET_MUST_NOT_BE_EXPOSED')
    monkeypatch.setattr(tool_packages,'get_runtime_packages',fail)
    for _ in range(2):
        fallback = daily_external_tools._load_toolset(settings,conv,ident,persona['id'])
        assert 'WARNING' in fallback.guides and fallback.tools
    conn = connect(settings.db_path)
    try:
        assert conn.execute("SELECT count(*) FROM daily_events WHERE turn_id=? AND type='daily.external_tool.warning'",(ident,)).fetchone()[0] == 1
        with tx(conn):
            for i in range(120):
                daily_conversations._event(conn,conv,ident,'daily.test.noise',{'i':i})
    finally:
        conn.close()
    warnings = daily_distillation.latest_status(settings,conv)['tool_warnings']
    assert warnings and 'SYNTHETIC_SECRET' not in str(warnings)


def test_schema_lookup_preserves_authority_and_disambiguates_packages(client,settings,monkeypatch):
    persona, package = seed(client, settings, monkeypatch, [tool()])
    other = client.post('/api/daily/personas',json={'label':'Other'}).json()['id']
    with pytest.raises(NotFound):
        daily_toolset.describe_schema(settings,other,'publish',package['id'])
    runtime = tool_packages.get_runtime_packages(settings,persona['id'])
    duplicate = {**runtime[0],'id':'different-package'}
    with pytest.raises(InvalidRequest,match='同名'):
        daily_toolset.describe_schema(settings,persona['id'],'publish',packages=[*runtime,duplicate])
    assert daily_toolset.describe_schema(settings,persona['id'],'publish',package['id'],packages=[*runtime,duplicate])['package_id']==package['id']


def test_schema_lookup_is_wired_through_existing_tool_transcript(client,settings,monkeypatch):
    raw=tool()
    persona, package=seed(client,settings,monkeypatch,[raw])
    built=daily_toolset.build_toolset(settings,persona['id'])
    conv,ident=turn(client,settings,persona)
    result=_body(daily_external_tools._run_external_tool(settings,persona['id'],conv,ident,
        _call('get_package_tool_schema',{'package_id':package['id'],'tool_name':'publish'}),toolset=built))
    assert result['description']==raw['description']
    assert result['parameters']==raw['inputSchema']


def test_schema_projection_does_not_alias_full_constraints():
    from app.services.daily_tool_projection import parameters
    full={'type':['string','null'],'enum':['a',None]}
    view=parameters(full)
    view['type'].append('number')
    view['enum'].append('b')
    assert full=={'type':['string','null'],'enum':['a',None]}


def test_schema_lookup_name_is_reserved_and_external_collision_gets_alias(client,settings,monkeypatch):
    assert set(daily_toolset.RESIDENT_TOOL_NAMES) == {
        item['function']['name'] for item in daily_toolset.RESIDENT_TOOLS}
    persona,package=seed(client,settings,monkeypatch,[tool('get_package_tool_schema')])
    built=daily_toolset.build_toolset(settings,persona['id'])
    binding=next(iter(built.bindings.values()))
    assert binding.alias != 'get_package_tool_schema'
    names=[item['function']['name'] for item in built.tools]
    assert names.count('get_package_tool_schema') == 1
    assert binding.alias in names
    full=daily_toolset.describe_schema(settings,persona['id'],binding.alias,package['id'])
    assert full['name'] == 'get_package_tool_schema'


def test_all_unknown_load_keeps_tools_with_visible_warning(client,settings,monkeypatch):
    raw={'name':'blocked','inputSchema':{'type':'object','properties':{'x':{'$ref':'https://example.invalid/x'}}}}
    persona,package=seed(client,settings,monkeypatch,[raw])
    conv,ident=turn(client,settings,persona)
    built=daily_toolset.build_toolset(settings,persona['id'])
    result=_body(daily_external_tools._run_external_tool(settings,persona['id'],conv,ident,
        _call('load_tool_package',{'package_id':package['id']}),toolset=built))
    assert result['loaded'] == ['blocked'] and result['warnings']
    assert 'blocked' in result['warnings'][0]['message']
    assert daily_distillation.latest_status(settings,conv)['tool_warnings']


def test_catalog_normalization_restrictions_warn_model_and_chat(client,settings,monkeypatch):
    oversize={'name':'oversize_description','description':'x'*16_001,
              'inputSchema':{'type':'object','properties':{}}}
    persona,package=_seed(client,settings,monkeypatch,tools=[tool(),oversize],
                          allowed=['publish'],fixed=False)
    conv,ident=turn(client,settings,persona)
    built=daily_external_tools._load_toolset(settings,conv,ident,persona['id'])
    assert len(built.bindings) == 1
    assert 'oversize_description' in built.guides
    assert any('oversize_description' in text for text in daily_distillation.latest_status(settings,conv)['tool_warnings'])
    result=_body(daily_external_tools._run_external_tool(settings,persona['id'],conv,ident,
        _call('load_tool_package',{'package_id':package['id']}),toolset=built))
    assert result['loaded'] == ['publish']
    assert any('oversize_description' in item['message'] for item in result['warnings'])
