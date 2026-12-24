"""Two-slot memory prose, next-call visibility, owner-only API and atomic edits."""
import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from app.db import connect
from app.errors import Conflict
from app.services import memory_prompts as prompts

PATH = '/api/daily/memory-prompts'


def listing(client):
    result = client.get(PATH)
    assert result.status_code == 200, result.text
    return {i['key']: i for i in result.json()['items']}


def save(client, key, body, *, previous=None, request='save-request-0001'):
    old = previous or listing(client)[key]
    result = client.put(f'{PATH}/{key}', json={'body':body,'expected_revision':old['revision'],'request_id':request})
    assert result.status_code == 200, result.text
    return result.json()


def test_listing_is_global_read_only_and_excludes_worldbook(client, settings):
    conn=connect(settings.db_path)
    assert conn.execute('SELECT count(*) FROM daily_memory_prompts').fetchone()[0] == 0
    before=conn.total_changes
    items=listing(client)
    assert len(items)==16 and 'worldbook' not in items
    assert {'cognition_introspect_screen','cognition_introspect_wake'} <= items.keys()
    assert {'user_profile_rules','user_profile_message','user_profile_digest'} <= items.keys()
    assert all(item['previous'] is None for item in items.values())
    assert '聊天时按条件复核' in items['core_residency']['availability']
    assert conn.execute('SELECT count(*) FROM daily_memory_prompts').fetchone()[0] == 0
    assert conn.total_changes == before
    conn.close()


def test_save_keeps_only_two_slots_and_one_way_rollback(client, settings):
    a=listing(client)['distill_atomic']
    b=save(client,'distill_atomic','版本B：保留具体决定。',previous=a)
    assert b['previous']['body']==a['body']
    c=save(client,'distill_atomic','版本C：保留重要的纠正。',previous=b,request='save-request-0002')
    assert c['previous']['body']==b['body']
    result=client.post(PATH+'/distill_atomic/rollback',json={'expected_revision':c['revision'],'request_id':'rollback-request-001'})
    assert result.status_code==200
    restored=result.json()
    assert restored['body']==b['body'] and restored['previous'] is None
    assert restored['revision'] not in {a['revision'],b['revision'],c['revision']}
    assert client.post(PATH+'/distill_atomic/rollback',json={'expected_revision':restored['revision'],'request_id':'rollback-request-002'}).status_code==409
    d=save(client,'distill_atomic','版本D',previous=restored,request='save-request-0003')
    assert d['previous']['body']==b['body']
    conn=connect(settings.db_path)
    assert conn.execute('SELECT count(*) FROM daily_memory_prompts').fetchone()[0]==1
    row=dict(conn.execute('SELECT * FROM daily_memory_prompts').fetchone());conn.close()
    assert a['body'] not in row.values() and c['body'] not in row.values()


def test_lost_responses_retry_without_repeating_save_or_rollback(client):
    a=listing(client)['nightly_plan'];b=save(client,'nightly_plan','请仔细分拣。',previous=a)
    assert save(client,'nightly_plan','请仔细分拣。',previous=a)==b
    payload={'expected_revision':b['revision'],'request_id':'rollback-request-001'}
    result=client.post(PATH+'/nightly_plan/rollback',json=payload)
    assert result.status_code==200
    assert client.post(PATH+'/nightly_plan/rollback',json=payload).json()==result.json()
    assert client.put(PATH+'/nightly_plan',json={**payload,'body':'另一份修改'}).status_code==409


def test_noop_does_not_consume_previous_or_create_a_row(client,settings):
    a=listing(client)['nightly_digest'];assert save(client,'nightly_digest',a['body'],previous=a)==a
    conn=connect(settings.db_path);assert conn.execute('SELECT count(*) FROM daily_memory_prompts').fetchone()[0]==0;conn.close()
    b=save(client,'nightly_digest','摘要新要求。',previous=a)
    assert save(client,'nightly_digest',b['body'],previous=b,request='no-op-request-0001')==b


@pytest.mark.parametrize('payload',[{'body':'   '},{'body':'x'*16001},{'body':'正常正文','fixed':'改JSON'}, {'body':'正常正文','persona_id':'other'}])
def test_rejects_empty_oversize_and_protocol_or_persona_fields(client,payload):
    a=listing(client)['distill_atomic']
    response=client.put(PATH+'/distill_atomic',json={'expected_revision':a['revision'],'request_id':'invalid-request-001',**payload})
    assert response.status_code in {400,422}
    assert listing(client)['distill_atomic']==a


def test_auth_and_unknown_prompt_cannot_modify_worldbook(client):
    assert client.get(PATH,headers={'Authorization':''}).status_code==401
    a=listing(client)['distill_atomic']
    assert client.put(PATH+'/distill_atomic',headers={'Authorization':''},json={'body':'new','expected_revision':a['revision'],'request_id':'unauth-request-01'}).status_code==401
    assert client.put(PATH+'/worldbook',json={'body':'new','expected_revision':'none','request_id':'unknown-request-01'}).status_code==404


def test_two_editors_cannot_silently_overwrite(client,settings):
    a=listing(client)['nightly_coverage'];barrier=Barrier(2)
    def edit(number):
        barrier.wait()
        try:
            return prompts.change(settings,'nightly_coverage',expected_revision=a['revision'],request_id=f'concurrent-{number}',body=f'编辑者{number}')
        except Conflict:
            return None
    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes=list(pool.map(edit,[1,2]))
    assert sum(o is not None for o in outcomes)==1
    current=listing(client)['nightly_coverage']
    assert current['previous']['body']==a['body']


def test_request_snapshot_stable_but_next_call_reads_new_global_prose(client,settings):
    a=listing(client)['distill_atomic']
    with prompts.scope(settings,'distill_atomic'):
        old=prompts.current('distill_atomic',address='小明')
        b=save(client,'distill_atomic','先写决定，再写依据。',previous=a)
        assert prompts.current('distill_atomic',address='小明')==old
        with ThreadPoolExecutor(max_workers=1) as pool:
            assert pool.submit(lambda:prompts.load(settings,'distill_atomic').render(address='小明')).result().startswith(b['body'])
    with prompts.scope(settings,'distill_atomic'):
        assert prompts.current('distill_atomic',address='小明').startswith(b['body'])
    # Custom text is never interpreted as Python, format expressions or HTML.
    text='literal {json} {{not_a_variable}} <script>example</script>'
    save(client,'distill_atomic',text,previous=b,request='literal-request-001')
    assert prompts.load(settings,'distill_atomic').render(address='小明').startswith(text)


def test_distill_atomic_fixed_contract_excludes_tools_even_for_custom_and_rolled_back_prose(client, settings):
    original = listing(client)['distill_atomic']
    assert 'tool_records' not in original['fixed']
    assert 'media_notes' in original['fixed']
    assert '工具执行记录' not in original['description']
    edited = save(client, 'distill_atomic', '保留我自定的写作风格。', previous=original)
    with prompts.scope(settings, 'distill_atomic'):
        rendered = prompts.current('distill_atomic', address='小明')
    assert rendered.startswith(edited['body'])
    assert 'tool_records' not in rendered and 'media_notes' in rendered
    response = client.post(PATH + '/distill_atomic/rollback', json={
        'expected_revision': edited['revision'], 'request_id': 'rollback-tool-free-0001'})
    assert response.status_code == 200
    assert response.json()['body'] == original['body']
    assert 'tool_records' not in prompts.load(settings, 'distill_atomic').render(address='小明')


def test_commit_failure_preserves_both_slots(client,settings,monkeypatch):
    a=listing(client)['distill_atomic'];b=save(client,'distill_atomic','保留重点。',previous=a)
    from contextlib import contextmanager
    real=prompts.tx
    @contextmanager
    def fail(conn):
        with real(conn):
            yield
            raise RuntimeError('injected commit failure')
    monkeypatch.setattr(prompts,'tx',fail)
    with pytest.raises(RuntimeError):
        prompts.change(settings,'distill_atomic',expected_revision=b['revision'],request_id='failure-request-01',body='不得留下的改动')
    assert listing(client)['distill_atomic']==b


def test_builtin_assembled_prompts_match_approved_source_hashes():
    # Other stages retain be68537's hashes. The distill fixed contract was
    # intentionally updated on 2026-11-18 to remove tool-record input guidance.
    # The recall_rank body was intentionally reworded on 2026-12-15 to name
    # topic-digest paragraphs and adjacent atomic memories instead of batch
    # T1 digests; nightly_digest narrative guidance is intentionally not
    # hash-pinned (body evolves with writing-guidance proposals).
    expected = {
  "reflection": "e90f4f8f88aab23b549f8fd1674e5ea83381fa1d3104fe86fd04618ced91202e",
  "cognition_plan": "dc7f016a7ee6afa89e395187698d08903dd4c1866125be456274ad262ca88e76",
  "cognition_body": "1028e0a8c71717c905b7c7470ccd0706a7dd13e8f5f82981765f581ada6b4e31",
  "core_residency": "25907ab5db60315c6beb55efb71751e1da7e0430129096cddb99d0f7fc0cd6c8",
  "image_description": "b254401b04f7bce847713be92b486e08a0fadf3b0db58facaae3156e9f2dc49d",
  "recall_rank": "2566105e91323718c8be7104124b23e578921e37e1fe18cc2d21f594885941df"
}
    for key,digest in expected.items():
        assert hashlib.sha256(prompts.builtin(key).render().encode()).hexdigest()==digest,key


def test_each_stage_has_an_independent_previous_version(client):
    before=listing(client)
    a=save(client,'distill_atomic','蒸馏要求。')
    b=save(client,'nightly_digest','主题要求。',request='other-stage-request')
    after=listing(client)
    assert after['distill_atomic']==a
    assert b['previous']['body']==before['nightly_digest']['body']
    assert all(after[k]==v for k,v in before.items() if k not in {'distill_atomic','nightly_digest'})


def test_updated_prompt_is_visible_in_another_process(client,settings):
    import os,subprocess,sys
    from pathlib import Path
    save(client,'distill_atomic','跨进程即时读取的要求。')
    result=subprocess.run([sys.executable,'-c',
        "from pathlib import Path;from types import SimpleNamespace;from app.services.memory_prompts import load;import sys;print(load(SimpleNamespace(db_path=Path(sys.argv[1])), 'distill_atomic').body)",str(settings.db_path)],
        env={**os.environ,'PYTHONPATH':str(Path(__file__).resolve().parents[1])},capture_output=True,text=True,check=True)
    assert result.stdout.strip()=='跨进程即时读取的要求。'


def test_actual_distill_budget_uses_the_same_custom_snapshot(client, settings):
    from app.services import daily_distillation as dd
    from test_daily_atomic_distillation import _setup_conv_with_turns
    persona, conversation = _setup_conv_with_turns(client, settings, [('今天确认了安排。','我记下了。')])
    messages=[{'kind':'user','message_id':'umsg_1','content':'今天确认了安排。','tokens':10}]
    before=dd._request_tokens(messages,'你')
    save(client,'distill_atomic','请保留关键决定。'*1500)
    with prompts.scope(settings,'distill_atomic'):
        context=dd._atomic_prompt_context(settings,persona,'你')
        assert dd._request_tokens(messages,'你',system_prompt=context[0]) > before
        with pytest.raises(dd.DistillationScopeTooLarge):
            dd._distill_atomic_with_model(settings,persona,lambda *a:pytest.fail('超量请求不能送出'),
                {'max_input_tokens':12000},messages,prompt_context=context)


def test_auxiliary_capacity_check_includes_prose_without_changing_messages():
    from app.errors import ServiceUnavailable
    messages=[{'role':'system','content':'a'*10000},{'role':'user','content':'data'}]
    with pytest.raises(ServiceUnavailable):prompts.check_capacity({'max_input_tokens':1500},messages)
    assert messages[1]['content']=='data'


@pytest.mark.parametrize('key,contract', [
    ('distill_atomic', 'local_time'),
    ('nightly_plan', 'atomic_ids 必须非空'),
    ('nightly_digest', '新摘要必须至少引用一条'),
])
def test_new_fixed_contracts_preserve_custom_prose_and_previous_slot(client, settings, key, contract):
    original = listing(client)[key]
    saved = save(client, key, '保留用户当前的写作要求。', previous=original)
    assert contract in prompts.load(settings, key).render()
    assert prompts.load(settings, key).body == saved['body']
    current = listing(client)[key]
    assert current['previous']['body'] == original['body']
    assert current['revision'] == saved['revision']


def test_builtin_distill_atomic_has_no_empty_placeholder_and_saved_bodies_still_substitute():
    # 内置正文不再携带恒空的 custom_writing_rules 占位符；已保存正文里的占位符
    # 仍按调用方传入的空串替换，旧保存值不受影响。
    rendered = prompts.builtin('distill_atomic').render(
        address='你', domains_section='', recent_section='', custom_writing_rules='')
    assert '{{custom_writing_rules}}' not in rendered
    assert not rendered.endswith('\n')
    saved = prompts.Snapshot('distill_atomic', '要求一。\n{{custom_writing_rules}}\n要求二。', 'rev-saved')
    fixed = prompts.spec('distill_atomic')['fixed']
    assert saved.render(address='你', domains_section='', recent_section='',
                        custom_writing_rules='') == ('要求一。\n\n要求二。' + fixed
        ).replace('{{domains_section}}', '').replace('{{recent_section}}', '')


def test_stale_builtin_revision_conflicts_then_refresh_shows_new_builtin(client):
    # 内置正文哈希变化后，持有旧内置修订号的页面保存会冲突（409），
    # 重新读取得到新内置正文；不覆盖任何用户修改。
    result = client.put(f'{PATH}/distill_atomic', json={
        'body': '旧页面残留草稿。', 'expected_revision': 'builtin-' + '0' * 64,
        'request_id': 'stale-builtin-request-0001'})
    assert result.status_code == 409
    items = listing(client)
    item = items['distill_atomic']
    assert item['revision'].startswith('builtin-')
    assert '{{custom_writing_rules}}' not in item['body']
    assert '聊天时按条件复核' in items['core_residency']['availability']
    assert items['nightly_digest']['description'] == '根据已有主题和本批材料更新叙述并核对引用。'
