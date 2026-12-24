const fs = require("node:fs");
const path = require("node:path");
const http = require("node:http");
const assert = require("node:assert/strict");
const os = require("node:os");
const { chromium } = require("playwright/test");

const REPO = process.env.AEVORA_REPO || path.resolve(__dirname, "../../..");
const DIST = process.env.AEVORA_DIST || "/tmp/aevora-a3-dist";
const OUT = process.env.AEVORA_QA_OUT || fs.mkdtempSync(path.join(os.tmpdir(), "aevora-usage-qa-"));
fs.mkdirSync(OUT, { recursive: true });

const MIME = {
  ".html": "text/html; charset=utf-8",
  ".js": "application/javascript; charset=utf-8",
  ".css": "text/css; charset=utf-8",
  ".svg": "image/svg+xml",
  ".webp": "image/webp",
  ".png": "image/png",
  ".jpg": "image/jpeg",
  ".woff2": "font/woff2",
  ".ttf": "font/ttf",
  ".json": "application/json",
};

const PERSONA = {
  id: "persona_qa_1",
  label: "鸯青",
  ai_persona: "测试人格",
  user_persona: "",
  status: "active",
  core_revision: 1,
};

const CONV = {
  id: "conv_qa_1",
  persona_id: "persona_qa_1",
  title: "缓存与用量展示验收",
  status: "active",
  distill_mode: "retain",
  retain_count: 40,
  idle_minutes: 20,
  idle_min_messages: 10,
  created_at: "2026-12-22T00:00:00Z",
  updated_at: "2026-12-22T00:05:00Z",
};

const MESSAGES = [
  {
    id: "m_u0", conversation_id: CONV.id, turn_id: "t0", role: "user",
    content: "旧历史消息（无用量统计）", attachments: [], source_kind: "user_input",
    created_at: "2026-12-22T00:00:01Z", turn_order: 1, message_order: 0,
  },
  {
    id: "m_a0", conversation_id: CONV.id, turn_id: "t0", role: "assistant",
    content: "这是一条没有历史用量数据的旧回复，下方不应出现统计行。",
    attachments: [], source_kind: "assistant_reply", model_name: "deepseek-chat",
    created_at: "2026-12-22T00:00:02Z", turn_order: 1, message_order: 1,
  },
  {
    id: "m_u1", conversation_id: CONV.id, turn_id: "t1", role: "user",
    content: "单次请求高缓存命中示例", attachments: [], source_kind: "user_input",
    created_at: "2026-12-22T00:01:01Z", turn_order: 2, message_order: 0,
  },
  {
    id: "m_a1", conversation_id: CONV.id, turn_id: "t1", role: "assistant",
    content: "这是单次请求的正式回复，下方展示精确输入与缓存命中率。",
    attachments: [], source_kind: "assistant_reply", model_name: "deepseek-chat",
    created_at: "2026-12-22T00:01:02Z", turn_order: 2, message_order: 1,
    usage: {
      turn_id: "t1", attempt_id: "a1", attempt_no: 1, is_replacement: false,
      model: "deepseek-chat", reasoning_effort: "default",
      request_count: 1, last_prompt_tokens: 13481, prompt_tokens: 13481,
      cached_tokens: 12793, uncached_tokens: 688, hit_ratio: 12793 / 13481,
      complete: true, cache_status: "known",
      requests: [{
        index: 1, phase: "initial", previous_tools: [],
        prompt_tokens: 13481, cached_tokens: 12793, uncached_tokens: 688,
        hit_ratio: 12793 / 13481, model: "deepseek-chat", reasoning_effort: "default",
        measured_at: "2026-12-22T00:01:02Z",
      }],
    },
  },
  {
    id: "m_u2", conversation_id: CONV.id, turn_id: "t2", role: "user",
    content: "帮我查一下记忆和待办", attachments: [], source_kind: "user_input",
    created_at: "2026-12-22T00:02:01Z", turn_order: 3, message_order: 0,
  },
  {
    id: "m_a2", conversation_id: CONV.id, turn_id: "t2", role: "assistant",
    content: "我已经查完记忆、待办和作品状态，这是多次工具调用后的最终回答。",
    attachments: [], source_kind: "assistant_reply", model_name: "gemini-3-flash-preview",
    created_at: "2026-12-22T00:02:10Z", turn_order: 3, message_order: 1,
    usage: {
      turn_id: "t2", attempt_id: "a2", attempt_no: 1, is_replacement: false,
      model: "gemini-3-flash-preview", reasoning_effort: "medium",
      request_count: 3, last_prompt_tokens: 14276, prompt_tokens: 39776,
      cached_tokens: 36736, uncached_tokens: 3040, hit_ratio: 36736 / 39776,
      complete: true, cache_status: "known",
      requests: [
        {
          index: 1, phase: "initial", previous_tools: [],
          prompt_tokens: 12000, cached_tokens: 11520, uncached_tokens: 480,
          hit_ratio: 0.96, model: "gemini-3-flash-preview", reasoning_effort: "medium",
          measured_at: "2026-12-22T00:02:02Z",
        },
        {
          index: 2, phase: "after_tools", previous_tools: ["list_memories", "list_todos", "get_creation"],
          prompt_tokens: 13500, cached_tokens: 11904, uncached_tokens: 1596,
          hit_ratio: 11904 / 13500, model: "gemini-3-flash-preview", reasoning_effort: "medium",
          measured_at: "2026-12-22T00:02:06Z",
        },
        {
          index: 3, phase: "after_tools", previous_tools: ["read_memory"],
          prompt_tokens: 14276, cached_tokens: 13312, uncached_tokens: 964,
          hit_ratio: 13312 / 14276, model: "gemini-3-flash-preview", reasoning_effort: "medium",
          measured_at: "2026-12-22T00:02:10Z",
        },
      ],
    },
  },
  {
    id: "m_u3", conversation_id: CONV.id, turn_id: "t3", role: "user",
    content: "编辑重发后的问题", attachments: [], source_kind: "user_input",
    created_at: "2026-12-22T00:03:01Z", turn_order: 4, message_order: 0,
  },
  {
    id: "m_a3", conversation_id: CONV.id, turn_id: "t3", role: "assistant",
    content: "这是编辑重发后重新生成的回复（显式缓存 0%）。",
    attachments: [], source_kind: "assistant_reply", model_name: "deepseek-chat",
    created_at: "2026-12-22T00:03:02Z", turn_order: 4, message_order: 1,
    usage: {
      turn_id: "t3", attempt_id: "a3", attempt_no: 2, is_replacement: true,
      model: "deepseek-chat", reasoning_effort: "default",
      request_count: 1, last_prompt_tokens: 13466, prompt_tokens: 13466,
      cached_tokens: 0, uncached_tokens: 13466, hit_ratio: 0,
      complete: true, cache_status: "known",
      requests: [{
        index: 1, phase: "replacement", previous_tools: [],
        prompt_tokens: 13466, cached_tokens: 0, uncached_tokens: 13466,
        hit_ratio: 0, model: "deepseek-chat", reasoning_effort: "default",
        measured_at: "2026-12-22T00:03:02Z",
      }],
    },
  },
  {
    id: "m_u4", conversation_id: CONV.id, turn_id: "t4", role: "user",
    content: "不返回缓存字段的模型测试", attachments: [], source_kind: "user_input",
    created_at: "2026-12-22T00:04:01Z", turn_order: 5, message_order: 0,
  },
  {
    id: "m_a4", conversation_id: CONV.id, turn_id: "t4", role: "assistant",
    content: "供应商未返回缓存字段时应显示「缓存未提供」，不得伪造为 0%。",
    attachments: [], source_kind: "assistant_reply", model_name: "custom-model",
    created_at: "2026-12-22T00:04:02Z", turn_order: 5, message_order: 1,
    usage: {
      turn_id: "t4", attempt_id: "a4", attempt_no: 1, is_replacement: false,
      model: "custom-model", reasoning_effort: "default",
      request_count: 1, last_prompt_tokens: 14276, prompt_tokens: 14276,
      cached_tokens: null, uncached_tokens: null, hit_ratio: null,
      complete: false, cache_status: "missing",
      requests: [{
        index: 1, phase: "initial", previous_tools: [],
        prompt_tokens: 14276, cached_tokens: null, uncached_tokens: null,
        hit_ratio: null, model: "custom-model", reasoning_effort: "default",
        measured_at: "2026-12-22T00:04:02Z",
      }],
    },
  },
];

function startServer() {
  return new Promise((resolve) => {
    const server = http.createServer((req, res) => {
      const url = new URL(req.url, "http://127.0.0.1");
      const p = url.pathname;
      const json = (obj, code = 200) => {
        res.writeHead(code, { "content-type": "application/json; charset=utf-8" });
        res.end(JSON.stringify(obj));
      };
      if (p === "/api/access") return json({ ok: true, authenticated: true });
      if (p === "/api/health") return json({ ok: true, schema_version: "146" });
      if (p === "/api/daily/personas") return json({ personas: [PERSONA] });
      if (p === "/api/daily/home-cards") return json({ bindings: { soren: PERSONA.id, astar: null } });
      if (p === "/api/daily/conversations" || p === `/api/daily/personas/${PERSONA.id}/conversations`) return json({ conversations: [CONV] });
      if (p === `/api/daily/conversations/${CONV.id}/messages`) {
        return json({ messages: MESSAGES, has_older: false, has_newer: false });
      }
      if (p === `/api/daily/conversations/${CONV.id}/distillation`) {
        return json({
          mode: "retain", retain_count: 40, undistilled_messages: 10,
          undistilled_completed_messages: 10, pending_messages: 0,
          idle_minutes: 20, idle_min_messages: 10, idle_seconds: 0,
          capacity: { estimated_tokens: 14276, display_limit: 200000, percent: 7, measured_at: "2026-12-22T00:04:02Z" },
          last_usage: MESSAGES[5].usage,
        });
      }
      if (p === `/api/daily/conversations/${CONV.id}/context-notice`) return json({ notice: null });
      if (p === `/api/daily/conversations/${CONV.id}/turns/active`) return json({ active: null });
      if (p === `/api/daily/conversations/${CONV.id}/pending-approvals`) return json({ approvals: [] });
      if (p.includes("/recall")) return json({ available: false, items: [] });
      if (p.startsWith("/api/notifications")) return json({ unread_count: 0, items: [] });
      if (p.startsWith("/api/")) return json({});

      let filePath = path.join(DIST, p === "/" ? "index.html" : p);
      if (!fs.existsSync(filePath) || fs.statSync(filePath).isDirectory()) {
        filePath = path.join(DIST, "index.html");
      }
      const ext = path.extname(filePath);
      res.writeHead(200, { "content-type": MIME[ext] || "application/octet-stream" });
      fs.createReadStream(filePath).pipe(res);
    });
    server.listen(0, "127.0.0.1", () => resolve({ server, port: server.address().port }));
  });
}

(async () => {
  const { server, port } = await startServer();
  const browser = await chromium.launch({ headless: true, args: ["--no-sandbox"] });
  try {
    const context = await browser.newContext({ viewport: { width: 1280, height: 900 } });
    await context.addInitScript(() => {
      window.sessionStorage.setItem("aevora_access_token", "qa-browser-token");
      window.localStorage.setItem("aevora_theme", "light");
    });
    const page = await context.newPage();
    const errors = [];
    page.on("pageerror", (e) => errors.push(String(e)));

    await page.goto(`http://127.0.0.1:${port}/#/daily/${PERSONA.id}?conversation=${CONV.id}`, { waitUntil: "networkidle" });
    try {
      await page.waitForSelector('[data-testid="message-usage"]', { timeout: 5000 });
    } catch (e) {
      console.log("BODY TEXT:", (await page.locator("body").innerText()).slice(0, 500));
      console.log("PAGE ERRORS:", errors);
      throw e;
    }

    // 1. Assert exact count: 4 messages have usage (m_a0 legacy has NO usage; user messages have NO usage)
    const usageCount = await page.locator('[data-testid="message-usage"]').count();
    assert.equal(usageCount, 4, `Expected 4 usage footers, got ${usageCount}`);

    // 2. Assert exact summary strings
    const texts = await page.locator('[data-testid="message-usage"] .msg-usage-summary').allInnerTexts();
    assert.match(texts[0], /输入 13,481 TK.*缓存 94\.9%/);
    assert.match(texts[1], /末次输入 14\.3k.*累计 39\.8k.*缓存 92\.4%.*3 次请求/);
    assert.match(texts[2], /重新生成.*输入 13,466 TK.*缓存 0%/);
    assert.match(texts[3], /输入 14,276 TK.*缓存未提供/);

    // 3. Assert top ChatMemoryStatus retains context % and has NO cache hit / per-request usage
    await page.locator(".chat-memory-summary").click();
    const memText = await page.locator(".chat-memory-details").innerText();
    assert.ok(!memText.includes("本轮缓存命中"), "Top bar must not show 本轮缓存命中");
    assert.ok(!memText.includes("逐次请求用量"), "Top bar must not show 逐次请求用量");
    await page.locator(".chat-memory-summary").click();

    // 4. Expand 3-request message details and verify tool names, model, effort, uncached tokens, and scroll stability
    const scroller = page.locator(".daily-messages, .chat-messages, main").first();
    const scrollBefore = await scroller.evaluate((el) => el.scrollTop);
    await page.locator('[data-testid="message-usage"] .msg-usage-toggle').nth(1).click();
    const detailText = await page.locator('[data-testid="message-usage-details"]').innerText();
    assert.ok(detailText.includes("gemini-3-flash-preview"), "Missing model name");
    assert.ok(detailText.includes("medium"), "Missing reasoning effort");
    assert.ok(detailText.includes("3,040 TK"), "Missing uncached tokens");
    assert.ok(detailText.includes("list_memories · list_todos · get_creation"), "Missing parallel tool names");
    assert.ok(detailText.includes("合计"), "Missing summary footer row");
    const scrollAfter = await scroller.evaluate((el) => el.scrollTop);
    assert.ok(Math.abs(scrollAfter - scrollBefore) < 40, `Scroll jumped unexpectedly: ${scrollBefore} -> ${scrollAfter}`);

    // Desktop Light screenshot
    await page.screenshot({ path: path.join(OUT, "desktop-light-usage.png"), fullPage: false });

    // Desktop Dark screenshot
    await page.evaluate(() => {
      document.documentElement.setAttribute("data-theme", "dark");
      window.localStorage.setItem("aevora_theme", "dark");
    });
    await page.reload({ waitUntil: "networkidle" });
    try {
      await page.waitForSelector('[data-testid="message-usage"]', { timeout: 5000 });
    } catch (e) {
      console.log("BODY TEXT:", (await page.locator("body").innerText()).slice(0, 500));
      console.log("PAGE ERRORS:", errors);
      throw e;
    }
    await page.locator('[data-testid="message-usage"] .msg-usage-toggle').nth(1).click();
    await page.screenshot({ path: path.join(OUT, "desktop-dark-usage.png"), fullPage: false });

    // Mobile 390px screenshot
    await page.setViewportSize({ width: 390, height: 844 });
    await page.waitForTimeout(200);
    const overflowX = await page.evaluate(() => document.documentElement.scrollWidth > document.documentElement.clientWidth + 2);
    assert.equal(overflowX, false, "Mobile 390px must not horizontally overflow");
    await page.screenshot({ path: path.join(OUT, "mobile-390-usage.png"), fullPage: false });

    assert.equal(errors.length, 0, `Page errors: ${errors.join("; ")}`);
    console.log("BROWSER_QA_PASSED:", OUT);
  } finally {
    await browser.close();
    server.close();
  }
})();
