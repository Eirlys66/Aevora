import { useCallback, useEffect, useState } from "react";
import {
  getAutoOrganizeState,
  retryAutoOrganizeJob,
  runAutoOrganizeQueue,
  setAutoOrganizeEnabled,
  setIncrementalOrganize,
  type ReadingAutoOrganizeState,
} from "../../api/readingMemory";
import { errorMessage } from "../../format";

const STATUS_LABELS: Record<string, string> = {
  queued: "排队中",
  running: "整理中",
  succeeded: "已完成",
  failed: "失败",
  skipped_manual: "已跳过人工版",
};

export default function AutoOrganizeSection({
  spaceId,
  ready,
  onChanged,
  onError,
}: {
  spaceId: string;
  ready: boolean;
  onChanged?: () => void;
  onError: (msg: string | null) => void;
}) {
  const [state, setState] = useState<ReadingAutoOrganizeState | null>(null);
  const [busy, setBusy] = useState(false);

  const load = useCallback(async () => {
    try {
      setState(await getAutoOrganizeState(spaceId));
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
        <strong>他读完一章后自动整理</strong>
        <label className="rr-mem-toggle">
          <input
            type="checkbox"
            checked={!!state?.enabled}
            disabled={busy || (!state?.enabled && (!ready || state?.auto_organize_available === false))}
            onChange={(e) => void run(() => setAutoOrganizeEnabled(spaceId, e.target.checked))}
          />
          <span>{state?.enabled ? "已开启" : "已关闭"}</span>
        </label>
      </div>
      <p className="rr-muted">
        {state?.auto_organize_available === false
          ? "独读空间暂无共读伙伴，可按需手动整理章节。"
          : "他实际读完整章后，会自动加入整理队列。支持分多次阅读，不受你的阅读进度影响。待整理章节可手动运行，或开启「自动处理待整理章节」后调用已有整理模型，可能产生费用。"}
      </p>
      {state?.incremental_available && (
        <>
          <label className="rr-mem-toggle">
            <input
              type="checkbox"
              checked={state.incremental_enabled}
              disabled={busy || (!state.incremental_enabled && (!state.enabled || !ready))}
              onChange={(e) => {
                const enabled = e.target.checked;
                void run(() => setIncrementalOrganize(spaceId, enabled, state.incremental_scope));
              }}
            />
            <span>允许本轮自动整理阶段和讨论</span>
          </label>
          <p className="rr-muted">
            需同时开启章节整理和后台整理。每连续 30 章摘要齐全后整理前情，按章合并变化的共享讨论。
            会把章节摘要、共享划线原句和署名讨论节选发送给阅读整理模型，可能增加多次调用费用。
            关闭后停止新增调用，已发送的内容无法撤回。手动修订会保留。
          </p>
          {state.incremental_failed && (
            <p role="status">阶段和讨论自动整理失败，已暂停。可手动整理，或关闭后重新授权再试。</p>
          )}
        </>
      )}
      {state && (
        <>
          <div className="rr-mem-row">
            <span className="rr-muted">待处理 {state.counts.queued} · 已完成 {state.counts.succeeded} · 失败 {state.counts.failed}</span>
            <button
              type="button"
              className="rr-btn"
              disabled={busy || !ready || state.counts.queued === 0}
              onClick={() => void run(() => runAutoOrganizeQueue(spaceId, 3))}
            >
              整理待处理章节
            </button>
          </div>
          {state.jobs.map((job) => (
            <div key={job.id} className="rr-mem-item">
              <div className="rr-mem-row">
                <span>第 {job.chapter_index + 1} 章</span>
                <span className="rr-chip">{STATUS_LABELS[job.status] || job.status}</span>
              </div>
              {job.last_error && <p className="rr-muted">错误：{job.last_error}</p>}
              {job.status === "failed" && (
                <button type="button" className="rr-btn" disabled={busy || !ready} onClick={() => void run(() => retryAutoOrganizeJob(job.id))}>
                  重试第 {job.chapter_index + 1} 章
                </button>
              )}
            </div>
          ))}
        </>
      )}
    </section>
  );
}
