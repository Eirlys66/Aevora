import { useCallback, useEffect, useRef, useState } from "react";
import * as api from "../api";
import { SavedToolDialog } from "./ChatPresentation";
import { notifyStarcoreChanged } from "../ui/useStarcoreCounts";

const UNIFIED_STATUS_LABELS: Record<string, string> = {
  pending: "等待执行",
  processing: "处理中",
  waiting_confirmation: "等待确认",
  retrying: "等待重试",
  completed: "已完成",
  partial: "部分完成",
  failed: "已失败",
  interrupted: "已中断 / 结果待核实",
  skipped: "已跳过",
  planning: "处理中",
  executing: "处理中",
  recorded: "已完成",
};

const KIND_LABELS: Record<string, string> = {
  wake: "自主唤醒",
  atomic: "原子记忆整理",
  nightly: "夜间主题整理",
  cognition: "月度认知整理",
  user_profile: "共享用户近况",
  letter: "暗房信箱",
  image_switch: "备用生图",
  tool_experience: "工具经验",
};

const TOOL_STATUS_LABELS: Record<string, string> = {
  succeeded: "成功",
  failed: "失败",
  unknown: "结果待核实",
  denied: "被拒绝",
  running: "执行中",
  pending: "等待执行",
};

const fmtTime = (value: string | null | undefined) =>
  value
    ? new Date(value).toLocaleString("zh-CN", {
        month: "numeric",
        day: "numeric",
        hour: "2-digit",
        minute: "2-digit",
      })
    : "未记录";

const fmtDuration = (ms: number | null | undefined) => {
  if (ms === null || ms === undefined) return null;
  if (ms < 1000) return `${ms}ms`;
  const sec = ms / 1000;
  if (sec < 60) return `${sec.toFixed(sec < 10 ? 1 : 0)} 秒`;
  const min = Math.floor(sec / 60);
  const rem = Math.round(sec % 60);
  return rem ? `${min} 分 ${rem} 秒` : `${min} 分钟`;
};

function ToolModalLoader({
  tool,
  onClose,
}: {
  tool: api.StarcoreProcessTool;
  onClose: () => void;
}) {
  const [data, setData] = useState<api.ChatDisplayDetail | null>(
    !tool.segment_id || !tool.attempt_id
      ? {
          status: tool.status,
          arguments: tool.fallback_arguments ?? tool.arguments_preview,
          result: tool.fallback_result ?? tool.result_preview,
        }
      : null,
  );
  const [error, setError] = useState(false);
  const [retry, setRetry] = useState(0);

  useEffect(() => {
    if (!tool.segment_id || !tool.attempt_id) return;
    const controller = new AbortController();
    setError(false);
    api
      .getChatDisplayDetail(
        tool.conversation_id,
        tool.turn_id,
        tool.attempt_id,
        tool.segment_id,
        0,
        controller.signal,
      )
      .then((res) => {
        if (!controller.signal.aborted) setData(res);
      })
      .catch(() => {
        if (!controller.signal.aborted) setError(true);
      });
    return () => controller.abort();
  }, [tool, retry]);

  return (
    <SavedToolDialog
      title={tool.tool_name || "工具详情"}
      initialTab="result"
      data={data}
      error={error}
      onRetry={() => setRetry((v) => v + 1)}
      onClose={onClose}
    />
  );
}

function ProcessDrawer({
  activityId,
  onSelectTool,
}: {
  activityId: string;
  onSelectTool: (tool: api.StarcoreProcessTool) => void;
}) {
  const [open, setOpen] = useState(false);
  const [data, setData] = useState<api.StarcoreActivityProcess | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  async function toggle() {
    if (open) {
      setOpen(false);
      return;
    }
    setOpen(true);
    if (data) return;
    setBusy(true);
    setError("");
    try {
      const res = await api.getStarcoreActivityProcess(activityId);
      setData(res);
    } catch {
      setError("暂时无法读取执行过程，请重试。");
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="sc-process-wrap">
      <button type="button" className="sc-process-toggle" aria-expanded={open} onClick={() => void toggle()}>
        <span aria-hidden="true">{open ? "▾" : "▸"}</span>
        {open ? "收起过程" : "展开过程"}
      </button>

      {open && (
        <div className="sc-process-drawer">
          {busy && <p className="sc-empty-inline">正在读取执行过程…</p>}
          {error && (
            <p role="alert" className="starcore-error">
              {error}
              <button
                type="button"
                onClick={() => {
                  setData(null);
                  void toggle();
                }}
              >
                重试
              </button>
            </p>
          )}
          {data && (
            <>
              <div className="sc-process-meta">
                <span>会话：{data.conversation_name}</span>
                {data.turn && <span>尝试次数：{data.turn.attempt_count}</span>}
                {data.turn?.error_code && <span>错误码：{data.turn.error_code}</span>}
              </div>

              {data.tools.length > 0 ? (
                <ul className="sc-tool-list">
                  {data.tools.map((tool) => (
                    <li key={tool.id}>
                      <button
                        type="button"
                        className="sc-tool-row"
                        onClick={() => onSelectTool(tool)}
                      >
                        <span className="sc-tool-main">
                          <strong>{tool.tool_name}</strong>
                          <span className={`sc-status-pill is-${tool.status}`}>
                            {TOOL_STATUS_LABELS[tool.status] ?? tool.status}
                          </span>
                          <time>{fmtTime(tool.started_at)}</time>
                          {fmtDuration(tool.duration_ms) && (
                            <span className="sc-dur">{fmtDuration(tool.duration_ms)}</span>
                          )}
                        </span>
                        <span className="sc-tool-preview">
                          {tool.result_preview || tool.arguments_preview || "点击查看参数与结果"}
                        </span>
                      </button>
                    </li>
                  ))}
                </ul>
              ) : (
                <p className="sc-empty-inline">本次回合没有调用工具。</p>
              )}

              {data.approvals.length > 0 && (
                <div className="sc-process-sub">
                  <strong>工具确认记录：</strong>
                  {data.approvals.map((a) => (
                    <span key={a.id} className="sc-chip">
                      {String(a.display.tool_name || a.tool_id || "工具")} · {a.status}
                    </span>
                  ))}
                </div>
              )}

              {(data.autonomy_changes.todos.length > 0 ||
                data.autonomy_changes.thoughts.length > 0 ||
                data.autonomy_changes.wakeups.length > 0) && (
                <div className="sc-process-sub">
                  <strong>本次关联的意念与待办变更：</strong>
                  <ul>
                    {data.autonomy_changes.todos.map((t) => (
                      <li key={t.id}>
                        待办《{t.title}》 · {t.status}
                      </li>
                    ))}
                    {data.autonomy_changes.thoughts.map((th) => (
                      <li key={th.id}>念头：{th.content}</li>
                    ))}
                    {data.autonomy_changes.wakeups.map((wk) => (
                      <li key={wk.id}>
                        唤醒预约：{wk.reason || "定时唤醒"} · {wk.status}
                      </li>
                    ))}
                  </ul>
                </div>
              )}
            </>
          )}
        </div>
      )}
    </div>
  );
}

function ActivityBody({
  item,
  onSelectTool,
}: {
  item: api.StarcoreActivity;
  onSelectTool: (tool: api.StarcoreProcessTool) => void;
}) {
  if (item.kind === "wake") {
    const s = item.stats;
    const dur = fmtDuration(s.duration_ms);
    return (
      <div className="sc-card-body">
        {s.reason && (
          <p className="sc-reason-line">
            <strong>触发原因：</strong>
            {s.reason}
          </p>
        )}
        <div className="sc-metric-row">
          <span className="sc-chip">{s.trigger_label}</span>
          {s.tool_counts.total > 0 && (
            <span className="sc-chip">
              工具：{s.tool_counts.succeeded} 成功
              {s.tool_counts.failed ? ` · ${s.tool_counts.failed} 失败` : ""}
              {s.tool_counts.unknown ? ` · ${s.tool_counts.unknown} 待核实` : ""}
              {s.tool_counts.denied ? ` · ${s.tool_counts.denied} 拒绝` : ""}
            </span>
          )}
          {s.autonomy.todos_completed > 0 && (
            <span className="sc-chip">待办完成 {s.autonomy.todos_completed} 项</span>
          )}
          {s.autonomy.thoughts_created > 0 && (
            <span className="sc-chip">新增念头 {s.autonomy.thoughts_created} 条</span>
          )}
          {s.autonomy.wakeups_created > 0 && (
            <span className="sc-chip">新增预约 {s.autonomy.wakeups_created} 次</span>
          )}
          {dur && <span className="sc-chip">耗时 {dur}</span>}
        </div>
        <p className="sc-card-desc">{s.summary}</p>
        <ProcessDrawer activityId={item.id} onSelectTool={onSelectTool} />
      </div>
    );
  }

  if (item.kind === "atomic") {
    const s = item.stats;
    const b = s.batches;
    return (
      <div className="sc-card-body">
        <div className="sc-metric-row">
          <span className="sc-chip">共 {b.total} 批</span>
          <span className="sc-chip">整理 {s.message_count} 条对话</span>
          <span className="sc-chip">产出 {s.atomic_count} 条原子记忆</span>
          {b.failed > 0 && <span className="sc-chip is-err">失败 {b.failed} 批</span>}
          {b.staged > 0 && <span className="sc-chip">暂存 {b.staged} 批</span>}
        </div>
        <p className="sc-card-desc">
          完成 {b.succeeded} 批（其中 {s.empty_batches} 批无需生成）
          {s.remaining_messages === null
            ? "；旧记录未保存剩余量。"
            : `；尚余 ${s.remaining_messages} 条待整理。`}
          {s.unknown_output_batches > 0 && ` 另有 ${s.unknown_output_batches} 批未记录产出数。`}
        </p>
        <ActivityIssues issues={s.issues} />
      </div>
    );
  }

  if (item.kind === "nightly") {
    const s = item.stats;
    const p = s.plans;
    const m = s.materials;
    return (
      <div className="sc-card-body">
        <div className="sc-metric-row">
          <span className="sc-chip">规划 {p.effective} 项</span>
          <span className="sc-chip">发布 {s.digest_count} 版摘要</span>
          <span className="sc-chip">新建主题 {s.new_topics} · 更新 {s.updated_topics}</span>
          {p.failed > 0 && <span className="sc-chip is-err">失败 {p.failed} 项</span>}
        </div>
        {s.skip_reason ? (
          <p className="sc-card-desc">
            {s.skip_reason === "zero_pending"
              ? "没有新增待整理材料，本轮未调用整理模型。"
              : "材料尚未达到初始化门槛，本轮跳过。"}
          </p>
        ) : (
          <p className="sc-card-desc">
            发布成功 {p.succeeded} 项，无需改写 {p.no_change} 项
            {p.planned + p.running + p.artifact_ready > 0
              ? `，待继续 ${p.planned + p.running + p.artifact_ready} 项`
              : ""}
            。
          </p>
        )}
        <details className="sc-inline-details">
          <summary>原子材料去向（已记录 {m.total} 条）</summary>
          <p>
            新增吸收 {m.absorbed} 条 · 已被旧摘要覆盖 {m.covered} 条 · 只审阅未吸收 {m.considered} 条 · 规划查看{" "}
            {m.inspected} 条（未处置 {m.without_disposition} 条）。
          </p>
        </details>
        <ActivityIssues issues={s.issues} />
      </div>
    );
  }

  return (
    <div className="sc-card-body">
      <p className="sc-card-desc">{item.stats.summary}</p>
    </div>
  );
}

function ActivityIssues({ issues }: { issues?: api.ActivityIssue[] }) {
  if (!issues || !issues.length) return null;
  return (
    <details className="starcore-issues">
      <summary>异常与恢复明细（{issues.length} 项）</summary>
      <ul>
        {issues.map((issue, idx) => (
          <li key={idx}>
            <p>
              <strong>
                {issue.label} · {issue.outcome}
              </strong>{" "}
              <time dateTime={issue.at}>{fmtTime(issue.at)}</time>
            </p>
            <p>
              阶段：{issue.stage}。{issue.message}
            </p>
            <p>{issue.next_step}</p>
          </li>
        ))}
      </ul>
    </details>
  );
}

export default function StarcoreActivities() {
  const [personaId, setPersonaId] = useState("");
  const [kind, setKind] = useState("");
  const [status, setStatus] = useState("");
  const [includeNoop, setIncludeNoop] = useState(false);

  const [items, setItems] = useState<api.StarcoreActivity[]>([]);
  const [personas, setPersonas] = useState<Array<{ id: string; label: string }>>([]);
  const [cursor, setCursor] = useState<string | null>(null);
  const [foldedNoop, setFoldedNoop] = useState(0);
  const [busy, setBusy] = useState(true);
  const [reading, setReading] = useState(false);
  const [error, setError] = useState("");
  const [activeTool, setActiveTool] = useState<api.StarcoreProcessTool | null>(null);

  const abortRef = useRef<AbortController | null>(null);

  const load = useCallback(
    async (mode: "latest" | "more" = "latest", nextCursor?: string | null) => {
      abortRef.current?.abort();
      const controller = new AbortController();
      abortRef.current = controller;
      setBusy(true);
      setError("");
      try {
        const page = await api.getStarcoreActivities(
          mode === "more" ? nextCursor ?? undefined : undefined,
          controller.signal,
          {
            persona_id: personaId || undefined,
            kind: kind || undefined,
            status: status || undefined,
            include_noop: includeNoop,
          },
        );
        if (controller.signal.aborted) return;
        setItems((prev) =>
          mode === "more"
            ? [...prev, ...page.items.filter((n) => !prev.some((old) => old.id === n.id))]
            : page.items,
        );
        setCursor(page.next_before);
        setFoldedNoop(page.folded_noop_count ?? 0);
        if (page.personas) setPersonas(page.personas);
      } catch {
        if (!controller.signal.aborted) setError("暂时无法读取后台动态，请重试。");
      } finally {
        if (!controller.signal.aborted) setBusy(false);
      }
    },
    [personaId, kind, status, includeNoop],
  );

  useEffect(() => {
    void load("latest");
    const onRefresh = () => void load("latest");
    window.addEventListener("aevora-notifications-refresh", onRefresh);
    return () => {
      abortRef.current?.abort();
      window.removeEventListener("aevora-notifications-refresh", onRefresh);
    };
  }, [load]);

  const unread = items.filter((it) => !it.read_at);

  async function markVisibleRead() {
    if (!unread.length || reading) return;
    setReading(true);
    setError("");
    try {
      await api.readStarcoreActivities(unread.map((it) => it.id));
      const now = new Date().toISOString();
      setItems((prev) => prev.map((it) => ({ ...it, read_at: it.read_at ?? now })));
      notifyStarcoreChanged();
    } catch {
      setError("未能保存全部已读，请重试。");
    } finally {
      setReading(false);
    }
  }

  return (
    <section className="sc-panel" aria-label="后台动态">
      <div className="sc-panel-bar">
        <div>
          <h2 className="sc-panel-title">后台动态</h2>
          <p className="sc-panel-sub">以一次活动为单位汇总唤醒、记忆整理、认知更新与近况维护。</p>
        </div>
        {unread.length > 0 && (
          <button
            type="button"
            className="sc-ghost-btn"
            disabled={reading}
            onClick={() => void markVisibleRead()}
          >
            {reading ? "标记中…" : `已展示项标为已读（${unread.length}）`}
          </button>
        )}
      </div>

      <div className="sc-filter-bar" role="region" aria-label="筛选条件">
        <select
          aria-label="按人格筛选"
          value={personaId}
          onChange={(e) => setPersonaId(e.target.value)}
        >
          <option value="">全部人格</option>
          <option value="__global__">全局（共享近况）</option>
          {personas.map((p) => (
            <option key={p.id} value={p.id}>
              {p.label}
            </option>
          ))}
        </select>

        <select aria-label="按活动类型筛选" value={kind} onChange={(e) => setKind(e.target.value)}>
          <option value="">全部类型</option>
          <option value="wake">自主唤醒</option>
          <option value="atomic">原子记忆整理</option>
          <option value="nightly">夜间主题整理</option>
          <option value="cognition">月度认知整理</option>
          <option value="image_switch">备用生图</option>
          <option value="tool_experience">工具经验</option>
          <option value="user_profile">共享用户近况</option>
          <option value="letter">暗房信箱</option>
        </select>

        <select aria-label="按状态筛选" value={status} onChange={(e) => setStatus(e.target.value)}>
          <option value="">全部状态</option>
          <option value="processing">处理中</option>
          <option value="waiting_confirmation">等待确认</option>
          <option value="retrying">等待重试</option>
          <option value="completed">已完成</option>
          <option value="partial">部分完成</option>
          <option value="failed">已失败</option>
          <option value="interrupted">已中断 / 结果待核实</option>
          <option value="skipped">已跳过</option>
        </select>

        {(personaId || kind || status || includeNoop) && (
          <button
            type="button"
            className="sc-link-btn"
            onClick={() => {
              setPersonaId("");
              setKind("");
              setStatus("");
              setIncludeNoop(false);
            }}
          >
            重置筛选
          </button>
        )}
      </div>

      {!includeNoop && foldedNoop > 0 && (
        <div className="sc-noop-bar">
          <span>已自动折叠 {foldedNoop} 条无变更的共享近况维护记录</span>
          <button type="button" className="sc-link-btn" onClick={() => setIncludeNoop(true)}>
            显示全部
          </button>
        </div>
      )}

      {error && (
        <p role="alert" className="starcore-error">
          {error}
          <button type="button" onClick={() => void load("latest")}>
            重试
          </button>
        </p>
      )}
      {busy && !items.length && (
        <p className="starcore-loading" role="status">
          正在读取后台动态…
        </p>
      )}

      {!busy && !error && !items.length && (
        <div className="sc-empty-box">
          <span className="sc-empty-icon" aria-hidden="true">✦</span>
          <p>当前筛选条件下暂无后台动态记录。</p>
        </div>
      )}

      {items.length > 0 && (
        <div className="sc-card-list">
          {items.map((item) => {
            const unified = item.stats.unified_status ?? item.stats.state;
            const title =
              item.kind === "wake"
                ? item.stats.trigger_label
                : item.kind === "nightly"
                  ? `${item.stats.run_date} 夜间主题整理`
                  : KIND_LABELS[item.kind] ?? item.kind;
            return (
              <article key={item.id} className={`sc-card${item.read_at ? " is-read" : ""}`}>
                <div className="sc-card-meta">
                  <div className="sc-meta-left">
                    <span className={`sc-chip sc-chip-persona${!item.persona_id ? " is-global" : ""}`}>
                      {item.persona_name}
                    </span>
                    <span className="sc-chip">{KIND_LABELS[item.kind] ?? item.kind}</span>
                    {item.conversation_name && (
                      <span className="sc-meta-sep">{item.conversation_name}</span>
                    )}
                    <span className={`sc-status-pill is-${unified}`}>
                      {UNIFIED_STATUS_LABELS[unified] ?? unified}
                    </span>
                  </div>
                  <time dateTime={item.updated_at}>{fmtTime(item.updated_at)}</time>
                </div>

                <h3 className="sc-card-title">
                  {!item.read_at && <span className="starcore-unread-dot" aria-label="未标为已读" />}
                  {title}
                </h3>

                <ActivityBody item={item} onSelectTool={setActiveTool} />

                <div className="sc-card-foot">
                  <small>{item.read_at ? "已读" : "未读"}</small>
                  <div className="sc-foot-links">
                    {item.kind === "wake" && item.stats.reply_target && (
                      <a href={`#${item.stats.reply_target}`}>
                        查看回复 <span aria-hidden="true">→</span>
                      </a>
                    )}
                    {item.kind === "wake" && !item.stats.reply_target && item.stats.conversation_target && (
                      <a href={`#${item.stats.conversation_target}`}>
                        前往会话 <span aria-hidden="true">→</span>
                      </a>
                    )}
                    {item.kind !== "wake" && item.target && (
                      <a href={`#${item.target}`}>
                        {item.kind === "letter" ? "前往信箱" : item.kind === "tool_experience" ? "查看经验" : "查看记忆"}{" "}
                        <span aria-hidden="true">→</span>
                      </a>
                    )}
                  </div>
                </div>
              </article>
            );
          })}
        </div>
      )}

      {cursor && !busy && (
        <button
          type="button"
          className="starcore-more"
          disabled={reading}
          onClick={() => void load("more", cursor)}
        >
          查看更早的后台记录
        </button>
      )}

      {activeTool && (
        <ToolModalLoader tool={activeTool} onClose={() => setActiveTool(null)} />
      )}
    </section>
  );
}
