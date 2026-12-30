import { useCallback, useEffect, useState } from "react";
import {
  listAgedAnnotations,
  listReadingRounds,
  startReadingReread,
  type ReadingAgedAnnotationItem,
  type ReadingRoundItem,
} from "../../api/readingMemory";
import { errorMessage } from "../../format";

export default function RereadHistoryTab({
  spaceId,
  onRereadStarted,
  onJumpChapter,
  onError,
}: {
  spaceId: string;
  onRereadStarted?: () => void;
  onJumpChapter: (chapterIndex: number, paraIndex?: number) => void;
  onError: (msg: string | null) => void;
}) {
  const [rounds, setRounds] = useState<ReadingRoundItem[]>([]);
  const [aged, setAged] = useState<ReadingAgedAnnotationItem[]>([]);
  const [revealPrior, setRevealPrior] = useState(false);
  const [confirming, setConfirming] = useState(false);
  const [busy, setBusy] = useState(false);

  const load = useCallback(async () => {
    try {
      const [rd, ag] = await Promise.all([
        listReadingRounds(spaceId),
        listAgedAnnotations(spaceId, revealPrior),
      ]);
      setRounds(rd.items);
      setAged(ag.items);
    } catch (e) {
      onError(errorMessage(e));
    }
  }, [spaceId, revealPrior, onError]);

  useEffect(() => {
    void load();
  }, [load]);

  async function confirmReread() {
    setBusy(true);
    try {
      await startReadingReread(spaceId, true);
      setConfirming(false);
      await load();
      onRereadStarted?.();
    } catch (e) {
      onError(errorMessage(e));
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="rr-mem-stack">
      <section className="rr-mem-card rr-mem-stack">
        <div className="rr-mem-row">
          <strong>阅读轮次 ({rounds.length})</strong>
          {!confirming ? (
            <button type="button" className="rr-btn" onClick={() => setConfirming(true)}>开启新一轮重读</button>
          ) : (
            <div className="rr-mem-row">
              <button type="button" className="rr-btn is-primary" disabled={busy} onClick={() => void confirmReread()}>确认重读</button>
              <button type="button" className="rr-btn" onClick={() => setConfirming(false)}>取消</button>
            </div>
          )}
        </div>
        {confirming && <p className="rr-muted">会保存本轮进度快照并重置当前游标，所有往轮划线、批注与手记均完整保留。</p>}
        {rounds.map((r) => (
          <div key={r.id} className="rr-mem-row">
            <span>第 {r.round_number} 轮 · {r.status === "active" ? "进行中" : "已归档"}</span>
            <small className="rr-muted">{r.started_at.slice(0, 10)}</small>
          </div>
        ))}
      </section>

      <section className="rr-mem-card rr-mem-stack">
        <div className="rr-mem-row">
          <strong>岁月批注 ({aged.length})</strong>
          <button type="button" className="rr-btn" onClick={() => setRevealPrior((v) => !v)}>
            {revealPrior ? "收起往轮批注" : "展开往轮批注"}
          </button>
        </div>
        {aged.length === 0 && <p className="rr-muted">暂无往轮划线或批注。</p>}
        {aged.map((item) => (
          <div key={item.highlight_id} className="rr-mem-item">
            <div className="rr-mem-row">
              <button type="button" className="rr-link-btn" onClick={() => onJumpChapter(item.chapter_index, item.start_para_index)}>
                第{item.round_number}轮 · 第{item.chapter_index + 1}章
              </button>
              <small className="rr-muted">{item.created_at.slice(0, 10)}</small>
            </div>
            <p className={item.spoiler_hidden ? "rr-muted" : ""}>{item.quote_text}</p>
            {item.note_text && <p className="rr-muted">{item.note_text}</p>}
            {item.annotations.map((a) => (
              <p key={a.id} className="rr-mem-excerpt">
                <small>[第{a.round_number}轮 · {a.created_at.slice(0, 10)}]</small> {a.body}
              </p>
            ))}
          </div>
        ))}
      </section>
    </div>
  );
}
