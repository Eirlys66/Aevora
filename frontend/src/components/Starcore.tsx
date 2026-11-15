import {useEffect,useRef,useState} from "react";
import * as api from "../api";
import {useStarcoreCounts} from "../ui/useStarcoreCounts";
import "./Starcore.css";
const sections=[{key:"action",title:"需要你处理",subtitle:"暂停的事情，等你决定下一步。",empty:"目前没有需要你处理的事项。"},{key:"reply",title:"未读回复",subtitle:"已经保存、还未被你看到的回复。",empty:"暂时没有未读回复。"},{key:"recovered",title:"已恢复",subtitle:"有过卡点，后来已经完成或恢复条件。",empty:"有新的恢复记录时，会留在这里。"}] as const;
const time=(value:string)=>new Date(value).toLocaleString("zh-CN",{month:"numeric",day:"numeric",hour:"2-digit",minute:"2-digit"});
function Notices({section}:{section:typeof sections[number]}){
 const [items,setItems]=useState<api.StarcoreNotice[]>([]),[cursor,setCursor]=useState<number|null>(null),[busy,setBusy]=useState(true),[error,setError]=useState("");
 const generation=useRef(0),expanded=useRef(false);
 const load=async(more=false)=>{const current=++generation.current;if(more)expanded.current=true;setBusy(true);setError("");try{const r=await api.getStarcoreNotices(section.key,more?cursor??undefined:undefined);if(current!==generation.current)return;setItems(old=>more?[...old,...r.items.filter(n=>!old.some(o=>o.id===n.id))]:r.items);setCursor(r.next_before);}catch{if(current===generation.current)setError("暂时无法读取这组动态，请重试。");}finally{if(current===generation.current)setBusy(false);}};
 const loadRef=useRef(load);loadRef.current=load;
 useEffect(()=>{
  const refresh=()=>{if(document.visibilityState==="visible"&&!expanded.current)void loadRef.current();};
  const manual=()=>{expanded.current=false;refresh();};
  void loadRef.current();const timer=window.setInterval(refresh,20000);
  document.addEventListener("visibilitychange",refresh);window.addEventListener("focus",refresh);window.addEventListener("aevora-notifications-changed",refresh);window.addEventListener("aevora-notifications-refresh",manual);
  return()=>{generation.current++;window.clearInterval(timer);document.removeEventListener("visibilitychange",refresh);window.removeEventListener("focus",refresh);window.removeEventListener("aevora-notifications-changed",refresh);window.removeEventListener("aevora-notifications-refresh",manual);};
 },[section.key]);
 const unread=items.filter(n=>!n.read_at&&(section.key!=="reply")).map(n=>n.id);
 async function read(){try{for(let offset=0;offset<unread.length;offset+=100){const ids=unread.slice(offset,offset+100);await api.readStarcoreNotices(ids);setItems(old=>old.map(n=>ids.includes(n.id)?{...n,read_at:n.read_at??new Date().toISOString()}:n));}window.dispatchEvent(new Event("aevora-notifications-changed"));}catch{setError("未能确认已读，请重试。事项的处理状态没有改变。");}}
 return <section className={`starcore-section starcore-${section.key}`} aria-labelledby={`starcore-${section.key}`}>
  <header className="starcore-section-head"><div><h2 id={`starcore-${section.key}`}><span aria-hidden="true">{section.key==="action"?"◇":section.key==="reply"?"☾":"✧"}</span>{section.title}</h2><p>{section.subtitle}</p></div>{unread.length>0&&<button type="button" onClick={()=>void read()}>已展示项标为已读</button>}</header>
  <div className="starcore-notices">{items.filter(n=>section.key!=="reply"||!n.read_at).map(n=><article key={n.id} className={`starcore-notice${n.read_at?" is-read":""}`}>
   <div className="starcore-notice-meta"><span>{n.persona_name??"Aevora"}{n.conversation_name&&` · ${n.conversation_name}`}</span><time dateTime={n.updated_at}>{time(n.updated_at)}</time></div>
   <h3>{!n.read_at&&<span className="starcore-unread-dot" aria-label="未读"/>}{n.title}</h3><p>{n.body}</p>
   <div className="starcore-notice-foot"><small>{section.key==="action"?"查看或标为已读不会自动重试":section.key==="reply"?"看到回复即可，不必再接话":n.resolved_at?"已确认状态恢复":"处理已完成"}</small>{n.target?<a href={`#${n.target}`}>{n.category==="reply"?"查看回复":n.source_kind==="models"?"前往配置":n.kind==="t1_paused"?"查看整理设置":"查看记录"}<span aria-hidden="true"> →</span></a>:<span>来源已不可用</span>}</div>
  </article>)}</div>
  {!busy&&!error&&!items.some(n=>section.key!=="reply"||!n.read_at)&&<p className="starcore-empty">{section.empty}</p>}
  {error&&<p role="alert" className="starcore-error">{error}<button onClick={()=>void load()}>重试</button></p>}
  {busy&&<p className="starcore-loading" role="status">正在收集星光…</p>}
  {cursor&&!busy&&<button className="starcore-more" onClick={()=>void load(true)}>查看更早的记录</button>}
 </section>;
}
export default function Starcore(){
 const counts=useStarcoreCounts();
 return <main className="aevora-ui starcore-page"><div className="starcore-sheet">
  <header className="starcore-heading"><a className="starcore-back" href="#/home" aria-label="返回欢迎页">←</a><div><p className="starcore-wordmark">Aevora</p><h1>星核</h1><p>通知中心</p></div><span className="starcore-heading-star" aria-hidden="true">✦</span></header>
  <div className="starcore-intro"><span className="starcore-emblem" aria-hidden="true"><img src="/welcome/starcore-overlay.webp" alt=""/></span><div><p>留给你的星光回响</p><span>{counts?`${counts.reply.unread} 条未读回复 · ${counts.action.total} 项待处理`:"你的回复与处理动态，都会在这里。"}</span></div><button className="starcore-refresh" onClick={()=>window.dispatchEvent(new Event("aevora-notifications-refresh"))}>刷新动态</button></div>
  {sections.map(section=><Notices key={section.key} section={section}/>)}
  <footer className="starcore-footer">✧<span>回复、整理与恢复，都有迹可循。</span>✧</footer>
 </div></main>;
}
