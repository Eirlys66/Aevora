import { useCallback, useEffect, useState } from "react";
import * as api from "../api";
import type { CognitionReviewOverview, CognitionReviewRunItem } from "../api";

type Props = { personaId: string; onError: (message: string | null) => void };

const RUN_STATUS: Record<string, string> = {
  running: "执行中",
  planned: "已规划",
  applied: "已执行待收尾",
  done: "已完成",
  aborted: "已作废",
};

/** 月度整理动作 → 一句人话。 */
const ACTION_LABEL: Record<string, string> = {
  merge: "合并",
  link: "连线",
  promote: "升格",
  keep: "保留不动",
  sink: "沉淀",
};

function formatTime(value: string | null): string {
  if (!value) return "—";
  const moment = new Date(value);
  if (Number.isNaN(moment.getTime())) return value;
  return moment.toLocaleString();
}

/** run.summary 在库里是 JSON 字符串；解析失败就当没有统计。 */
function parseSummary(raw: string): Record<string, number> {
  try {
    const value = JSON.parse(raw) as unknown;
    if (value && typeof value === "object" && !Array.isArray(value)) {
      return Object.fromEntries(
        Object.entries(value as Record<string, unknown>)
          .filter(([, v]) => typeof v === "number")
          .map(([k, v]) => [k, v as number]),
      );
    }
  } catch {
    // 脏数据不值得让面板崩掉
  }
  return {};
}

const SUMMARY_LABEL: Record<string, string> = {
  packed: "装入",
  remaining: "装不下留批",
  skipped_links: "被沉淀跳过的连线",
  cleared: "计数清零",
  missed: "保留计一次",
  sunk: "沉淀",
  promoted: "升格产物",
  merged: "合并产物",
  deferred: "名单外顺延",
};

/**
 * 月度认知整理的只读面板。
 *
 * 整理本身由 worker 到期跑（或手工脚本），界面不提供触发按钮：一轮要多次
 * 调模型，HTTP 里跑会超时；手工补跑走 `monthly_cognition_review.py --force`。
 */
export default function CognitionReviewPanel({ personaId, onError }: Props) {
  const [overview, setOverview] = useState<CognitionReviewOverview | null>(null);
  const [loading, setLoading] = useState(true);

  const load = useCallback(async () => {
    setLoading(true);
    try {
      setOverview(await api.getCognitionReview(personaId));
    } catch (error) {
      onError(error instanceof Error ? error.message : "读取月度整理状态失败");
    } finally {
      setLoading(false);
    }
  }, [onError, personaId]);

  useEffect(() => { void load(); }, [load]);

  if (loading && !overview) return <p className="daily-muted">正在读取月度整理状态…</p>;
  if (!overview) return <p className="daily-muted">没有读到月度整理数据。</p>;

  const { state, latest } = overview;
  const summary = latest.run ? parseSummary(latest.run.summary) : {};

  return (
    <div className="daily-form daily-cog-review">
      <p className="daily-muted">
        月度整理按自然月运行：到期时检查自上次整理以来的新增认知，有新增才开批；
        开批时把当时的全部活跃认知固定为本轮名单，之后分批只处理名单内的条目。
        整理期间新增的条目与产物顺延到下月。本面板只读，不提供触发按钮。
      </p>

      <section className={`daily-material-judge ${overview.enabled ? "" : "is-paused"}`}>
        <strong>{overview.enabled ? "整理循环已启用" : "整理循环未启用"}</strong>
        <span>
          {overview.enabled
            ? `开关 AEVORA_COGNITION_REVIEW=1 · 单批容量 ${overview.batch_chars} 字符`
            : "未开启（AEVORA_COGNITION_REVIEW=0）。开启后由 worker 在到期时自动运行；手工补跑用 scripts/monthly_cognition_review.py"}
        </span>
        {state && (
          <span>
            上次整理的月份：{state.last_month || "—"} · 下次到期：
            {state.next_due_at ? formatTime(state.next_due_at) : "—"}
          </span>
        )}
        {!state && <span>还没有整理记录：启用后第一次到期会把全部存量当新增审一遍。</span>}
      </section>

      <button className="daily-secondary" disabled={loading} onClick={() => void load()}>
        {loading ? "读取中…" : "刷新（只读）"}
      </button>

      <h3>最近一批</h3>
      {!latest.run && <p className="daily-muted">这个人格还没有整理批次。</p>}
      {latest.run && (
        <section className="daily-material-queue-card">
          <div className="daily-material-head">
            <strong>
              {latest.run.month} · 第 {latest.run.batch_no} 批 · {RUN_STATUS[latest.run.status] ?? latest.run.status}
            </strong>
            <span>
              开始 {formatTime(latest.run.started_at)} · 结束 {formatTime(latest.run.finished_at)}
            </span>
          </div>
          {latest.run.status === "applied" && (
            <p className="daily-material-blocked">
              卡在"已执行待收尾"：产物已建好但收尾没有完成。下次开批会自动恢复收尾，不需要人工处理。
            </p>
          )}
          {latest.run.status === "aborted" && (
            <p className="daily-material-error" role="alert">这批被作废了；名单内的条目下轮仍会进批。</p>
          )}
          {Object.keys(summary).length > 0 && (
            <p className="daily-muted">
              {Object.entries(summary)
                .map(([key, value]) => `${SUMMARY_LABEL[key] ?? key} ${value}`)
                .join(" · ")}
            </p>
          )}
          <div>
            <button className="daily-secondary" onClick={() => void load()}>
              {latest.items.length > 0 ? `条目明细 ${latest.items.length} 条（见下）` : "没有条目明细"}
            </button>
          </div>
          {latest.items.map((item: CognitionReviewRunItem) => (
            <article className="daily-material-judgement" key={`${item.t3_id}:${item.applied_at ?? ""}`}>
              <div className="daily-material-judgement-head">
                <span className={`daily-material-kind cog-action-${item.action}`}>
                  {ACTION_LABEL[item.action] ?? item.action}
                </span>
                <span className="daily-material-topic">{item.title ?? item.t3_id}</span>
              </div>
              {item.target_t3_id && item.target_t3_id !== item.t3_id && (
                <p className="daily-muted">对象：{item.target_t3_id}</p>
              )}
              {item.result_id && <p className="daily-muted">产物：{item.result_id}</p>}
              {item.reason && <p className="daily-material-reason">{item.reason}</p>}
              {item.applied_at && <p className="daily-muted">执行于 {formatTime(item.applied_at)}</p>}
            </article>
          ))}
        </section>
      )}
    </div>
  );
}
