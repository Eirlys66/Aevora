"""Reasoning effort survives reloads and is resolved independently for every turn."""
import sys
import pytest
from test_workspace_codex import config, bridge, TASK, FAKE, start, wait
from test_workspace_codex_followup import eventually, running, stop
from codex_bridge.catalog import reasoning_options
from codex_bridge.protocol import Rpc
from codex_bridge.server import Bridge
from codex_bridge.store import Store


def ready(bridge):
    return eventually(lambda:bridge.dispatch({'op':'inspect'}),lambda r:r['account_state']=='connected')


def select(bridge, effort, model=''):
    return bridge.dispatch({'op':'select_effort','model':model,'effort':effort})


def test_catalog_efforts_and_selection_are_model_bound(bridge):
    info=ready(bridge)
    assert info['selected_effort']==''
    assert info['models'][0]['default_reasoning_effort']=='medium'
    assert info['models'][0]['reasoning_efforts']==['low','medium','high','ultra']
    select(bridge,'ultra')
    with pytest.raises(ValueError,match='不支持'):select(bridge,'made-up')
    with pytest.raises(ValueError,match='无效'):select(bridge,[])
    bridge.dispatch({'op':'select_model','model':'qa-b'})
    assert bridge.dispatch({'op':'inspect'})['selected_effort']==''
    with pytest.raises(ValueError,match='已改变'):select(bridge,'high')
    with pytest.raises(ValueError,match='不支持'):select(bridge,'ultra','qa-b')
    assert select(bridge,'high','qa-b')['selected_effort']=='high'
    bridge.dispatch({'op':'select_model','model':'qa-b'})
    assert Store(bridge.config.state/'control').option('effort')=='high'


def test_running_effort_is_snapshot_and_idempotent_replay_keeps_original(bridge):
    ready(bridge);select(bridge,'high')
    ident=start(bridge,'slow',key='effort-turn-key')['run_id']
    row=running(bridge,ident)
    assert row['effort']==row['actual_effort']=='high'
    select(bridge,'low')
    assert start(bridge,'slow',key='effort-turn-key')=={'run_id':ident,'created':False}
    assert bridge.store.detail(TASK,ident)['actual_effort']=='high'
    stop(bridge,ident)
    row=wait(bridge,start(bridge)['run_id'])
    assert row['effort']==row['actual_effort']=='low'
    assert Store(bridge.config.state/'control').detail(TASK,ident)['actual_effort']=='high'


def test_resume_model_default_clears_previous_explicit_effort(bridge):
    ready(bridge);select(bridge,'high')
    assert wait(bridge,start(bridge)['run_id'])['actual_effort']=='high'
    select(bridge,'')
    row=wait(bridge,start(bridge)['run_id'])
    assert row['effort']=='' and row['actual_effort']=='medium'
    bridge.dispatch({'op':'select_model','model':'qa-b'})
    row=wait(bridge,start(bridge)['run_id'])
    assert row['effort']=='' and row['actual_effort']=='low'


def test_v2_private_history_controls_and_options_are_preserved(config):
    root=config.state/'control';store=Store(root)
    store.bind(TASK,'retained-thread');store.set_option('model','qa-a')
    store.reserve(TASK,'old-key','retained message','old','qa-a')
    store.update('old',status='running',turn='retained-turn')
    control=store.control(TASK,'old','control-key','retained control')
    store.update('old',status='completed')
    with store.db() as db:
        db.execute('ALTER TABLE runs DROP COLUMN effort')
        db.execute('ALTER TABLE runs DROP COLUMN actual_effort')
        db.execute('PRAGMA user_version=2')
    upgraded=Store(root);row=upgraded.detail(TASK,'old')
    assert row['content']=='retained message' and row['effort']==row['actual_effort']==''
    assert row['controls'][0]['id']==control['id']
    assert upgraded.session(TASK)=='retained-thread' and upgraded.option('model')=='qa-a'
    assert Store(root).detail(TASK,'old')==row


@pytest.mark.parametrize('metadata',[
    {},
    {'defaultReasoningEffort':'high','supportedReasoningEfforts':[]},
    {'defaultReasoningEffort':'secret','supportedReasoningEfforts':[{'reasoningEffort':'bad value'}]},
])
def test_missing_or_invalid_catalog_never_invents_options(metadata):
    assert reasoning_options(metadata)=={'reasoning_efforts':[],'default_reasoning_effort':''}


@pytest.mark.parametrize('mode',['missing','removed','mismatch'])
def test_cli_capability_changes_do_not_silently_apply_another_effort(config,tmp_path,mode):
    source=FAKE
    if mode=='missing':
        source=source.replace("'supportedReasoningEfforts':[{'reasoningEffort':v} for v in ['low','medium','high','ultra']]", "'supportedReasoningEfforts':[]")
    if mode=='removed':
        source=source.replace("['low','medium','high','ultra']", "['low','medium']")
    if mode=='mismatch':
        source=source.replace("'reasoningEffort':configured_effort", "'reasoningEffort':'low'")
    script=tmp_path/'effort_agent.py';script.write_text(source)
    value=Bridge(config,lambda argv,env:Rpc([sys.executable,'-u',str(script)],{'PATH':'/usr/bin:/bin'}))
    try:
        if mode!='missing':value.store.set_option('effort','high')
        row=wait(value,start(value)['run_id'])
        if mode=='missing':
            assert row['status']=='completed' and row['actual_effort']==''
        else:
            assert row['status']=='failed' and row['actual_effort']=='' and not row['turn']
    finally:value.shutdown()
