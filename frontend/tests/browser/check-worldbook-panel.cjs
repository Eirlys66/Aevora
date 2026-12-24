// Bounded static preview + synthetic APIs. Verifies WorldbookPanel mobile/desktop reading & filter layout.
const { chromium } = require('playwright/test');
const http = require('node:http');
const fs = require('node:fs');
const path = require('node:path');
const assert = require('node:assert/strict');

const DIST = process.env.AEVORA_QA_DIST || path.resolve(__dirname, '../../dist');
const now = new Date().toISOString();

const persona = {
  id: 'wb-soren',
  label: '阿青',
  ai_persona: '第一段人设背景描述。\n'.repeat(30),
  user_persona: '用户称呼与偏好记录。\n'.repeat(12),
  core_revision: 3,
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

const allBlocks = [
  {
    id: 'blk-1',
    title: '称呼与语气约定',
    preview: '平时说话放松自然，不要端着架子，也不用每次都总结。长句可以拆短，保留停顿感与温度。',
    content: '平时说话放松自然，不要端着架子。\n'.repeat(18),
    mode: 'active',
    char_count: 342,
    revision: 2,
    can_move_up: false,
    can_move_down: true,
  },
  {
    id: 'blk-2',
    title: '列车世界观补充设定',
    preview: '窗外会随着心情与季节变换风景，偶尔停靠在无人小站，茶壶一直在小桌上温着。',
    content: '窗外会随着心情与季节变换风景。\n'.repeat(14),
    mode: 'on_demand',
    char_count: 256,
    revision: 1,
    can_move_up: true,
    can_move_down: true,
  },
  {
    id: 'blk-3',
    title: '旧版测试备注（停用）',
    preview: '历史调试遗留片段，保留备查但不再参与任何对话上下文。',
    content: '历史调试遗留片段。',
    mode: 'disabled',
    char_count: 28,
    revision: 1,
    can_move_up: true,
    can_move_down: false,
  },
];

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
const assetErrors = [];

(async () => {
  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
  const base = `http://127.0.0.1:${server.address().port}`;
  const browser = await chromium.launch({ headless: true, args: ['--no-sandbox'] });

  async function openWorldbook(viewport, theme) {
    const context = await browser.newContext({
      viewport,
      hasTouch: viewport.width <= 500,
      isMobile: viewport.width <= 500,
      reducedMotion: 'reduce',
    });
    await context.addInitScript((t) => { localStorage.setItem('aevora_theme', t); }, theme);
    const page = await context.newPage();
    page.on('pageerror', (e) => errors.push(e.message));
    page.on('response', (r) => { if (r.status() >= 400) assetErrors.push(`${r.status()} ${r.url()}`); });

    await page.route('**/api/**', async (route) => {
      const req = route.request();
      const url = new URL(req.url());
      const ep = url.pathname.replace('/api', '');
      let body = {};
      if (ep === '/access') body = { token_required: false };
      else if (ep === '/daily/personas') body = { personas: [persona] };
      else if (ep === '/daily/home-cards') body = { bindings: { soren: persona.id } };
      else if (ep === '/daily/autonomy/settings') body = [];
      else if (ep === '/daily/background/settings') body = { cognition_review_enabled: false, nightly_consolidation_enabled: false };
      else if (ep.endsWith('/conversations')) body = { conversations: [{ id: 'conv-wb', persona_id: persona.id, title: '测试会话', retain_count: 40, distill_mode: 'retain', distill_idle_minutes: 20, distill_idle_min_messages: 10, created_at: now, updated_at: now }] };
      else if (ep.endsWith('/messages')) body = { messages: [] };
      else if (ep.endsWith('/events')) body = { events: [], next_cursor: 0, has_more: false };
      else if (ep.endsWith('/distillation')) body = { mode: 'retain', retain_count: 40, effective_retain: 40, pending_messages: 0, pending_chars: 0, undistilled_messages: 0, undistilled_completed_messages: 0, triggered: false, latest_batch: null, server_time: now };
      else if (ep.endsWith('/core')) body = persona;
      else if (ep.endsWith('/worldbook-blocks')) {
        const mode = url.searchParams.get('mode');
        const filtered = mode ? allBlocks.filter((b) => b.mode === mode) : allBlocks;
        body = {
          blocks: filtered,
          total: filtered.length,
          total_all: allBlocks.length,
          active_count: allBlocks.filter((b) => b.mode === 'active').length,
          on_demand_count: allBlocks.filter((b) => b.mode === 'on_demand').length,
          disabled_count: allBlocks.filter((b) => b.mode === 'disabled').length,
          offset: 0,
          limit: 20,
          has_more: false,
          next_offset: 0,
        };
      } else if (ep.includes('/worldbook-blocks/')) {
        const id = ep.split('/').pop();
        body = allBlocks.find((b) => b.id === id) || allBlocks[0];
      } else if (ep.endsWith('/assets')) body = { assets: [], total: 0 };
      await route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(body) });
    });

    await page.goto(`${base}/#/daily/${persona.id}?conversation=conv-wb`, { waitUntil: 'networkidle' });
    await page.getByRole('button', { name: '打开会话列表', exact: true }).click();
    await page.getByRole('button', { name: '功能中心' }).click();
    await page.locator('.fc-root').waitFor({ state: 'visible' });
    await page.getByRole('button', { name: /世界书/ }).click();
    await page.locator('.wb-panel').waitFor({ state: 'visible' });
    return { context, page };
  }

  try {
    // 1. Mobile 390x844 Light
    for (const theme of ['light', 'dark']) {
      const { context, page } = await openWorldbook({ width: 390, height: 844 }, theme);

      const modalRect = await page.locator('.daily-modal--worldbook').evaluate((el) => {
        const r = el.getBoundingClientRect();
        return { width: Math.round(r.width), height: Math.round(r.height), scrollWidth: el.scrollWidth };
      });
      assert.equal(modalRect.width, 390, `${theme}: mobile modal fills width`);
      assert.equal(modalRect.height, 844, `${theme}: mobile modal fills height`);
      assert.ok(modalRect.scrollWidth <= 390, `${theme}: no horizontal overflow in modal (${modalRect.scrollWidth})`);

      // Core reading expand/collapse
      const aiArea = page.locator('#wb-core-ai');
      const hBefore = (await aiArea.boundingBox()).height;
      await page.locator('.wb-section-card').nth(1).getByRole('button', { name: '展开阅读' }).click();
      const hAfter = (await aiArea.boundingBox()).height;
      assert.ok(hAfter > hBefore + 40, `${theme}: expand reading increases textarea height (${hBefore} -> ${hAfter})`);
      await page.locator('.wb-section-card').nth(1).getByRole('button', { name: '收起' }).click();

      // Switch to blocks tab
      await page.getByRole('tab', { name: /自定义提示词/ }).click();
      await page.locator('.wb-cards').waitFor({ state: 'visible' });

      // Compact "+ 新建" label on mobile
      assert.equal(await page.locator('.wb-new-label-short').isVisible(), true, `${theme}: short new button visible on mobile`);
      assert.equal(await page.locator('.wb-new-label-full').isVisible(), false, `${theme}: full new button hidden on mobile`);

      // Filter pills stay on a single horizontal row
      const pillTops = await page.locator('.wb-filter-pill').evaluateAll((els) =>
        els.map((el) => Math.round(el.getBoundingClientRect().top)),
      );
      assert.equal(pillTops.length, 4, `${theme}: 4 filter pills`);
      assert.ok(pillTops.every((t) => Math.abs(t - pillTops[0]) <= 2), `${theme}: filter pills stay single-row (${pillTops.join(',')})`);

      // Status tags & card layout
      assert.equal(await page.locator('.wb-card').count(), 3, `${theme}: 3 blocks shown in all view`);
      assert.equal(await page.locator('.wb-mode-tag').count(), 3, `${theme}: 3 mode tags rendered`);

      // Filter by active
      await page.getByRole('button', { name: /常驻启用 \(1\)/ }).click();
      await page.waitForFunction(() => document.querySelectorAll('.wb-card').length === 1);

      // Open block editor & test expand
      await page.locator('.wb-card').first().click();
      await page.locator('#wb-block-content').waitFor({ state: 'visible' });
      const ebBefore = (await page.locator('#wb-block-content').boundingBox()).height;
      await page.getByRole('button', { name: '展开阅读' }).click();
      const ebAfter = (await page.locator('#wb-block-content').boundingBox()).height;
      assert.ok(ebAfter > ebBefore + 40, `${theme}: editor expand reading works (${ebBefore} -> ${ebAfter})`);

      await context.close();
    }

    // 2. Desktop 1280x800 Light
    {
      const { context, page } = await openWorldbook({ width: 1280, height: 800 }, 'light');
      await page.getByRole('tab', { name: /自定义提示词/ }).click();
      await page.locator('.wb-cards').waitFor({ state: 'visible' });
      assert.equal(await page.locator('.wb-new-label-full').isVisible(), true, 'desktop: full new button visible');
      assert.equal(await page.locator('.wb-new-label-short').isVisible(), false, 'desktop: short new button hidden');
      await context.close();
    }

    assert.equal(errors.length, 0, `pageerrors: ${errors.join('; ')}`);
    assert.equal(assetErrors.length, 0, `asset errors: ${assetErrors.join('; ')}`);
    console.log('OK: WorldbookPanel mobile (light+dark) & desktop browser checks passed');
  } finally {
    await browser.close();
    server.close();
  }
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
