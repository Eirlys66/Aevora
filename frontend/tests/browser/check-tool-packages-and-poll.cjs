// Bounded static preview + synthetic APIs. Verifies M-002 poll retry and ToolPackagesPanel compact checklist UX.
const { chromium } = require('playwright/test');
const http = require('node:http');
const fs = require('node:fs');
const path = require('node:path');
const assert = require('node:assert/strict');

const DIST = process.env.AEVORA_QA_DIST || path.resolve(__dirname, '../../dist');
const now = new Date().toISOString();

const persona = {
  id: 'tp-soren',
  label: '阿青',
  ai_persona: '',
  user_persona: '',
  core_revision: 1,
  ai_persona_sections: {},
  user_persona_sections: {},
  ai_persona_resident: {},
  user_persona_resident: {},
  system_prompt: '',
  prompt_enabled: true,
  status: 'active',
  created_at: now,
  updated_at: now,
};

function makePkg() {
  return {
    id: 'pkg-notion',
    label: 'Notion 工作台',
    summary: '读写页面、数据库与评论',
    instructions: '查询笔记时优先按标题检索',
    endpoint_host: 'mcp.notion.example',
    persona_enabled: true,
    fixed_injection: false,
    credential_configured: true,
    status: 'ready',
    last_refreshed_at: now,
    last_error: null,
    restricted_tools: [],
    validation_warnings: [],
    tools: Array.from({ length: 12 }, (_, idx) => ({
      name: `notion_tool_${idx + 1}`,
      title: `工具 ${idx + 1}`,
      description: `第 ${idx + 1} 个远程工具的详细说明文本，用于测试单行截断与筛选匹配。`,
      allowed: idx < 2,
    })),
  };
}

const server = http.createServer((req, res) => {
  const requestPath = decodeURIComponent(new URL(req.url, 'http://local').pathname);
  const file = path.resolve(DIST, '.' + (requestPath === '/' ? '/index.html' : requestPath));
  if (!file.startsWith(DIST + path.sep) || !fs.existsSync(file) || fs.statSync(file).isDirectory()) {
    res.writeHead(404);
    res.end();
    return;
  }
  const mime = { '.html': 'text/html', '.js': 'text/javascript', '.css': 'text/css', '.webp': 'image/webp', '.jpg': 'image/jpeg', '.svg': 'image/svg+xml', '.ttf': 'font/ttf', '.woff2': 'font/woff2' };
  res.writeHead(200, { 'Content-Type': mime[path.extname(file)] || 'application/octet-stream' });
  fs.createReadStream(file).pipe(res);
});

const errors = [];

(async () => {
  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
  const base = `http://127.0.0.1:${server.address().port}`;
  const browser = await chromium.launch({ headless: true, args: ['--no-sandbox'] });

  try {
    const context = await browser.newContext({
      viewport: { width: 390, height: 844 },
      hasTouch: true,
      isMobile: true,
      reducedMotion: 'reduce',
    });
    const page = await context.newPage();
    page.on('pageerror', (e) => errors.push(e.message));

    let failDistill = true;
    let distillCalls = 0;
    let currentPkg = makePkg();
    let putPayloads = [];

    await page.route('**/api/**', async (route) => {
      const req = route.request();
      const url = new URL(req.url());
      const ep = url.pathname.replace('/api', '');

      if (ep.endsWith('/distillations/latest')) {
        distillCalls += 1;
        if (failDistill) {
          await route.fulfill({ status: 503, contentType: 'application/json', body: JSON.stringify({ detail: 'temporary outage' }) });
          return;
        }
        await route.fulfill({
          status: 200,
          contentType: 'application/json',
          body: JSON.stringify({
            mode: 'retain',
            retain_count: 40,
            effective_retain: 40,
            pending_messages: 12,
            pending_chars: 1200,
            undistilled_messages: 12,
            undistilled_completed_messages: 12,
            triggered: false,
            latest_batch: null,
            server_time: now,
          }),
        });
        return;
      }

      if (ep.endsWith('/tool-packages') && req.method() === 'GET') {
        await route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({ packages: [currentPkg] }) });
        return;
      }
      if (ep.includes('/tool-packages/pkg-notion') && req.method() === 'PUT') {
        const body = JSON.parse(req.postData() || '{}');
        putPayloads.push(body);
        const allowed = new Set(body.allowed_tools || []);
        currentPkg = {
          ...currentPkg,
          persona_enabled: !!body.enabled,
          tools: currentPkg.tools.map((t) => ({ ...t, allowed: allowed.has(t.name) })),
        };
        await route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(currentPkg) });
        return;
      }

      let body = {};
      if (ep === '/access') body = { token_required: false };
      else if (ep === '/daily/personas') body = { personas: [persona] };
      else if (ep === '/daily/home-cards') body = { bindings: { soren: persona.id } };
      else if (ep === '/daily/autonomy/settings') body = [];
      else if (ep === '/daily/background/settings') body = { cognition_review_enabled: false, nightly_consolidation_enabled: false };
      else if (ep.endsWith('/conversations')) body = { conversations: [{ id: 'conv-tp', persona_id: persona.id, title: '测试会话', retain_count: 40, distill_mode: 'retain', distill_idle_minutes: 20, distill_idle_min_messages: 10, created_at: now, updated_at: now }] };
      else if (ep.endsWith('/messages')) body = { messages: [] };
      else if (ep.endsWith('/events')) body = { events: [], next_cursor: 0, has_more: false };
      else if (ep.endsWith('/assets')) body = { assets: [], total: 0 };
      await route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(body) });
    });

    // 1. M-002: initial 503 shows status unknown + manual retry, clicking retry recovers
    await page.goto(`${base}/#/daily/${persona.id}?conversation=conv-tp`, { waitUntil: 'networkidle' });
    await page.locator('.chat-memory-retry').waitFor({ state: 'visible' });
    const unknownText = await page.locator('.chat-memory-bottom').textContent();
    assert.ok(unknownText.includes('整理状态暂时未知'), `expected unknown status text, got: ${unknownText}`);

    failDistill = false;
    await page.locator('.chat-memory-retry').click();
    await page.waitForFunction(() => (document.querySelector('.chat-memory-bottom')?.textContent || '').includes('未整理 12 条'));
    assert.equal(await page.locator('.chat-memory-retry').count(), 0, 'retry button disappears after recovery');

    // 2. ToolPackagesPanel: open via Function Center -> 外部工具包
    await page.getByRole('button', { name: '打开会话列表', exact: true }).click();
    await page.getByRole('button', { name: '功能中心' }).click();
    await page.locator('.fc-root').waitFor({ state: 'visible' });
    await page.getByRole('button', { name: /工具包/ }).click();
    await page.locator('.tp-panel').waitFor({ state: 'visible' });

    // Add form collapsed by default when packages exist; 12-tool package collapsed by default
    assert.equal(await page.locator('.tp-add-form').count(), 0, 'add form collapsed when packages exist');
    assert.equal(await page.locator('.tp-tools-scroll').count(), 0, '12-tool checklist collapsed by default');
    const summaryText = await page.locator('.tp-collapsed-summary').textContent();
    assert.ok(summaryText.includes('工具 1、工具 2'), `collapsed summary lists selected tools: ${summaryText}`);

    // Expand checklist -> bounded scroll + search + batch select + save
    await page.getByRole('button', { name: /展开勾选 \(12\)/ }).click();
    await page.locator('.tp-tools-scroll').waitFor({ state: 'visible' });
    const scrollMetrics = await page.locator('.tp-tools-scroll').evaluate((el) => ({
      scrollHeight: el.scrollHeight,
      clientHeight: el.clientHeight,
      modalOverflow: el.closest('.daily-modal').scrollWidth - el.closest('.daily-modal').clientWidth,
    }));
    assert.ok(scrollMetrics.scrollHeight > scrollMetrics.clientHeight, 'tool list scrolls inside bounded container');
    assert.ok(scrollMetrics.modalOverflow <= 1, `no horizontal overflow (${scrollMetrics.modalOverflow})`);

    // Search narrows to 1 item
    await page.locator('.tp-search').fill('notion_tool_10');
    assert.equal(await page.locator('.tp-tool-row').count(), 1, 'search filters to matching tool');
    await page.getByRole('button', { name: '全选匹配 (1)' }).click();
    assert.equal(await page.locator('.tp-dirty-tag').isVisible(), true, 'dirty tag appears after edit');

    // Save persists 3 allowed tools
    await page.getByRole('button', { name: '保存更改' }).click();
    await page.locator('.tp-saved-tag').waitFor({ state: 'visible' });
    assert.equal(putPayloads.length, 1);
    assert.equal(putPayloads[0].allowed_tools.length, 3);
    assert.ok(putPayloads[0].allowed_tools.includes('notion_tool_10'));

    await context.close();
    assert.equal(errors.length, 0, `pageerrors: ${errors.join('; ')}`);
    console.log('OK: M-002 poll retry & ToolPackagesPanel compact checklist checks passed');
  } finally {
    await browser.close();
    server.close();
  }
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
