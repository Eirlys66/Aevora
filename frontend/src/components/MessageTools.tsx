import { useEffect, useId, useState } from "react";
import { getDailyMessageTools, type DailyMessageTools } from "../api";
import { ChatIcon } from './ChatChrome';
import {SavedToolDialog} from './ChatPresentation';

const labels = { completed: "完成", failed: "失败", unknown: "结果未确认" };

/** Owner-visible durable evidence; opening this never invokes a model or tool. */
export default function MessageTools({ conversationId, messageId, count }: {
  conversationId: string; messageId: string; count: number;
}) {
  const [open, setOpen] = useState(false);
  const [data, setData] = useState<DailyMessageTools | null>(null);
  const [offset, setOffset] = useState(0);
  const [retry, setRetry] = useState(0);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState(false);
  const panelId = useId();
  const [selected,setSelected]=useState<{item:DailyMessageTools['items'][number];tab:'arguments'|'result'}|null>(null);
  useEffect(() => {
    if (!open || (data && data.offset === offset)) return;
    const controller = new AbortController();
    setBusy(true); setError(false);
    getDailyMessageTools(conversationId, messageId, offset, controller.signal).then(next => {
      if (!controller.signal.aborted) setData(old => ({ ...next,
        items: offset && old ? [...old.items, ...next.items] : next.items }));
    }).catch(() => { if (!controller.signal.aborted) setError(true); })
      .finally(() => { if (!controller.signal.aborted) setBusy(false); });
    return () => controller.abort();
    // Cache already-read pages while this reply is mounted.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [open, offset, retry, conversationId, messageId]);
  return <div className="chat-message-tools">
    <button className="chat-recall-toggle chat-tools-toggle" aria-expanded={open}
      aria-controls={panelId} onClick={() => setOpen(!open)}>
      <ChatIcon name="tools" /><span>工具记录 · {data?.total ?? count} 项</span>
      <ChatIcon name="chevron" />
    </button>
    {open && <section className="chat-recall-panel chat-tools-panel" id={panelId} aria-label="本条工具记录">
      {busy && <p className="chat-recall-note" role="status">正在读取工具记录…</p>}
      {error && <div className="chat-recall-note" role="status">暂时无法读取工具记录。 <button
        className="chat-recall-retry" onClick={() => setRetry(retry + 1)}>重新读取</button></div>}
      {data?.state === "partial" && <p className="chat-recall-note">部分记录无法完整读取，以下只展示校验通过的内容。</p>}
      {data?.state === "empty" && <p className="chat-recall-note">没有保存下来的工具调用记录。</p>}
      {data?.items.map(item => <article className="chat-tool-record" key={item.id}>
        <header><strong>{item.name}</strong><span data-status={item.status}>{labels[item.status]}</span></header>
        {item.attempt_status !== "completed" && <p className="chat-recall-note">来自第 {item.attempt_no} 次尝试，该次回复未完成。</p>}
        <button className="chat-tool-call" onClick={()=>setSelected({item,tab:'arguments'})}>查看调用参数 <span>{item.arguments.slice(0,40)}</span></button>
        <button className="chat-tool-result" onClick={()=>setSelected({item,tab:'result'})}>查看执行结果 <span>{item.result.slice(0,120)||'结果未确认'}</span></button>
      </article>)}
      {data?.has_more && <button className="chat-recall-retry" disabled={busy}
        onClick={() => setOffset(data.next_offset)}>继续查看</button>}
    </section>}
    {selected&&<SavedToolDialog title={selected.item.name} initialTab={selected.tab} data={{...selected.item,state:selected.item.result?'available':'partial'}} onClose={()=>setSelected(null)}/>}
  </div>;
}
