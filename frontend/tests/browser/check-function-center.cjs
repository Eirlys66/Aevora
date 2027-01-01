// Bounded static preview + synthetic APIs. Verifies full-screen persona cabin Function Center.
const { chromium } = require('playwright/test');
const http = require('node:http');
const fs = require('node:fs');
const path = require('node:path');
const os = require('node:os');
const assert = require('node:assert/strict');

const DIST = process.env.AEVORA_QA_DIST || path.resolve(__dirname, '../../dist');
const OUT = process.env.AEVORA_QA_OUT || fs.mkdtempSync(path.join(os.tmpdir(), 'aevora-fc-'));
fs.mkdirSync(OUT, { recursive: true });

const now = new Date().toISOString();
const personas = [
  { id: 'fc-soren', label: '鸯青', ai_persona: '', user_persona: '', ai_persona_sections: {}, user_persona_sections: {}, ai_persona_resident: {}, user_persona_resident: {}, system_prompt: '', prompt_enabled: true, status: 'active', created_at: now, updated_at: now },
  { id: 'fc-astar', label: '溯光', ai_persona: '', user_persona: '', ai_persona_sections: {}, user_persona_sections: {}, ai_persona_resident: {}, user_persona_resident: {}, system_prompt: '', prompt_enabled: true, status: 'active', created_at: now, updated_at: now },
  { id: 'fc-guest', label: '旅人', ai_persona: '', user_persona: '', ai_persona_sections: {}, user_persona_sections: {}, ai_persona_resident: {}, user_persona_resident: {}, system_prompt: '', prompt_enabled: true, status: 'active', created_at: now, updated_at: now },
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
const checks = [];

(async () => {
  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
  const base = `http://127.0.0.1:${server.address().port}`;
  const browser = await chromium.launch({ headless: true, args: ['--no-sandbox'] });

  async function openFunctionCenter(personaId, viewport, theme) {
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
      else if (ep === '/daily/personas') body = { personas };
      else if (ep === '/daily/home-cards') body = { bindings: { soren: 'fc-soren', astar: 'fc-astar' } };
      else if (ep === '/daily/autonomy/settings') body = [];
      else if (ep === '/daily/background/settings') body = { cognition_review_enabled: false, nightly_consolidation_enabled: false };
      else if (ep.endsWith('/conversations')) body = { conversations: [{ id: `conv-${personaId}`, persona_id: personaId, title: '测试会话', retain_count: 40, distill_mode: 'retain', distill_idle_minutes: 20, distill_idle_min_messages: 10, created_at: now, updated_at: now }] };
      else if (ep.endsWith('/messages')) body = { messages: [] };
      else if (ep.endsWith('/events')) body = { events: [], next_cursor: 0, has_more: false };
      else if (ep.endsWith('/distillation')) body = { mode: 'retain', retain_count: 40, effective_retain: 40, pending_messages: 0, pending_chars: 0, undistilled_messages: 0, undistilled_completed_messages: 0, triggered: false, latest_batch: null, server_time: now };
      else if (ep.endsWith('/core')) body = personas.find((p) => p.id === personaId) || personas[0];
      else if (ep.endsWith('/worldbook-blocks')) body = { blocks: [], total: 0, total_all: 0, active_count: 0, on_demand_count: 0, disabled_count: 0, offset: 0, limit: 20, has_more: false, next_offset: 0 };
      else if (ep.endsWith('/assets')) body = { assets: [], total: 0 };
      await route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(body) });
    });

    await page.goto(`${base}/#/daily/${personaId}?conversation=conv-${personaId}`, { waitUntil: 'networkidle' });
    await page.getByRole('button', { name: '打开会话列表', exact: true }).click();
    await page.getByRole('button', { name: '功能中心' }).click();
    await page.locator('.fc-root').waitFor({ state: 'visible' });
    await page.waitForFunction(() => {
      const img = document.querySelector('.fc-art');
      return img && img.complete && img.naturalWidth > 0;
    });
    return { context, page };
  }

  try {
    // 1. Soren Light Mobile (390x844)
    {
      const { context, page } = await openFunctionCenter('fc-soren', { width: 390, height: 844 }, 'light');
      const title = await page.locator('.fc-title-wrap h2').textContent();
      assert.equal(title, '鸯青的车厢');
      const src = await page.locator('.fc-art').getAttribute('src');
      assert.equal(src, '/function-center/soren-light.webp');

      const metrics = await page.evaluate(() => {
        const root = document.querySelector('.fc-root');
        const stage = document.querySelector('.fc-stage').getBoundingClientRect();
        const hotspots = Array.from(document.querySelectorAll('.fc-hotspot')).map((el) => {
          const r = el.getBoundingClientRect();
          return {
            text: el.textContent.trim(),
            insideStage: r.left >= stage.left - 2 && r.right <= stage.right + 2 && r.top >= stage.top - 2 && r.bottom <= stage.bottom + 2,
          };
        });
        const dock = Array.from(document.querySelectorAll('.fc-dock-pill')).map((el) => el.textContent.trim());
        return {
          overflowX: root.scrollWidth > root.clientWidth + 1,
          overflowY: root.scrollHeight > root.clientHeight + 1,
          stageW: Math.round(stage.width),
          stageH: Math.round(stage.height),
          hotspots,
          dock,
        };
      });
      assert.equal(metrics.overflowX, false, `No horizontal overflow on mobile: ${JSON.stringify(metrics)}`);
      assert.equal(metrics.overflowY, false, `No vertical overflow on mobile: ${JSON.stringify(metrics)}`);
      assert.equal(metrics.hotspots.length, 7);
      assert.ok(metrics.hotspots.every((h) => h.insideStage), `Hotspots out of stage: ${JSON.stringify(metrics.hotspots)}`);
      assert.deepEqual(metrics.dock, ['读书室', '主题摘要', '模型配置', '域', '记忆提示词']);
      await page.screenshot({ path: path.join(OUT, 'soren-light-mobile.png') });
      checks.push(`soren-light-mobile OK (${metrics.stageW}x${metrics.stageH})`);

      // Open directory sheet, verify 12 entries, Escape closes sheet only
      await page.getByRole('button', { name: '展开全部功能' }).click();
      await page.locator('.fc-sheet').waitFor({ state: 'visible' });
      const cardCount = await page.locator('.fc-card').count();
      assert.equal(cardCount, 12);
      await page.screenshot({ path: path.join(OUT, 'soren-light-sheet.png') });
      await page.keyboard.press('Escape');
      await page.locator('.fc-sheet').waitFor({ state: 'hidden' });
      assert.equal(await page.locator('.fc-root').isVisible(), true, 'Escape closes sheet without closing Function Center');
      checks.push('directory-sheet-12-items + Escape OK');

      // Click hotspot -> opens Worldbook panel above Function Center
      await page.locator('.fc-hotspot', { hasText: '世界书' }).click();
      await page.getByRole('dialog', { name: '世界书' }).waitFor({ state: 'visible' });
      checks.push('hotspot-navigation OK');
      await context.close();
    }

    // 2. Astar Dark Mobile (390x844)
    {
      const { context, page } = await openFunctionCenter('fc-astar', { width: 390, height: 844 }, 'dark');
      assert.equal(await page.locator('.fc-title-wrap h2').textContent(), '溯光的车厢');
      assert.equal(await page.locator('.fc-art').getAttribute('src'), '/function-center/astar-dark.webp');
      await page.screenshot({ path: path.join(OUT, 'astar-dark-mobile.png') });
      checks.push('astar-dark-mobile OK');
      await context.close();
    }

    // 3. Soren Light Desktop (1440x900)
    {
      const { context, page } = await openFunctionCenter('fc-soren', { width: 1440, height: 900 }, 'light');
      const stage = await page.locator('.fc-stage').boundingBox();
      assert.ok(stage.height >= 700 && stage.width >= 380, `Unexpected desktop stage size: ${JSON.stringify(stage)}`);
      await page.screenshot({ path: path.join(OUT, 'soren-light-desktop.png') });
      checks.push(`soren-light-desktop OK (${Math.round(stage.width)}x${Math.round(stage.height)})`);
      await context.close();
    }

    // 4. Fallback persona Light Mobile (390x844)
    {
      const { context, page } = await openFunctionCenter('fc-guest', { width: 390, height: 844 }, 'light');
      assert.equal(await page.locator('.fc-title-wrap h2').textContent(), '旅人的车厢');
      assert.equal(await page.locator('.fc-art').getAttribute('src'), '/function-center/default-light.webp');
      await page.getByRole('button', {name: '沿途书店', exact: true}).click();
      await page.locator('.shop-page').waitFor();
      assert.match(page.url(), /view=bookshop&persona=fc-guest/);
      checks.push('fallback-persona-cabin and bookshop navigation OK');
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
