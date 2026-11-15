"""Edited prose reaches real services, with synthetic models and real isolated storage.

Reuse established lifecycle scenarios, wrapping only the model transport to inspect
what the application actually sends, rather than testing a parallel mock assembler.
"""
import importlib
from functools import wraps
import pytest

from app.services import memory_prompts as prompts

CASES = [
    ('distill','test_daily_distillation','test_full_context_lifecycle_count_fallback_and_token_tail','daily_distillation','_distill_with_model',0),
    ('material_judge','test_topic_digests','test_create_publishes_exactly_one_digest_and_promotes','daily_materials','run_judge_batch',None),
    ('topic_create','test_topic_digests','test_create_publishes_exactly_one_digest_and_promotes','daily_topic_digests','run_synthesis',None),
    ('topic_coverage','test_topic_coverage','test_rescan_does_not_ask_the_model_again','daily_topic_coverage','check_coverage',None),
    ('topic_update','test_topic_synthesis','test_update_writes_a_new_revision_and_keeps_the_old_one','daily_topic_synthesis','run_update_synthesis',None),
    ('reflection','test_reflection_review','test_new_decision_creates_reflection_entry','daily_reflection_review','run_review','module'),
    ('cognition_plan','test_cognition_review','test_planner_plans_once_and_fills_merge_body','daily_cognition_planner','plan_batch','module'),
    ('cognition_body','test_cognition_review','test_planner_plans_once_and_fills_merge_body','daily_cognition_planner','plan_batch','module'),
    ('core_residency','test_daily_core_memories','test_residency_review_batches_only_new_overflow_candidates','daily_core_memories','review_if_due',3),
    ('image_description','test_daily_media','test_extract_description_idempotent_and_failed_path','daily_assets','extract_image_description',2),
    ('recall_rank','test_recall_rank','test_rerank_success_with_redundant','daily_recall_rank','rerank',0),
]

@pytest.mark.parametrize('key,module_name,scenario,service_name,entry,position',CASES,ids=[c[0] for c in CASES])
def test_edited_prose_reaches_actual_model_call(client,settings,monkeypatch,key,module_name,scenario,service_name,entry,position):
    marker=f'\n核验标记：{key}，请保留事实依据。\n'
    old=prompts.load(settings,key)
    prompts.change(settings,key,expected_revision=old.revision,request_id='integration-request',body=old.body+marker)
    service=importlib.import_module('app.services.'+service_name)
    real_entry=getattr(service,entry)
    seen=[]
    def watch(request):
        @wraps(request)
        def wrapped(profile,messages,*a,**kw):
            content=messages[0]['content']
            if key=='image_description':content=content[0]['text']
            applies = not (key=='cognition_plan' and str(content).startswith('把下面这些认知条目')) and not (key=='cognition_body' and not str(content).startswith('把下面这些认知条目'))
            if applies:
                assert marker in content,(key,content)
                seen.append(content)
            return request(profile,messages,*a,**kw)
        return wrapped
    def invoke(args,kwargs):
        args=list(args);kwargs=dict(kwargs)
        if position=='module':
            request=service._request
            service._request=watch(request)
            try:return real_entry(*args,**kwargs)
            finally:service._request=request
        if position is None:
            request=kwargs.get('request_model')
            assert request is not None,'Scenario must supply its synthetic model'
            kwargs['request_model']=watch(request)
        elif 'request_model' in kwargs:
            kwargs['request_model']=watch(kwargs['request_model'])
        else:
            args[position]=watch(args[position])
        return real_entry(*args,**kwargs)
    if key=='recall_rank':
        async def wrapped(*args,**kwargs):return await invoke(args,kwargs)
    else:
        def wrapped(*args,**kwargs):return invoke(args,kwargs)
    monkeypatch.setattr(service,entry,wrapped)
    case=getattr(importlib.import_module(module_name),scenario)
    available={'client':client,'settings':settings,'monkeypatch':monkeypatch}
    import inspect
    case(**{name:available[name] for name in inspect.signature(case).parameters})
    assert seen,'Actual model call was not exercised'


def test_edit_during_distillation_retry_keeps_request_then_next_batch_uses_new_prose(client,settings):
    import json
    from app.services import daily_distillation as dd
    from test_topic_digests import _persona,_conversation,_seed_turns,_configure
    _configure(client,'memory_processing')
    p=_persona(client);one=_conversation(client,p['id']);two=_conversation(client,p['id'])
    _seed_turns(settings,one['id'],4);_seed_turns(settings,two['id'],4)
    from app.db import connect
    conn=connect(settings.db_path)
    conn.execute("UPDATE daily_conversations SET distill_mode='manual' WHERE id IN (?,?)",(one['id'],two['id']));conn.close()
    original=prompts.load(settings,'distill');seen=[]
    def fake(profile,messages):
        seen.append(messages[0]['content'])
        if len(seen)==1:
            prompts.change(settings,'distill',expected_revision=original.revision,request_id='change-while-calling',body='新版：先记录纠正，再记录决定。')
            raise OSError('transient synthetic upstream failure')
        return {'content':json.dumps({'title':'整理','content':'我记录了实际安排。'},ensure_ascii=False)}
    first=dd.run_distillation(settings,one['id'],request_model=fake,intent='manual')
    assert seen[0]==seen[1] and not seen[1].startswith('新版：')
    dd.run_distillation(settings,two['id'],request_model=fake,intent='manual')
    assert seen[2].startswith('新版：')
    from app.db import connect
    conn=connect(settings.db_path)
    assert conn.execute('select count(*) from daily_distillations where status=\'succeeded\'').fetchone()[0]==2
    conn.close()
