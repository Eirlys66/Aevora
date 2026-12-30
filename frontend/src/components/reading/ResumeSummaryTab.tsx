import { useCallback, useEffect, useState } from "react";
import {
  ackReadingOrganizerDisclosure,
  editAnnotationDigest,
  editChapterSummary,
  editReadingFact,
  generateAnnotationDigest,
  generateChapterSummary,
  getReadingResume,
  listAnnotationDigests,
  listChapterSummaries,
  listReadingFacts,
  type ReadingChapterSummaryItem,
  type ReadingDigestItem,
  type ReadingFactItem,
  type ReadingResumeContext,
} from "../../api/readingMemory";
import { errorMessage } from "../../format";
import AutoOrganizeSection from "./AutoOrganizeSection";
import StageSummarySection from "./StageSummarySection";

export default function ResumeSummaryTab({
  spaceId,
  currentChapter,
  totalChapters,
  onJumpChapter,
  onError,
}: {
  spaceId: string;
  currentChapter: number;
  totalChapters: number;
  onJumpChapter: (chapterIndex: number, paraIndex?: number) => void;
  onError: (msg: string | null) => void;
}) {
  const [resume, setResume] = useState<ReadingResumeContext | null>(null);
  const [summaries, setSummaries] = useState<ReadingChapterSummaryItem[]>([]);
  const [digests, setDigests] = useState<ReadingDigestItem[]>([]);
  const [facts, setFacts] = useState<ReadingFactItem[]>([]);
  const [busy, setBusy] = useState(false);
  const [editingSumId, setEditingSumId] = useState<string | null>(null);
  const [editingText, setEditingText] = useState("");
  const [editingFactId, setEditingFactId] = useState<string | null>(null);
  const [editingFactVal, setEditingFactVal] = useState("");

  const loadAll = useCallback(async () => {
    try {
      const [r, cs, dg, fs] = await Promise.all([
        getReadingResume(spaceId),
        listChapterSummaries(spaceId),
        listAnnotationDigests(spaceId),
        listReadingFacts(spaceId, currentChapter),
      ]);
      setResume(r);
      setSummaries(cs.items);
      setDigests(dg.items);
      setFacts(fs.items);
    } catch (e) {
      onError(errorMessage(e));
    }
  }, [spaceId, currentChapter, onError]);

  useEffect(() => {
    void loadAll();
  }, [loadAll]);

  async function runAction(fn: () => Promise<unknown>) {
    setBusy(true);
    try {
      await fn();
      await loadAll();
    } catch (e) {
      onError(errorMessage(e));
    } finally {
      setBusy(false);
    }
  }

  const org = resume?.organizer;

  return (
    <div className="rr-mem-stack">
      {org && (
        <section className="rr-mem-card">
          <div className="rr-mem-row">
            <strong>阅读整理模型</strong>
            <span className="rr-chip">{org.configured ? (org.model || "已配置") : "未配置"}</span>
          </div>
          {!org.configured && (
            <p className="rr-muted">未配置独立的 reading_processing 模型，不会借用主聊天模型；续读将回退到可见原文片段。</p>
          )}
          {org.configured && !org.disclosure_acknowledged && (
            <div className="rr-mem-stack">
              <p className="rr-muted">首次整理将把当前可读正文发送至已配置的阅读整理模型（{org.endpoint_host || "自定义接口"}），不会改写日常长期记忆。</p>
              <button type="button" className="rr-btn is-primary" disabled={busy} onClick={() => void runAction(() => ackReadingOrganizerDisclosure(spaceId))}>
                确认并启用阅读整理
              </button>
            </div>
          )}
        </section>
      )}

      {resume && (
        <section className="rr-mem-card">
          <div className="rr-mem-row">
            <strong>续读概览 · 第 {resume.round.current_round} 轮</strong>
            <span className="rr-muted">整理 {resume.engagement_counts.organized} · 略读 {resume.engagement_counts.skimmed} · 精读 {resume.engagement_counts.deep_read}</span>
          </div>
          {resume.used_fallback && <p className="rr-muted">当前尚无摘要，已展示可见原文回退片段。</p>}
          {resume.fallback_excerpts.map((ex, i) => (
            <div key={i} className="rr-mem-excerpt">
              <button type="button" className="rr-link-btn" onClick={() => onJumpChapter(ex.chapter_index, ex.para_index)}>第 {ex.chapter_index + 1} 章</button>
              <span> {ex.text}</span>
            </div>
          ))}
        </section>
      )}

      <section className="rr-mem-card">
        <div className="rr-mem-row">
          <strong>章节摘要 ({summaries.length})</strong>
          <button
            type="button"
            className="rr-btn"
            disabled={busy || !org?.configured || !org?.disclosure_acknowledged}
            onClick={() => void runAction(() => generateChapterSummary(spaceId, currentChapter, false))}
          >
            整理第 {currentChapter + 1} 章
          </button>
        </div>
        {summaries.length === 0 && <p className="rr-muted">还没有章节摘要。</p>}
        {summaries.map((s) => (
          <div key={s.id} className="rr-mem-item">
            <div className="rr-mem-row">
              <button type="button" className="rr-link-btn" onClick={() => onJumpChapter(s.chapter_index, s.sources[0]?.start_para)}>
                第 {s.chapter_index + 1} 章 {s.chapter_title}
              </button>
              <span>
                {s.is_manual_override && <span className="rr-chip">已人工修正</span>}
                {s.is_stale && <span className="rr-chip">待更新</span>}
                {s.coverage_complete === false && <span className="rr-chip">部分整理 {Math.round((s.coverage_ratio ?? 0) * 100)}%</span>}
              </span>
            </div>
            {editingSumId === s.id ? (
              <div className="rr-mem-stack">
                <textarea rows={3} value={editingText} onChange={(e) => setEditingText(e.target.value)} />
                <div className="rr-mem-row">
                  <button type="button" className="rr-btn is-primary" disabled={busy} onClick={() => void runAction(async () => { await editChapterSummary(s.id, editingText); setEditingSumId(null); })}>保存修正</button>
                  <button type="button" className="rr-btn" onClick={() => setEditingSumId(null)}>取消</button>
                </div>
              </div>
            ) : (
              <>
                <p>{s.summary_text}</p>
                <div className="rr-mem-row"><button type="button" className="rr-btn" onClick={() => { setEditingSumId(s.id); setEditingText(s.summary_text); }}>人工修正</button><button type="button" className="rr-btn" disabled={busy || !org?.configured || !org?.disclosure_acknowledged} onClick={() => void runAction(() => generateChapterSummary(spaceId, s.chapter_index, true))}>重新整理</button></div>
              </>
            )}
          </div>
        ))}
      </section>

      <StageSummarySection
        spaceId={spaceId}
        totalChapters={totalChapters}
        ready={!!org?.configured && !!org?.disclosure_acknowledged}
        onJumpChapter={(ch) => onJumpChapter(ch)}
        onChanged={() => void loadAll()}
        onError={onError}
      />

      <AutoOrganizeSection
        spaceId={spaceId}
        ready={!!org?.configured && !!org?.disclosure_acknowledged}
        onChanged={() => void loadAll()}
        onError={onError}
      />

      <section className="rr-mem-card">
        <div className="rr-mem-row">
          <strong>批注摘要 ({digests.length})</strong>
          <button
            type="button"
            className="rr-btn"
            disabled={busy || !org?.configured || !org?.disclosure_acknowledged}
            onClick={() => void runAction(() => generateAnnotationDigest(spaceId))}
          >
            整理批注
          </button>
        </div>
        {digests.map((d) => (
          <div key={d.id} className="rr-mem-item">
            <div className="rr-mem-row">
              <span>{d.scope_kind === "space" ? "全书共享讨论" : `第 ${(d.chapter_index ?? 0) + 1} 章`}</span>
              <span>
                {d.is_stale && <span className="rr-chip">待更新</span>}
                {d.is_manual_override && <span className="rr-chip">已人工修正</span>}
              </span>
            </div>
            <p>{d.digest_text}</p>
            <button type="button" className="rr-btn" disabled={busy} onClick={() => { const next = window.prompt("修正批注摘要", d.digest_text); if (next && next.trim()) void runAction(() => editAnnotationDigest(d.id, next.trim())); }}>修正</button>
          </div>
        ))}
      </section>

      <section className="rr-mem-card">
        <strong>当前位置已知事实 ({facts.length})</strong>
        {facts.length === 0 && <p className="rr-muted">暂未整理事实版本。</p>}
        {facts.map((f) => (
          <div key={f.id} className="rr-mem-item">
            <div className="rr-mem-row">
              <span>{f.entity_name} · {f.fact_key}</span>
              <span className="rr-chip">v{f.fact_version} · 第{f.known_at_chapter + 1}章</span>
            </div>
            {editingFactId === f.id ? (
              <div className="rr-mem-stack">
                <input value={editingFactVal} onChange={(e) => setEditingFactVal(e.target.value)} />
                <div className="rr-mem-row">
                  <button type="button" className="rr-btn is-primary" disabled={busy} onClick={() => void runAction(async () => { await editReadingFact(f.id, editingFactVal); setEditingFactId(null); })}>保存</button>
                  <button type="button" className="rr-btn" onClick={() => setEditingFactId(null)}>取消</button>
                </div>
              </div>
            ) : (
              <div className="rr-mem-row">
                <span>{f.fact_value}</span>
                <button type="button" className="rr-btn" onClick={() => { setEditingFactId(f.id); setEditingFactVal(f.fact_value); }}>修正</button>
              </div>
            )}
          </div>
        ))}
      </section>
    </div>
  );
}
