import {memo,useCallback,useEffect,useRef,useState,type FormEvent} from 'react';
import * as api from '../api';
import {errorMessage,formatTime} from '../format';
import MarkdownMessage from './MarkdownMessage';
import './CodexWorkbench.css';

const active=(status:string)=>['starting','running','stopping'].includes(status);
const phaseLabels:Record<string,string>={connecting:'正在连接 CLI',starting_turn:'正在开始本轮',working:'正在处理',command:'正在运行命令',editing:'正在修改文件',replying:'正在回复'};
const controlLabels:Record<string,string>={pending:'等待发送',sending:'等待 CLI 回执',sent:'CLI 已接收',failed:'未送达，请作为新消息发送',unknown:'送达状态未知，请核对后再发送'};
const labels:Record<string,string>={starting:'正在连接',running:'正在处理',stopping:'正在停止',completed:'本轮完成',failed:'本轮未完成',interrupted:'已中断'};
const effortLabels:Record<string,string>={none:'无',minimal:'最低',low:'低',medium:'中',high:'高',xhigh:'很高',max:'最高',ultra:'极高'};
const effortName=(value:string)=>effortLabels[value]?`${effortLabels[value]} · ${value}`:value;
const runEffort=(run:api.CodexRun)=>run.actual_effort?effortName(run.actual_effort):run.effort?`${effortName(run.effort)}（待 CLI 确认）`:'等级未记录';
function readPending(key:string):{key:string;content:string;run?:string}|null {
  try {const value=JSON.parse(sessionStorage.getItem(key)||'null');return value&&typeof value.key==='string'&&typeof value.content==='string'?value:null;}catch{return null;}
}
export default function CodexWorkbench({taskId,title,onBack,focused=false,onToggleFocus}:{taskId:string;title:string;onBack:()=>void;focused?:boolean;onToggleFocus?:()=>void}) {
  const storageKey='aevora_codex_pending:'+taskId;
  const pending=useRef(readPending(storageKey));
  const [draftReset,setDraftReset]=useState<{seq:number;value:string;onlyIf?:string}>(()=>({seq:0,value:pending.current?.content||''}));
  const [history,setHistory]=useState<api.CodexHistory|null>(null);
  const [connection,setConnection]=useState<api.CodexConnection|null>(null);
  const [error,setError]=useState('');
  const [connectionError,setConnectionError]=useState('');
  const [sending,setSending]=useState(false);
  const [stopping,setStopping]=useState(false);
  const [refresh,setRefresh]=useState(0);
  const [loadingOlder,setLoadingOlder]=useState(false);
  const [loadingDetail,setLoadingDetail]=useState('');
  const [changingModel,setChangingModel]=useState(false);
  const [changingEffort,setChangingEffort]=useState(false);
  const [mobileControlsOpen,setMobileControlsOpen]=useState(false);
  const feed=useRef<HTMLDivElement>(null);
  const follow=useRef(true);
  const mounted=useRef(true);
  useEffect(()=>{mounted.current=true;return()=>{mounted.current=false;};},[]);
  useEffect(()=>{
    let alive=true,timer:number|undefined;
    const poll=async()=>{
      let working=false;
      try {
        const [state,info]=await Promise.all([api.codexHistory(taskId),api.codexStatus()]);
        if(!alive)return;
        setHistory(old=>{
          if(!old||old.runs.length&&state.runs.length&&!old.runs.some(r=>state.runs.some(n=>n.id===r.id)))return state;
          const incoming=new Map(state.runs.map(r=>[r.id,r]));
          let changed=old.busy_elsewhere!==state.busy_elsewhere;
          const rows=old.runs.map(r=>{
            const newer=incoming.get(r.id);incoming.delete(r.id);
            if(!newer)return r;
            const merged=!active(r.status)&&!active(newer.status)&&r.detail_loaded&&!newer.detail_loaded?{...newer,items:r.items,detail_loaded:true}:newer;
            if(sameRunSnapshot(r,merged))return r;
            changed=true;
            return merged;
          });
          if(!changed&&incoming.size===0)return old;
          return {...state,runs:[...rows,...incoming.values()],next_before:old.next_before};
        });setConnection(old=>sameConnection(old,info)?old:info);setConnectionError(old=>old===''?old:'');
        working=state.runs.some(r=>active(r.status));
        const sent=pending.current;
        if(sent&&state.runs.some(r=>sent.run?r.id===sent.run&&r.controls.some(c=>c.key===sent.key):r.key===sent.key)){
          pending.current=null;try{sessionStorage.removeItem(storageKey);}catch{/* optional recovery cache */}
          setDraftReset(prev=>({seq:prev.seq+1,value:'',onlyIf:sent.content}));
        }
      }catch(e){if(alive)setConnectionError(errorMessage(e));}
      finally{if(alive)timer=window.setTimeout(poll,working?650:4000);}
    };
    void poll();return()=>{alive=false;window.clearTimeout(timer);};
  },[taskId,storageKey,refresh]);
  useEffect(()=>{if(follow.current)feed.current?.scrollTo({top:feed.current.scrollHeight});},[history]);
  const current=history?.runs.find(r=>active(r.status));
  const selectedModel=connection?.models.find(m=>connection.selected_model?m.id===connection.selected_model:m.is_default);
  const efforts=selectedModel?.reasoning_efforts||[];
  const changingSelection=changingModel||changingEffort;
  async function older(){
    if(!history?.next_before||loadingOlder)return;
    setLoadingOlder(true);const el=feed.current,previous=el?.scrollHeight||0;
    try{
      const page=await api.codexHistory(taskId,history.next_before);if(!mounted.current)return;
      follow.current=false;
      setHistory(old=>old?{...old,runs:[...page.runs.filter(r=>!old.runs.some(x=>x.id===r.id)),...old.runs],next_before:page.next_before}:old);
      requestAnimationFrame(()=>{if(el)el.scrollTop+=el.scrollHeight-previous;});
    }catch(e){if(mounted.current)setError(errorMessage(e));}finally{if(mounted.current)setLoadingOlder(false);}
  }
  const detail = useCallback(async (id:string)=>{
    setLoadingDetail(id);
    try{const run=await api.codexDetail(taskId,id);if(mounted.current)setHistory(old=>old?{...old,runs:old.runs.map(r=>r.id===id?run:r)}:old);}
    catch(e){if(mounted.current)setError(errorMessage(e));}finally{if(mounted.current)setLoadingDetail('');}
  }, [taskId]);
  async function selectModel(model:string){
    setChangingModel(true);setError('');
    try{const selection=await api.codexSelectModel(model);if(mounted.current){setConnection(old=>old?{...old,...selection}:old);setRefresh(n=>n+1);}}
    catch(e){if(mounted.current)setError(errorMessage(e));}finally{if(mounted.current)setChangingModel(false);}
  }
  async function selectEffort(effort:string){
    if(!connection)return;
    setChangingEffort(true);setError('');
    try{const selection=await api.codexSelectEffort(connection.selected_model,effort);if(mounted.current){setConnection(old=>old?{...old,...selection}:old);setRefresh(n=>n+1);}}
    catch(e){if(mounted.current)setError(errorMessage(e));}finally{if(mounted.current)setChangingEffort(false);}
  }
  async function refreshModels(){
    try{await api.codexRefreshModels();if(mounted.current)setRefresh(n=>n+1);}catch(e){if(mounted.current)setError(errorMessage(e));}
  }
  const sendText = useCallback(async (draft:string):Promise<boolean> => {
    if(!draft.trim()||sending||changingSelection||current?.status==='stopping'||history?.busy_elsewhere)return false;
    let value=pending.current;
    if(!value||value.content!==draft){value={key:Array.from(crypto.getRandomValues(new Uint8Array(16)),v=>v.toString(16).padStart(2,'0')).join(''),content:draft,...(current?{run:current.id}:{})};pending.current=value;}
    try{sessionStorage.setItem(storageKey,JSON.stringify(value));}catch{/* memory fallback */}
    setSending(true);setError('');follow.current=true;
    try{
      if(value.run)await api.codexSteer(taskId,value.run,value.content,value.key);
      else await api.codexSend(taskId,value.content,value.key);
      if(!mounted.current)return false;
      pending.current=null;try{sessionStorage.removeItem(storageKey);}catch{/* optional */}
      setRefresh(n=>n+1);
      return true;
    }catch(e){if(mounted.current)setError(errorMessage(e));return false;}
    finally{if(mounted.current)setSending(false);}
  },[taskId,storageKey,sending,changingSelection,current?.id,current?.status,history?.busy_elsewhere]);
  async function stop(){
    if(!current)return;setStopping(true);
    try{await api.codexStop(taskId,current.id);if(mounted.current)setRefresh(n=>n+1);}
    catch(e){if(mounted.current)setError(errorMessage(e));}
    finally{if(mounted.current)setStopping(false);}
  }
  return <main className="col col-workbench codex-workbench">
    <header className="codex-heading">
      <button type="button" className="btn tiny codex-back" onClick={onBack}>返回任务</button>
      <div className="codex-title-wrap"><span className="muted small codex-kicker">Codex 工作区</span><h2>{title}</h2></div>
      {onToggleFocus&&<button type="button" className="btn tiny codex-focus-toggle" onClick={onToggleFocus}>{focused?'展开边栏':'收起边栏'}</button>}
      <button type="button" className="btn tiny codex-controls-toggle" aria-expanded={mobileControlsOpen} onClick={()=>setMobileControlsOpen(v=>!v)}>{mobileControlsOpen?'收起模型 ▴':'模型 ▾'}</button>
      <span className="badge">test 分支</span>
    </header>
    <div className={`codex-collapsible${mobileControlsOpen?' is-open':''}`}>
    <div className="codex-scope">直接讨论、修改与测试代码。正式合并和上线未开放。</div>
    <div className="codex-model-bar">
      <div className="codex-selector">
      <label htmlFor="codex-model">下轮模型</label>
      <select id="codex-model" value={connection?.selected_model||''} disabled={changingSelection||!connection} onChange={e=>void selectModel(e.target.value)}>
        <option value="">CLI 默认模型</option>
        {connection?.selected_model&&!connection.models.some(m=>m.id===connection.selected_model)&&<option value={connection.selected_model}>{connection.selected_model}（列表待确认）</option>}
        {connection?.models.map(m=><option key={m.id} value={m.id}>{m.name}{m.is_default?' · 默认':''}</option>)}
      </select>
      </div>
      <div className="codex-selector">
      <label htmlFor="codex-effort">下轮思考等级</label>
      <select id="codex-effort" value={connection?.selected_effort||''} disabled={changingSelection||!connection||(!efforts.length&&!connection.selected_effort)} onChange={e=>void selectEffort(e.target.value)}>
        <option value="">{selectedModel?.default_reasoning_effort?`模型默认（${effortName(selectedModel.default_reasoning_effort)}）`:'CLI 默认'}</option>
        {connection?.selected_effort&&!efforts.includes(connection.selected_effort)&&<option value={connection.selected_effort}>{effortName(connection.selected_effort)}（列表待确认）</option>}
        {efforts.map(effort=><option key={effort} value={effort}>{effortName(effort)}</option>)}
      </select>
      </div>
      <button type="button" className="btn tiny" disabled={connection?.checking} onClick={()=>void refreshModels()}>{connection?.checking?'正在检查…':'刷新模型'}</button>
      <span className="muted small">{current?`本轮：${current.actual_model||current.model||'CLI 默认模型'} · ${runEffort(current)} · `:''}模型和思考等级切换从下一轮生效{!efforts.length?' · CLI 尚未提供此模型的可选等级':''}</span>
      {connection?.catalog_error&&<span className="codex-error small">{connection.catalog_error}</span>}
    </div>
    </div>
    <div className="codex-feed" ref={feed} onScroll={()=>{
      const el=feed.current;if(el)follow.current=el.scrollHeight-el.scrollTop-el.clientHeight<100;
    }} aria-label="Codex 对话">
      {!history?.runs.length&&<div className="codex-empty"><h3>从一个想法，或一个问题开始</h3>
        <p>告诉 Codex 你想调整日常区的什么地方，也可以先让它查看代码、讨论方案。</p>
        <p className="muted">例如：先看看日常区的记忆面板，帮我梳理一下可以怎样调整。</p></div>}
      {history?.next_before&&<button type="button" className="btn tiny codex-older" disabled={loadingOlder} onClick={()=>void older()}>{loadingOlder?'正在加载…':'加载更早对话'}</button>}
      {history?.runs.map(run=><CodexRunCard key={run.id} run={run} connectionError={active(run.status)?connectionError:''} loadingDetail={loadingDetail===run.id} onLoadDetail={detail}/>)}
    </div>
    {(error||connectionError)&&<div className="banner error" role="alert">{error||connectionError}<button type="button" className="btn tiny" onClick={()=>{setError('');setRefresh(n=>n+1);}}>重新连接</button></div>}
    {connection&&!connection.logged_in&&<p className="codex-notice">{connection.account_state==='signed_out'?'Codex 尚未完成专用登录，需要先在服务器连接账号。':'正在确认 Codex 账号状态；无法确认时请刷新检查。'}</p>}
    {history?.busy_elsewhere&&<p className="codex-notice">另一个任务正在修改测试目录，完成后即可继续。</p>}
    <CodexComposer reset={draftReset} sending={sending} stopping={stopping} hasHistory={Boolean(history)} loggedIn={Boolean(connection?.logged_in)} busyElsewhere={Boolean(history?.busy_elsewhere)} current={current} changingSelection={changingSelection} onStop={stop} onSendText={sendText}/>
  </main>;
}


function sameItems(a:api.CodexRun['items'],b:api.CodexRun['items']):boolean {
  if(a===b)return true;
  if(a.length!==b.length)return false;
  for(let i=0;i<a.length;i++){
    const x=a[i],y=b[i];
    if(x.id!==y.id||x.type!==y.type||x.status!==y.status||x.text!==y.text||x.command!==y.command||x.exit_code!==y.exit_code||x.truncated!==y.truncated)return false;
    if((x.changes?.length||0)!==(y.changes?.length||0))return false;
    if(x.changes&&y.changes&&JSON.stringify(x.changes)!==JSON.stringify(y.changes))return false;
  }
  return true;
}
function sameControls(a:api.CodexRun['controls'],b:api.CodexRun['controls']):boolean {
  if(a===b)return true;
  if(a.length!==b.length)return false;
  for(let i=0;i<a.length;i++){
    if(a[i].id!==b[i].id||a[i].status!==b[i].status||a[i].content!==b[i].content||a[i].key!==b[i].key)return false;
  }
  return true;
}
function sameRunSnapshot(a:api.CodexRun,b:api.CodexRun):boolean {
  if(a===b)return true;
  if(a.updated!==b.updated||a.status!==b.status||a.phase!==b.phase||a.error!==b.error||a.error_code!==b.error_code||a.model!==b.model||a.actual_model!==b.actual_model||a.effort!==b.effort||a.actual_effort!==b.actual_effort||a.truncated!==b.truncated)return false;
  if(active(a.status)||active(b.status)){
    if(a.activity!==b.activity||a.turn!==b.turn)return false;
  }else if(a.detail_loaded!==b.detail_loaded){
    return false;
  }
  return sameItems(a.items,b.items)&&sameControls(a.controls,b.controls);
}
function sameModels(a:api.CodexConnection['models'],b:api.CodexConnection['models']):boolean {
  if(a===b)return true;
  if(a.length!==b.length)return false;
  for(let i=0;i<a.length;i++){
    const x=a[i],y=b[i];
    if(x.id!==y.id||x.name!==y.name||x.is_default!==y.is_default||x.default_reasoning_effort!==y.default_reasoning_effort)return false;
    const xe=x.reasoning_efforts||[],ye=y.reasoning_efforts||[];
    if(xe.length!==ye.length||xe.some((e,j)=>e!==ye[j]))return false;
  }
  return true;
}
function sameConnection(a:api.CodexConnection|null,b:api.CodexConnection):boolean {
  return Boolean(a&&a.logged_in===b.logged_in&&a.account_state===b.account_state&&a.checking===b.checking&&a.catalog_error===b.catalog_error&&a.selected_model===b.selected_model&&a.selected_effort===b.selected_effort&&sameModels(a.models,b.models));
}
function CodexActivityClock({since,connectionError}:{since:string;connectionError:string}) {
  const [clock,setClock]=useState(()=>Date.now());
  useEffect(()=>{const timer=window.setInterval(()=>setClock(Date.now()),1000);return()=>window.clearInterval(timer);},[]);
  return <p className="muted small" role="status">{connectionError?'连接中断，运行状态待确认':`距上次活动 ${Math.max(0,Math.floor((clock-Date.parse(since))/1000))} 秒`} · 停止不会撤销已有修改</p>;
}
const CodexRunCard=memo(function CodexRunCard({run,connectionError,loadingDetail,onLoadDetail}:{run:api.CodexRun;connectionError:string;loadingDetail:boolean;onLoadDetail:(id:string)=>Promise<void>}) {
  return <article className="codex-turn">
    <div className="codex-user"><div className="msg-head"><strong>你</strong><time>{formatTime(run.created)}</time></div><div className="codex-user-text">{run.content}</div></div>
    <div className="codex-agent"><div className="msg-head"><strong>Codex</strong><span role={active(run.status)?'status':undefined}>{active(run.status)?phaseLabels[run.phase]||labels[run.status]:labels[run.status]||run.status}{run.actual_model||run.model?' · '+(run.actual_model||run.model):''} · {runEffort(run)}</span></div>
      {active(run.status)&&<CodexActivityClock since={run.activity||run.updated} connectionError={connectionError}/>}
      {run.controls.map(control=><div className="codex-supplement" key={control.id}><span className="muted small">你的补充 · {controlLabels[control.status]||control.status}</span><div className="codex-user-text">{control.content}</div></div>)}
      {!run.detail_loaded&&<button type="button" className="btn tiny" disabled={loadingDetail} onClick={()=>void onLoadDetail(run.id)}>{loadingDetail?'正在加载…':run.has_process?'查看本轮过程':'查看完整回复'}</button>}
      {run.items.map(item=>item.type==='agentMessage'?<MarkdownMessage key={item.id} content={item.text}/>:<details key={item.id} className="codex-process">
        <summary>{item.type==='commandExecution'?'运行命令':item.type==='fileChange'?'修改文件':'提交测试分支'}{item.status==='failed'?' · 未完成':''}</summary>
        {item.truncated&&<p className="muted small">过程过长，当前保留部分内容。</p>}
        {item.command&&<pre>{item.command}</pre>}
        {item.text&&<pre>{item.text}</pre>}
        {item.exit_code!=null&&<p className="muted small">退出码 {item.exit_code}</p>}
        {item.changes?.map((change,index)=><div key={index}><p>{change.path}</p><pre>{change.diff}</pre></div>)}
      </details>)}
      {Boolean(run.truncated)&&<p className="muted small">本轮过程较长，仅保留部分过程。</p>}
      {run.error&&<p className="codex-error" role="alert">{run.error} <span className="muted small">记录 {run.id.slice(0,8)} · {run.error_code}</span></p>}
      {run.status==='interrupted'&&<p className="muted small">已停止继续处理。已写入的修改仍会保留，可以核对后继续对话。</p>}
    </div>
  </article>;
});
function CodexComposer({reset,sending,stopping,hasHistory,loggedIn,busyElsewhere,current,changingSelection,onStop,onSendText}:{reset:{seq:number;value:string;onlyIf?:string};sending:boolean;stopping:boolean;hasHistory:boolean;loggedIn:boolean;busyElsewhere:boolean;current:api.CodexRun|undefined;changingSelection:boolean;onStop:()=>Promise<void>;onSendText:(text:string)=>Promise<boolean>}) {
  const [draft,setDraft]=useState(reset.value);
  useEffect(()=>{if(reset.seq>0)setDraft(cur=>(reset.onlyIf===undefined||cur===reset.onlyIf)?reset.value:cur);},[reset]);
  async function handleSubmit(e:FormEvent){e.preventDefault();const submitted=draft;if(await onSendText(submitted))setDraft(cur=>cur===submitted?'':cur);}
  return <form className="codex-composer" onSubmit={e=>void handleSubmit(e)}>
    <label className="sr-only" htmlFor="codex-input">发送给 Codex</label>
    <textarea id="codex-input" rows={2} maxLength={16000} value={draft} onChange={e=>setDraft(e.target.value)} placeholder="和 Codex 讨论，或告诉它要修改什么…"
      onKeyDown={e=>{if(e.key==='Enter'&&!e.shiftKey&&!e.nativeEvent.isComposing){e.preventDefault();e.currentTarget.form?.requestSubmit();}}}/>
    <div className="codex-compose-actions"><span className="muted small">独立工作记忆 · Enter 发送，Shift+Enter 换行</span>
    <div className="codex-buttons">{current&&<button type="button" className="btn" disabled={stopping||current.status==='stopping'} onClick={()=>void onStop()}>{stopping||current.status==='stopping'?'正在停止…':'停止'}</button>}
    <button className="btn primary" type="submit" disabled={!draft.trim()||sending||!hasHistory||!loggedIn||busyElsewhere||current?.status==='stopping'||(!!current&&!current.turn)||changingSelection}>{sending?'发送中…':current?'补充指令':'发送'}</button></div></div>
  </form>;
}
