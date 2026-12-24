"""Cancellable Chat-Completions transport; structured model tasks do not use it."""
from __future__ import annotations
import json
import codecs
import io
import logging
import httpx
from . import token_count, model_reasoning, model_sampling
from .daily_model_io import MINIMAX_TOOL_MARKERS, inspect_minimax_tool_markup, is_minimax_profile

MAX_FRAME = 1024 * 1024
MAX_RESPONSE = 4 * 1024 * 1024
_BUFFERED: set[tuple[str,str]] = set()
log=logging.getLogger('aevora.daily')
DSML = '<｜｜DSML｜｜'


class _MiniMaxStreamGuard:
    """Incremental Markdown-aware guard that intercepts MiniMax tool markup outside code."""

    def __init__(self) -> None:
        self.pending = ''
        self.protocol = False
        self.fence_char = ''
        self.fence_len = 0
        self.fence_line = ''
        self.inline_bt = 0
        self.at_bol = True

    def _is_potential_fence_prefix(self, s: str) -> bool:
        stripped = s.lstrip(' \t')
        if len(s) - len(stripped) > 3:
            return False
        if not stripped:
            return True
        ch = stripped[0]
        if ch not in ('`', '~'):
            return False
        rest = stripped.lstrip(ch)
        if not rest:
            return True
        run = len(stripped) - len(rest)
        if run >= 3:
            return not (ch == '`' and '`' in rest)
        return False

    def feed(self, part: str) -> str:
        if self.protocol:
            return ''
        self.pending += part
        out: list[str] = []

        while self.pending and not self.protocol:
            if self.fence_char:
                if '\n' in self.pending:
                    line, self.pending = self.pending.split('\n', 1)
                    full = self.fence_line + line
                    self.fence_line = ''
                    out.append(line + '\n')
                    s_line = full.lstrip(' \t')
                    if (
                        len(full) - len(s_line) <= 3
                        and s_line.startswith(self.fence_char * self.fence_len)
                        and not s_line.lstrip(self.fence_char).strip()
                    ):
                        self.fence_char = ''
                        self.fence_len = 0
                        self.at_bol = True
                    continue
                out.append(self.pending)
                self.fence_line += self.pending
                self.pending = ''
                break

            if self.at_bol and self.inline_bt == 0:
                if '\n' in self.pending:
                    nl_idx = self.pending.index('\n')
                    first_line = self.pending[:nl_idx]
                    s_line = first_line.lstrip(' \t')
                    if len(first_line) - len(s_line) <= 3 and (s_line.startswith('```') or s_line.startswith('~~~')):
                        fc = s_line[0]
                        fl = len(s_line) - len(s_line.lstrip(fc))
                        info = s_line[fl:]
                        if not (fc == '`' and '`' in info):
                            self.fence_char = fc
                            self.fence_len = fl
                            self.fence_line = ''
                            out.append(self.pending[:nl_idx + 1])
                            self.pending = self.pending[nl_idx + 1:]
                            continue
                elif self._is_potential_fence_prefix(self.pending):
                    break

            p = self.pending
            lower_p = p.lower()
            i = 0
            n = len(p)
            hold_from = n

            while i < n:
                ch = p[i]
                if ch == '\n':
                    out.append('\n')
                    self.inline_bt = 0
                    self.at_bol = True
                    i += 1
                    hold_from = i
                    break
                if ch == '`':
                    j = i
                    while j < n and p[j] == '`':
                        j += 1
                    if j == n:
                        hold_from = i
                        break
                    run_len = j - i
                    out.append(p[i:j])
                    if self.inline_bt == 0:
                        self.inline_bt = run_len
                    elif self.inline_bt == run_len:
                        self.inline_bt = 0
                    self.at_bol = False
                    i = j
                    continue
                if self.inline_bt > 0:
                    out.append(ch)
                    self.at_bol = False
                    i += 1
                    continue
                matched = False
                for m in MINIMAX_TOOL_MARKERS:
                    if lower_p.startswith(m, i):
                        matched = True
                        break
                if matched:
                    self.protocol = True
                    self.pending = ''
                    hold_from = n
                    break
                rem_len = n - i
                is_prefix = False
                for m in MINIMAX_TOOL_MARKERS:
                    if rem_len < len(m) and m.startswith(lower_p[i:]):
                        is_prefix = True
                        break
                if is_prefix:
                    hold_from = i
                    break
                out.append(ch)
                self.at_bol = False
                i += 1

            if self.protocol:
                break
            self.pending = p[hold_from:]
            if hold_from == 0:
                break

        return ''.join(out)

    def flush(self) -> str:
        if self.protocol or not self.pending:
            self.pending = ''
            return ''
        rem = self.pending
        self.pending = ''
        return rem


class ProtocolError(RuntimeError):
    pass


class ReasoningOnly(ProtocolError):
    def __init__(self, text):
        super().__init__("模型仅返回思考，没有生成正文")
        self.text = text


def _result(message, usage, reason, parse_dsml, *, minimax=False):
    if reason not in {'stop','tool_calls'}:
        raise ProtocolError('模型输出未完整结束或达到输出上限；草稿保留但不作为正式回答')
    content=message.get('content') or ''
    calls=message.get('tool_calls') or []
    if not isinstance(content,str) or not isinstance(calls,list):raise ProtocolError('无效模型响应')
    if not calls and DSML in content:content,calls=parse_dsml(content)
    minimax_stripped = False
    minimax_unparsed_invoke = False
    if minimax:
        content, minimax_stripped, minimax_unparsed_invoke = inspect_minimax_tool_markup(content)
    if not calls and minimax_unparsed_invoke:
        raise ProtocolError('模型输出了未解析的工具调用标记')
    if not calls and not content.strip():
        if reason == "stop" and not minimax_stripped and model_reasoning.visible_text(message).strip():
            raise ReasoningOnly(model_reasoning.visible_text(message))
        raise ProtocolError('模型输出了未解析的工具调用标记' if minimax_stripped else '模型返回空正文')
    seen=set()
    for call in calls:
        if not isinstance(call,dict) or not isinstance(call.get('id'),str) or not call['id'] or call['id'] in seen:raise ProtocolError('无效工具调用身份')
        seen.add(call['id']);fn=call.get('function')
        if not isinstance(fn,dict) or not isinstance(fn.get('name'),str) or not fn['name']:raise ProtocolError('无效工具名称')
        try:args=json.loads(fn['arguments'])
        except (TypeError,ValueError,KeyError):raise ProtocolError('工具参数未完整接收') from None
        if not isinstance(args,dict):raise ProtocolError('工具参数必须为对象')
    return {'content':content.strip(),'tool_calls':calls,'usage':usage if isinstance(usage,dict) else {},
        '_reasoning_text': model_reasoning.visible_text(message),
        **({'_reasoning_replay': message['reasoning_content']} if isinstance(message.get('reasoning_content'), str) else {})}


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


async def request(profile, messages, tools, writer, parse_dsml, unsupported, *, on_accepted=None, tool_choice=None):
    try:
        return await _request_inner(profile, messages, tools, writer, parse_dsml, unsupported, on_accepted=on_accepted, tool_choice=tool_choice)
    except ProtocolError as exc:
        log.warning('模型流式解析失败 model=%s reason=%s', profile.get('model'), str(exc)[:300])
        raise


async def _request_inner(profile, messages, tools, writer, parse_dsml, unsupported, *, on_accepted=None, tool_choice=None):
    messages = [{k: v for k, v in row.items() if not k.startswith(("_response_", "_cache_"))} for row in messages]
    base=profile['base_url'].rstrip('/')
    endpoint=base if base.endswith('/chat/completions') else base+'/chat/completions'
    key=(base,profile['model']);stream=key not in _BUFFERED;minimax=is_minimax_profile(profile)
    payload={'model':profile['model'],'messages':messages,'stream':stream,'max_tokens':int(profile.get('_output_tokens') or 16000)}
    payload.update(model_reasoning.request_options(profile))
    payload.update(model_sampling.request_options(profile))
    if stream:payload["stream_options"]={"include_usage":True}
    if tools:payload.update(tools=tools,tool_choice=tool_choice or 'auto')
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
                    # 流式路径此前只抛状态码不带错误体，没法区分网关抖动和请求被拒
                    # （2026-12-08 turn_7cb68d09 取证时盲区）。与 daily_model_io 对齐。
                    log.warning('模型流式请求被拒 HTTP %s model=%s request_id=%s body=%s',
                                response.status_code, profile.get('model'),
                                response.headers.get('x-request-id', ''),
                                error_bytes.decode(errors='replace')[:2000])
                    if response.status_code in {400,422} and 'temperature' in payload and 'temperature' in error:
                        raise model_sampling.TemperatureRejected()
                    if response.status_code in {400,422} and profile.get('reasoning_effort','default')!='default' and any(field in error for field in ('reasoning_effort','thinking')):
                        raise ProtocolError('模型接口拒绝当前思考设置，请在模型配置中选择“跟随平台”或接口支持的档位')
                    # Retry only an explicitly rejected usage option or stream mode.
                    if response.status_code in {400,422} and 'stream_options' in error and 'stream_options' in payload:
                        payload.pop('stream_options')
                        continue
                    if stream and retry<2 and response.status_code in {400,422} and 'stream' in error and any(s in error for s in ['not support','unsupported','not allowed']):
                        stream=False;payload['stream']=False;payload.pop('stream_options',None);_BUFFERED.add(key)
                        writer.emit('compatibility',{'mode':'buffered','reason':'stream_unsupported'})
                        continue
                    if tools and response.status_code in {400,404,422}:
                        from .daily_model_io import is_tool_compat_error
                        if tool_choice != 'none' or is_tool_compat_error(response.status_code, error):
                            raise unsupported(response.status_code)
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
                        result=_result(choice['message'],data.get('usage'),choice.get('finish_reason'),parse_dsml,minimax=minimax)
                    except (KeyError,IndexError,TypeError,ValueError):raise ProtocolError('模型服务返回无效响应') from None
                    break
                text='';pending='';calls={};usage={};finish=None;done=False;frame=[];frame_size=0;raw_size=0;protocol=False;mm_guard=_MiniMaxStreamGuard() if minimax else None
                reasoning = ''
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
                    thought = model_reasoning.visible_text(delta)
                    if thought:
                        writer.thinking(thought)
                        reasoning += thought
                    part=delta.get('content')
                    if part is not None:
                        if not isinstance(part,str):raise ProtocolError('无效正文增量')
                        if finish is not None:
                            if part:raise ProtocolError('无效正文增量')
                            part=''
                    if part:
                        text+=part
                        # Hold a marker-length suffix so split DSML markers never
                        # leak into the UI. Only visible content is observed;
                        # Reasoning is routed separately; refusal/audio are not forwarded.
                        if not protocol:
                            pending+=part
                            if DSML in pending:
                                before=pending.split(DSML,1)[0]
                                if mm_guard is not None:
                                    out_ready=(mm_guard.feed(before) if before else '')+mm_guard.flush()
                                    if out_ready:writer.text(out_ready)
                                    mm_guard.protocol=True;mm_guard.pending=''
                                elif before:
                                    writer.text(before)
                                pending='';protocol=True;_BUFFERED.add(key)
                                writer.emit('compatibility',{'mode':'buffered','reason':'dsml'})
                            else:
                                # Only retain an actual possible DSML prefix. Holding
                                # an arbitrary suffix delays short public text until
                                # after a later thought, corrupting presentation order.
                                hold=0
                                for size in range(1,min(len(pending),len(DSML)-1)+1):
                                    if pending.endswith(DSML[:size]):hold=size
                                ready=pending[:-hold] if hold else pending
                                pending=pending[-hold:] if hold else ''
                                if ready:
                                    if mm_guard is not None:
                                        out_ready=mm_guard.feed(ready)
                                        if out_ready:writer.text(out_ready)
                                        if mm_guard.protocol:protocol=True
                                    else:
                                        writer.text(ready)
                    for fragment in delta.get('tool_calls') or []:
                        if finish is not None:raise ProtocolError('结束后仍有工具增量')
                        if not isinstance(fragment,dict):raise ProtocolError('无效工具增量')
                        index=fragment.get('index')
                        if index is None:
                            fid=fragment.get('id') or ''
                            matched=next((k for k,v in calls.items() if fid and v.get('id')==fid),None)
                            if matched is not None:
                                index=matched
                            elif not fid and calls:
                                index=max(calls)
                            else:
                                index=max(calls,default=-1)+1
                        if type(index) is not int or not 0<=index<64:raise ProtocolError('无效工具索引')
                        call=calls.setdefault(index,{'id':'','type':'function','function':{'name':'','arguments':''}})
                        for field in ['id']:
                            if fragment.get(field):call[field]+=fragment[field]
                        if isinstance(fragment.get('extra_content'),dict):
                            call['extra_content']=fragment['extra_content']
                        fn=fragment.get('function') or {}
                        for field in ['name','arguments']:
                            if fn.get(field):call['function'][field]+=fn[field]
                    if choice.get('finish_reason') is not None:
                        if finish is not None:raise ProtocolError('重复结束帧')
                        finish=choice['finish_reason']
                if not done or finish is None:raise ProtocolError('模型流意外断开，未确认完整结束')
                if not protocol:
                    if mm_guard is not None:
                        rem=(mm_guard.feed(pending) if pending else '')+mm_guard.flush()
                        if rem:writer.text(rem)
                    elif pending:writer.text(pending)
                result=_result({'content':text,'tool_calls':[calls[i] for i in sorted(calls)],'reasoning_content':reasoning},usage,finish,parse_dsml,minimax=minimax)
                break
        else:raise ProtocolError('模型流兼容回退失败')
    if result['tool_calls'] and not tools:raise ProtocolError('模型在未启用工具时返回工具调用')
    try:token_count.calibrate(messages,tools,result['usage'].get('prompt_tokens'))
    except OSError:pass
    return result
