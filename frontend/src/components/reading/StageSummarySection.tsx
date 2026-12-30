import { useCallback, useEffect, useState } from "react";
import {
  editStageSummary,
  generateStageSummary,
  listStageSummaries,
  type ReadingStageSummaryItem,
} from "../../api/readingMemory";
import { errorMessage } from "../../format";

export default function StageSummarySection({
  spaceId,
  totalChapters,
  ready,
  onJumpChapter,
  onChanged,
  onError,
}: {
  spaceId: string;
  totalChapters: number;
  ready: boolean;
  onJumpChapter: (chapterIndex: number) => void;
  onChanged?: () => void;
  onError: (msg: string | null) => void;
}) {
  const maxIdx = Math.max(0, totalChapters - 1);
  const [items, setItems] = useState<ReadingStageSummaryItem[]>([]);
  const [startCh, setStartCh] = useState(0);
  const [endCh, setEndCh] = useState(Math.min(maxIdx, 29));
  const [busy, setBusy] = useState(false);
  const [editingId, setEditingId] = useState<string | null>(null);
  const [editingText, setEditingText] = useState("");

  useEffect(() => {
    setEndCh((prev) => Math.min(maxIdx, prev === 0 ? Math.min(maxIdx, 29) : prev));
  }, [maxIdx]);

  const load = useCallback(async () => {
    try {
      const res = await listStageSummaries(spaceId);
      setItems(res.items);
    } catch (e) {
      onError(errorMessage(e));
    }
  }, [spaceId, onError]);

  useEffect(() => {
    void load();
  }, [load]);

  async function run(fn: () => Promise<unknown>) {
    setBusy(true);
    try {
      await fn();
      await load();
      onChanged?.();
    } catch (e) {
      onError(errorMessage(e));
    } finally {
      setBusy(false);
    }
  }

  return (
    <section className="rr-mem-card rr-mem-stack">
      <div className="rr-mem-row">
        <strong>阶段摘要 ({items.length})</strong>
        <button
          type="button"
          className="rr-btn"
          disabled={busy || !ready || endCh < startCh}
          onClick={() => void run(() => generateStageSummary(spaceId, startCh, endCh, false))}
        >
          生成阶段摘要
        </button>
      </div>
      <div className="rr-mem-row">
        <label className="rr-muted">起章
          <input type="number" min={1} max={Math.max(1, totalChapters)} value={startCh + 1} onChange={(e) => setStartCh(Math.max(0, Math.min(maxIdx, Number(e.target.value) - 1)))} />
        </label>
        <label className="rr-muted">止章
          <input type="number" min={1} max={Math.max(1, totalChapters)} value={endCh + 1} onChange={(e) => setEndCh(Math.max(0, Math.min(maxIdx, Number(e.target.value) - 1)))} />
        </label>
      </div>
      {items.length === 0 && <p className="rr-muted">还没有阶段摘要（默认最多 30 章一批）。</p>}
      {items.map((st) => (
        <div key={st.id} className="rr-mem-item">
          <div className="rr-mem-row">
            <button type="button" className="rr-link-btn" onClick={() => onJumpChapter(st.stage_start_chapter)}>
              第 {st.stage_start_chapter + 1}–{st.stage_end_chapter + 1} 章
            </button>
            <span>
              {st.is_manual_override && <span className="rr-chip">已人工修正</span>}
              {st.is_stale && <span className="rr-chip">待更新</span>}
              {st.coverage_complete === false && <span className="rr-chip">部分整理 {Math.round((st.coverage_ratio ?? 0) * 100)}%</span>}
            </span>
          </div>
          {editingId === st.id ? (
            <div className="rr-mem-stack">
              <textarea rows={3} value={editingText} onChange={(e) => setEditingText(e.target.value)} />
              <div className="rr-mem-row">
                <button type="button" className="rr-btn is-primary" disabled={busy} onClick={() => void run(async () => { await editStageSummary(st.id, editingText); setEditingId(null); })}>保存阶段修正</button>
                <button type="button" className="rr-btn" onClick={() => setEditingId(null)}>取消</button>
              </div>
            </div>
          ) : (
            <>
              <p>{st.summary_text}</p>
              <div className="rr-mem-row">
                <button type="button" className="rr-btn" onClick={() => { setEditingId(st.id); setEditingText(st.summary_text); }}>编辑阶段</button>
                <button type="button" className="rr-btn" disabled={busy || !ready} onClick={() => void run(() => generateStageSummary(spaceId, st.stage_start_chapter, st.stage_end_chapter, true))}>重新整理阶段</button>
              </div>
            </>
          )}
        </div>
      ))}
    </section>
  );
}
