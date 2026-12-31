import {useCallback, useEffect, useRef, useState} from 'react';
import * as api from '../api';
import './UserProfilePanel.css';

type Draft = {key?: string; topic: string; content: string; next_step: string; kind: string; status: string; available_at: string; due_at: string; expires_at: string};
const empty = (): Draft => ({topic:'',content:'',next_step:'',kind:'task',status:'active',available_at:'',due_at:'',expires_at:''});
const errorText = (e: unknown) => e instanceof Error ? e.message : '操作失败，请重试';
const timeText = (s?: string | null) => s ? new Date(s).toLocaleString('zh-CN') : '未设置';
const statuses: Record<string,string> = {active:'当前关注',unknown:'结果未确认',stale:'久未确认',done:'已完成',cancelled:'已取消',retired:'已淡出'};
const jobStatuses: Record<string,string> = {queued:'等待处理',running:'处理中',waiting:'等待原子发布',done:'已完成',failed:'待处理',skipped:'已跳过'};

export default function UserProfilePanel({onCloseGuard,onOpenPrompts,onModels}: {
  onCloseGuard:(guard:()=>boolean)=>void; onOpenPrompts:(key:string)=>void; onModels:()=>void;
}) {
  const [data,setData]=useState<api.UserProfileView|null>(null),[error,setError]=useState(''),[notice,setNotice]=useState(''),[busy,setBusy]=useState(false);
  const [draft,setDraft]=useState<Draft|null>(null),[activity,setActivity]=useState<{text:string;phase:string;ttl_minutes:number}|null>(null);
  const [source,setSource]=useState<Awaited<ReturnType<typeof api.getUserProfileSource>>|null>(null),[sourceError,setSourceError]=useState('');
  const draftRevision=useRef(0),requestId=useRef(''),sequence=useRef(0),sourceSequence=useRef(0),mounted=useRef(true);
  const state=useRef({dirty:false,busy:false});state.current={dirty:!!draft||!!activity,busy};
  const canLeave=useCallback(()=>!state.current.busy&&(!state.current.dirty||window.confirm('放弃尚未保存的近况修改？')),[]);
  useEffect(()=>{
    mounted.current=true;onCloseGuard(canLeave);
    const unload=(e:BeforeUnloadEvent)=>{if(state.current.dirty||state.current.busy){e.preventDefault();e.returnValue='';}};
    window.addEventListener('beforeunload',unload);
    return ()=>{mounted.current=false;sequence.current++;sourceSequence.current++;onCloseGuard(()=>true);window.removeEventListener('beforeunload',unload);};
  },[canLeave,onCloseGuard]);
  const refresh=useCallback(async()=>{
    if(state.current.busy)return;
    const seq=++sequence.current;
    try{const next=await api.getUserProfile();if(mounted.current&&seq===sequence.current){setData(next);setError('');}}
    catch(e){if(mounted.current&&seq===sequence.current)setError(errorText(e));}
  },[]);
  useEffect(()=>{const tick=()=>{if(!document.hidden)void refresh();};tick();const timer=window.setInterval(tick,5000);document.addEventListener('visibilitychange',tick);return ()=>{window.clearInterval(timer);document.removeEventListener('visibilitychange',tick);};},[refresh]);
  async function mutate(action:()=>Promise<api.UserProfileView>,clearDraft=false){
    if(state.current.busy)return;
    state.current.busy=true;setBusy(true);setError('');setNotice('');sequence.current++;
    try{const next=await action();if(!mounted.current)return;setData(next);setNotice('已保存，后续调用生效。');if(clearDraft){setDraft(null);setActivity(null);requestId.current='';}}
    catch(e){if(mounted.current)setError(errorText(e));}
    finally{state.current.busy=false;if(mounted.current)setBusy(false);}
  }
  function change(op:string,value:unknown,revision=data?.revision,clearDraft=false){
    if(!revision)return;
    const body={op,value,expected_revision:revision,request_id:clearDraft?requestId.current||(requestId.current=api.newIdempotencyKey()):api.newIdempotencyKey()};
    void mutate(()=>api.changeUserProfile(body),clearDraft);
  }
  function begin(item?:api.UserRecentEntry){
    if(!data||!canLeave())return;
    setDraft(item?{key:item.key,topic:item.topic,content:item.content,next_step:item.next_step??'',kind:item.kind,status:item.status,available_at:item.available_at??'',due_at:item.due_at??'',expires_at:item.expires_at??''}:empty());
    setActivity(null);draftRevision.current=data.revision;requestId.current='';setNotice('');
  }
  async function showSource(id:string){
    const seq=++sourceSequence.current;setSource(null);setSourceError('');
    if(id==='manual'){setSourceError('这条资料包含你的人工修改。');return;}
    try{const next=await api.getUserProfileSource(id);if(mounted.current&&seq===sourceSequence.current)setSource(next);}
    catch(e){if(mounted.current&&seq===sourceSequence.current)setSourceError(errorText(e));}
  }
  const dirty=!!draft||!!activity;
  return <div className="user-profile-panel">
    <p>所有人格共享近期生活与安排；各人格世界书中的手填用户资料独立保留。</p>
    {error&&<p role="alert">{error}{dirty?' 草稿仍保留；请刷新核对后重新进入编辑。':''}</p>}
    <button disabled={busy} onClick={()=>void refresh()}>刷新近况</button>{notice&&<p role="status">{notice}</p>}
    {!data?<p role="status">正在读取用户近况…</p>:<>
      <section><h3>自动维护</h3><button role="switch" aria-label="是否开启用户近况维护" aria-checked={data.enabled} disabled={busy||dirty} onClick={()=>change('enabled',!data.enabled)}>{data.enabled?'已开启':'已关闭'}</button>
        <p>关闭后不接收新消息、不调用维护模型、不自动注入；已有资料保留。再次开启不会自动读取历史。</p>
        <p>维护模型：{data.model.configured?data.model.model:'尚未配置'} · 后台：{data.worker.running?data.worker.enabled?'已就绪':'未启用此功能':'暂未看到运行证据'} · 待处理 {['queued','running','waiting'].reduce((n,k)=>n+(data.queue[k]??0),0)} 项</p>
        <div className="user-profile-actions"><button disabled={busy} onClick={onModels}>配置维护模型</button><button disabled={busy} onClick={()=>onOpenPrompts('user_profile_rules')}>编辑近况提示词</button></div>
      </section>
      <section><h3>此刻活动</h3>{data.current_state?<><p>{data.current_state.text} · {data.current_state.included ? '当前有效' : '已结束或过期，不注入'} · 有效至 {timeText(data.current_state.expires_at)}</p>{data.current_state.sources.map(id=><button key={id} onClick={()=>void showSource(id)}>查看活动来源</button>)}</>:<p>当前没有活动记录。</p>}
        <div className="user-profile-actions"><button disabled={busy} onClick={()=>{if(canLeave()){setDraft(null);setActivity({text:data.current_state?.text??'',phase:data.current_state?.phase??'unknown',ttl_minutes:60});draftRevision.current=data.revision;requestId.current='';}}}>编辑活动</button><button disabled={busy||dirty||!data.current_state} onClick={()=>change('state',null)}>清除活动</button></div>
        {activity&&<form onSubmit={e=>{e.preventDefault();change('state',activity,draftRevision.current,true);}}>
          <label>活动正文<textarea disabled={busy} value={activity.text} onChange={e=>{setActivity({...activity,text:e.target.value});requestId.current='';}}/></label>
          <label>阶段<select disabled={busy} value={activity.phase} onChange={e=>{setActivity({...activity,phase:e.target.value});requestId.current='';}}>{[['planned','计划'],['ongoing','进行中'],['finished','已结束'],['unknown','未确认']].map(([k,v])=><option key={k} value={k}>{v}</option>)}</select></label>
          <label>有效分钟<input type="number" min="1" max="600" disabled={busy} value={activity.ttl_minutes} onChange={e=>{setActivity({...activity,ttl_minutes:Number(e.target.value)});requestId.current='';}}/></label>
          <button disabled={busy||!activity.text.trim()}>保存活动</button><button type="button" disabled={busy} onClick={()=>setActivity(null)}>取消编辑</button>
        </form>}
      </section>
      <section><h3>近期事项</h3><button disabled={busy} onClick={()=>begin()}>新建事项</button>{data.items.length===0&&<p>暂时没有近期事项，允许清单为空。</p>}
        {data.items.map(item=><article key={item.key}><strong>{item.topic||'近期事项'}</strong><span> · {statuses[item.status]??item.status}{item.included?' · 当前注入':' · 未注入'}</span><p>{item.content}</p>{item.next_step&&<p>下一步：{item.next_step}</p>}<small>确认于 {timeText(item.source_ts)}</small>
          <div className="user-profile-actions"><button disabled={busy} onClick={()=>begin(item)}>编辑事项</button><button disabled={busy||dirty} onClick={()=>{if(window.confirm('删除这条近况？旧维护任务将不能恢复它。'))change('delete',{key:item.key});}}>删除事项</button>{item.sources.map(id=><button key={id} onClick={()=>void showSource(id)}>来源 {id==='manual'?'人工':id.slice(-6)}</button>)}</div>
        </article>)}
        {draft&&<form aria-label="事项编辑" onSubmit={e=>{e.preventDefault();change('save',{...draft,category:'recent',available_at:draft.available_at||null,due_at:draft.due_at||null,expires_at:draft.expires_at||null},draftRevision.current,true);}}>
          {(['topic','content','next_step'] as const).map(field=><label key={field}>{{topic:'主题（最多40字）',content:'正文（最多160字）',next_step:'下一步（最多80字）'}[field]}<textarea disabled={busy} value={draft[field]} onChange={e=>{setDraft({...draft,[field]:e.target.value});requestId.current='';}}/></label>)}
          <label>类型<select disabled={busy} value={draft.kind} onChange={e=>{setDraft({...draft,kind:e.target.value});requestId.current='';}}><option value="task">明确待办</option><option value="project">正在进行</option><option value="context">持续近况</option></select></label>
          <label>状态<select disabled={busy} value={draft.status} onChange={e=>{setDraft({...draft,status:e.target.value});requestId.current='';}}>{Object.entries(statuses).map(([k,v])=><option key={k} value={k}>{v}</option>)}</select></label>
          {(['available_at','due_at','expires_at'] as const).map(field=><label key={field}>{{available_at:'可开始时间',due_at:'截止时间',expires_at:'有效期'}[field]}<input placeholder="如 2026-12-15T10:00:00+08:00" disabled={busy} value={draft[field]} onChange={e=>{setDraft({...draft,[field]:e.target.value});requestId.current='';}}/></label>)}
          <button disabled={busy||!draft.content.trim()}>保存事项</button><button type="button" disabled={busy} onClick={()=>setDraft(null)}>取消编辑</button>
        </form>}
      </section>
      <section><h3>真实注入预览</h3><p>{data.enabled?`约 ${data.preview_tokens} tokens；已结束或过期活动不注入。`:'功能关闭，后续新回合不注入。'}</p><pre>{data.preview||'当前没有注入内容。'}</pre></section>
      <section><h3>手动7日初始化</h3><p>跨人格读取固定最近7天的真实用户消息，会调用维护模型；不会自动启动。失败批次保留断点，可从下方重试。</p>
        <button disabled={busy||!data.enabled||dirty} onClick={()=>{if(window.confirm('从所有人格最近7天的聊天初始化近况？会产生模型调用费用，已有资料按来源校对。')){const body={expected_revision:data.revision,request_id:api.newIdempotencyKey()};void mutate(()=>api.initializeUserProfile(body));}}}>从最近7天聊天初始化</button>
        {data.initialization&&<p>固定窗口：{timeText(data.initialization.window_start)} — {timeText(data.initialization.window_end)}；{data.initialization.total_sources} 条来源，{data.initialization.batches.done??0}/{data.initialization.total_batches} 批完成。</p>}
      </section>
      <details><summary>维护记录与待处理项</summary>{data.jobs.map(job=><article key={job.seq}><p>{job.kind==='message'?'逐消息维护':job.kind==='digest'?'蒸馏附加校对':'7日初始化'} · {job.status==='done'&&job.error?'部分写入':jobStatuses[job.status]} · 已尝试 {job.attempts} 次</p>{job.error&&<p>{job.error}</p>}{job.status==='failed'&&job.kind!=='digest'&&job.epoch===data.epoch&&<button disabled={busy||!data.enabled||dirty} onClick={()=>void mutate(()=>api.retryUserProfileJob(job.seq))}>重试任务 {job.seq}</button>}</article>)}</details>
      <button disabled={busy||dirty} onClick={()=>{if(window.confirm('清空共享近况与活动？已有任务将失效，不会自动读取历史。'))change('clear',null);}}>清空共享近况</button>
    </>}
    {(source||sourceError)&&<section aria-label="近况来源"><h3>用户原文来源</h3>{sourceError?<p role="status">{sourceError}</p>:source&&<><p>{timeText(source.created_at)} · 人格 {source.persona_id} · 原文 {source.id}</p><pre>{source.content}</pre><small>SHA-256：{source.sha256}</small></>}<button onClick={()=>{sourceSequence.current++;setSource(null);setSourceError('');}}>收起来源</button></section>}
  </div>;
}
