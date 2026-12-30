import { useEffect, useState } from "react";
import { inspectBookMemory, type BookMemoryRow, type BookMemoryView } from "../../api/readingMemory";
import { errorMessage } from "../../format";
import "./BookMemoryTab.css";

const shelves = [
  ["recent_chapter_summaries", "章节摘要"],
  ["stage_summaries", "阶段摘要"],
  ["facts", "人物与事件"],
  ["annotation_digests", "批注摘要"],
  ["latest_journals", "阅读手记"],
] as const;

function status(row: BookMemoryRow, available: boolean) {
  if (row.private) return "仅自己可见";
  if (row.stale) return "待更新";
  if (!available) return "";
  if (row.excerpt !== null) return row.excerpt === row.body ? "已带入" : "带入节选";
  return row.candidate ? "预算裁去" : "未入选";
}

function MemoryIndex({ data }: { data: BookMemoryView }) {
  const [query, setQuery] = useState("");
  const q = query.trim().toLowerCase();
  return <>
    <input className="rr-input" type="search" aria-label="搜索书籍记忆" placeholder="搜人物、事件或手记中的一句话" value={query} onChange={e => setQuery(e.target.value)} />
    <p>仅列出你在本轮可见的资料。人物与事件按当前进度显示。{data.preview && "未入选的资料可能超出最近取材范围，或当前不可供伙伴读取。"}</p>
    {shelves.map(([key, name]) => {
      const rows = data.groups[key].filter(r => !q || (r.title + " " + r.body).toLowerCase().includes(q));
      return <details className="rr-index-section" key={key + (q ? ":search" : "")} open={q ? true : undefined}>
        <summary>{name}<small>{rows.length} 条</small></summary>
        {!rows.length && <p>{q ? "没有匹配的内容" : "本轮暂无可见记录"}</p>}
        {rows.map(r => <details className="rr-index-row" key={r.id}>
          <summary>{r.title}<small>{status(r, !!data.preview)}</small></summary>
          <p>{r.chapter !== null && `第 ${r.chapter + 1} 章 · `}{r.manual ? "手动修订" : "保存内容"}</p>
          <blockquote>{r.body}</blockquote>
          {r.excerpt !== null && r.excerpt !== r.body && <>
            <p>本次带入的节选</p><blockquote>{r.excerpt}</blockquote>
          </>}
        </details>)}
      </details>;
    })}
  </>;
}

function ContextPreview({ data }: { data: BookMemoryView }) {
  const p = data.preview;
  if (!p) return <p role="status">{data.reason}</p>;
  const items = Object.values(data.groups).flat();
  const dropped = items.filter(r => r.candidate && r.excerpt === null);
  return <>
    <p>如果{data.persona}现在调取前情，会带上什么？这里只展示你可见的部分。预览不会调用模型或记录略读。</p>
    <div className="rr-index-meter">
      <strong>前情约 {p.size.toLocaleString()} 字符</strong>
      <meter min={0} max={p.budget} value={Math.min(p.size, p.budget)} aria-label="前情预算使用量" />
      <p>目标 {p.budget.toLocaleString()} 字符，含结构和来源。{p.trimmed ? "已分层压缩。" : "未触发预算压缩。"}书签与待回复优先保留，可能超出目标。</p>
    </div>
    <h4>上次停下的地方</h4>
    <p>{p.chapter === null ? "伙伴还没有保存阅读位置" : `伙伴读到第 ${p.chapter + 1} 章`}</p>
    <p>本轮已打开 {p.opened} 章 · {p.ahead ? "允许超前阅读" : "按已打开章节阅读"}</p>
    {p.bookmarks.map((text, i) => <blockquote key={i}>书签 · {text}</blockquote>)}
    {p.pending.map((text, i) => <blockquote key={i}>待回复 · {text}</blockquote>)}
    {shelves.map(([key, name]) => {
      const rows = data.groups[key].filter(r => r.excerpt !== null);
      return rows.length > 0 && <section key={key}>
        <h4>{name} · {rows.length}</h4>
        {rows.map(r => <div key={r.id}><p>{r.title}</p><blockquote>{r.excerpt}</blockquote></div>)}
      </section>;
    })}
    {p.fallback.length > 0 && <section><h4>摘要不足，补入附近原文</h4>
      {p.fallback.map((text, i) => <blockquote key={i}>{text}</blockquote>)}</section>}
    {!p.fallback.length && !items.some(r => r.excerpt !== null) && <p>这次没有可展示的摘要、手记或原文。</p>}
    {dropped.length > 0 && <details className="rr-index-section">
      <summary>因预算未带入<small>{dropped.length} 条</small></summary>
      {dropped.map(r => <p key={r.id}>{r.title}</p>)}
    </details>}
  </>;
}

export default function BookMemoryTab({ spaceId }: { spaceId: string }) {
  const [data, setData] = useState<BookMemoryView | null>(null);
  const [error, setError] = useState("");
  const [preview, setPreview] = useState(false);
  const [revision, setRevision] = useState(0);
  useEffect(() => {
    let current = true;
    inspectBookMemory(spaceId).then(result => {
      if (current) setData(result);
    }).catch(e => { if (current) setError(errorMessage(e)); });
    return () => { current = false; };
  }, [spaceId, revision]);

  return <div className="rr-memory-index">
    <header><strong>{data ? `《${data.title}》 · 第 ${data.round} 轮` : "书籍记忆"}</strong>
      <button className="rr-btn" type="button" disabled={!data && !error} onClick={() => {
        setError(""); setData(null); setRevision(n => n + 1);
      }}>刷新</button>
    </header>
    <nav aria-label="记忆视图">
      <button type="button" aria-pressed={!preview} onClick={() => setPreview(false)}>记忆目录</button>
      <button type="button" aria-pressed={preview} onClick={() => setPreview(true)}>上下文预览</button>
    </nav>
    {data ? (preview ? <ContextPreview data={data} /> : <MemoryIndex data={data} />)
      : <p role="status">{error || "正在读取本轮记忆…"}</p>}
  </div>;
}
