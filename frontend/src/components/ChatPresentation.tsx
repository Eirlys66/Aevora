import {memo, useEffect, useRef, useState} from 'react';
import * as api from '../api';
import MarkdownMessage from './MarkdownMessage';
import AevoraDialog from '../ui/AevoraDialog';
import './ChatPresentation.css';

const statuses:Record<string,string>={generating:'接收中',running:'执行中',completed:'已完成',failed:'失败',interrupted:'未完成',unknown:'结果未确认',waiting_confirmation:'等待确认'};
type Scope={conversation:string;turn:string;attempt:string};
type Preferences={detail?:'compact'|'detailed';autoCollapse?:boolean};
const pretty=(text:string)=>{try{return JSON.stringify(JSON.parse(text),null,2);}catch{return text;}};
// Preserve manual choices when a live reply is replaced by its saved history.
// IDs include the attempt; the bounded cache never carries choices to a new turn.
async function copySavedText(text:string){
  if(navigator.clipboard?.writeText){await navigator.clipboard.writeText(text);return;}
  const field=document.createElement('textarea');field.value=text;
  field.style.position='fixed';field.style.opacity='0';
  (document.querySelector('dialog[open]')??document.body).appendChild(field);
  try{field.select();if(!document.execCommand('copy'))throw new Error('copy unavailable');}finally{field.remove();}
}
const manualExpansion=new Map<string,boolean>();
function rememberExpansion(key:string,open:boolean){
  manualExpansion.delete(key);manualExpansion.set(key,open);
  if(manualExpansion.size>500)manualExpansion.delete(manualExpansion.keys().next().value!);
}

function Thought({item,scope}:{item:api.ChatDisplayItem;scope:Scope}) {
  const key=scope.attempt+':thought:'+item.id;
  const [open,setOpen]=useState(manualExpansion.get(key)??false),[pages,setPages]=useState<Record<number,string>>({}),[error,setError]=useState(false);
  const [more,setMore]=useState(false),[offset,setOffset]=useState(0),[retry,setRetry]=useState(0),[busy,setBusy]=useState(false);
  const text=Object.keys(pages).map(Number).sort((a,b)=>a-b).map(k=>pages[k]).join('');
  useEffect(()=>{
    if(!open)return;
    const controller=new AbortController();let reading=false;
    const read=()=>{
      if(reading)return;reading=true;setBusy(true);setError(false);
      api.getChatDisplayDetail(scope.conversation,scope.turn,scope.attempt,item.id,offset,controller.signal)
        .then(data=>{if(!controller.signal.aborted){setPages(old=>({...old,[offset]:data.text??''}));setMore(!!data.has_more);}})
        .catch(()=>{if(!controller.signal.aborted)setError(true);})
        .finally(()=>{reading=false;if(!controller.signal.aborted)setBusy(false);});
    };
    read();
    const timer=item.status==='generating'?window.setInterval(read,400):undefined;
    return()=>{controller.abort();window.clearInterval(timer);};
  },[open,scope.conversation,scope.turn,scope.attempt,item.id,item.status,offset,retry]);
  return <section className="chat-thought">
    <button className="chat-process-toggle" aria-expanded={open} onClick={()=>setOpen(v=>{rememberExpansion(key,!v);return !v;})}><span aria-hidden="true">{open?'▾':'▸'}</span>思考过程{item.status!=='completed'&&<small>{statuses[item.status]??item.status}</small>}</button>
    {open&&<div className="chat-thought-body">
      {text&&<MarkdownMessage content={text}/>}
      {busy&&!text&&<small role="status">正在读取…</small>}
      {error&&<p role="alert">读取失败。<button onClick={()=>setRetry(v=>v+1)}>重试</button></p>}
      {more&&<button disabled={busy} onClick={()=>setOffset(v=>v+16000)}>继续查看</button>}
      {!text&&!busy&&!error&&<small>尚无已保存的文本。</small>}
    </div>}
  </section>;
}

function ToolDetails({item,scope,initialTab,onClose}:{item:api.ChatDisplayItem;scope:Scope;initialTab:'arguments'|'result';onClose:()=>void}) {
  const [data,setData]=useState<api.ChatDisplayDetail|null>(null),[error,setError]=useState(false),[retry,setRetry]=useState(0);
  useEffect(()=>{const controller=new AbortController();setError(false);
    api.getChatDisplayDetail(scope.conversation,scope.turn,scope.attempt,item.id,0,controller.signal)
      .then(value=>{if(!controller.signal.aborted)setData(value);}).catch(()=>{if(!controller.signal.aborted)setError(true);});
    return()=>controller.abort();
  },[scope.conversation,scope.turn,scope.attempt,item.id,retry]);
  return <SavedToolDialog title={item.tool_name||'工具详情'} initialTab={initialTab} data={data} error={error} onRetry={()=>setRetry(v=>v+1)} onClose={onClose}/>;
}

export function SavedToolDialog({title,initialTab,data,error=false,onRetry=()=>{},onClose}:{title:string;initialTab:'arguments'|'result';data:api.ChatDisplayDetail|null;error?:boolean;onRetry?:()=>void;onClose:()=>void}) {
  const [tab,setTab]=useState(initialTab),[copied,setCopied]=useState('');
  useEffect(()=>{
    const scroller=document.querySelector<HTMLElement>('.daily-messages');
    const top=scroller?.scrollTop,hash=window.location.hash;
    return()=>{window.requestAnimationFrame(()=>{
      if(scroller?.isConnected&&top!==undefined&&window.location.hash===hash)scroller.scrollTop=top;
    });};
  },[]);
  const raw=data?.[tab]??'';
  return <AevoraDialog title={title} description="查看本次调用保存的参数与结果。" onClose={onClose}>
    <div className="chat-tool-modal">
      <div className="chat-detail-tabs" role="tablist" aria-label="工具详情">
        <button role="tab" aria-selected={tab==='arguments'} onClick={()=>setTab('arguments')}>调用参数</button>
        <button role="tab" aria-selected={tab==='result'} onClick={()=>setTab('result')}>执行结果</button>
      </div>
      {error?<p role="alert">读取失败。<button onClick={()=>onRetry()}>重试</button></p>:!data?<p role="status">正在读取…</p>:<>
        <p className="chat-detail-status">{statuses[data.status]??data.status}</p>
        {data.state==='unavailable'?<p>调用记录尚未保存或无法读取。<button onClick={()=>onRetry()}>重新读取</button></p>:<>
          {raw?<pre>{pretty(raw)}</pre>:<p>{tab==='result'?(data.state==='available'?'已保存的返回内容为空。':'没有完整结果记录，不能据此确认操作是否完成。'):'未保存参数。'}</p>}
          {tab==='arguments'&&data.arguments_truncated&&<p>参数较长，这里展示的是已保存内容。</p>}
          {tab==='result'&&data.truncated&&<p>结果较长，这里展示的是已保存的截断内容。</p>}
          {tab==='result'&&raw&&!data.delivered&&<p>未确认这份结果是否原样送达模型。</p>}
          {data.state==='partial'&&<p>部分记录无法完整读取。</p>}
          <button className="daily-secondary" disabled={!raw} onClick={()=>{void copySavedText(raw).then(()=>setCopied('已复制')).catch(()=>setCopied('复制失败，请手动选择文本'));}}>复制{tab==='arguments'?'参数':'结果'}</button><span role="status">{copied}</span>
        </>}
      </>}
    </div>
  </AevoraDialog>;
}

function ProcessGroup({items,scope,finished,detail='compact',autoCollapse=true}: {items:api.ChatDisplayItem[];scope:Scope;finished:boolean}&Preferences) {
  const key=scope.attempt+':group:'+items[0].id;
  const [open,setOpen]=useState(manualExpansion.get(key)??(detail==='detailed'&&!(finished&&autoCollapse)));
  const touched=useRef(manualExpansion.has(key)),wasFinished=useRef(finished);
  const [modal,setModal]=useState<{item:api.ChatDisplayItem;tab:'arguments'|'result'}|null>(null);
  useEffect(()=>{if(!touched.current)setOpen(detail==='detailed'&&!(finished&&autoCollapse));},[detail]);
  useEffect(()=>{if(finished&&!wasFinished.current&&autoCollapse&&!touched.current)setOpen(false);wasFinished.current=finished;},[finished,autoCollapse]);
  const count=items.filter(i=>i.kind==='tool').length;
  return <section className="chat-process-group">
    <button className="chat-process-toggle" aria-expanded={open} onClick={()=>{touched.current=true;setOpen(v=>{rememberExpansion(key,!v);return !v;});}}><span aria-hidden="true">{open?'▾':'▸'}</span>{count?`思考与工具调用（${count}）`:'思考过程'}</button>
    {open&&<div className="chat-process-items">{items.map(item=>item.kind==='thinking'?<Thought key={item.id} item={item} scope={scope}/>:<div key={item.id} className="chat-tool-line">
      <button className="chat-tool-call" onClick={()=>setModal({item,tab:'arguments'})}><span aria-hidden="true">→</span><strong>{item.tool_name||'工具调用'}</strong><span>{item.arguments_preview}</span></button>
      <button className="chat-tool-result" onClick={()=>setModal({item,tab:'result'})}><span aria-hidden="true">↳</span><small>{statuses[item.status]??item.status}</small><span>{item.result_preview||'查看已保存结果'}</span></button>
    </div>)}</div>}
    {modal&&<ToolDetails item={modal.item} scope={scope} initialTab={modal.tab} onClose={()=>setModal(null)}/>}
  </section>;
}

export function ToolAttention({tools}:{tools:Array<{name:string;status:string}>}) {
  const attention=tools.filter(tool=>['failed','waiting_confirmation','interrupted','unknown'].includes(tool.status));
  return attention.length>0?<p className="chat-tool-attention" role="status">{attention.map(tool=>`${tool.name}：${statuses[tool.status]??tool.status}`).join('；')}</p>:null;
}

export const ChatTimeline = memo(function ChatTimeline({scope,page,finished,...preferences}:{scope:Scope;page:api.ChatPresentationPage;finished:boolean}&Preferences) {
  const [extra,setExtra]=useState<api.ChatDisplayItem[]>([]),[more,setMore]=useState(page.has_more),[busy,setBusy]=useState(false),[error,setError]=useState(false);
  const abort=useRef<AbortController|null>(null);
  useEffect(()=>{setExtra([]);setMore(page.has_more);setError(false);return()=>abort.current?.abort();},[scope.conversation,scope.turn,scope.attempt]);
  useEffect(()=>{if(!extra.length)setMore(page.has_more);},[page.has_more,extra.length]);
  const map=new Map(extra.map(i=>[i.id,i]));for(const i of page.items)map.set(i.id,i);
  const items=[...map.values()].sort((a,b)=>a.ordinal-b.ordinal);
  const visibleItems=items.filter(item=>!['answer','public_process_text'].includes(item.kind)||!!item.text?.trim());
  const groups:Array<{key:string;items:api.ChatDisplayItem[];process:boolean}>=[];
  for(const item of visibleItems) {
    const process=item.kind==='thinking'||item.kind==='tool';
    const last=groups[groups.length-1];
    if(process&&last?.process)last.items.push(item);else groups.push({key:item.id,items:[item],process});
  }
  async function nextPage(){
    abort.current?.abort();const controller=new AbortController();abort.current=controller;setBusy(true);setError(false);
    try{const next=await api.getChatPresentation(scope.conversation,scope.turn,scope.attempt,items[items.length-1]?.ordinal??0,controller.signal);
      if(!controller.signal.aborted){setExtra(old=>[...old,...next.items]);setMore(next.has_more);}}
    catch{if(!controller.signal.aborted)setError(true);}finally{if(!controller.signal.aborted)setBusy(false);}
  }
  return <div className="chat-timeline">{groups.map(group=>group.process?<ProcessGroup key={group.key} items={group.items} scope={scope} finished={finished} {...preferences}/>:<div key={group.key} className="chat-public-text">{group.items[0].text&&<MarkdownMessage content={group.items[0].text!} streaming={!finished}/>}</div>)}
    {error&&<p role="alert">无法读取后续过程。<button onClick={()=>void nextPage()}>重试</button></p>}
    {more&&<button className="daily-secondary" disabled={busy} onClick={()=>void nextPage()}>{busy?'正在读取…':'继续查看后续过程'}</button>}
  </div>;
});

export default memo(function MessagePresentation({conversation,turn,attempts,...preferences}:{conversation:string;turn:string;attempts:api.ChatPresentationAttempt[]}&Preferences) {
  const completed=attempts.filter(a=>a.status==='completed');
  const preferred=completed[completed.length-1]??attempts[attempts.length-1];
  const [selected,setSelected]=useState(preferred?.attempt_id??'');
  const attempt=attempts.find(a=>a.attempt_id===selected)??preferred;
  if(!attempt)return null;
  return <div className="chat-message-presentation">
    {attempts.length>1&&<label className="chat-attempt-picker">处理记录<select aria-label="选择处理尝试" value={attempt.attempt_id} onChange={e=>setSelected(e.target.value)}>{attempts.map(a=><option key={a.attempt_id} value={a.attempt_id}>第 {a.attempt_no} 次 · {a.status==='completed'?'完成':a.status==='running'?'处理中':'未完成'}</option>)}</select></label>}
    {attempt.status!=='completed'&&<small className="chat-incomplete-note">这次回复未完成；以下为已保存的过程，不代表正式回答。</small>}
    <ToolAttention tools={attempt.items.filter(item=>item.kind==='tool').map(item=>({name:item.tool_name||'工具调用',status:item.status}))}/>
    <ChatTimeline key={attempt.attempt_id} scope={{conversation,turn,attempt:attempt.attempt_id}} page={attempt} finished={attempt.status!=='running'} {...preferences}/>
  </div>;
});
