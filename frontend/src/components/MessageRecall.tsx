import { useEffect, useId, useState } from "react";
import { getDailyMessageRecall, type DailyMessageRecall } from "../api";
import { ChatIcon } from "./ChatChrome";

/** One lazy, read-only request per opened formal reply; the bubble stays untouched. */
export default function MessageRecall({ conversationId, messageId }: { conversationId: string; messageId: string }) {
  const [open, setOpen] = useState(false);
  const [data, setData] = useState<DailyMessageRecall | null>(null);
  const [error, setError] = useState(false);
  const [retry, setRetry] = useState(0);
  const panelId = useId();
  useEffect(() => {
    if (!open || data) return;
    const controller = new AbortController();
    setError(false);
    getDailyMessageRecall(conversationId, messageId, controller.signal)
      .then((result) => { if (!controller.signal.aborted) setData(result); })
      .catch(() => { if (!controller.signal.aborted) setError(true); });
    return () => controller.abort();
  }, [conversationId, messageId, open, data, retry]);
  const caption = data?.state === "empty" ? "本条未召回记忆" : data?.state === "unavailable" ? "本条暂无召回记录" : "点击查看本条召回了什么……";
  return <div className="chat-message-recall">
    <button className="chat-recall-toggle" aria-expanded={open} aria-controls={panelId} onClick={() => setOpen(!open)}>
      <ChatIcon name="recall" /><span>{caption}</span><ChatIcon name="chevron" />
    </button>
    {open && <section className="chat-recall-panel" id={panelId} aria-label="本条召回的记忆">
      {!data && !error && <p className="chat-recall-note" role="status">正在读取当次召回记录…</p>}
      {error && <div className="chat-recall-note" role="status"><p>暂时无法读取召回记录。</p><button className="chat-recall-retry" onClick={() => setRetry(retry + 1)}>重新读取</button></div>}
      {data?.state === "empty" && <p className="chat-recall-note">本条回复没有新召回并注入的记忆。</p>}
      {data?.state === "unavailable" && <p className="chat-recall-note">{data.reason === "integrity" ? "本条召回记录暂时无法完整读取。" : "本条暂无可确认的召回记录，不能据此判断当时没有召回。"}</p>}
      {data?.state === "partial" && <p className="chat-recall-note">{data.reason === "legacy" ? "以下是保存下来的历史片段，当时的完整确认信息不可用。" : "部分召回记录无法完整读取，以下仅展示校验通过的片段。"}</p>}
      {data && data.items.length > 0 && <>
        <p className="chat-recall-note">当次保存的召回原文片段 · {data.items.length} 条</p>
        {data.items.map((item) => <article className="chat-recall-item" key={item.id}>
          <header><h4>{item.title}</h4><small>{item.source_kind === "topic_digest" ? "主题摘要片段" : "记忆片段"}{item.paragraph_no ? ` · 第 ${item.paragraph_no} 段` : ""}</small></header>
          {item.preceding_content && <div className="chat-recall-preceding"><small>随片段注入的前文</small><div className="chat-recall-text">{item.preceding_content}</div></div>}
          <div className="chat-recall-text">{item.content}</div>
        </article>)}
      </>}
    </section>}
  </div>;
}
