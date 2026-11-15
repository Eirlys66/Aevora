import { useEffect, useRef, useState } from "react";
import * as api from "../api";
import type { MemoryDetail, MemoryItem, MemoryKind, MemoryLink, MemoryRevision } from "../api";
import MarkdownMessage from "./MarkdownMessage";
import MessageRecall from "./MessageRecall";
import MaterialPoolPanel from "./MaterialPoolPanel";
import TopicDigestPanel from "./TopicDigestPanel";
import ReflectionReviewPanel from "./ReflectionReviewPanel";
import CognitionReviewPanel from "./CognitionReviewPanel";
import "./MemoryCenter.css";

const stages: {kind: MemoryKind; label: string; intro: string}[] = [
  {kind:"batch",label:"整理批次",intro:"从哪些对话开始，整理出了什么。"},
  {kind:"memory",label:"批次记忆",intro:"一批对话整理出的记忆，可能同时包含多个主题。"},
  {kind:"material",label:"材料与归属",intro:"查看每个版本的材料、段落归属和处理结果。"},
  {kind:"topic",label:"主题摘要",intro:"汇总同一主题的多份材料，查看来源、更新过程与历史版本。"},
  {kind:"card",label:"心语卡",intro:"挂靠记忆或主题的表达与反思；反思卡可进一步整理为认知。"},
  {kind:"cognition",label:"认知",intro:"查看认知正文、来源，以及与核心记忆的关联。"},
  {kind:"core",label:"核心记忆",intro:"查看核心记忆、常驻状态与关联认知。"},
];
const names = Object.fromEntries(stages.map(s=>[s.kind,s.label]));
const statusNames: Record<string,string> = {
  active:"有效", archived:"已归档", writing:"保存中", inconsistent:"需要检查", current:"当前版本", superseded:"历史版本",
  running:"处理中", staged:"产物已暂存", succeeded:"已完成", failed:"失败", pending:"待处理", judging:"判定中", judged:"已判定",
  stalled:"等待处理", candidate:"候选", inactive:"非活跃", artifact_ready:"等待发布", coverage_ready:"覆盖检查已完成",
  synthesizing:"正在综合", published:"已发布", declined:"本次不建摘要", aborted:"已作废", expired_pending:"过期待核实",
  discarded:"已放弃", saved:"已保存", ok:"正常", needs_recheck:"需要复核",
};
const label = (value: string) => statusNames[value] ?? value;
const message = (error: unknown) => error instanceof Error ? error.message : "读取失败，请重试";

export default function MemoryCenter({personaId, initialKind = "batch", initialSelection, conversationId = "", onError, onCloseGuard, onOpenPrompts}:
  {personaId: string; initialKind?: MemoryKind; initialSelection?:MemoryLink; conversationId?: string; onError: (text: string | null)=>void; onCloseGuard?: (guard:()=>boolean)=>void; onOpenPrompts?: (key:string)=>void}) {
  const [kind,setKind] = useState<MemoryKind>(initialKind);
  const [counts,setCounts] = useState<Record<string,number>>({});
  const [items,setItems] = useState<MemoryItem[]>([]);
  const [total,setTotal] = useState(0);
  const [offset,setOffset] = useState(0);
  const [search,setSearch] = useState("");
  const [query,setQuery] = useState("");
  const [filters,setFilters] = useState({status:"",since:"",until:""});
  const [thisConversation,setThisConversation] = useState(false);
  const [trail,setTrail] = useState<MemoryLink[]>(initialSelection?[initialSelection]:[]);
  const selected = trail[trail.length-1];
  const [detail,setDetail] = useState<MemoryDetail|null>(null);
  const [history,setHistory] = useState<MemoryRevision[]>([]);
  const [historyMore,setHistoryMore] = useState(false);
  const [loading,setLoading] = useState(false);
  const [error,setError] = useState<string|null>(null);
  const [editing,setEditing] = useState(false);
  const [title,setTitle] = useState("");
  const [body,setBody] = useState("");
  const [saving,setSaving] = useState(false);
  const [extraBusy,setExtraBusy] = useState(false);
  const savedRevision = useRef("");
  const [notice,setNotice] = useState("");
  const [refresh,setRefresh] = useState(0);
  const saveKey = useRef("");
  const mounted = useRef(true);
  const detailRequests = useRef<AbortController[]>([]);
  const dirty = editing && detail && (title !== detail.title || body !== detail.edit_body);
  const allowLeave = () => !saving && (!dirty || window.confirm("放弃尚未保存的修改？"));
  const guardState = useRef({dirty:false,saving:false});
  guardState.current={dirty:!!dirty,saving};
  useEffect(()=>{
    onCloseGuard?.(()=>!guardState.current.saving && (!guardState.current.dirty || window.confirm("放弃尚未保存的修改？")));
    return ()=>onCloseGuard?.(()=>true);
  },[onCloseGuard]);
  const stage = stages.find(s=>s.kind===kind)!;

  useEffect(()=>{ mounted.current=true; return ()=>{mounted.current=false; detailRequests.current.forEach(c=>c.abort());}; },[]);
  useEffect(()=>{
    const c=new AbortController();
    void api.getMemoryOverview(personaId,c.signal).then(r=>setCounts(r.counts)).catch(e=>{if(!c.signal.aborted)setError(message(e));});
    return ()=>c.abort();
  },[personaId,refresh]);
  useEffect(()=>{
    const c=new AbortController();setLoading(true);setError(null);setItems([]);
    void api.listMemoryItems(personaId,kind,offset,query,thisConversation && ["batch","memory"].includes(kind) ? conversationId : "",c.signal,filters)
      .then(r=>{if(!c.signal.aborted){setItems(r.items);setTotal(r.total);}})
      .catch(e=>{if(!c.signal.aborted)setError(message(e));}).finally(()=>{if(!c.signal.aborted)setLoading(false);});
    return ()=>c.abort();
  },[personaId,kind,offset,query,thisConversation,conversationId,refresh,filters]);
  useEffect(()=>{
    detailRequests.current.forEach(c=>c.abort()); detailRequests.current=[];
    setExtraBusy(false);setEditing(false);setDetail(null);setError(null);setNotice("");
    if(!selected)return;
    const c=new AbortController();setLoading(true);
    void api.getMemoryDetail(personaId,selected,c.signal).then(r=>{
      if(c.signal.aborted)return;setDetail(r);setHistory(r.history.items);setHistoryMore(r.history.has_more);
      if(r.revision_id===savedRevision.current)setNotice("已保存新版本，历史与来源已保留。");
    }).catch(e=>{if(!c.signal.aborted)setError(message(e));}).finally(()=>{if(!c.signal.aborted)setLoading(false);});
    return ()=>c.abort();
  },[personaId,selected,refresh]);

  function choose(next: MemoryKind) {if(!allowLeave())return;setKind(next);setFilters(f=>({...f,status:""}));setOffset(0);setQuery("");setSearch("");setTrail([]);}
  function open(item: MemoryLink) {if(!allowLeave())return;setTrail(old=>[...old,item]);}
  function back() {if(!allowLeave())return;setTrail(old=>old.slice(0,-1));}
  async function more(part: "history"|"links") {
    if(!detail||!selected||extraBusy)return;
    const c=new AbortController();detailRequests.current.push(c);setExtraBusy(true);
    try{
      if(part==="history") {const r=await api.getMemoryHistory(personaId,selected,history.length,c.signal);if(!c.signal.aborted){setHistory(old=>[...old,...r.items]);setHistoryMore(r.has_more);}}
      else {const r=await api.getMemoryDetail(personaId,selected,c.signal,detail.links.length);if(!c.signal.aborted)setDetail(old=>old?{...old,links:[...old.links,...r.links],links_has_more:r.links_has_more}:old);}
    }catch(e){if(!c.signal.aborted)setError(message(e));}finally{if(!c.signal.aborted)setExtraBusy(false);}
  }
  async function save() {
    if(!detail?.revision_id||!selected||saving)return;
    setSaving(true);setError(null);
    try{
      const r=await api.correctMemoryText(personaId,selected,{title,body,expected_revision_id:detail.revision_id,idempotency_key:saveKey.current});
      if(!mounted.current)return;
      savedRevision.current=r.revision_id;setEditing(false);setTrail(old=>[...old.slice(0,-1),{...selected,revision_id:r.revision_id}]);setRefresh(n=>n+1);
    }catch(e){if(mounted.current)setError(message(e));}finally{if(mounted.current)setSaving(false);}
  }
  return <div className="memory-center">
    {onOpenPrompts && <button type="button" className="daily-secondary" onClick={()=>onOpenPrompts(({batch:"distill",memory:"distill",material:"material_judge",topic:"topic_create",card:"reflection",cognition:"cognition_plan",core:"core_residency"} as Record<string,string>)[kind] ?? "distill")}>查看本阶段提示词</button>}
    <nav className="memory-stages" aria-label="记忆阶段">{stages.map(s=><button key={s.kind} type="button" aria-current={kind===s.kind ? "page" : undefined} disabled={saving} onClick={()=>choose(s.kind)}>{s.label}<small>{counts[s.kind] ?? "…"}</small></button>)}</nav>
    {!selected ? <>
      <div className="memory-intro"><h3>{stage.label}</h3><p>{stage.intro}</p></div>
      {kind==="material"&&<details className="memory-existing"><summary>材料处理概览</summary><MaterialPoolPanel key={refresh} personaId={personaId} onError={onError}/></details>}
      {kind==="topic"&&<details className="memory-existing"><summary>候选与摘要概览</summary><TopicDigestPanel key={refresh} personaId={personaId} onError={onError}/></details>}
      {kind==="card"&&<details className="memory-existing" open={initialKind==="card" || undefined}><summary>选择反思卡进行整理</summary><ReflectionReviewPanel key={refresh} personaId={personaId} onError={onError}/></details>}
      {kind==="cognition"&&<details className="memory-existing"><summary>月度认知整理状态</summary><CognitionReviewPanel key={refresh} personaId={personaId} onError={onError}/></details>}
      <form className="memory-search" onSubmit={e=>{e.preventDefault();setOffset(0);setQuery(search);}}><label className="aevora-visually-hidden" htmlFor="memory-search">按标题查找</label><input id="memory-search" value={search} onChange={e=>setSearch(e.target.value)} placeholder="按标题查找" maxLength={200}/><button type="submit" className="daily-secondary">查找</button><button type="button" className="daily-secondary" onClick={()=>setRefresh(n=>n+1)}>刷新</button></form>
      <div className="memory-filters">
        <label>状态<select aria-label="筛选状态" value={filters.status} onChange={e=>{setFilters(f=>({...f,status:e.target.value}));setOffset(0);}}><option value="">全部</option>{({batch:["running","staged","succeeded","failed"],memory:["active","archived","writing","inconsistent"],material:["pending","judging","judged","stalled"],topic:["candidate","active","archived"],card:["active","archived","writing","inconsistent"],cognition:["active","inactive","archived"],core:["active","archived"]} as Record<string,string[]>)[kind]?.map(s=><option key={s} value={s}>{label(s)}</option>)}</select></label>
        <label>创建日期从<input aria-label="开始日期" type="date" value={filters.since} onChange={e=>{setFilters(f=>({...f,since:e.target.value}));setOffset(0);}}/></label>
        <label>到<input aria-label="结束日期" type="date" value={filters.until} onChange={e=>{setFilters(f=>({...f,until:e.target.value}));setOffset(0);}}/></label>
      </div>
      {!!conversationId&&["batch","memory"].includes(kind)&&<label className="memory-filter"><input type="checkbox" checked={thisConversation} onChange={e=>{setThisConversation(e.target.checked);setOffset(0);}}/>只看当前会话</label>}
      {!loading&&!error&&!items.length&&<p className="memory-empty">{query?"没有符合条件的记录。":"这个人格还没有这类记录。"}</p>}
      <div className="memory-list">{items.map(item=><button type="button" key={item.id} onClick={()=>open(item)}><span><strong>{item.title}</strong><small>{new Date(item.created_at).toLocaleString()}</small></span><span className="memory-status">{label(item.status)}</span></button>)}</div>
      <div className="memory-pagination"><button className="daily-secondary" disabled={!offset||loading} onClick={()=>setOffset(Math.max(0,offset-25))}>上一页</button><span>{total} 条记录 · 第 {Math.floor(offset/25)+1} 页</span><button className="daily-secondary" disabled={offset+items.length>=total||loading} onClick={()=>setOffset(offset+25)}>下一页</button></div>
    </> : <>
      <button type="button" className="daily-secondary memory-back" disabled={saving} onClick={back}>返回{trail.length>1?"上一条记录":stage.label}</button>
      <p className="memory-trail">{trail.map(t=>names[t.kind]??(t.kind==="run"?"主题处理记录":"原始对话")).join(" / ")}</p>
      {detail&&<article className="memory-detail">
        <header><h3>{detail.title}</h3><span>{label(detail.status)}{detail.revision_no ? ` · 版本 ${detail.revision_no} · ${label(detail.revision_state??"")}` : ""}</span></header>
        {detail.notes.map((note,i)=><p key={i} className="memory-note">{note}</p>)}
        {notice&&<p role="status">{notice}</p>}
        {editing ? <form className="memory-editor" onSubmit={e=>{e.preventDefault();void save();}}>
          <label>标题<input required maxLength={200} value={title} disabled={saving} onChange={e=>{setTitle(e.target.value);saveKey.current=api.newIdempotencyKey();}}/></label>
          <label>正文<textarea required rows={12} maxLength={detail.body_limit ?? 100000} value={body} disabled={saving} onChange={e=>{setBody(e.target.value);saveKey.current=api.newIdempotencyKey();}}/></label>
          {detail.kind==="core"&&<small>核心记忆沿用第一人称表达。</small>}
          <p>保存会生成新版本，保留历史与来源。已有下游内容不会立即重写；新版按后续流程参与处理。</p>
          <div className="memory-actions"><button className="daily-primary" disabled={saving||!dirty}>{saving?"正在保存…":"保存为新版本"}</button><button type="button" className="daily-secondary" disabled={saving} onClick={()=>{if(allowLeave())setEditing(false);}}>取消编辑</button></div>
        </form> : <>
          {detail.body ? (["user","assistant"].includes(detail.kind) ? <pre className="memory-source">{detail.body}</pre> : <MarkdownMessage content={detail.revision_id ? detail.edit_body : detail.body}/>) : <p className="memory-empty">这条记录尚无已保存正文。</p>}
          {detail.editable&&<button type="button" className="daily-secondary" onClick={()=>{setTitle(detail.title);setBody(detail.edit_body);saveKey.current=api.newIdempotencyKey();setEditing(true);}}>编辑当前版本</button>}
        </>}
        {detail.kind==="assistant"&&detail.conversation_id&&<MessageRecall key={detail.id} conversationId={detail.conversation_id} messageId={detail.id}/>}
        {detail.records.length>0&&<section className="memory-records"><h4>处理记录</h4>{detail.records.map((r,i)=><div key={i}><strong>{r.title}</strong><p>{r.text}</p></div>)}{detail.records_truncated&&<p>这里只展示最近100条处理记录。</p>}</section>}
        {detail.links.length>0&&<section><h4>来源与关联</h4><div className="memory-links">{detail.links.map((link,i)=><button type="button" key={`${link.kind}:${link.id}:${link.revision_id}:${i}`} disabled={saving} onClick={()=>open(link)}><strong>{link.title}</strong><small>{link.relation}</small></button>)}</div>{detail.links_has_more&&<button className="daily-secondary" disabled={extraBusy||saving} onClick={()=>void more("links")}>查看更多关联</button>}</section>}
        {!!detail.revision_id&&<section><h4>版本历史</h4>{detail.revision_state==="superseded"&&<button className="daily-secondary" disabled={saving} onClick={()=>open({...detail,revision_id:null})}>查看当前版本</button>}
          <div className="memory-versions">{history.map(r=><button type="button" key={r.id} disabled={saving||r.id===detail.revision_id} onClick={()=>open({...detail,revision_id:r.id})}>版本 {r.revision_no} · {label(r.state)}<small>{new Date(r.created_at).toLocaleString()}</small></button>)}</div>
          {historyMore&&<button className="daily-secondary" disabled={extraBusy||saving} onClick={()=>void more("history")}>更早版本</button>}
        </section>}
      </article>}
    </>}
    {loading&&<p role="status">正在读取记忆记录…</p>}
    {error&&<div role="alert" className="memory-error"><p>{error}</p><button type="button" className="daily-secondary" disabled={saving} onClick={()=>{if(allowLeave())setRefresh(n=>n+1);}}>重新读取</button>{editing&&<p>修改内容仍在编辑框中。版本冲突时请先复制草稿，再重新读取核对。</p>}</div>}
  </div>;
}
