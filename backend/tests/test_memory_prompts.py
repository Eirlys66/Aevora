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
    assert len(items)==11 and 'worldbook' not in items
    assert all(item['previous'] is None for item in items.values())
    assert '未接入自动调度' in items['core_residency']['availability']
    assert conn.execute('SELECT count(*) FROM daily_memory_prompts').fetchone()[0] == 0
    assert conn.total_changes == before
    conn.close()


def test_save_keeps_only_two_slots_and_one_way_rollback(client, settings):
    a=listing(client)['distill']
    b=save(client,'distill','版本B：保留具体决定。',previous=a)
    assert b['previous']['body']==a['body']
    c=save(client,'distill','版本C：保留重要的纠正。',previous=b,request='save-request-0002')
    assert c['previous']['body']==b['body']
    result=client.post(PATH+'/distill/rollback',json={'expected_revision':c['revision'],'request_id':'rollback-request-001'})
    assert result.status_code==200
    restored=result.json()
    assert restored['body']==b['body'] and restored['previous'] is None
    assert restored['revision'] not in {a['revision'],b['revision'],c['revision']}
    assert client.post(PATH+'/distill/rollback',json={'expected_revision':restored['revision'],'request_id':'rollback-request-002'}).status_code==409
    d=save(client,'distill','版本D',previous=restored,request='save-request-0003')
    assert d['previous']['body']==b['body']
    conn=connect(settings.db_path)
    assert conn.execute('SELECT count(*) FROM daily_memory_prompts').fetchone()[0]==1
    row=dict(conn.execute('SELECT * FROM daily_memory_prompts').fetchone());conn.close()
    assert a['body'] not in row.values() and c['body'] not in row.values()


def test_lost_responses_retry_without_repeating_save_or_rollback(client):
    a=listing(client)['material_judge'];b=save(client,'material_judge','请仔细分拣。',previous=a)
    assert save(client,'material_judge','请仔细分拣。',previous=a)==b
    payload={'expected_revision':b['revision'],'request_id':'rollback-request-001'}
    result=client.post(PATH+'/material_judge/rollback',json=payload)
    assert result.status_code==200
    assert client.post(PATH+'/material_judge/rollback',json=payload).json()==result.json()
    assert client.put(PATH+'/material_judge',json={**payload,'body':'另一份修改'}).status_code==409


def test_noop_does_not_consume_previous_or_create_a_row(client,settings):
    a=listing(client)['topic_create'];assert save(client,'topic_create',a['body'],previous=a)==a
    conn=connect(settings.db_path);assert conn.execute('SELECT count(*) FROM daily_memory_prompts').fetchone()[0]==0;conn.close()
    b=save(client,'topic_create','摘要新要求。',previous=a)
    assert save(client,'topic_create',b['body'],previous=b,request='no-op-request-0001')==b


@pytest.mark.parametrize('payload',[{'body':'   '},{'body':'x'*16001},{'body':'正常正文','fixed':'改JSON'}, {'body':'正常正文','persona_id':'other'}])
def test_rejects_empty_oversize_and_protocol_or_persona_fields(client,payload):
    a=listing(client)['distill']
    response=client.put(PATH+'/distill',json={'expected_revision':a['revision'],'request_id':'invalid-request-001',**payload})
    assert response.status_code in {400,422}
    assert listing(client)['distill']==a


def test_auth_and_unknown_prompt_cannot_modify_worldbook(client):
    assert client.get(PATH,headers={'Authorization':''}).status_code==401
    a=listing(client)['distill']
    assert client.put(PATH+'/distill',headers={'Authorization':''},json={'body':'new','expected_revision':a['revision'],'request_id':'unauth-request-01'}).status_code==401
    assert client.put(PATH+'/worldbook',json={'body':'new','expected_revision':'none','request_id':'unknown-request-01'}).status_code==404


def test_two_editors_cannot_silently_overwrite(client,settings):
    a=listing(client)['topic_update'];barrier=Barrier(2)
    def edit(number):
        barrier.wait()
        try:
            return prompts.change(settings,'topic_update',expected_revision=a['revision'],request_id=f'concurrent-{number}',body=f'编辑者{number}')
        except Conflict:
            return None
    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes=list(pool.map(edit,[1,2]))
    assert sum(o is not None for o in outcomes)==1
    current=listing(client)['topic_update']
    assert current['previous']['body']==a['body']


def test_request_snapshot_stable_but_next_call_reads_new_global_prose(client,settings):
    a=listing(client)['distill']
    with prompts.scope(settings,'distill'):
        old=prompts.current('distill',address='小明')
        b=save(client,'distill','先写决定，再写依据。',previous=a)
        assert prompts.current('distill',address='小明')==old
        with ThreadPoolExecutor(max_workers=1) as pool:
            assert pool.submit(lambda:prompts.load(settings,'distill').render(address='小明')).result().startswith(b['body'])
    with prompts.scope(settings,'distill'):
        assert prompts.current('distill',address='小明').startswith(b['body'])
    # Custom text is never interpreted as Python, format expressions or HTML.
    text='literal {json} {{not_a_variable}} <script>example</script>'
    save(client,'distill',text,previous=b,request='literal-request-001')
    assert prompts.load(settings,'distill').render(address='小明').startswith(text)


def test_commit_failure_preserves_both_slots(client,settings,monkeypatch):
    a=listing(client)['distill'];b=save(client,'distill','保留重点。',previous=a)
    from contextlib import contextmanager
    real=prompts.tx
    @contextmanager
    def fail(conn):
        with real(conn):
            yield
            raise RuntimeError('injected commit failure')
    monkeypatch.setattr(prompts,'tx',fail)
    with pytest.raises(RuntimeError):
        prompts.change(settings,'distill',expected_revision=b['revision'],request_id='failure-request-01',body='不得留下的改动')
    assert listing(client)['distill']==b


def test_builtin_assembled_prompts_match_previous_source_hashes():
    # Frozen from be68537, before extracting any prose. Placeholders replace only dynamic values.
    expected = {
  "distill": "29516e57561c45e25aa895be36418515626997f8b69b60444c34946c9a2f5984",
  "material_judge": "e06fa627e05cc3f11572f0039c015fd57aa21dd875a3f4800ef3a116525cbd9c",
  "topic_create": "fa728e524092f31e697e65e76860035ef1348dee274d8911d347cb1a168aef48",
  "topic_coverage": "a2a9ad1d686f5915c19e032556fb5ee2562fbf9d7559e55fc3b6313afbb8911a",
  "topic_update": "d82019d82957865280cf3ed76d0770979f82bd1306d531d4f12dfd20e2b82788",
  "reflection": "e90f4f8f88aab23b549f8fd1674e5ea83381fa1d3104fe86fd04618ced91202e",
  "cognition_plan": "dc7f016a7ee6afa89e395187698d08903dd4c1866125be456274ad262ca88e76",
  "cognition_body": "1028e0a8c71717c905b7c7470ccd0706a7dd13e8f5f82981765f581ada6b4e31",
  "core_residency": "25907ab5db60315c6beb55efb71751e1da7e0430129096cddb99d0f7fc0cd6c8",
  "image_description": "b254401b04f7bce847713be92b486e08a0fadf3b0db58facaae3156e9f2dc49d",
  "recall_rank": "c66a5cb286c1a682c3486508a2aafaa11a97d49385422153784eddd3081d81b2"
}
    for key,digest in expected.items():
        assert hashlib.sha256(prompts.builtin(key).render().encode()).hexdigest()==digest,key


def test_each_stage_has_an_independent_previous_version(client):
    before=listing(client)
    a=save(client,'distill','蒸馏要求。')
    b=save(client,'topic_create','主题要求。',request='other-stage-request')
    after=listing(client)
    assert after['distill']==a
    assert b['previous']['body']==before['topic_create']['body']
    assert all(after[k]==v for k,v in before.items() if k not in {'distill','topic_create'})


def test_updated_prompt_is_visible_in_another_process(client,settings):
    import os,subprocess,sys
    from pathlib import Path
    save(client,'distill','跨进程即时读取的要求。')
    result=subprocess.run([sys.executable,'-c',
        "from pathlib import Path;from types import SimpleNamespace;from app.services.memory_prompts import load;import sys;print(load(SimpleNamespace(db_path=Path(sys.argv[1])), 'distill').body)",str(settings.db_path)],
        env={**os.environ,'PYTHONPATH':str(Path(__file__).resolve().parents[1])},capture_output=True,text=True,check=True)
    assert result.stdout.strip()=='跨进程即时读取的要求。'


def test_actual_distill_budget_uses_the_same_custom_snapshot(client,settings):
    from app.services import daily_distillation as dd
    messages=[{'kind':'user','content':'今天确认了安排。','tokens':10}]
    before=dd._request_tokens(messages,'你')
    save(client,'distill','请保留关键决定。'*1500)
    with prompts.scope(settings,'distill'):
        assert dd._request_tokens(messages,'你')>before
        with pytest.raises(dd.DistillationScopeTooLarge):
            dd._distill_with_model(lambda *a:pytest.fail('超量请求不能送出'),{'max_input_tokens':12000},messages)


def test_auxiliary_capacity_check_includes_prose_without_changing_messages():
    from app.errors import ServiceUnavailable
    messages=[{'role':'system','content':'a'*10000},{'role':'user','content':'data'}]
    with pytest.raises(ServiceUnavailable):prompts.check_capacity({'max_input_tokens':1500},messages)
    assert messages[1]['content']=='data'
