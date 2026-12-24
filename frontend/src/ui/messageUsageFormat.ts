/** Pure formatting helpers for per-message token & prompt-cache summaries. */

export function formatExactTokens(value: number | null | undefined): string {
  if (typeof value !== "number" || !Number.isFinite(value) || value < 0) return "未提供";
  return Math.round(value).toLocaleString("en-US");
}

export function formatCompactTokens(value: number | null | undefined): string {
  if (typeof value !== "number" || !Number.isFinite(value) || value < 0) return "未提供";
  if (value >= 10000) return `${(value / 1000).toFixed(1)}k`;
  return Math.round(value).toLocaleString("en-US");
}

export function formatHitRatio(
  hitRatio: number | null | undefined,
  cacheStatus?: string,
  complete?: boolean,
  knownHitRatio?: number | null,
): string {
  if (cacheStatus === "partial" || (complete === false && hitRatio == null && cacheStatus !== "missing" && cacheStatus !== "unknown")) {
    if (typeof knownHitRatio === "number" && Number.isFinite(knownHitRatio) && knownHitRatio >= 0 && knownHitRatio <= 1) {
      return knownHitRatio === 0 ? "缓存 ≥0%" : `缓存 ≥${(knownHitRatio * 100).toFixed(1)}%`;
    }
    return "部分数据缺失";
  }
  if (cacheStatus === "missing") return "缓存未提供";
  if (cacheStatus === "unknown") return "缓存未知";
  if (typeof hitRatio !== "number" || !Number.isFinite(hitRatio) || hitRatio < 0 || hitRatio > 1) {
    return "缓存未提供";
  }
  if (hitRatio === 0) return "缓存 0%";
  return `缓存 ${(hitRatio * 100).toFixed(1)}%`;
}

export function formatCellRatio(
  cached: number | null | undefined,
  hitRatio: number | null | undefined,
): string {
  if (cached == null || typeof hitRatio !== "number" || !Number.isFinite(hitRatio) || hitRatio < 0 || hitRatio > 1) {
    return "未提供";
  }
  if (cached === 0 || hitRatio === 0) return "0%";
  return `${(hitRatio * 100).toFixed(1)}%`;
}

export function formatPhaseLabel(phase: string | null | undefined, previousTools: string[] | undefined, index: number): string {
  if (phase === "replacement") return "重新生成";
  if (phase === "initial") return "首次请求";
  if (phase === "after_tools") return previousTools && previousTools.length ? "读取工具结果后" : "工具续答";
  if (phase === "final_response") return previousTools && previousTools.length ? "读取工具结果后" : "最终回复";
  if (phase === "tools_unsupported_fallback" || phase === "tools_unavailable_fallback") return "纯文字降级";
  return `请求 #${index}`;
}

export function formatSummaryLine(usage: {
  is_replacement?: boolean;
  request_count: number;
  last_prompt_tokens: number | null;
  prompt_tokens: number | null;
  cached_tokens: number | null;
  hit_ratio: number | null;
  known_cached_tokens?: number | null;
  known_hit_ratio?: number | null;
  complete: boolean;
  cache_status?: string;
}): string {
  const parts: string[] = [];
  if (usage.is_replacement) parts.push("重新生成");
  const cacheStr = formatHitRatio(usage.hit_ratio, usage.cache_status, usage.complete, usage.known_hit_ratio);
  if (usage.request_count > 1) {
    parts.push(`末次输入 ${formatCompactTokens(usage.last_prompt_tokens)}`);
    parts.push(`累计 ${formatCompactTokens(usage.prompt_tokens)}`);
    parts.push(cacheStr);
    parts.push(`${usage.request_count} 次请求`);
  } else {
    const promptVal = usage.prompt_tokens ?? usage.last_prompt_tokens;
    parts.push(promptVal != null ? `输入 ${formatExactTokens(promptVal)} TK` : "输入未提供");
    parts.push(cacheStr);
  }
  return parts.join("  ·  ");
}
