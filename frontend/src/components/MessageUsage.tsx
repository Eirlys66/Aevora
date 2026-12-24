import { memo, useState } from "react";
import type { DailyMessageUsage } from "../api";
import {
  formatCellRatio,
  formatExactTokens,
  formatPhaseLabel,
  formatSummaryLine,
} from "../ui/messageUsageFormat";

const EFFORT_LABELS: Record<string, string> = {
  default: "跟随平台",
  enabled: "开启",
  disabled: "关闭",
  low: "low",
  medium: "medium",
  high: "high",
  xhigh: "xhigh",
  max: "max",
};

function formatTime(iso: string | null | undefined): string {
  if (!iso) return "";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "";
  return d.toLocaleTimeString("zh-CN", { hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false });
}

export const MessageUsage = memo(function MessageUsage({ usage }: { usage: DailyMessageUsage }) {
  const [open, setOpen] = useState(false);

  if (!usage || !Array.isArray(usage.requests) || usage.requests.length === 0) {
    return null;
  }

  const summary = formatSummaryLine(usage);
  const tooltipParts: string[] = [];
  if (usage.last_prompt_tokens != null && usage.request_count > 1) {
    tooltipParts.push(`末次输入 ${formatExactTokens(usage.last_prompt_tokens)} TK`);
  }
  if (usage.prompt_tokens != null) {
    tooltipParts.push(`${usage.request_count > 1 ? "累计输入" : "输入"} ${formatExactTokens(usage.prompt_tokens)} TK`);
  }
  if (usage.cached_tokens != null) {
    tooltipParts.push(`缓存 ${formatExactTokens(usage.cached_tokens)} TK`);
  } else if (usage.cache_status === "partial" && usage.known_cached_tokens != null) {
    tooltipParts.push(`已报缓存 ${formatExactTokens(usage.known_cached_tokens)} TK（${usage.known_cache_count ?? "?"}/${usage.request_count} 次返回）`);
  }
  if (usage.uncached_tokens != null) {
    tooltipParts.push(`未缓存 ${formatExactTokens(usage.uncached_tokens)} TK`);
  }
  const tooltip = tooltipParts.join(" · ");
  const lastMeasured = usage.requests[usage.requests.length - 1]?.measured_at;

  return (
    <div className="msg-usage" data-testid="message-usage">
      <button
        type="button"
        className={`msg-usage-toggle${open ? " is-open" : ""}`}
        aria-expanded={open}
        title={tooltip || undefined}
        onClick={() => setOpen((v) => !v)}
      >
        <span className="msg-usage-summary">{summary}</span>
        <span className="msg-usage-chevron" aria-hidden="true">{open ? "⌃" : "⌄"}</span>
      </button>

      {open && (
        <div className="msg-usage-details" data-testid="message-usage-details">
          <div className="msg-usage-meta">
            {usage.model && <span>模型：{usage.model}</span>}
            {usage.reasoning_effort && usage.reasoning_effort !== "default" && (
              <span>思考：{EFFORT_LABELS[usage.reasoning_effort] ?? usage.reasoning_effort}</span>
            )}
            <span>类型：{usage.is_replacement ? "编辑重发 / 重新生成" : "普通发送"}</span>
            {usage.uncached_tokens != null && (
              <span>未缓存输入：{formatExactTokens(usage.uncached_tokens)} TK</span>
            )}
            {usage.cache_status === "partial" && usage.known_cached_tokens != null && (
              <span>缓存口径：{usage.known_cache_count ?? "?"}/{usage.request_count} 次返回（未返回按缺失计，合计为已报下界）</span>
            )}
            {lastMeasured && <span>时间：{formatTime(lastMeasured)}</span>}
          </div>

          <div className="msg-usage-table-wrap">
            <table className="msg-usage-table">
              <thead>
                <tr>
                  <th>请求</th>
                  <th>阶段</th>
                  <th className="is-num">输入</th>
                  <th className="is-num">缓存</th>
                  <th className="is-num">命中率</th>
                </tr>
              </thead>
              <tbody>
                {usage.requests.map((req) => (
                  <tr key={req.index}>
                    <td>#{req.index}</td>
                    <td>
                      <div>{formatPhaseLabel(req.phase, req.previous_tools, req.index)}</div>
                      {req.previous_tools && req.previous_tools.length > 0 && (
                        <div className="msg-usage-tools">{req.previous_tools.join(" · ")}</div>
                      )}
                    </td>
                    <td className="is-num">{formatExactTokens(req.prompt_tokens)}</td>
                    <td className="is-num">{req.cached_tokens != null ? formatExactTokens(req.cached_tokens) : "未提供"}</td>
                    <td className="is-num">{formatCellRatio(req.cached_tokens, req.hit_ratio)}</td>
                  </tr>
                ))}
              </tbody>
              {usage.request_count > 1 && (
                <tfoot>
                  <tr>
                    <td>合计</td>
                    <td>{usage.request_count} 次请求</td>
                    <td className="is-num">{formatExactTokens(usage.prompt_tokens)}</td>
                    <td className="is-num">
                      {usage.cached_tokens != null
                        ? formatExactTokens(usage.cached_tokens)
                        : usage.cache_status === "partial" && usage.known_cached_tokens != null
                          ? `已报 ${formatExactTokens(usage.known_cached_tokens)}`
                          : usage.cache_status === "partial" ? "部分缺失" : "未提供"}
                    </td>
                    <td className="is-num">
                      {usage.complete
                        ? formatCellRatio(usage.cached_tokens, usage.hit_ratio)
                        : usage.cache_status === "partial" && typeof usage.known_hit_ratio === "number"
                          ? (usage.known_hit_ratio === 0 ? "≥0%" : `≥${(usage.known_hit_ratio * 100).toFixed(1)}%`)
                          : usage.cache_status === "partial" ? "部分缺失" : "未提供"}
                    </td>
                  </tr>
                </tfoot>
              )}
            </table>
          </div>
        </div>
      )}
    </div>
  );
});

export default MessageUsage;
