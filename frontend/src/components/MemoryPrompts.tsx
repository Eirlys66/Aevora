import {useEffect, useRef, useState} from "react";
import * as api from "../api";
import type {MemoryPrompt} from "../api";
import "./MemoryPrompts.css";

const roleLabels: Record<string,string> = {"memory_processing / user_profile":"记忆处理模型／近况维护模型",cognition_processing:"认知处理模型",user_profile:"用户近况维护模型",memory_processing:"记忆处理模型",nightly_processing:"夜间整理模型",reading_processing:"阅读整理模型",assistant_primary:"主聊天模型",reranker:"精排模型"};
const errorText = (e: unknown) => e instanceof Error ? e.message : "操作失败，请重试";
const dateText = (s: string | null) => !s || s === "builtin" ? "系统默认" : new Date(s).toLocaleString("zh-CN");

export default function MemoryPrompts({initialKey = "distill_atomic", onCloseGuard}: {
  initialKey?: string; onCloseGuard: (guard:()=>boolean)=>void;
}) {
  const [items,setItems] = useState<MemoryPrompt[]>([]);
  const [selected,setSelected] = useState(initialKey);
  const [draft,setDraft] = useState("");
  const [busy,setBusy] = useState(false);
  const [loading,setLoading] = useState(true);
  const [error,setError] = useState("");
  const [notice,setNotice] = useState("");
  const [refresh,setRefresh] = useState(0);
  const item = items.find(i=>i.key===selected);
  const dirty = !!item && draft !== item.body;
  const state = useRef({dirty:false,busy:false});
  state.current.dirty = dirty;
  const mounted = useRef(true);
  const saveRequest = useRef("");
  const rollbackRequest = useRef("");
  const canLeave = () => !state.current.busy && (!state.current.dirty || window.confirm("放弃尚未保存的提示词修改？"));
  useEffect(()=>{
    mounted.current=true;
    onCloseGuard(canLeave);
    const unload = (e: BeforeUnloadEvent) => {if(state.current.dirty || state.current.busy){e.preventDefault();e.returnValue="";}};
    window.addEventListener("beforeunload",unload);
    return ()=>{mounted.current=false;onCloseGuard(()=>true);window.removeEventListener("beforeunload",unload);};
  },[onCloseGuard]);
  useEffect(()=>{
    const controller=new AbortController();setLoading(true);setError("");
    void api.getMemoryPrompts(controller.signal).then(data=>{
      if(controller.signal.aborted)return;
      setItems(data.items);
      const next=data.items.find(i=>i.key===initialKey) ?? data.items[0];
      if(next){setSelected(next.key);setDraft(next.body);}
      saveRequest.current="";rollbackRequest.current="";
    }).catch(e=>{if(!controller.signal.aborted)setError(errorText(e));})
      .finally(()=>{if(!controller.signal.aborted)setLoading(false);});
    return ()=>controller.abort();
  },[refresh,initialKey]);
  const choose = (next: MemoryPrompt) => {
    if(next.key===selected || !canLeave())return;
    setSelected(next.key);setDraft(next.body);setError("");setNotice("");saveRequest.current="";rollbackRequest.current="";
  };
  const apply = async (rollback=false) => {
    if(!item || state.current.busy)return;
    if(rollback && (!item.previous || !window.confirm("回退到上一版？当前版本将被替换，回退后不能再次回退。")))return;
    state.current.busy=true;setBusy(true);setError("");setNotice("");
    const ref=rollback ? rollbackRequest : saveRequest;
    if(!ref.current)ref.current=api.newIdempotencyKey();
    try {
      const args={expected_revision:item.revision,request_id:ref.current};
      const result=rollback ? await api.rollbackMemoryPrompt(item.key,args) : await api.saveMemoryPrompt(item.key,{...args,body:draft});
      if(!mounted.current)return;
      setItems(old=>old.map(i=>i.key===result.key ? result : i));setDraft(result.body);
      saveRequest.current="";rollbackRequest.current="";
      setNotice(result.warning ? `${rollback ? "已回退" : "已保存"}，但说明过长时会跳过自动信封目录，聊天不受影响；原因见上方提示。`
        : rollback ? "已回退。从下一次调用开始使用；当前没有可回退的上一版。"
        : "已保存。从下一次调用开始使用，正在进行的调用保持原样。");
    } catch(e) {if(mounted.current)setError(errorText(e));}
    finally {state.current.busy=false;if(mounted.current)setBusy(false);}
  };
  return <div className="memory-prompts">
    <p className="prompt-intro">所有人格共用。修改只影响后续调用，已有记忆保持原样；每项只保留当前版和上一版。</p>
    {loading && <p role="status">正在读取提示词…</p>}
    {error && <div className="prompt-error" role="alert"><p>{error}</p><button className="daily-secondary" disabled={busy} onClick={()=>{if(canLeave()){setNotice("");setRefresh(n=>n+1);}}}>重新读取</button></div>}
    {!loading && <label className="prompt-selector">选择整理环节<select aria-label="选择提示词环节" value={selected} disabled={busy} onChange={e=>{const next=items.find(i=>i.key===e.target.value);if(next)choose(next);}}>{[...new Set(items.map(i=>i.group))].map(group=><optgroup key={group} label={group}>{items.filter(i=>i.group===group).map(i=><option key={i.key} value={i.key}>{i.label}</option>)}</optgroup>)}</select></label>}
    {!loading && <div className="prompt-layout"><nav className="prompt-nav" aria-label="记忆提示词环节">
      {[...new Set(items.map(i=>i.group))].map(group=><section key={group}><h3>{group}</h3>{items.filter(i=>i.group===group).map(i=><button key={i.key} type="button" disabled={busy} aria-current={i.key===selected ? "page" : undefined} onClick={()=>choose(i)}>{i.label}</button>)}</section>)}
    </nav>
    {item && <section className="prompt-editor" aria-label="提示词编辑">
      <header><p className="prompt-eyebrow">全局通用 · {item.group}</p><h3>{item.label}</h3><p>{item.description}</p><small>使用模型：{roleLabels[item.role] ?? item.role} · 当前保存：{dateText(item.saved_at)}</small></header>
      <p className="prompt-availability">{item.availability}</p>
      {item.warning && <p className="prompt-warning" role="status">{item.warning}</p>}
      <form onSubmit={e=>{e.preventDefault();void apply();}}>
        <label htmlFor="memory-prompt-body">整理要求</label>
        <p className="prompt-hint">可修改写作风格、保留重点、判断标准、示例和详细程度。双花括号中的称呼或任务类型会由系统填入；JSON 格式由程序固定。</p>
        <textarea id="memory-prompt-body" value={draft} maxLength={item.max_body_chars} rows={17} disabled={busy} spellCheck={false} onChange={e=>{setDraft(e.target.value);saveRequest.current="";setNotice("");}}/>
        <div className="prompt-count">{draft.length.toLocaleString()} / {item.max_body_chars.toLocaleString()} 字{dirty ? " · 有未保存修改" : ""}</div>
        <div className="prompt-actions">
          <button className="daily-primary" type="submit" disabled={busy || !dirty || !draft.trim()}>{busy ? "处理中…" : "保存并应用"}</button>
          <button className="daily-secondary" type="button" disabled={busy || !dirty} onClick={()=>{setDraft(item.body);saveRequest.current="";setError("");setNotice("");}}>撤销草稿</button>
          <button className="daily-secondary" type="button" disabled={busy || dirty || !item.previous} onClick={()=>void apply(true)}>回退到上一版</button>
        </div>
      </form>
      {notice && <p className="prompt-notice" role="status">{notice}</p>}
      <details className="prompt-fixed" key={`${item.key}:fixed`}><summary>输出格式与程序约束（只读）</summary><pre>{item.fixed}</pre><p>输入资料仍由原链路组装，来源、人格边界、字段和动作校验保持不变。</p></details>
      <details className="prompt-previous" key={`${item.key}:${item.revision}`}><summary>上一版{item.previous ? ` · ${dateText(item.previous.saved_at)}` : " · 暂无可回退版本"}</summary>
        {item.previous ? <><p>回退会恢复以下整理要求并清除上一版；回退后只能继续修改当前版本。</p><pre>{item.previous.body}</pre></> : <p>修改并保存当前版本后，这里才会保留一份上一版。</p>}
      </details>
    </section>}
    </div>}
  </div>;
}
