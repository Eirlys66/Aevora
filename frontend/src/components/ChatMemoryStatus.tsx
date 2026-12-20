import { useEffect, useState } from "react";
import type { DailyDistillationStatus, DailyDistillMode } from "../api";
import { ChatIcon } from "./ChatChrome";

export const MEMORY_MODE_LABELS: Record<DailyDistillMode, string> = { retain: "保留整理", idle: "空闲整理", manual: "手动整理" };
export default function ChatMemoryStatus({ status, mode, busy, manualBusy, onOrganize, onSettings }: {
  status: DailyDistillationStatus | null; mode: DailyDistillMode; busy: boolean; manualBusy: boolean; onOrganize: () => void; onSettings: () => void;
}) {
  const [open, setOpen] = useState(false);
  const [elapsed, setElapsed] = useState(0);
  useEffect(() => {
    setElapsed(0);
    if (mode !== "idle") return;
    const started = performance.now();
    const timer = window.setInterval(() => setElapsed(Math.floor((performance.now() - started) / 1000)), 1000);
    return () => window.clearInterval(timer);
  }, [status, mode]);
  const capacity = status?.context_capacity;
  const cache = status?.cache_usage;
  const cacheText = (tokens: number | null | undefined, ratio: number | null | undefined) => tokens == null ? "未提供" : `${tokens.toLocaleString()} tokens${ratio != null ? ` · ${(ratio * 100).toFixed(1)}%` : ""}`;
  const percent = capacity?.estimated_tokens != null && capacity.display_limit
    ? Math.round(capacity.estimated_tokens / capacity.display_limit * 100) : null;
  const retainBlocked = capacity?.estimated_tokens != null && capacity.work_tokens
    ? capacity.estimated_tokens >= capacity.work_tokens * (capacity.block_ratio ?? .85) : false;
  const running = manualBusy || (status?.latest_batch?.status === "running" && status.distillation_running !== false);
  const recoverable = status?.latest_batch?.status === "running" && status.distillation_running === false;
  const failed = status?.latest_batch?.status === "failed" || status?.latest_batch?.status === "staged";
  const unavailable = status?.idle_scheduler_enabled === false;
  let detail = status ? "" : "正在读取整理状态…";
  if (status) {
    if (running) detail = "正在整理记忆…";
    else if (recoverable) detail = "上次整理已中断 · 可恢复";
    else if (mode === "idle" && status.auto_paused) detail = "自动整理已暂停 · 查看处理方式";
    else if (failed) detail = status.latest_batch?.status === "staged" ? "整理结果待保存 · 可恢复" : "上次整理失败 · 原文已保留";
    else if (mode === "retain") detail = capacity?.count_triggered || retainBlocked
      ? "已达到整理条件 · 下次发送时先整理" : `未整理 ${status.undistilled_messages} 条 · 近期保留 ${status.retain_count} 条`;
    else if (mode === "manual") detail = percent !== null && percent >= 100 ? "已达到容量上限 · 整理后再继续" : percent !== null && percent >= 85 ? "上下文容量偏高 · 建议先整理" : `待整理 ${status.pending_messages} 条`;
    else if (unavailable) detail = "自动整理未启用 · 可手动整理";
    else if (busy || status.idle_reason === "replying") detail = "对话进行中 · 结束后重新计时";
    else if (status.undistilled_completed_messages < status.idle_min_messages) detail = `未整理 ${status.undistilled_completed_messages}／${status.idle_min_messages} 条 · 等待积累`;
    else if (!status.idle_anchor_at) detail = "等待本轮对话结束后计时";
    else {
      const seconds = status.idle_minutes * 60 - status.idle_seconds - elapsed;
      detail = seconds <= 0 ? "已满足条件 · 等待后台整理" : seconds < 60 ? "不足 1 分钟后可整理 · 数量已达标" : `约 ${Math.ceil(seconds / 60)} 分钟后可整理 · 数量已达标`;
    }
  }
  return <section className="chat-memory" aria-label="当前记忆整理状态">
    <button className="chat-memory-summary" aria-expanded={open} onClick={() => setOpen(!open)}>
      <span className="chat-memory-top"><strong>{MEMORY_MODE_LABELS[mode]}</strong><small>{percent !== null ? `上下文约 ${percent}%` : capacity?.stale_after_distillation ? "容量待更新" : "容量待测量"}</small></span>
      <span className="chat-memory-bottom"><span>{detail}</span><ChatIcon name="chevron" /></span>
    </button>
    {mode === "manual" && !open && <button className="chat-memory-quick" disabled={busy || running || !status?.pending_messages} onClick={onOrganize}>整理记忆</button>}
    {open && <div className="chat-memory-details">
      <dl><div><dt>上次请求估算</dt><dd>{capacity?.estimated_tokens != null ? `${capacity.estimated_tokens.toLocaleString()} tokens` : "暂无有效测量"}</dd></div>
        <div><dt>{mode === "retain" ? "工作窗口" : "输入上限"}</dt><dd>{capacity?.display_limit ? `${capacity.display_limit.toLocaleString()} tokens` : "模型尚未配置或容量不可用"}</dd></div>
        {capacity?.measured_at && <div><dt>测量时间</dt><dd>{new Date(capacity.measured_at).toLocaleString("zh-CN")}</dd></div>}
        {mode === "idle" && status && <><div><dt>空闲条件</dt><dd>{status.idle_minutes} 分钟／至少 {status.idle_min_messages} 条已完成消息</dd></div><div><dt>已完成未整理消息</dt><dd>{status.undistilled_completed_messages} 条</dd></div></>}
      </dl>
      <p>{mode === "retain" ? "工作窗口达 50% 时提醒，达 85% 或未整理消息积累到 100 条时，发送前需要整理。整理后按完整回合保留近期原文。" : mode === "idle" ? "回复与工具结束后开始计时；继续聊天会重新计时。数量和空闲时长都达标后，等待后台检查并整理。" : "由你决定何时整理；达到输入上限后，需要先整理再继续。"}</p>
      <p>本轮缓存命中：{cacheText(cache?.cached_tokens, cache?.hit_ratio)}{cache && !cache.complete ? "（部分请求数据缺失）" : ""}</p>
      {cache && <details><summary>逐次请求用量（{cache.requests.length} 次）</summary><dl>{cache.requests.map((request, index) => <div key={index}><dt>请求 {index + 1}</dt><dd>输入 {request.prompt_tokens?.toLocaleString() ?? "未提供"} · 缓存 {cacheText(request.cached_tokens, request.hit_ratio)}</dd></div>)}</dl></details>}
      <p>缓存命中率按供应商返回的输入 tokens 计算，工具续答计入本轮；未返回用量的请求无法计量。</p>
      <p>容量为最近一次请求的估算，包含人设、记忆、工具与媒体等信息，并非当前输入草稿的实时预估。整理后会在下一次请求时更新。</p>
      {status?.latest_batch?.status === "succeeded" && <p>上次整理 {status.latest_batch.message_count} 条{status.latest_batch.remainder_messages ? `，当时尚余 ${status.latest_batch.remainder_messages} 条` : ""}。</p>}
      {status?.auto_error && <p className="chat-memory-warning">自动整理暂停：{status.auto_error}</p>}
      <div className="chat-memory-actions"><button className="daily-secondary" onClick={onSettings}>整理设置</button>
        <button className="daily-secondary" disabled={busy || running || !status?.pending_messages} onClick={onOrganize}>{running ? "整理中…" : recoverable ? "恢复整理" : failed ? "重试整理" : "整理记忆"}</button></div>
    </div>}
  </section>;
}
