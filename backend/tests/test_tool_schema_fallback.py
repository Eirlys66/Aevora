"""Unknown external constraints warn and defer validation, without granting access."""

from app.services import daily_external_tools
from app.services import daily_recall_engine
import json
import socket

import pytest

from app.services import daily_model_io
from app.db import connect, tx
from app.errors import InvalidRequest
from app.services import daily_distillation, daily_tool_schema as schema, daily_toolset, tool_packages
from test_daily_toolset_batch2 import _call, _body, _clean_tool_store
from test_tool_catalog_compact import seed, turn


def external_tool(name='read_remote'):
    return {'name':name, 'description':'Read synthetic remote data.', 'inputSchema':{
        'type':'object', 'properties':{'text':{'type':'string','maxLength':4}},
        'required':['text'], 'unevaluatedProperties':False}}


def test_unknown_constraints_defer_whole_external_schema_without_resolving_refs(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail('Schema inspection must not access the network')
    monkeypatch.setattr(socket, 'create_connection', forbidden)
    monkeypatch.setattr(socket, 'getaddrinfo', forbidden)
    raw={'type':'object', 'required':['text'], 'properties':{
        'text':{'type':'string','maxLength':4},
        'extra':{'$ref':'https://example.invalid/schema'}}, 'unevaluatedProperties':False}
    unknown=schema.validate_external(raw, {'text':'longer than four characters'})
    assert set(unknown) == {'$ref','unevaluatedProperties'}
    assert raw['properties']['extra']['$ref'] == 'https://example.invalid/schema'


def test_supported_external_schema_keeps_existing_validation():
    with pytest.raises(schema.SchemaViolation):
        schema.validate_external({'type':'object','required':['text']}, {})
    assert not schema.validate_external({'type':'object','required':['text']}, {'text':'ok'})


def test_internal_validation_does_not_use_external_fallback():
    with pytest.raises(InvalidRequest):
        daily_external_tools._validate_tool_arguments(external_tool()['inputSchema'],{'text':'too long'})


def test_unknown_constraints_do_not_allow_non_object_call_arguments():
    with pytest.raises(InvalidRequest,match='JSON 对象'):
        daily_external_tools._validate_tool_arguments(external_tool()['inputSchema'],['wrong shape'],external=True)


@pytest.mark.parametrize('keyword', ['$ref','$dynamicRef','if','then','else','dependentSchemas',
                                    'patternProperties','not','contains','prefixItems'])
def test_unknown_constraint_values_are_never_evaluated(keyword):
    raw={'type':'object',keyword:{'deliberately':'opaque'},'required':['missing']}
    assert schema.validate_external(raw,{}) == (keyword,)


@pytest.mark.parametrize('bad', [
    {'unknownRule':True, 'properties':[]},
    {'unknownRule':True, 'properties':{'x':{'pattern':'['}}},
])
def test_unknown_keyword_does_not_hide_malformed_known_structure(bad):
    with pytest.raises(schema.SchemaUnsupported):
        schema.validate_external(bad, {})


def test_fallback_visible_loadable_warned_and_queryable(client,settings,monkeypatch):
    persona,package=seed(client,settings,monkeypatch,[external_tool()])
    conv,ident=turn(client,settings,persona)
    built=daily_external_tools._load_toolset(settings,conv,ident,persona['id'])
    assert len(built.bindings) == 1 and not built.skipped
    assert built.warnings and built.warnings[0]['code'] == 'schema_validation_skipped'
    assert '跳过本地Schema校验' in built.guides
    binding=next(iter(built.bindings.values()))
    assert daily_toolset.registered_binding(built,package['id'],binding.tool_name).alias == binding.alias
    full=daily_toolset.describe_schema(settings,persona['id'],binding.alias)
    assert full['executable'] and full['validation_mode'] == 'remote'
    assert full['parameters'] == external_tool()['inputSchema']
    loaded=daily_toolset.describe_load(settings,persona['id'],package['id'])
    assert loaded['loaded'] == ['read_remote'] and loaded['warnings']
    listed=tool_packages.list_packages(settings,persona['id'])[0]
    assert not listed['restricted_tools'] and listed['validation_warnings']
    daily_external_tools._load_toolset(settings,conv,ident,persona['id'])
    conn=connect(settings.db_path)
    try:
        assert conn.execute("SELECT count(*) FROM daily_events WHERE turn_id=? AND type='daily.external_tool.warning'",(ident,)).fetchone()[0] == 1
    finally:
        conn.close()
    assert daily_distillation.latest_status(settings,conv)['tool_warnings']


@pytest.mark.parametrize('qualified',[False,True])
def test_native_and_qualified_calls_reach_remote_with_unknown_schema(client,settings,monkeypatch,qualified):
    persona,package=seed(client,settings,monkeypatch,[external_tool()])
    conv,ident=turn(client,settings,persona)
    built=daily_external_tools._load_toolset(settings,conv,ident,persona['id'])
    binding=next(iter(built.bindings.values()))
    calls=[]
    monkeypatch.setattr(tool_packages,'call_remote_tool',lambda endpoint,token,name,args:
                        (calls.append((name,args)) or {'ok':True}))
    args={'text':'longer than four characters'}
    call=_call('call_package_tool',{'package_id':package['id'],'tool_name':binding.tool_name,'arguments':args}) if qualified else _call(binding.alias,args)
    result=_body(daily_external_tools._run_external_tool(settings,persona['id'],conv,ident,call,toolset=built))
    assert result['ok'] is True and calls == [('read_remote',args)]
    conn=connect(settings.db_path)
    try:
        row=conn.execute('SELECT status,args_json FROM daily_tool_executions WHERE turn_id=?',(ident,)).fetchone()
        assert row['status'] == 'succeeded' and json.loads(row['args_json']) == args
    finally:
        conn.close()


def test_authority_is_rechecked_even_when_validation_is_skipped(client,settings,monkeypatch):
    persona,package=seed(client,settings,monkeypatch,[external_tool()])
    conv,ident=turn(client,settings,persona)
    built=daily_toolset.build_toolset(settings,persona['id'])
    binding=next(iter(built.bindings.values()))
    conn=connect(settings.db_path)
    try:
        with tx(conn):
            conn.execute("UPDATE daily_tool_grants SET revoked_at='2026-11-17T00:00:00Z' WHERE persona_id=?",(persona['id'],))
    finally:
        conn.close()
    monkeypatch.setattr(tool_packages,'call_remote_tool',lambda *args,**kwargs:pytest.fail('Revoked tool executed'))
    result=_body(daily_external_tools._run_external_tool(settings,persona['id'],conv,ident,
                 _call(binding.alias,{'text':'anything'}),toolset=built))
    assert result['ok'] is False


def test_parameter_size_limit_still_applies(client,settings,monkeypatch):
    persona,package=seed(client,settings,monkeypatch,[external_tool()])
    monkeypatch.setattr(tool_packages,'call_remote_tool',lambda *args,**kwargs:pytest.fail('Oversize call executed'))
    with pytest.raises(InvalidRequest,match='64 KB'):
        tool_packages.call_tool(settings,persona['id'],package['id'],'read_remote',{'text':'x'*65_536},'unused')


def test_fallback_keeps_existing_destructive_confirmation(client,settings,monkeypatch):
    persona,package=seed(client,settings,monkeypatch,[external_tool('delete_post')])
    conv=client.post('/api/daily/conversations',json={'persona_id':persona['id']}).json()['id']
    assert client.put('/api/daily/model-profiles/assistant_primary',json={
        'base_url':'https://provider.invalid/v1','model':'synthetic-fallback',
        'api_key':'test','max_input_tokens':200000}).status_code == 200
    def model(profile,messages,tools=None):
        return {'content':'','tool_calls':[_call('delete_post',{'text':'longer than four'})]}
    async def no_recall(*args,**kwargs):
        return {'context':'','injected':[],'reserved':[],'scores':{},'engine':'v2'}
    monkeypatch.setattr(daily_model_io,'_request_model',model)
    monkeypatch.setattr(daily_recall_engine,'prepare',no_recall)
    monkeypatch.setattr(tool_packages,'call_remote_tool',lambda *args,**kwargs:pytest.fail('Unconfirmed deletion executed'))
    response=client.post(f'/api/daily/conversations/{conv}/turns',
        json={'content':'删除测试帖','idempotency_key':'fallback-confirmation-0001'})
    assert response.status_code == 200, response.text
    conn=connect(settings.db_path)
    try:
        assert conn.execute('SELECT status FROM daily_tool_approvals WHERE turn_id=?',
            (response.json()['turn']['id'],)).fetchone()[0] == 'pending'
        assert conn.execute('SELECT count(*) FROM daily_tool_executions').fetchone()[0] == 0
    finally:
        conn.close()
