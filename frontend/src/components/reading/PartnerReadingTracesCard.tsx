import { useEffect, useState } from "react";
import { getReadingStats, type PartnerReadingTraces } from "../../api/readingMemorial";
import type { ReadingBook } from "../../api/reading";
import { errorMessage } from "../../format";

export function PartnerReadingTracesCard({
  traces,
  showBookTitle = false,
}: {
  traces: PartnerReadingTraces;
  showBookTitle?: boolean;
}) {
  const [expanded, setExpanded] = useState(false);

  useEffect(() => {
    setExpanded(false);
  }, [traces.space_id, traces.round_number]);

  const hasPrivate = traces.private_note_count > 0;

  return (
    <section className="rr-traces-card" aria-label="他的阅读痕迹">
      <div className="rr-traces-head">
        <strong>{showBookTitle ? `《${traces.book_title}》 · 他的阅读痕迹` : "他的阅读痕迹"}</strong>
        <span className="rr-muted" style={{ fontSize: 12 }}>
          {traces.persona_label} · 第 {traces.round_number} 轮
        </span>
      </div>
      <div className="rr-traces-grid">
        <div className="rr-traces-cell">
          <span className="rr-traces-label">共享划线</span>
          <strong className="rr-traces-val">{traces.highlight_count}</strong>
        </div>
        <div className="rr-traces-cell">
          <span className="rr-traces-label">共享批注</span>
          <strong className="rr-traces-val">{traces.shared_note_count}</strong>
        </div>
        {hasPrivate ? (
          <button
            type="button"
            className={`rr-traces-cell is-clickable${expanded ? " is-expanded" : ""}`}
            aria-expanded={expanded}
            onClick={() => setExpanded((prev) => !prev)}
          >
            <span className="rr-traces-label">
              <span aria-hidden="true">🔒</span> 私人批注
            </span>
            <strong className="rr-traces-val">{traces.private_note_count}</strong>
            <span className="rr-traces-sub">{expanded ? "收起章节" : "按章查看"}</span>
          </button>
        ) : (
          <div className="rr-traces-cell">
            <span className="rr-traces-label">私人批注</span>
            <strong className="rr-traces-val">0</strong>
          </div>
        )}
        <div className="rr-traces-cell">
          <span className="rr-traces-label">共享摘抄</span>
          <strong className="rr-traces-val">{traces.excerpt_count}</strong>
        </div>
      </div>

      {hasPrivate && expanded && (
        <div className="rr-traces-chapters" data-testid="private-note-chapters">
          <div className="rr-traces-chapters-head">
            <strong>他的私人批注 · {traces.private_note_count} 条</strong>
            <span className="rr-muted">仅展示章节与数量，保留他的私人空间</span>
          </div>
          <ul className="rr-traces-chapter-list">
            {traces.private_note_chapters.map((ch) => (
              <li key={ch.chapter_index} className="rr-traces-chapter-row">
                <span className="rr-traces-chapter-name">{ch.chapter_title}</span>
                <span className="rr-traces-chapter-count">{ch.count} 条</span>
              </li>
            ))}
          </ul>
        </div>
      )}
    </section>
  );
}

export function BookDetailTracesSection({
  book,
  defaultPersonaId,
  onError,
}: {
  book: ReadingBook;
  defaultPersonaId?: string;
  onError: (msg: string | null) => void;
}) {
  const coreadSpaces = (book.spaces || []).filter((s) => s.space_kind === "coread" && s.status === "active");
  const initialSpace =
    coreadSpaces.find((s) => s.persona_id === defaultPersonaId)?.id || coreadSpaces[0]?.id || "";
  const [selectedSpaceId, setSelectedSpaceId] = useState(initialSpace);
  const [traces, setTraces] = useState<PartnerReadingTraces | null>(null);
  const [loading, setLoading] = useState(false);

  useEffect(() => {
    const next =
      coreadSpaces.find((s) => s.persona_id === defaultPersonaId)?.id || coreadSpaces[0]?.id || "";
    setSelectedSpaceId(next);
  }, [book.id, defaultPersonaId, coreadSpaces.length]);

  useEffect(() => {
    if (!selectedSpaceId) {
      setTraces(null);
      return;
    }
    let cancelled = false;
    setLoading(true);
    setTraces(null);
    getReadingStats({ space_id: selectedSpaceId })
      .then((res) => {
        if (!cancelled) setTraces(res.partner_traces ?? null);
      })
      .catch((e) => {
        if (!cancelled) onError(errorMessage(e));
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => { cancelled = true; };
  }, [selectedSpaceId, onError]);

  if (coreadSpaces.length === 0) return null;

  return (
    <div className="rr-traces-wrap">
      {coreadSpaces.length > 1 && (
        <label className="rr-field" style={{ marginBottom: 6 }}>
          查看共读伙伴
          <select className="rr-select" value={selectedSpaceId} onChange={(e) => setSelectedSpaceId(e.target.value)}>
            {coreadSpaces.map((sp) => (
              <option key={sp.id} value={sp.id}>{sp.persona_label || sp.persona_id || "共读伙伴"}</option>
            ))}
          </select>
        </label>
      )}
      {loading && <p className="rr-muted" style={{ margin: 0, fontSize: 12 }}>正在统计他的阅读痕迹…</p>}
      {!loading && traces && <PartnerReadingTracesCard traces={traces} />}
    </div>
  );
}
