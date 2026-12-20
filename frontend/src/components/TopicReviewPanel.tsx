import { useCallback, useEffect, useState } from "react";
import * as api from "../api";
import type { MemoryLink, TopicReviewGroup, TopicReviewRun, TopicReviewsResponse } from "../api";

type Props = {
  personaId: string;
  refresh: number;
  onOpenTopic: (link: MemoryLink) => void;
  onChanged: () => void;
  onError: (text: string | null) => void;
};

const reasonLabels: Record<string, string> = {
  duplicate: "高度重复",
  long: "正文过长",
  idle: "长期沉寂",
};

const actionLabels: Record<string, string> = {
  keep: "保留原样",
  merge: "已合并",
  distill: "已单篇沉淀",
  merge_distill: "已合并沉淀",
  failed: "处理失败",
};

const runStatusLabels: Record<string, string> = {
  completed: "已完成",
  partial: "部分完成",
  running: "进行中",
  failed: "失败",
};

function fmtTime(iso: string | null): string {
  if (!iso) return "—";
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? iso : d.toLocaleString();
}

export default function TopicReviewPanel({ personaId, refresh, onOpenTopic, onChanged, onError }: Props) {
  const [data, setData] = useState<TopicReviewsResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [localError, setLocalError] = useState<string | null>(null);
  const [busyKey, setBusyKey] = useState<string | null>(null);
  const [notice, setNotice] = useState<string>("");
  const [tick, setTick] = useState(0);

  const load = useCallback((signal?: AbortSignal) => {
    setLoading(true);
    setLocalError(null);
    return api.listTopicReviews(personaId, 20, signal)
      .then((res) => { if (!signal?.aborted) setData(res); })
      .catch((err) => {
        if (!signal?.aborted) {
          const msg = err instanceof Error ? err.message : "读取每周回顾失败";
          setLocalError(msg);
          onError(msg);
        }
      })
      .finally(() => { if (!signal?.aborted) setLoading(false); });
  }, [personaId, onError]);

  useEffect(() => {
    const c = new AbortController();
    void load(c.signal);
    return () => c.abort();
  }, [load, refresh, tick]);

  async function handleUndo(run: TopicReviewRun, group: TopicReviewGroup) {
    if (!group.output || busyKey) return;
    const ok = window.confirm(
      `确定撤销「${group.primary_name}」这次的${actionLabels[group.action] ?? group.action}吗？\n` +
      `系统会按历史原文发布恢复版本并还原被归档主题与来源归属（若回顾后已有新改动则会安全拒绝）。`
    );
    if (!ok) return;
    const key = `${run.id}:${group.output}`;
    setBusyKey(key);
    setNotice("");
    setLocalError(null);
    try {
      await api.undoTopicReview(personaId, run.id, group.output);
      setNotice(`已撤销「${group.primary_name}」的本次回顾改动，原主题与来源已恢复。`);
      setTick((n) => n + 1);
      onChanged();
    } catch (err) {
      const msg = err instanceof Error ? err.message : "撤销失败，请重试";
      setLocalError(msg);
      onError(msg);
    } finally {
      setBusyKey(null);
    }
  }

  const thr = data?.thresholds;
  return (
    <section className="topic-review-panel" aria-label="每周主题回顾">
      {thr && (
        <div className="topic-review-rules">
          <div className="topic-review-rules-head">
            <strong>现行每周回顾规则（优先审重复）</strong>
            <button type="button" className="daily-secondary" disabled={loading} onClick={() => setTick((n) => n + 1)}>
              刷新记录
            </button>
          </div>
          <div className="topic-review-rule-pills">
            <span>普通重复 ≥ {thr.duplicate_min_cosine.toFixed(2)}</span>
            <span>沉寂关联 ≥ {thr.idle_related_min_cosine.toFixed(2)}（≥{thr.idle_days}天）</span>
            <span>超长重复/关联 ≥ {thr.long_min_cosine.toFixed(2)}（&gt;{thr.long_chars}字）</span>
            <span>每轮最多 {thr.max_groups} 组（纯超长 ≤ {thr.max_long_only_groups} 组）</span>
          </div>
        </div>
      )}
      {notice && <p className="topic-review-notice" role="status">{notice}</p>}
      {localError && <div className="memory-error" role="alert"><p>{localError}</p></div>}
      {loading && !data && <p className="daily-muted" role="status">正在读取每周回顾记录…</p>}
      {!loading && data && data.reviews.length === 0 && (
        <p className="memory-empty">还没有每周主题回顾记录。开启夜间巩固后，每周凌晨 05:00 窗口到期会自动执行。</p>
      )}
      {data && data.reviews.length > 0 && (
        <div className="topic-review-runs">
          {data.reviews.map((run) => (
            <article key={run.id} className="topic-review-run-card">
              <header className="topic-review-run-head">
                <div>
                  <strong>{run.review_date || fmtTime(run.created_at)}</strong>
                  <small>执行于 {fmtTime(run.created_at)}</small>
                </div>
                <span className={`memory-badge memory-badge-${run.status}`}>
                  {runStatusLabels[run.status] ?? run.status} · {run.groups.length} 组
                </span>
              </header>
              {run.groups.length === 0 ? (
                <p className="daily-muted topic-review-empty-run">本轮未命中待审主题，未调用模型。</p>
              ) : (
                <div className="topic-review-group-list">
                  {run.groups.map((g, idx) => {
                    const key = `${run.id}:${g.output ?? g.primary_id}:${idx}`;
                    const isUndone = Boolean(g.undone_at);
                    const actionText = isUndone ? "已撤销" : (actionLabels[g.action] ?? g.action);
                    const badgeTone = isUndone ? "undone" : g.action === "keep" ? "neutral" : g.action === "failed" ? "error" : "changed";
                    return (
                      <div key={key} className="topic-review-group">
                        <div className="topic-review-group-top">
                          <div className="topic-review-tags">
                            {g.reasons.map((r) => (
                              <span key={r} className={`memory-chip memory-chip-${r}`}>{reasonLabels[r] ?? r}</span>
                            ))}
                            <span className={`memory-badge memory-badge-${badgeTone}`}>{actionText}</span>
                          </div>
                          {g.can_undo && g.output && (
                            <button type="button" className="daily-secondary topic-review-undo-btn" disabled={busyKey !== null} onClick={() => void handleUndo(run, g)}>
                              {busyKey === `${run.id}:${g.output}` ? "正在撤销…" : "撤销本次改动"}
                            </button>
                          )}
                        </div>
                        <div className="topic-review-topics">
                          {g.topics.map((t) => (
                            <button key={t.id} type="button" className={`topic-review-topic-chip ${t.role === "primary" ? "is-primary" : ""}`}
                              onClick={() => onOpenTopic({ kind: "topic", id: t.id, title: t.name, relation: t.role === "primary" ? "主主题" : "关联主题", revision_id: null })}>
                              <span>{t.name}</span>
                              <small>{t.role === "primary" ? "主" : "关联"}{t.status === "archived" ? " · 已归档" : ""}</small>
                            </button>
                          ))}
                        </div>
                        {isUndone && g.undone_at && <p className="daily-muted topic-review-meta">已于 {fmtTime(g.undone_at)} 撤销并恢复原版</p>}
                      </div>
                    );
                  })}
                </div>
              )}
            </article>
          ))}
        </div>
      )}
    </section>
  );
}
