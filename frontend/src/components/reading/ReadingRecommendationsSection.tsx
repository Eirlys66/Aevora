import { useEffect, useState } from "react";
import type { DailyPersona } from "../../api/personas";
import {
  createReadingRecommendation,
  updateReadingRecommendation,
  type ReadingBook,
  type ReadingRecommendation,
} from "../../api/reading";
import { errorMessage } from "../../format";

export default function ReadingRecommendationsSection({
  books,
  recs,
  personas,
  defaultPersonaId,
  onReload,
  onError,
}: {
  books: ReadingBook[];
  recs: ReadingRecommendation[];
  personas: DailyPersona[];
  defaultPersonaId: string;
  onReload: () => Promise<void>;
  onError: (msg: string | null) => void;
}) {
  const [recTitle, setRecTitle] = useState("");
  const [recReason, setRecReason] = useState("");
  const [recBookId, setRecBookId] = useState("");
  const [recPersonaId, setRecPersonaId] = useState(defaultPersonaId);

  useEffect(() => {
    if (!recPersonaId && defaultPersonaId) setRecPersonaId(defaultPersonaId);
  }, [defaultPersonaId, recPersonaId]);

  async function handleCreateRec() {
    if (!recTitle.trim() || !recPersonaId) return;
    try {
      await createReadingRecommendation({
        title: recTitle.trim(),
        reason: recReason.trim(),
        book_id: recBookId || null,
        to_kind: "persona",
        to_id: recPersonaId,
      });
      setRecTitle("");
      setRecReason("");
      await onReload();
    } catch (e) {
      onError(errorMessage(e));
    }
  }

  return (
    <section className="rr-panel-card">
      <h3>推荐书单</h3>
      <p className="rr-muted" style={{ margin: 0 }}>推荐只作书单留言，不会自动授予对方阅读权限。</p>
      <div className="rr-row">
        <input className="rr-input" style={{ flex: 1, minWidth: 140 }} value={recTitle} onChange={(e) => setRecTitle(e.target.value)} placeholder="推荐书名" />
        <input className="rr-input" style={{ flex: 1, minWidth: 140 }} value={recReason} onChange={(e) => setRecReason(e.target.value)} placeholder="推荐理由" />
        <select className="rr-select" aria-label="关联书架书籍" value={recBookId} onChange={(e) => {
          const bid = e.target.value;
          setRecBookId(bid);
          if (bid && !recTitle.trim()) {
            const hit = books.find((b) => b.id === bid);
            if (hit) setRecTitle(hit.title);
          }
        }}>
          <option value="">不关联（仅文字留言）</option>
          {books.filter((b) => !b.deleted_at).map((b) => <option key={b.id} value={b.id}>《{b.title}》</option>)}
        </select>
        <select className="rr-select" value={recPersonaId} onChange={(e) => setRecPersonaId(e.target.value)}>
          {personas.map((p) => <option key={p.id} value={p.id}>{p.label}</option>)}
        </select>
        <button type="button" className="rr-btn" onClick={() => void handleCreateRec()}>推荐</button>
      </div>
      {recs.length > 0 && (
        <div style={{ display: "flex", flexDirection: "column", gap: 6 }}>
          {recs.map((rec) => (
            <div key={rec.id} className="rr-list-item" style={{ flexDirection: "row", alignItems: "center", justifyContent: "space-between", flexWrap: "wrap" }}>
              <div>
                <small className="rr-muted">{rec.from_kind === "persona"
                  ? (personas.find((p) => p.id === rec.from_id)?.label || "伙伴") + "推荐给你"
                  : "你推荐给" + (personas.find((p) => p.id === rec.to_id)?.label || "伙伴")}</small>
                <br />
                <strong>《{rec.title}》</strong> {rec.reason && <span className="rr-muted">— {rec.reason}</span>}
              </div>
              <div className="rr-row">
                <span className="rr-badge">{rec.status === "pending" ? "待阅" : rec.status === "accepted" ? "已收下" : "已忽略"}</span>
                {rec.status === "pending" && (
                  <>
                    <button type="button" className="rr-btn" onClick={() => void updateReadingRecommendation(rec.id, "accepted").then(onReload)}>收下</button>
                    <button type="button" className="rr-btn" onClick={() => void updateReadingRecommendation(rec.id, "dismissed").then(onReload)}>忽略</button>
                  </>
                )}
              </div>
            </div>
          ))}
        </div>
      )}
    </section>
  );
}
