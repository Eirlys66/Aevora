import { useEffect, useState } from "react";
import * as api from "../api";

type Props = {
  personaId: string;
  selectedId: string;
  kind: "atomic" | "topic";
  refresh: number;
  onSelect: (id: string) => void;
};

export default function MemoryDomainBrowser({ personaId, selectedId, kind, refresh, onSelect }: Props) {
  const [domains, setDomains] = useState<api.MemoryDomain[]>([]);
  const [error, setError] = useState(false);
  const [retry, setRetry] = useState(0);
  const [loading, setLoading] = useState(true);

  useEffect(() => {
    const c = new AbortController();
    setLoading(true);
    setError(false);
    void api.getMemoryDomains(personaId, c.signal)
      .then((r) => { if (!c.signal.aborted) setDomains(r.domains); })
      .catch(() => { if (!c.signal.aborted) setError(true); })
      .finally(() => { if (!c.signal.aborted) setLoading(false); });
    return () => c.abort();
  }, [personaId, refresh, retry]);

  const countOf = (d: api.MemoryDomain) => (kind === "topic" ? d.topic_count : d.atomic_count);
  const totalCount = domains.reduce((sum, d) => sum + countOf(d), 0);

  return (
    <div className="memory-domain-bar" role="region" aria-label="按域筛选">
      {loading && <span className="daily-muted">读取域筛选…</span>}
      {error && (
        <span className="daily-muted" role="alert">
          读取域失败 <button type="button" className="daily-secondary" onClick={() => setRetry((v) => v + 1)}>重试</button>
        </span>
      )}
      {!loading && !error && (
        <div className="memory-domain-pills">
          <button type="button" className="memory-domain-pill" aria-pressed={!selectedId} onClick={() => onSelect("")}>
            <span>全部域</span><small>{totalCount}</small>
          </button>
          {domains.map((d) => (
            <button type="button" key={d.id} className="memory-domain-pill" aria-pressed={selectedId === d.id}
              onClick={() => onSelect(selectedId === d.id ? "" : d.id)}>
              <span>{d.name}{d.status !== "active" ? "（归档）" : ""}</span>
              <small>{countOf(d)}</small>
            </button>
          ))}
        </div>
      )}
    </div>
  );
}
