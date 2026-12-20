"""Edited prose reaches real services, with synthetic models and real isolated storage.

Reuse established lifecycle scenarios, wrapping only the model transport to inspect
what the application actually sends, rather than testing a parallel mock assembler.
"""
import importlib
from functools import wraps
import pytest

from app.services import memory_prompts as prompts

CASES = [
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
            applies = not (key=='cognition_plan' and '把下面这些认知条目' in str(content)) and not (key=='cognition_body' and '把下面这些认知条目' not in str(content))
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
