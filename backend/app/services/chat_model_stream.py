"""Cancellable Chat-Completions transport; structured model tasks do not use it."""
from __future__ import annotations
import json
import codecs
import io
import httpx
from . import token_count

MAX_FRAME = 1024 * 1024
MAX_RESPONSE = 4 * 1024 * 1024
_BUFFERED: set[tuple[str,str]] = set()
DSML = '<｜｜DSML｜｜'


class ProtocolError(RuntimeError):
    pass


def _result(message, usage, reason, parse_dsml):
    if reason not in {'stop','tool_calls'}:
        raise ProtocolError('模型输出未完整结束或达到输出上限；草稿保留但不作为正式回答')
    content=message.get('content') or ''
    calls=message.get('tool_calls') or []
    if not isinstance(content,str) or not isinstance(calls,list):raise ProtocolError('无效模型响应')
    if not calls and DSML in content:content,calls=parse_dsml(content)
    if not calls and not content.strip():raise ProtocolError('模型返回空正文')
    seen=set()
    for call in calls:
        if not isinstance(call,dict) or not isinstance(call.get('id'),str) or not call['id'] or call['id'] in seen:raise ProtocolError('无效工具调用身份')
        seen.add(call['id']);fn=call.get('function')
        if not isinstance(fn,dict) or not isinstance(fn.get('name'),str) or not fn['name']:raise ProtocolError('无效工具名称')
        try:args=json.loads(fn['arguments'])
        except (TypeError,ValueError,KeyError):raise ProtocolError('工具参数未完整接收') from None
        if not isinstance(args,dict):raise ProtocolError('工具参数必须为对象')
    return {'content':content.strip(),'tool_calls':calls,'usage':usage if isinstance(usage,dict) else {}}


async def _lines(response):
    decoder=io.IncrementalNewlineDecoder(codecs.getincrementaldecoder('utf-8')(errors='strict'),True)
    pending='';size=0
    async for chunk in response.aiter_bytes():
        size+=len(chunk)
        if size>MAX_RESPONSE:raise ProtocolError('模型响应过大')
        pending+=decoder.decode(chunk)
        while '\n' in pending:
            line,pending=pending.split('\n',1)
            if len(line)>MAX_FRAME:raise ProtocolError('模型流行过大')
            yield line
        if len(pending)>MAX_FRAME:raise ProtocolError('模型流行过大')
    pending+=decoder.decode(b'',final=True)
    # A trailing CR is held by IncrementalNewlineDecoder until EOF.
    while '\n' in pending:
        line,pending=pending.split('\n',1)
        if len(line)>MAX_FRAME:raise ProtocolError('模型流行过大')
        yield line
    if pending:yield pending


async def request(profile, messages, tools, writer, parse_dsml, unsupported, *, on_accepted=None):
    messages = [{k: v for k, v in row.items() if not k.startswith("_response_")} for row in messages]
    base=profile['base_url'].rstrip('/')
    endpoint=base if base.endswith('/chat/completions') else base+'/chat/completions'
    key=(base,profile['model']);stream=key not in _BUFFERED
    payload={'model':profile['model'],'messages':messages,'stream':stream,'max_tokens':int(profile.get('_output_tokens') or 16000)}
    if stream:payload["stream_options"]={"include_usage":True}
    if tools:payload.update(tools=tools,tool_choice='auto')
    headers={'Content-Type':'application/json'}
    if profile.get('api_key'):headers['Authorization']='Bearer '+profile['api_key']
    # Timeout is for inactivity; existing tool-segment accounting still controls
    # business limits. Cancelling this task closes the async connection.
    async with httpx.AsyncClient(timeout=httpx.Timeout(90,connect=15),follow_redirects=False) as client:
        for retry in range(3):
            async with client.stream('POST',endpoint,json=payload,headers=headers) as response:
                if response.status_code>=400:
                    error_bytes=bytearray()
                    async for block in response.aiter_bytes():
                        error_bytes.extend(block[:8192-len(error_bytes)])
                        if len(error_bytes)>=8192:break
                    error=error_bytes.decode(errors='replace').lower()
                    # Retry only an explicitly rejected usage option or stream mode.
                    if response.status_code in {400,422} and 'stream_options' in error and 'stream_options' in payload:
                        payload.pop('stream_options')
                        continue
                    if stream and retry<2 and response.status_code in {400,422} and 'stream' in error and any(s in error for s in ['not support','unsupported','not allowed']):
                        stream=False;payload['stream']=False;payload.pop('stream_options',None);_BUFFERED.add(key)
                        writer.emit('compatibility',{'mode':'buffered','reason':'stream_unsupported'})
                        continue
                    if tools and response.status_code in {400,404,422}:raise unsupported(response.status_code)
                    raise ProtocolError(f'模型服务返回 HTTP {response.status_code}')
                if on_accepted is not None and 200 <= response.status_code < 300:
                    on_accepted()  # HTTP success confirms the submitted body, not model completion.
                if not stream or 'text/event-stream' not in response.headers.get('content-type','').lower():
                    writer.emit('compatibility',{'mode':'buffered'})
                    raw=bytearray()
                    async for block in response.aiter_bytes():
                        raw.extend(block)
                        if len(raw)>MAX_RESPONSE:raise ProtocolError('模型响应过大')
                    try:
                        data=json.loads(raw);choice=data['choices'][0]
                        result=_result(choice['message'],data.get('usage'),choice.get('finish_reason'),parse_dsml)
                    except (KeyError,IndexError,TypeError,ValueError):raise ProtocolError('模型服务返回无效响应') from None
                    break
                text='';pending='';calls={};usage={};finish=None;done=False;frame=[];frame_size=0;raw_size=0;protocol=False
                async for line in _lines(response):
                    raw_size+=len(line.encode())
                    if raw_size>MAX_RESPONSE:raise ProtocolError('模型响应过大')
                    if line.startswith(':'):continue
                    if line:
                        frame_size+=len(line.encode())
                        if frame_size>MAX_FRAME:raise ProtocolError('模型流帧过大')
                        if line.startswith('data:'):frame.append(line[5:].lstrip(' '))
                        continue
                    if not frame:frame_size=0;continue
                    value='\n'.join(frame);frame=[];frame_size=0
                    if value=='[DONE]':done=True;break
                    try:data=json.loads(value)
                    except ValueError:raise ProtocolError('模型流不是合法JSON') from None
                    if not isinstance(data,dict) or data.get('error'):raise ProtocolError('模型流返回错误')
                    if isinstance(data.get('usage'),dict):usage=data['usage']
                    choices=data.get('choices')
                    if not choices:continue  # usage-only frame
                    if not isinstance(choices,list) or len(choices)!=1 or choices[0].get('index',0)!=0:raise ProtocolError('只支持单一聊天候选')
                    choice=choices[0];delta=choice.get('delta') or {}
                    if not isinstance(delta,dict):raise ProtocolError('无效增量')
                    part=delta.get('content')
                    if part is not None:
                        if not isinstance(part,str) or finish is not None:raise ProtocolError('无效正文增量')
                        text+=part
                        # Hold a marker-length suffix so split DSML markers never
                        # leak into the UI. Only visible content is observed;
                        # reasoning_content/refusal/audio are never forwarded.
                        if not protocol:
                            pending+=part
                            if DSML in pending:
                                before=pending.split(DSML,1)[0]
                                if before:writer.text(before)
                                pending='';protocol=True;_BUFFERED.add(key)
                                writer.emit('compatibility',{'mode':'buffered','reason':'dsml'})
                            elif len(pending)>=len(DSML):
                                writer.text(pending[:-(len(DSML)-1)]);pending=pending[-(len(DSML)-1):]
                    for fragment in delta.get('tool_calls') or []:
                        if finish is not None:raise ProtocolError('结束后仍有工具增量')
                        index=fragment.get('index')
                        if type(index) is not int or not 0<=index<64:raise ProtocolError('无效工具索引')
                        call=calls.setdefault(index,{'id':'','type':'function','function':{'name':'','arguments':''}})
                        for field in ['id']:
                            if fragment.get(field):call[field]+=fragment[field]
                        fn=fragment.get('function') or {}
                        for field in ['name','arguments']:
                            if fn.get(field):call['function'][field]+=fn[field]
                    if choice.get('finish_reason') is not None:
                        if finish is not None:raise ProtocolError('重复结束帧')
                        finish=choice['finish_reason']
                if not done or finish is None:raise ProtocolError('模型流意外断开，未确认完整结束')
                if pending and not protocol:writer.text(pending)
                result=_result({'content':text,'tool_calls':[calls[i] for i in sorted(calls)]},usage,finish,parse_dsml)
                break
        else:raise ProtocolError('模型流兼容回退失败')
    if result['tool_calls'] and not tools:raise ProtocolError('模型在未启用工具时返回工具调用')
    try:token_count.calibrate(messages,tools,result['usage'].get('prompt_tokens'))
    except OSError:pass
    return result
