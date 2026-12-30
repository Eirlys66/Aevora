// Bounded static preview + synthetic APIs. Verifies #1 Album "TA" labels, #2 Composer paste image, and #3 Red-dot cross-tab sync.
const { chromium } = require('playwright/test');
const http = require('node:http');
const fs = require('node:fs');
const path = require('node:path');
const assert = require('node:assert/strict');

const DIST = process.env.AEVORA_QA_DIST || path.resolve(__dirname, '../../dist');
const now = new Date().toISOString();

const PNG_1X1 = Buffer.from(
  'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=',
  'base64',
);

const persona = {
  id: 'b1-soren',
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

  let attentionUnread = 1;
  let readingPage = false;
  let revision = 1;
  const receipts = [];

  try {
    const context = await browser.newContext({ viewport: { width: 1280, height: 800 }, reducedMotion: 'reduce' });
    await context.route('**/api/**', async (route) => {
      const req = route.request();
      const url = new URL(req.url());
      const ep = url.pathname.replace('/api', '');
      if (ep.includes('/assets/') && ep.endsWith('/file')) {
        await route.fulfill({ status: 200, contentType: 'image/png', body: PNG_1X1 });
        return;
      }
      if (readingPage && ep === '/starcore/attention') {
        if (req.method() === 'GET') {
          const offset = Number(url.searchParams.get('offset') || 0);
          const items = Array.from({ length: offset === 0 ? 50 : 1 }, (_, index) => ({
            id: `attention:reading:${offset + index}:rev${revision}`,
            source_type: 'reading_coread', status: 'waiting_confirmation', severity: 'medium',
            title: `书中讨论 ${offset + index} 版本 ${revision}`, read_at: offset ? null : now,
            where: '列车读书室', updated_at: now, diagnostics: {},
          }));
          await route.fulfill({ json: { total: 51, unread: 1, items } });
          return;
        }
      }
      if (readingPage && ep === '/starcore/attention/read' && req.method() === 'POST') {
        receipts.push(...req.postDataJSON().ids);
        revision++;
        await route.fulfill({ json: { ok: true } });
        return;
      }
      if (ep === '/starcore/counts') {
        await route.fulfill({
          status: 200,
          contentType: 'application/json',
          body: JSON.stringify({
            reply: { total: 0, unread: 0 },
            action: { total: 0, unread: 0 },
            recovered: { total: 0, unread: 0 },
            attention: { total: 1, unread: attentionUnread },
            worker_running: true,
          }),
        });
        return;
      }
      if (ep === '/starcore/attention' && req.method() === 'GET') {
        await route.fulfill({
          status: 200,
          contentType: 'application/json',
          body: JSON.stringify({
            total: 1,
            unread: attentionUnread,
            items: [
              {
                id: 'att-1',
                source_type: 'wake_turn',
                status: 'failed',
                severity: 'medium',
                persona_id: persona.id,
                persona_name: persona.label,
                conversation_id: 'conv-b1',
                conversation_name: '测试会话',
                title: '示例待关注项',
                where: '测试',
                what_failed: '示例失败',
                preserved: '原文保留',
                next_step: '查看',
                user_action_needed: false,
                user_action_label: '已记录',
                updated_at: now,
                read_at: attentionUnread === 0 ? now : null,
                resolved: false,
                target: null,
                target_label: '',
                turn_id: null,
                diagnostics: {},
              },
            ],
          }),
        });
        return;
      }
      if (ep === '/starcore/attention/read' && req.method() === 'POST') {
        attentionUnread = 0;
        await route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({ ok: true }) });
        return;
      }
      if (ep === '/starcore/activities') {
        await route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({ items: [], next_before: null }) });
        return;
      }
      if (ep === '/starcore/notifications') {
        await route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({ items: [], next_before: null }) });
        return;
      }

      let body = {};
      if (ep === '/access') body = { token_required: false };
      else if (ep === '/daily/personas') body = { personas: [persona] };
      else if (ep === '/daily/home-cards') body = { bindings: { soren: persona.id } };
      else if (ep === '/daily/autonomy/settings') body = [];
      else if (ep === '/daily/background/settings') body = { cognition_review_enabled: false, nightly_consolidation_enabled: false };
      else if (ep.endsWith('/image-settings')) body = { album_tools_enabled: false, image_gen_enabled: false, provider: 'images_api', daily_limit: 3, used_today: 0, cli_issue: null };
      else if (ep.endsWith('/conversations')) body = { conversations: [{ id: 'conv-b1', persona_id: persona.id, title: '测试会话', retain_count: 40, distill_mode: 'retain', distill_idle_minutes: 20, distill_idle_min_messages: 10, created_at: now, updated_at: now }] };
      else if (ep.endsWith('/messages')) body = { messages: [] };
      else if (ep.endsWith('/events')) body = { events: [], next_cursor: 0, has_more: false };
      else if (ep.endsWith('/distillations/latest')) body = { mode: 'retain', retain_count: 40, effective_retain: 40, pending_messages: 0, pending_chars: 0, undistilled_messages: 0, undistilled_completed_messages: 0, triggered: false, latest_batch: null, server_time: now };
      else if (ep.endsWith('/assets') || ep.endsWith('/album')) {
        body = {
          total: 1,
          items: [
            {
              id: 'asset-1',
              binding_id: 'bind-1',
              persona_id: persona.id,
              conversation_id: 'conv-b1',
              user_message_id: null,
              assistant_message_id: 'msg-a1',
              kind: 'image',
              origin: 'model_generated',
              original_filename: 'sunset.png',
              mime_type: 'image/png',
              size_bytes: PNG_1X1.length,
              created_at: now,
              sent_at: now,
            },
          ],
        };
      }
      await route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(body) });
    });

    // ── #3 Red-dot cross-tab sync ─────────────────────────────────
    const homePage = await context.newPage();
    homePage.on('pageerror', (e) => errors.push(e.message));
    await homePage.goto(`${base}/#/home`, { waitUntil: 'networkidle' });
    await homePage.locator('.train-signal.is-lit').waitFor({ state: 'visible' });

    const starPage = await context.newPage();
    starPage.on('pageerror', (e) => errors.push(e.message));
    await starPage.goto(`${base}/#/starcore`, { waitUntil: 'networkidle' });
    await starPage.locator('.sc-tab-badge').waitFor({ state: 'visible' });
    await starPage.getByRole('tab', { name: /需要处理/ }).click();
    await starPage.getByRole('button', { name: /全部标为已读|标为已读/ }).first().click();

    // Badge clears on starPage AND signal lamp extinguishes on homePage via storage sync!
    await starPage.waitForFunction(() => document.querySelectorAll('.sc-tab-badge').length === 0);
    await homePage.bringToFront();
    await homePage.waitForFunction(() => document.querySelectorAll('.train-signal.is-lit').length === 0);

    // A reply arrives while the previous page's receipt is in flight.
    readingPage = true;
    await starPage.bringToFront();
    await starPage.evaluate(() => window.dispatchEvent(new Event('aevora-notifications-refresh')));
    await starPage.getByRole('button', { name: '下一页', exact: true }).click();
    await starPage.getByText('书中讨论 50 版本 1', { exact: false }).waitFor();
    await starPage.getByRole('button', { name: '已展示项标为已读' }).click();
    await starPage.getByText('书中讨论 50 版本 2', { exact: false }).waitFor();
    await starPage.getByRole('button', { name: '已展示项标为已读' }).waitFor();
    assert.deepEqual(receipts, ['attention:reading:50:rev1']);
    await starPage.getByRole('button', { name: '上一页', exact: true }).click();
    await starPage.getByText('书中讨论 0 版本 2', { exact: false }).waitFor();
    await starPage.close();
    readingPage = false;

    // ── #2 Paste image in DailyComposer ───────────────────────────
    const chatPage = await context.newPage();
    chatPage.on('pageerror', (e) => errors.push(e.message));
    await chatPage.goto(`${base}/#/daily/${persona.id}?conversation=conv-b1`, { waitUntil: 'networkidle' });
    const textarea = chatPage.locator('.daily-composer textarea');
    await textarea.waitFor({ state: 'visible' });
    await textarea.evaluate((el) => {
      const dt = new DataTransfer();
      const bytes = new Uint8Array([137, 80, 78, 71, 13, 10, 26, 10]);
      dt.items.add(new File([bytes], '', { type: 'image/png' }));
      const ev = new ClipboardEvent('paste', { bubbles: true, cancelable: true, clipboardData: dt });
      el.dispatchEvent(ev);
    });
    await chatPage.locator('.daily-composer-asset').waitFor({ state: 'visible' });
    const pastedName = await chatPage.locator('.daily-asset-name').first().textContent();
    assert.ok(pastedName.startsWith('pasted-image-') && pastedName.endsWith('.png'), `auto filename: ${pastedName}`);

    // ── #1 Album "TA" labels ──────────────────────────────────────
    await chatPage.getByRole('button', { name: '打开会话列表', exact: true }).click();
    await chatPage.getByRole('button', { name: '功能中心' }).click();
    await chatPage.locator('.fc-root').waitFor({ state: 'visible' });
    await chatPage.waitForFunction(() => {
      const img = document.querySelector('.fc-art');
      return img && img.complete && img.naturalWidth > 0;
    });
    await chatPage.locator('.fc-root').getByRole('button', { name: '相册' }).click({ force: true });
    await chatPage.locator('.daily-album').waitFor({ state: 'visible' });
    await chatPage.locator('.daily-album-pill', { hasText: 'TA 发的' }).waitFor({ state: 'visible' });
    await chatPage.locator('.daily-album-cell').first().waitFor({ state: 'visible' });
    assert.equal((await chatPage.locator('.daily-album-origin').first().textContent()).trim(), 'TA');
    await chatPage.locator('.daily-album-cell').first().click();
    const lbHead = await chatPage.locator('.daily-album-lightbox header').textContent();
    assert.ok(lbHead.includes('TA 发的'), `lightbox header: ${lbHead}`);

    await context.close();
    assert.equal(errors.length, 0, `pageerrors: ${errors.join('; ')}`);
    console.log('OK: Batch 1 (#1 Album TA, #2 Paste Image, #3 Red-dot cross-tab sync) passed');
  } finally {
    await browser.close();
    server.close();
  }
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
