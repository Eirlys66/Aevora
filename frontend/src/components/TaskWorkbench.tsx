import { useRef, useState, type FormEvent } from "react";
import type { Artifact, CapabilityMeta, EventItem, Message, TaskDetail } from "../types";
import type { ProposalDraftResult, ProposalInput } from "../api";
import { errorMessage, eventLabel, formatTime, phaseLabel, shortId } from "../format";
import ArtifactPanel from "./ArtifactPanel";
import ProposalCard from "./ProposalCard";

interface Props {
  detail: TaskDetail;
  messages: Message[];
  events: EventItem[];
  artifacts: Artifact[];
  maxUploadBytes: number;
  capabilityMeta: Record<string, CapabilityMeta>;
  lowRisk: Set<string>;
  highRisk: Set<string>;
  busy: boolean;
  onSend: (content: string) => Promise<boolean>;
  onReply: () => Promise<void>;
  onConfirm: (proposalId: string) => Promise<void>;
  onConsent: (proposalId: string) => Promise<void>;
  onNewProposal: (input: ProposalInput) => Promise<void>;
  onDraftProposal: () => Promise<ProposalDraftResult>;
  onAccept: () => Promise<void>;
  onCancelJob: (jobId: string) => Promise<void>;
  onUpload: (files: File[]) => Promise<void>;
  onBack: () => void;
}

const EMPTY_PROPOSAL: ProposalInput = {
  goal: "",
  scope: "",
  command_argv: [],
  capabilities: [],
  done_criteria: "",
  risk_notes: "",
};

export default function TaskWorkbench({
  detail,
  messages,
  events,
  artifacts,
  maxUploadBytes,
  capabilityMeta,
  lowRisk,
  highRisk,
  busy,
  onSend,
  onReply,
  onConfirm,
  onConsent,
  onNewProposal,
  onDraftProposal,
  onAccept,
  onCancelJob,
  onUpload,
  onBack,
}: Props) {
  const [draft, setDraft] = useState("");
  const [showProposalForm, setShowProposalForm] = useState(false);
  const [proposalDraft, setProposalDraft] = useState<ProposalInput>(EMPTY_PROPOSAL);
  const [commandArgvText, setCommandArgvText] = useState("[]");
  // 两个错误分开存，因为它们的"该出现在哪里"不一样：
  // sendError 属于讨论区（发消息失败），proposalError 属于右侧提案面板
  // （起草或提交失败）。共用一份会把发消息的报错搬到提案面板里去。
  const [sendError, setSendError] = useState<string | null>(null);
  // 回复失败与发送失败分开：发送失败意味着"一个字都没出去"，回复失败意味着
  // "消息在库里，只是没人接话"。两种提示的措辞和用户下一步动作都不一样。
  const [replyError, setReplyError] = useState<string | null>(null);
  const [proposalError, setProposalError] = useState<string | null>(null);
  const [sending, setSending] = useState(false);
  const [replying, setReplying] = useState(false);
  // 起草中与"提交提案中"是两件事，分开计数：共用一个 busy 会让
  // 起草时整张表单变灰、或者提交时按钮显示"起草中…"。
  const [drafting, setDrafting] = useState(false);
  // 起草是慢操作（默认 60s、上限 180s），这期间用户完全可以继续编辑甚至提交。
  // 用序号判断"这份草稿回来时还算不算数"，避免迟到的草稿把用户刚提交的表单覆盖掉。
  const draftSeq = useRef(0);
  const [draftMeta, setDraftMeta] = useState<{
    model: string;
    messageCount: number;
    notes: string[];
  } | null>(null);

  const capabilityLabels: Record<string, string> = {};
  for (const [key, meta] of Object.entries(capabilityMeta)) {
    capabilityLabels[key] = meta.label;
  }

  async function handleSend() {
    const text = draft.trim();
    if (!text || sending) return;
    setSending(true);
    setSendError(null);
    setReplyError(null);
    try {
      const sent = await onSend(text);
      // 只有真的发出去才清空。若触发每日确认，草稿必须留着。
      if (!sent) return;
      setDraft("");
      // 消息落库之后才去要回复：这样即使模型慢或挂掉，用户的话已经在讨论区里，
      // 输入框也立刻空出来，不必干等一次最长 180 秒的模型调用。
      setSending(false);
      setReplying(true);
      try {
        await onReply();
      } catch (error) {
        setReplyError(errorMessage(error));
      } finally {
        setReplying(false);
      }
    } catch (error) {
      setSendError(errorMessage(error));
    } finally {
      setSending(false);
    }
  }

  async function send(event: FormEvent) {
    event.preventDefault();
    await handleSend();
  }

  async function submitProposal(event: FormEvent) {
    event.preventDefault();
    if (!proposalDraft.goal.trim()) return;
    // 提交即作废在途草稿：即使模型稍后返回，也不该覆盖这份已提交的内容。
    draftSeq.current += 1;
    setProposalError(null);
    try {
      const parsed: unknown = JSON.parse(commandArgvText || "[]");
      if (!Array.isArray(parsed) || !parsed.every((part) => typeof part === "string")) {
        throw new Error("命令必须是 JSON 字符串数组，例如 [\"/bin/echo\", \"hello\"]");
      }
      const command_argv = parsed as string[];
      await onNewProposal({ ...proposalDraft, command_argv });
      setProposalDraft(EMPTY_PROPOSAL);
      setCommandArgvText("[]");
      setDraftMeta(null);
      setShowProposalForm(false);
    } catch (error) {
      setProposalError(errorMessage(error));
    }
  }

  /**
   * 让模型起草。
   *
   * 三条行为约定：
   * 1. 只**填**表单，不提交——草稿落进输入框，等用户改完自己点「提交提案」；
   * 2. 失败时**不清空**用户已经填的内容，只在表单旁边报错；
   * 3. 覆盖已有输入前不弹二次确认，但草稿来源会一直显示在表单顶部，
   *    并且一旦用户提交就消失——不留"这是谁的版本"的模糊状态。
   *
   * 这里**不**设置全局 busy：起草最长 180 秒，不该顺手把讨论、产物和提案编辑
   * 一起冻住。只有这个按钮自己显示"起草中…"并禁用。
   */
  async function handleDraft() {
    if (drafting) return;
    const seq = ++draftSeq.current;
    setDrafting(true);
    setProposalError(null);
    try {
      const result = await onDraftProposal();
      // 起草期间用户可能已经提交了提案——那份草稿已经过期，不能覆盖手上的表单。
      if (seq !== draftSeq.current) return;
      setProposalDraft(result.draft);
      setCommandArgvText(JSON.stringify(result.draft.command_argv, null, 2));
      setDraftMeta({
        model: result.model,
        messageCount: result.input.message_count,
        notes: result.notes,
      });
      setShowProposalForm(true);
    } catch (error) {
      if (seq === draftSeq.current) setProposalError(errorMessage(error));
    } finally {
      setDrafting(false);
    }
  }

  function toggleCapability(name: string) {
    setProposalDraft((prev) => ({
      ...prev,
      capabilities: prev.capabilities.includes(name)
        ? prev.capabilities.filter((c) => c !== name)
        : [...prev.capabilities, name],
    }));
  }

  const consent = detail.default_consent;
  const job = detail.latest_job;

  return (
    <main className="col col-workbench">
      <header className="col-head">
        <button type="button" className="btn tiny ghost mobile-only" onClick={onBack}>
          ← 任务
        </button>
        <span className="col-title">{detail.title}</span>
        <span className={`badge phase-${detail.phase}`}>{phaseLabel(detail.phase)}</span>
      </header>

      <div className="wb-status">
        <span>
          <em>目标</em> {detail.goal || "（未填写）"}
        </span>
        <span>
          <em>完成条件</em> {detail.done_criteria || "（未填写）"}
        </span>
        <span>
          <em>默认同意</em>{" "}
          {consent ? (
            <span className="ok">
              已勾选 · 绑定 v{consent.proposal_version} · {consent.capabilities.length} 项低风险能力
              {detail.daily_ack.confirmed
                ? ` · 今日(${detail.daily_ack.day})已确认（全局）`
                : " · 今日尚未确认"}
            </span>
          ) : (
            <span className="muted">未勾选</span>
          )}
        </span>
        <span>
          <em>作业</em>{" "}
          {job ? (
            <span className="mono">
              {shortId(job.id)} · {job.status} · {job.executor}
            </span>
          ) : (
            <span className="muted">无</span>
          )}
        </span>
      </div>

      {detail.phase === "awaiting_review" && (
        <div className="banner">
          作业已结束，等待验收。
          <button type="button" className="btn tiny primary" onClick={() => void onAccept()} disabled={busy}>
            验收通过
          </button>
        </div>
      )}

      {job && ["queued", "leased", "running"].includes(job.status) && (
        <div className="banner">
          作业 {job.status}。取消只落库请求，不等于回滚。
          <button
            type="button"
            className="btn tiny"
            onClick={() => void onCancelJob(job.id)}
            disabled={busy}
          >
            请求取消
          </button>
        </div>
      )}

      {sendError && <div className="banner error">{sendError}</div>}

      <div className="wb-grid">
        <section className="wb-discussion">
          <div className="section-head">
            <span>任务讨论</span>
            {/* 这句原来写的是"讨论回合不具备写类工具"——技术上没错，但对着
                "我发话了怎么没人回"的困惑等于没说。现在模型会回话，要把
                "只会说话、不会动手"说清楚，并指出起草按钮在哪。 */}
            <span className="muted small">模型只回话、不动手 · 起草用右侧「让模型起草」</span>
          </div>

          <ul className="messages">
            {messages.map((message) => (
              <li key={message.id} className={`msg msg-${message.role}`}>
                <div className="msg-head">
                  <span className="msg-author">{message.author}</span>
                  <span className="muted small">{formatTime(message.created_at)}</span>
                  {message.daily_ack_auth && (
                    <span className="badge tiny-badge">每日确认后发送</span>
                  )}
                </div>
                <div className="msg-body">{message.content}</div>
              </li>
            ))}
            {messages.length === 0 && (
              <li className="empty">这里写背景与约束，模型会接着你的话往下聊。</li>
            )}
            {replying && (
              <li className="msg msg-assistant msg-thinking">模型正在回复…</li>
            )}
          </ul>

          {replyError && (
            <div className="banner error reply-error">
              消息已保存，但模型没有回复：{replyError}
            </div>
          )}

          <ArtifactPanel
            artifacts={artifacts}
            maxBytes={maxUploadBytes}
            busy={busy}
            onUpload={onUpload}
          />

          <form className="composer" onSubmit={send}>
            <textarea
              value={draft}
              onChange={(e) => setDraft(e.target.value)}
              placeholder="说说要做什么、不要做什么、怎么算做完…（Enter 发送，Shift+Enter 换行）"
              rows={3}
              onKeyDown={(e) => {
                if (e.key === "Enter" && !e.shiftKey) {
                  e.preventDefault();
                  void handleSend();
                }
              }}
            />
            <button type="submit" className="btn primary" disabled={sending || !draft.trim()}>
              {sending ? "发送中…" : "发送"}
            </button>
          </form>
        </section>

        <aside className="wb-side">
          <div className="section-head">
            <span>提案</span>
            <div className="head-actions">
              <button
                type="button"
                className="btn tiny"
                onClick={() => void handleDraft()}
                disabled={busy || drafting}
                title="让模型根据任务目标与最近讨论起草一份提案草稿。草稿只会填进下面的表单，不会自动提交。"
              >
                {drafting ? "起草中…" : "让模型起草"}
              </button>
              <button
                type="button"
                className="btn tiny"
                onClick={() => setShowProposalForm((v) => !v)}
              >
                {showProposalForm ? "收起" : "新建提案"}
              </button>
            </div>
          </div>

          {/* 起草/提交的失败提示贴着表单放：放在整页顶部会让人以为整页都废了。
              表单收起时也要能看到，所以放在 section-head 之后、表单之前。 */}
          {proposalError && (
            <div className="banner error proposal-error">{proposalError}</div>
          )}

          {showProposalForm && (
            <form className="stack pad proposal-form" onSubmit={submitProposal}>
              {draftMeta && (
                <div className="draft-note">
                  <div className="draft-note-head">
                    <span className="badge tiny-badge">草稿</span>
                    <span>
                      由模型 <span className="mono">{draftMeta.model}</span> 起草，
                      读了 {draftMeta.messageCount} 条讨论消息
                    </span>
                  </div>
                  <ul>
                    {draftMeta.notes.map((note) => (
                      <li key={note}>{note}</li>
                    ))}
                  </ul>
                </div>
              )}
              <p className="muted small">
                可以手填，也可以让模型起草。提交后旧提案与旧授权会自动失效；
                提交本身不会产生作业，还需要再点一次「按此方案执行」。
              </p>
              <input
                value={proposalDraft.goal}
                onChange={(e) => setProposalDraft({ ...proposalDraft, goal: e.target.value })}
                placeholder="这次要达成什么"
              />
              <textarea
                value={proposalDraft.scope}
                onChange={(e) => setProposalDraft({ ...proposalDraft, scope: e.target.value })}
                placeholder="影响范围（改哪些文件）"
                rows={2}
              />
              <label className="field-label" htmlFor="proposal-command-argv">
                执行命令参数（JSON 数组；每个元素是一个独立参数，不经过 shell）
              </label>
              <textarea
                id="proposal-command-argv"
                value={commandArgvText}
                onChange={(e) => setCommandArgvText(e.target.value)}
                placeholder={'[\n  "/bin/echo",\n  "hello"\n]'}
                rows={4}
                spellCheck={false}
              />
              <p className="muted small">
                只有明确启用 SandboxExecutor、声明 run_project_command 且确认此提案后，命令才会进入沙盒。留空表示不提交命令。
              </p>
              <textarea
                value={proposalDraft.done_criteria}
                onChange={(e) => setProposalDraft({ ...proposalDraft, done_criteria: e.target.value })}
                placeholder="完成条件"
                rows={2}
              />
              <textarea
                value={proposalDraft.risk_notes}
                onChange={(e) => setProposalDraft({ ...proposalDraft, risk_notes: e.target.value })}
                placeholder="风险说明"
                rows={2}
              />
              <fieldset className="caps-field">
                <legend>所需能力</legend>
                {Object.entries(capabilityMeta).map(([name, meta]) => (
                  <label key={name} className={`cap-option ${meta.risk}`}>
                    <input
                      type="checkbox"
                      checked={proposalDraft.capabilities.includes(name)}
                      onChange={() => toggleCapability(name)}
                    />
                    <span>{meta.label}</span>
                    <em>{meta.risk === "high" ? "高风险" : "低风险"}</em>
                  </label>
                ))}
              </fieldset>
              <button type="submit" className="btn primary" disabled={busy || !proposalDraft.goal.trim()}>
                提交提案
              </button>
            </form>
          )}

          <div className="proposals">
            {detail.proposals.map((proposal) => (
              <ProposalCard
                key={proposal.id}
                proposal={proposal}
                isCurrent={proposal.id === detail.current_proposal_id}
                capabilityLabels={capabilityLabels}
                highRisk={highRisk}
                busy={busy}
                onConfirm={() => void onConfirm(proposal.id)}
                onConsent={() => void onConsent(proposal.id)}
              />
            ))}
            {detail.proposals.length === 0 && !showProposalForm && (
              <p className="empty">还没有提案。任务处于讨论阶段，服务端不会为你创建作业。</p>
            )}
          </div>

          {lowRisk.size > 0 && (
            <p className="muted small">
              「默认同意」只会覆盖低风险能力；本系统的低风险清单是：
              {[...lowRisk].map((c) => capabilityLabels[c] ?? c).join("、")}。
            </p>
          )}

          <div className="section-head">
            <span>事件时间线</span>
            <span className="muted small">{events.length} 条</span>
          </div>
          <ol className="timeline">
            {events.map((event) => (
              <li key={event.seq} className={`tl-${event.type.split(".")[0]}`}>
                <span className="tl-seq">#{event.seq}</span>
                <span className="tl-type">{eventLabel(event.type)}</span>
                <span className="tl-time">{formatTime(event.created_at)}</span>
              </li>
            ))}
            {events.length === 0 && <li className="empty">暂无事件</li>}
          </ol>
        </aside>
      </div>
    </main>
  );
}
