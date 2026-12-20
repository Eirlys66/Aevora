"""Start once, observe repeatedly. No subscriber can dispatch a model/tool."""
import asyncio
import json
from fastapi import APIRouter, Depends, Query, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import StreamingResponse
from ..config import Settings
from ..schemas import DailyTurnCreate, DailyMessageRef, DailyMessageAction
from ..services import daily_chat_stream as chat
from .deps import settings_dep

router=APIRouter(prefix='/daily',tags=['daily'])


@router.get('/conversations/{conversation_id}/turns/{turn_id}/presentation')
def presentation(conversation_id:str,turn_id:str,attempt_id:str=Query(...),
                 after:int=Query(0,ge=0),settings:Settings=Depends(settings_dep)):
    from ..services import daily_chat_display
    return daily_chat_display.read(settings,conversation_id,turn_id,attempt_id,after=after)


@router.get('/conversations/{conversation_id}/turns/{turn_id}/presentation/{segment_id}')
def presentation_detail(conversation_id:str,turn_id:str,segment_id:str,attempt_id:str=Query(...),
                        offset:int=Query(0,ge=0),settings:Settings=Depends(settings_dep)):
    from ..services import daily_chat_display
    return daily_chat_display.detail(settings,conversation_id,turn_id,attempt_id,segment_id,offset=offset)


@router.post('/conversations/{conversation_id}/turns/start',status_code=202)
async def start(conversation_id:str,payload:DailyTurnCreate,settings:Settings=Depends(settings_dep)):
    return await chat.submit(settings,conversation_id,payload.content,payload.idempotency_key,
        streaming=True,wait=False,skip_distillation_check=payload.skip_distillation_check,
        asset_ids=payload.asset_ids,topic_ids=payload.topic_ids,
        quote=payload.quote.model_dump() if payload.quote else None)


@router.post('/conversations/{conversation_id}/turns/action', status_code=202)
async def message_action(conversation_id: str, payload: DailyMessageAction, settings: Settings = Depends(settings_dep)):
    from ..errors import InvalidRequest
    if payload.quote or payload.skip_distillation_check:
        raise InvalidRequest("本轮操作不能更换引用或跳过整理")
    return await chat.submit(settings, conversation_id, payload.content, payload.idempotency_key,
        streaming=True, wait=False, asset_ids=payload.asset_ids, topic_ids=payload.topic_ids,
        operation=payload.model_dump(include={"turn_id", "turn_version", "action"}))


@router.post('/conversations/{conversation_id}/messages/delete')
def delete_message(conversation_id: str, payload: DailyMessageRef, settings: Settings = Depends(settings_dep)):
    from ..services import daily_message_actions
    return daily_message_actions.delete(settings, conversation_id, payload.model_dump())


@router.get('/conversations/{conversation_id}/turns/current')
def current(conversation_id:str,settings:Settings=Depends(settings_dep)):
    from ..db import connect
    conn=connect(settings.db_path)
    try:
        if not conn.execute('SELECT 1 FROM daily_conversations WHERE id=?',(conversation_id,)).fetchone():
            from ..errors import NotFound
            raise NotFound('会话不存在')
        row=conn.execute("SELECT id FROM daily_turns WHERE conversation_id=? AND status='pending'",(conversation_id,)).fetchone()
    finally:conn.close()
    return {'stream':chat.lookup(settings,conversation_id,turn_id=row['id']) if row else None}


@router.get('/conversations/{conversation_id}/turns/lookup')
def lookup(conversation_id:str,idempotency_key:str=Query(...,min_length=1,max_length=200),settings:Settings=Depends(settings_dep)):
    return chat.lookup(settings,conversation_id,key=idempotency_key)


@router.get('/conversations/{conversation_id}/turns/{turn_id}/status')
def status(conversation_id:str,turn_id:str,settings:Settings=Depends(settings_dep)):
    return chat.lookup(settings,conversation_id,turn_id=turn_id)


@router.get('/conversations/{conversation_id}/turns/{turn_id}/stream')
async def stream(request:Request,conversation_id:str,turn_id:str,attempt_id:str=Query(...),
                 after:int=Query(0,ge=0),settings:Settings=Depends(settings_dep)):
    await run_in_threadpool(chat.lookup,settings,conversation_id,turn_id=turn_id)
    async def generate():
        cursor=after;attempt=attempt_id;ticks=0
        yield ': connected\n\n'
        while not await request.is_disconnected():
            state,events=await run_in_threadpool(chat.read_events,settings,conversation_id,turn_id,attempt,cursor)
            if events is None:
                yield 'event: snapshot\ndata: '+json.dumps(state,ensure_ascii=False)+'\n\n'
                cursor=state['seq'];attempt=state['attempt_id']
            else:
                for event in events:
                    yield f"id: {event['seq']}\ndata: "+json.dumps(event,ensure_ascii=False)+'\n\n'
                    cursor=event['seq']
            if state['state'] in chat.TERMINAL and cursor>=state['seq']:break
            ticks+=1
            if ticks%100==0:yield ': keep-alive\n\n'
            await asyncio.sleep(.15)
    return StreamingResponse(generate(),media_type='text/event-stream',headers={
        'Cache-Control':'no-store','X-Accel-Buffering':'no','Connection':'keep-alive'})
