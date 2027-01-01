import { useCallback, useEffect, useState } from "react";
import { inspectBookMemory, type BookMemoryRow, type BookMemoryView } from "../../api/readingMemory";
import { errorMessage } from "../../format";
import BookContextPreview, { MEMORY_SHELVES } from "./BookContextPreview";
import "./BookMemoryTab.css";

function rowStatus(row: BookMemoryRow, available: boolean) {
  if (row.private) return "仅自己可见";
  if (row.stale) return "待更新";
  if (!available) return "";
  if (row.excerpt !== null) return row.excerpt === row.body ? "已带入" : "部分缩短";
  return row.candidate ? "部分未带入" : "未入选";
}

function MemoryIndex({ data }: { data: BookMemoryView }) {
  const [query, setQuery] = useState("");
  const q = query.trim().toLowerCase();
  return (
    <>
      <input
        className="rr-input"
        type="search"
        aria-label="搜索书籍记忆"
        placeholder="搜人物、事件或手记中的一句话"
        value={query}
        onChange={(e) => setQuery(e.target.value)}
      />
      <p>
        仅列出你在本轮可见的资料。人物与事件按当前进度显示。
        {data.preview && "未入选的资料可能超出最近取材范围，或当前不可供伙伴读取。"}
      </p>
      {MEMORY_SHELVES.map(([key, name]) => {
        const rows = data.groups[key].filter((r) => !q || (r.title + " " + r.body).toLowerCase().includes(q));
        return (
          <details className="rr-index-section" key={key + (q ? ":search" : "")} open={q ? true : undefined}>
            <summary>{name}<small>{rows.length} 条</small></summary>
            {!rows.length && <p>{q ? "没有匹配的内容" : "本轮暂无可见记录"}</p>}
            {rows.map((r) => (
              <details className="rr-index-row" key={r.id}>
                <summary>{r.title}<small>{rowStatus(r, !!data.preview)}</small></summary>
                <p>{r.chapter !== null && `第 ${r.chapter + 1} 章 · `}{r.manual ? "手动修订" : "保存内容"}</p>
                <blockquote>{r.body}</blockquote>
                {r.excerpt !== null && r.excerpt !== r.body && (
                  <>
                    <p>本次带入的节选</p>
                    <blockquote>{r.excerpt}</blockquote>
                  </>
                )}
              </details>
            ))}
          </details>
        );
      })}
    </>
  );
}

export default function BookMemoryTab({ spaceId }: { spaceId: string }) {
  const [data, setData] = useState<BookMemoryView | null>(null);
  const [error, setError] = useState("");
  const [preview, setPreview] = useState(false);
  const [revision, setRevision] = useState(0);

  const refresh = useCallback(() => {
    setError("");
    setRevision((n) => n + 1);
  }, []);

  useEffect(() => {
    let current = true;
    inspectBookMemory(spaceId)
      .then((result) => {
        if (current) setData(result);
      })
      .catch((e) => {
        if (current) setError(errorMessage(e));
      });
    return () => {
      current = false;
    };
  }, [spaceId, revision]);

  return (
    <div className="rr-memory-index">
      <header>
        <strong>{data ? `《${data.title}》 · 第 ${data.round} 轮` : "书籍记忆"}</strong>
        <button
          className="rr-btn"
          type="button"
          disabled={!data && !error}
          onClick={() => {
            setError("");
            setData(null);
            setRevision((n) => n + 1);
          }}
        >
          刷新
        </button>
      </header>
      <nav aria-label="记忆视图">
        <button type="button" aria-pressed={!preview} onClick={() => setPreview(false)}>记忆目录</button>
        <button type="button" aria-pressed={preview} onClick={() => setPreview(true)}>上下文预览</button>
      </nav>
      {data ? (
        preview ? <BookContextPreview data={data} onRefresh={refresh} /> : <MemoryIndex data={data} />
      ) : (
        <p role="status">{error || "正在读取本轮记忆…"}</p>
      )}
    </div>
  );
}
