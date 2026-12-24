// Bounded static preview + synthetic APIs. Verifies 3-pane desktop + 3-layer mobile + collapsible right filter bar.
const { chromium } = require('playwright/test');
const http = require('node:http');
const fs = require('node:fs');
const path = require('node:path');
const os = require('node:os');
const assert = require('node:assert/strict');

const DIST = process.env.AEVORA_QA_DIST || path.resolve(__dirname, '../../dist');
const OUT = process.env.AEVORA_QA_OUT || fs.mkdtempSync(path.join(os.tmpdir(), 'aevora-ma-'));
fs.mkdirSync(OUT, { recursive: true });

const now = new Date().toISOString();
const persona = {
  id: 'ma-soren', label: '鸯青', ai_persona: '', user_persona: '',
  ai_persona_sections: {}, user_persona_sections: {}, ai_persona_resident: {}, user_persona_resident: {},
  system_prompt: '', prompt_enabled: true, status: 'active', created_at: now, updated_at: now,
};

const sampleTopics = [
  { id: 't-1', kind: 'topic', title: '黑沙滩的圆舞曲', status: 'active', created_at: now, updated_at: now },
  { id: 't-2', kind: 'topic', title: '雪球滚进了家', status: 'active', created_at: now, updated_at: now },
  { id: 't-3', kind: 'topic', title: '列车上的花房', status: 'active', created_at: now, updated_at: now },
  { id: 't-4', kind: 'topic', title: '窗边的晚风', status: 'active', created_at: now, updated_at: now },
  { id: 't-5', kind: 'topic', title: '冬夜热茶与手账', status: 'active', created_at: now, updated_at: now },
];

const server = http.createServer((req, res) => {
  const requestPath = decodeURIComponent(new URL(req.url, 'http://local').pathname);
  const file = path.resolve(DIST, '.' + (requestPath === '/' ? '/index.html' : requestPath));
  if (!file.startsWith(DIST + path.sep) || !fs.existsSync(file) || fs.statSync(file).isDirectory()) {
    res.writeHead(404); res.end(); return;
  }
  const mime = { '.html': 'text/html', '.js': 'text/javascript', '.css': 'text/css', '.webp': 'image/webp', '.jpg': 'image/jpeg', '.svg': 'image/svg+xml', '.ttf': 'font/ttf', '.woff2': 'font/woff2' };
  res.writeHead(200, { 'Content-Type': mime[path.extname(file)] || 'application/octet-stream' });
  fs.createReadStream(file).pipe(res);
});

const errors = [];
const assetErrors = [];
const checks = [];

(async () => {
  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
  const base = `http://127.0.0.1:${server.address().port}`;
  const browser = await chromium.launch({ headless: true, args: ['--no-sandbox'] });

  async function openArchive(viewport, theme) {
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
      const ep = new URL(req.url()).pathname.replace('/api', '');
      let body = {};
      if (ep === '/access') body = { token_required: false };
      else if (ep === '/daily/personas') body = { personas: [persona] };
      else if (ep === '/daily/home-cards') body = { bindings: { soren: persona.id, astar: null } };
      else if (ep === '/daily/autonomy/settings') body = [];
      else if (ep === '/daily/background/settings') body = { cognition_review_enabled: false, nightly_consolidation_enabled: false };
      else if (ep.endsWith('/conversations')) body = { conversations: [{ id: 'conv-ma', persona_id: persona.id, title: '窗边日常', retain_count: 40, distill_mode: 'retain', distill_idle_minutes: 20, distill_idle_min_messages: 10, created_at: now, updated_at: now }] };
      else if (ep.endsWith('/messages')) body = { messages: [] };
      else if (ep.endsWith('/events')) body = { events: [], next_cursor: 0, has_more: false };
      else if (ep.endsWith('/distillation')) body = { mode: 'retain', retain_count: 40, effective_retain: 40, pending_messages: 0, pending_chars: 0, undistilled_messages: 0, undistilled_completed_messages: 0, triggered: false, latest_batch: null, server_time: now };
      else if (ep.endsWith('/domains')) body = { domains: [{ id: 'd-daily', name: '日常', topic_count: 3, atomic_count: 18 }, { id: 'd-play', name: '玩乐', topic_count: 2, atomic_count: 12 }] };
      else if (ep.endsWith('/memory-center')) body = { counts: { topic: 28, atomic: 268, core: 4, cognition: 18, card: 12, batch: 46 } };
      else if (ep.endsWith('/revisions') && ep.includes('/memory-center/items/')) body = { items: [{ id: 'rev-1', revision_no: 1, state: 'current', edit_actor: 'nightly', created_at: now }], has_more: false };
      else if (/\/memory-center\/items\/[^/]+\/[^/]+$/.test(ep)) body = {
        id: 't-1', kind: 'topic', title: '黑沙滩的圆舞曲', status: 'active',
        body: '他提起灯盏，和浪花一起听见海风吹过车厢窗沿。', edit_body: '他提起灯盏，和浪花一起听见海风吹过车厢窗沿。',
        revision_id: 'rev-1', revision_no: 1, revision_state: 'current',
        created_at: now, updated_at: now, notes: [], records: [], links: [{ kind: 'atomic', id: 'a-1', title: '海边散步片段', relation: '来源记忆', revision_id: null }],
        links_has_more: false,
      };
      else if (/\/memory-center\/items\/[^/]+$/.test(ep)) body = { items: sampleTopics, total: sampleTopics.length, has_more: false };
      else if (ep.endsWith('/memory-center/atomic')) body = { items: [], total: 0 };
      else if (ep.endsWith('/letters')) body = { letters: [], ready_count: 2 };
      await route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(body) });
    });

    await page.goto(`${base}/#/daily/${persona.id}?conversation=conv-ma`, { waitUntil: 'networkidle' });
    await page.getByRole('button', { name: '打开会话列表', exact: true }).click();
    await page.getByRole('button', { name: '功能中心', exact: true }).click();
    await page.locator('.fc-hotspot', { hasText: '记忆总览' }).click();
    await page.locator('.memory-center').waitFor({ state: 'visible' });
    await page.waitForFunction(() => {
      const img = document.querySelector('.memory-archive-banner');
      return img && img.complete && img.naturalWidth > 0;
    });
    return { context, page };
  }

  try {
    // 1. Mobile 3-layer drill-down + slide-over right filter drawer (390x844)
    {
      const { context, page } = await openArchive({ width: 390, height: 844 }, 'light');
      assert.equal(await page.locator('.memory-center').getAttribute('data-mobile-view'), 'home');
      assert.equal(await page.locator('.memory-stages button').count(), 7);
      await page.screenshot({ path: path.join(OUT, 'memory-archive-mobile-home.png') });

      // Tap 主题摘要 -> drills into clean full-screen list
      await page.locator('.memory-stages button', { hasText: '主题摘要' }).click();
      assert.equal(await page.locator('.memory-center').getAttribute('data-mobile-view'), 'list');
      await page.locator('.memory-row-card').first().waitFor({ state: 'visible' });
      const listOverflow = await page.evaluate(() => document.documentElement.scrollWidth > innerWidth + 1);
      assert.equal(listOverflow, false, 'No horizontal overflow on mobile list');
      await page.screenshot({ path: path.join(OUT, 'memory-archive-mobile-list.png') });

      // Open slide-over right filter drawer, set date filter, verify badge clears when switching to 原子记忆
      await page.locator('.memory-filter-toggle').click();
      assert.equal(await page.locator('.memory-filter-aside').evaluate((el) => el.classList.contains('is-open')), true);
      await page.getByLabel('开始日期').fill('2026-12-01');
      assert.equal(await page.locator('.memory-filter-dot').textContent(), '1');
      await page.getByRole('button', { name: '收起筛选栏' }).click();
      await page.locator('.memory-mobile-back').click();
      await page.locator('.memory-stages button', { hasText: '原子记忆' }).click();
      assert.equal(await page.locator('.memory-filter-dot').count(), 0, 'Date filter badge must not leak into 原子记忆');
      await page.locator('.memory-mobile-back').click();
      await page.locator('.memory-stages button', { hasText: '主题摘要' }).click();
      await page.locator('.memory-filter-toggle').click();
      await page.locator('.memory-filter-reset').click();
      await page.getByRole('button', { name: '收起筛选栏' }).click();
      assert.equal(await page.locator('.memory-filter-aside').evaluate((el) => el.classList.contains('is-open')), false);

      // Open detail -> full-screen reader
      await page.locator('.memory-row-card').first().click();
      await page.locator('.memory-detail > header h3').waitFor({ state: 'visible' });
      assert.equal(await page.locator('.memory-center').getAttribute('data-mobile-view'), 'detail');
      await page.screenshot({ path: path.join(OUT, 'memory-archive-mobile-detail.png') });
      checks.push('mobile-3-layer + filter-drawer OK');
      await context.close();
    }

    // 2. Desktop 3-pane layout with collapsible right filter sidebar (1440x900)
    {
      const { context, page } = await openArchive({ width: 1440, height: 900 }, 'light');
      await page.locator('.memory-stages button', { hasText: '主题摘要' }).click();
      await page.locator('.memory-row-card').first().waitFor({ state: 'visible' });
      const collapsedW = await page.locator('.memory-filter-aside').evaluate((el) => Math.round(el.getBoundingClientRect().width));
      assert.equal(collapsedW, 0, 'Desktop right filter bar starts collapsed');
      await page.screenshot({ path: path.join(OUT, 'memory-archive-desktop-collapsed.png') });

      // Expand right filter sidebar
      await page.locator('.memory-filter-toggle').click();
      const expandedW = await page.locator('.memory-filter-aside').evaluate((el) => Math.round(el.getBoundingClientRect().width));
      assert.ok(expandedW >= 240, `Desktop right filter bar should expand, got ${expandedW}`);
      await page.screenshot({ path: path.join(OUT, 'memory-archive-desktop-expanded.png') });

      // Collapse again
      await page.locator('.memory-filter-toggle').click();
      const reCollapsedW = await page.locator('.memory-filter-aside').evaluate((el) => Math.round(el.getBoundingClientRect().width));
      assert.equal(reCollapsedW, 0, 'Desktop right filter bar collapses cleanly');
      checks.push(`desktop-3-pane OK (filter 0 -> ${expandedW} -> 0)`);
      await context.close();
    }

    assert.deepEqual(errors, [], `Page errors: ${errors.join('; ')}`);
    assert.deepEqual(assetErrors, [], `Asset errors: ${assetErrors.join('; ')}`);
    console.log('ALL CHECKS PASSED:', checks.join(' | '));
    console.log('SCREENSHOTS:', OUT);
  } finally {
    await browser.close();
    server.close();
  }
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
