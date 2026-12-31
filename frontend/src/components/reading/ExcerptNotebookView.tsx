import { useCallback, useEffect, useState } from "react";
import { listReadingExcerpts, type ReadingHighlight } from "../../api/reading";
import { errorMessage } from "../../format";

export default function ExcerptNotebookView({
  onJump,
  onError,
}: {
  onJump: (item: ReadingHighlight) => void;
  onError: (msg: string | null) => void;
}) {
  const [query, setQuery] = useState("");
  const [items, setItems] = useState<ReadingHighlight[]>([]);
  const [loading, setLoading] = useState(true);

  const load = useCallback(async (q: string) => {
    setLoading(true);
    try {
      const res = await listReadingExcerpts({ q: q.trim() || undefined });
      setItems(res.excerpts);
    } catch (e) {
      onError(errorMessage(e));
    } finally {
      setLoading(false);
    }
  }, [onError]);

  useEffect(() => {
    void load("");
  }, [load]);

  return (
    <div className="rr-scroll">
      <div className="rr-shelf-inner">
        <div className="rr-row">
          <input
            className="rr-input"
            style={{ flex: 1, maxWidth: 420 }}
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            onKeyDown={(e) => { if (e.key === "Enter") void load(query); }}
            placeholder="搜索摘抄原句、批注或书名…"
          />
          <button type="button" className="rr-btn is-primary" onClick={() => void load(query)}>搜索</button>
        </div>
        {loading && <p className="rr-muted">正在翻开摘抄本…</p>}
        {!loading && items.length === 0 && (
          <div className="rr-panel-card"><p className="rr-muted" style={{ margin: 0 }}>还没有收藏的摘抄。在阅读时选中文字即可划线并加入摘抄本。</p></div>
        )}
        {items.map((item) => (
          <article key={item.id} className="rr-list-item">
            <div className="rr-meta-row">
              <strong>《{item.book_title || "书籍"}》</strong>
              {item.persona_label && <span className="rr-badge is-brass">共读 · {item.persona_label}</span>}
              <span className="rr-badge">{item.author_kind === "user" ? "我" : "他"}</span>
              <span>第 {item.chapter_index + 1} 章</span>
              <span>{item.visibility === "private" ? "仅自己可见" : "共读可见"}</span>
            </div>
            <blockquote className="rr-quote">{item.quote_text}</blockquote>
            {item.note_text && <p style={{ margin: 0, fontSize: 13 }}>{item.note_text}</p>}
            <div className="rr-actions">
              <button type="button" className="rr-btn" onClick={() => onJump(item)}>回到原句</button>
            </div>
          </article>
        ))}
      </div>
    </div>
  );
}
