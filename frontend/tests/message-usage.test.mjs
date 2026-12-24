import test from "node:test";
import assert from "node:assert/strict";
import {
  formatSummaryLine,
  formatPhaseLabel,
  formatCellRatio,
} from "../src/ui/messageUsageFormat.ts";

test("single request normal, replacement, zero cache, and missing cache formatting", () => {
  assert.equal(
    formatSummaryLine({
      is_replacement: false,
      request_count: 1,
      last_prompt_tokens: 13481,
      prompt_tokens: 13481,
      cached_tokens: 12793,
      hit_ratio: 12793 / 13481,
      complete: true,
      cache_status: "known",
    }),
    "输入 13,481 TK  ·  缓存 94.9%",
  );

  assert.equal(
    formatSummaryLine({
      is_replacement: true,
      request_count: 1,
      last_prompt_tokens: 13466,
      prompt_tokens: 13466,
      cached_tokens: 0,
      hit_ratio: 0,
      complete: true,
      cache_status: "known",
    }),
    "重新生成  ·  输入 13,466 TK  ·  缓存 0%",
  );

  assert.equal(
    formatSummaryLine({
      is_replacement: false,
      request_count: 1,
      last_prompt_tokens: 14276,
      prompt_tokens: 14276,
      cached_tokens: null,
      hit_ratio: null,
      complete: false,
      cache_status: "missing",
    }),
    "输入 14,276 TK  ·  缓存未提供",
  );
});

test("multi-request compact formatting and partial missing status", () => {
  assert.equal(
    formatSummaryLine({
      is_replacement: false,
      request_count: 3,
      last_prompt_tokens: 14276,
      prompt_tokens: 39776,
      cached_tokens: 36736,
      hit_ratio: 36736 / 39776,
      complete: true,
      cache_status: "known",
    }),
    "末次输入 14.3k  ·  累计 39.8k  ·  缓存 92.4%  ·  3 次请求",
  );

  assert.equal(
    formatSummaryLine({
      is_replacement: false,
      request_count: 2,
      last_prompt_tokens: 12000,
      prompt_tokens: 22000,
      cached_tokens: null,
      hit_ratio: null,
      complete: false,
      cache_status: "partial",
    }),
    "末次输入 12.0k  ·  累计 22.0k  ·  部分数据缺失  ·  2 次请求",
  );

  assert.equal(
    formatSummaryLine({
      is_replacement: false,
      request_count: 3,
      last_prompt_tokens: 33907,
      prompt_tokens: 68058,
      cached_tokens: null,
      hit_ratio: null,
      known_cached_tokens: 47140,
      known_hit_ratio: 47140 / 68058,
      complete: false,
      cache_status: "partial",
    }),
    "末次输入 33.9k  ·  累计 68.1k  ·  缓存 ≥69.3%  ·  3 次请求",
  );

  assert.equal(formatPhaseLabel("after_tools", ["list_memories", "list_todos"], 2), "读取工具结果后");
  assert.equal(formatPhaseLabel(null, [], 2), "请求 #2");
  assert.equal(formatCellRatio(null, null), "未提供");
  assert.equal(formatCellRatio(0, 0), "0%");
});
