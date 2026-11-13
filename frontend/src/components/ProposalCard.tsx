import type { Proposal } from "../types";
import { formatTime, shortId } from "../format";

interface Props {
  proposal: Proposal;
  isCurrent: boolean;
  capabilityLabels: Record<string, string>;
  highRisk: Set<string>;
  busy: boolean;
  onConfirm: () => void;
  onConsent: () => void;
}

export default function ProposalCard({
  proposal,
  isCurrent,
  capabilityLabels,
  highRisk,
  busy,
  onConfirm,
  onConsent,
}: Props) {
  const pending = proposal.status === "pending";
  const superseded = proposal.status === "superseded";

  return (
    <article className={`proposal ${superseded ? "superseded" : ""} ${isCurrent ? "current" : ""}`}>
      <header className="proposal-head">
        <span className="proposal-version">提案 v{proposal.version}</span>
        <span className={`badge status-${proposal.status}`}>
          {proposal.status === "pending" ? "待确认" : proposal.status === "confirmed" ? "已确认" : "已被取代"}
        </span>
        {isCurrent && pending && <span className="badge current-tag">当前版本</span>}
      </header>

      <dl className="proposal-meta">
        <dt>目标</dt>
        <dd>{proposal.goal}</dd>
        <dt>范围</dt>
        <dd>{proposal.scope || "（未填写）"}</dd>
        <dt>执行命令 argv</dt>
        <dd>
          {proposal.command_argv?.length ? (
            <pre className="mono proposal-argv">{JSON.stringify(proposal.command_argv, null, 2)}</pre>
          ) : "（未提交命令）"}
        </dd>
        <dt>完成条件</dt>
        <dd>{proposal.done_criteria || "（未填写）"}</dd>
        <dt>允许目录</dt>
        <dd className="mono">{proposal.project_root}</dd>
        <dt>风险说明</dt>
        <dd>{proposal.risk_notes || "（未填写）"}</dd>
      </dl>

      <div className="caps">
        {proposal.capabilities.length === 0 && <span className="muted small">未声明任何能力</span>}
        {proposal.capabilities.map((cap) => (
          <span key={cap} className={`cap ${highRisk.has(cap) ? "cap-high" : "cap-low"}`}>
            {capabilityLabels[cap] ?? cap}
            <em>{highRisk.has(cap) ? "高风险" : "低风险"}</em>
          </span>
        ))}
      </div>

      <footer className="proposal-foot">
        <span className="muted small mono">摘要 {shortId(proposal.digest)}</span>
        <span className="muted small">{formatTime(proposal.created_at)}</span>
      </footer>

      {pending && isCurrent && (
        <div className="proposal-actions">
          <button type="button" className="btn primary" onClick={onConfirm} disabled={busy}>
            按此方案执行
          </button>
          <button type="button" className="btn" onClick={onConsent} disabled={busy}>
            同范围后续操作默认同意
          </button>
        </div>
      )}
      {pending && isCurrent && (
        <p className="muted small">
          确认后由后端原子记录授权并创建作业。默认同意只覆盖低风险能力与当前版本；高风险操作始终需要单独确认。
        </p>
      )}
      {proposal.job && (
        <p className="muted small">
          作业 <span className="mono">{shortId(proposal.job.id)}</span> · 执行器{" "}
          <span className="mono">{proposal.job.executor}</span> · 状态{" "}
          <span className="mono">{proposal.job.status}</span>
        </p>
      )}
    </article>
  );
}
