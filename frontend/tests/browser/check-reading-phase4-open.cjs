// Isolated Chromium acceptance for Phase 4 opening: chapter-level open, immediate ask/leave, 3 reading modes, 390px mobile.
const { chromium } = require('playwright/test');
const { spawn } = require('node:child_process');
const http = require('node:http');
const fs = require('node:fs');
const path = require('node:path');
const os = require('node:os');
const assert = require('node:assert/strict');

const REPO = process.env.AEVORA_REPO || path.resolve(__dirname, '../../..');
const PYTHON = process.env.AEVORA_PYTHON || path.join(REPO, 'backend/.venv/bin/python');
const BACKEND = path.join(REPO, 'backend');
const DIST = process.env.AEVORA_DIST || path.join(REPO, 'frontend/dist');
const OUT = process.env.AEVORA_QA_OUT || path.join(REPO, 'audit/20261227-reading-phase4-open');
fs.mkdirSync(OUT, { recursive: true });

const tmpRoot = fs.mkdtempSync(path.join(os.tmpdir(), 'aevora-reading-p4-'));
const token = 'reading-p4-token-2026';
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

function getFreePort() {
  return new Promise((resolve, reject) => {
    const s = http.createServer();
    s.listen(0, '127.0.0.1', () => {
      const port = s.address().port;
      s.close(() => resolve(port));
    });
    s.on('error', reject);
  });
}

async function apiJson(base, reqPath, init = {}) {
  const headers = { Authorization: `Bearer ${token}`, ...(init.headers || {}) };
  const res = await fetch(`${base}${reqPath}`, { ...init, headers });
  const text = await res.text();
  let json = null;
  try { json = JSON.parse(text); } catch {}
  return { status: res.status, json, text };
}

(async () => {
  const mockModel = http.createServer((req, res) => {
    let raw = '';
    req.on('data', (c) => raw += c);
    req.on('end', () => {
      if (req.method !== 'POST' || !req.url.includes('/chat/completions')) {
        res.writeHead(200, { 'Content-Type': 'application/json' });
        res.end(JSON.stringify({ data: [{ id: 'mock-p4', context_window: 256000 }] }));
        return;
      }
      res.writeHead(200, { 'Content-Type': 'application/json' });
      res.end(JSON.stringify({
        model: 'mock-p4',
        choices: [{ message: { content: '我看到你刚打开这一章，我们一起聊这句吧。' }, finish_reason: 'stop' }],
      }));
    });
  });
  await new Promise((resolve) => mockModel.listen(0, '127.0.0.1', resolve));
  const mockUrl = `http://127.0.0.1:${mockModel.address().port}/v1`;

  const port = await getFreePort();
  const base = `http://127.0.0.1:${port}`;
  const dbPath = path.join(tmpRoot, 'aevora.db');
  const readingDir = path.join(tmpRoot, 'reading');
  fs.mkdirSync(readingDir, { recursive: true });
  fs.writeFileSync(path.join(tmpRoot, 'model_profiles.json'), JSON.stringify({
    assistant_primary: { base_url: mockUrl, model: 'mock-p4', api_key: 'sk-mock', context_window: 256000, max_input_tokens: 180000, hard_input_tokens: 200000, soft_trigger_tokens: 80000, block_tokens: 150000 },
  }));

  const bootCode = `
from contextlib import closing
from pathlib import Path
from app.clock import utcnow_iso
from app.db import connect, init_db
db = Path(${JSON.stringify(dbPath)})
init_db(db)
now = utcnow_iso()
with closing(connect(db)) as c:
    c.execute("INSERT INTO daily_personas (id, label, ai_persona, created_at, updated_at) VALUES ('p-soren', '鸯青', '温柔共读伙伴', ?, ?)", (now, now))
    c.execute("INSERT INTO meta (key, value, updated_at) VALUES ('daily_home_soren', 'p-soren', ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (now,))
    c.commit()
`;
  const boot = spawn(PYTHON, ['-c', bootCode], { cwd: BACKEND, env: { ...process.env, PYTHONPATH: BACKEND } });
  await new Promise((resolve, reject) => boot.on('exit', (c) => c === 0 ? resolve() : reject(new Error('boot failed'))));

  let apiLogs = '';
  const apiProc = spawn(PYTHON, ['-m', 'uvicorn', 'app.main:app', '--host', '127.0.0.1', '--port', String(port)], {
    cwd: BACKEND,
    env: {
      ...process.env,
      PYTHONPATH: BACKEND,
      AEVORA_ROOT: tmpRoot,
      AEVORA_DB_PATH: dbPath,
      AEVORA_READING_DATA_DIR: readingDir,
      AEVORA_FRONTEND_DIST: DIST,
      AEVORA_API_TOKEN: token,
    },
  });
  apiProc.stdout.on('data', (d) => apiLogs += d);
  apiProc.stderr.on('data', (d) => apiLogs += d);

  const browser = await chromium.launch({ headless: true, args: ['--no-sandbox'] });
  const errors = [];
  const checks = [];

  try {
    let ready = false;
    for (let i = 0; i < 40; i++) {
      try { if ((await apiJson(base, '/api/health')).status === 200) { ready = true; break; } } catch {}
      await sleep(250);
    }
    assert.ok(ready, apiLogs);

    const txt = [
      '第一章 启程', '首屏第一行安全句。\n第一章末尾秘语：END_CH0_OK。',
      '第二章 站台', 'CH1_LOCKED_SECRET。',
      '第三章 长桥', 'CH2_LOCKED_SECRET。',
      '第四章 终点', 'CH3_JUMP_OPEN_OK。',
    ].join('\n');
    const form = new FormData();
    form.append('file', new Blob([txt], { type: 'text/plain' }), 'p4-demo.txt');
    const imp = await (await fetch(`${base}/api/reading/books/import`, {
      method: 'POST', headers: { Authorization: `Bearer ${token}` }, body: form,
    })).json();
    const sp = (await apiJson(base, `/api/reading/books/${imp.book.id}/spaces/invite`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ persona_id: 'p-soren' }),
    })).json.space.id;

    const ctx = await browser.newContext({ viewport: { width: 1280, height: 800 } });
    await ctx.addInitScript((tk) => {
      window.sessionStorage.setItem('aevora_access_token', tk);
      window.localStorage.setItem('aevora_theme', 'light');
    }, token);
    const page = await ctx.newPage();
    page.on('pageerror', (e) => errors.push(e.message));

    // 1. Open Ch 0 with ZERO scroll/turn -> light hint visible + whole Ch 0 readable + Ch 1 locked
    await page.goto(`${base}/#/reading?persona=p-soren`, { waitUntil: 'networkidle' });
    await page.getByRole('button', { name: '继续阅读' }).click();
    await page.waitForSelector('text=打开一章，他就能看到整章');
    await sleep(400);
    const pCh0 = (await apiJson(base, `/api/reading/spaces/${sp}/chapters/0?as_persona_id=p-soren`)).json;
    assert.ok(JSON.stringify(pCh0).includes('END_CH0_OK'), 'Opened Ch 0 must be fully readable without scrolling');
    const pCh1 = (await apiJson(base, `/api/reading/spaces/${sp}/chapters/1?as_persona_id=p-soren`)).json;
    assert.equal(pCh1.chapter.locked, true, 'Unopened Ch 1 must stay locked');
    checks.push('first-screen-chapter-open-ok');

    // 2. Immediate highlight + ask/leave works on first screen without scrolling
    const hlRes = await apiJson(base, `/api/reading/spaces/${sp}/highlights`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ start_para_index: 1, start_char_offset: 0, end_para_index: 1, end_char_offset: 5, visibility: 'space' }),
    });
    assert.equal(hlRes.status, 201, hlRes.text);
    await page.reload({ waitUntil: 'networkidle' });
    await page.waitForSelector('text=打开一章，他就能看到整章');
    await page.getByRole('button', { name: '批注', exact: true }).click();
    await page.getByRole('button', { name: '讨论/互动' }).first().click();
    await page.locator('.rr-side-panel textarea').fill('这句你怎么看？');
    await page.getByRole('button', { name: '问问他' }).click();
    await page.waitForSelector('text=我们一起聊这句吧');
    await page.locator('.rr-side-panel textarea').fill('再留一条给你');
    await page.getByRole('button', { name: '留给他看' }).click();
    await page.waitForSelector('text=已加入他的待读列表');
    checks.push('immediate-ask-and-leave-ok');

    // 3. Jump to Ch 4 (index 3) via TOC -> Ch 1 & 2 stay locked, Ch 0 & 3 persist across reload
    await page.getByRole('button', { name: '目录', exact: true }).click();
    await page.getByRole('button', { name: /第四章 终点/ }).click();
    await sleep(500);
    await page.reload({ waitUntil: 'networkidle' });
    const opened = (await apiJson(base, `/api/reading/spaces/${sp}/opened-chapters`)).json.opened_chapters;
    assert.deepEqual(opened, [0, 3], `Expected [0,3], got ${JSON.stringify(opened)}`);
    checks.push('jump-open-and-reload-persist-ok');

    // 4. Switch reading modes in Aa drawer (独立 -> 允许超前 + 自由阅读) & verify persistence
    await page.waitForSelector('text=打开一章，他就能看到整章');
    await page.getByRole('button', { name: 'Aa', exact: true }).click();
    await page.getByRole('button', { name: '各自读' }).click();
    await page.getByLabel(/允许他超前阅读/).click();
    await page.getByLabel(/自由阅读许可/).click();
    await sleep(400);
    const tocMeta = (await apiJson(base, `/api/reading/spaces/${sp}/toc`)).json.space;
    assert.equal(tocMeta.boundary_mode, 'independent');
    assert.equal(tocMeta.allow_ahead, true);
    assert.equal(tocMeta.free_reading_enabled, true);
    await page.screenshot({ path: path.join(OUT, 'phase4-modes-desktop.png') });
    checks.push('three-modes-settings-persist-ok');

    // 5. Mobile 390px overflow check
    const mCtx = await browser.newContext({ viewport: { width: 390, height: 844 } });
    await mCtx.addInitScript((tk) => {
      window.sessionStorage.setItem('aevora_access_token', tk);
      window.localStorage.setItem('aevora_theme', 'light');
    }, token);
    const mPage = await mCtx.newPage();
    mPage.on('pageerror', (e) => errors.push(`mobile:${e.message}`));
    await mPage.goto(`${base}/#/reading?persona=p-soren`, { waitUntil: 'networkidle' });
    await mPage.getByRole('button', { name: '继续阅读' }).click();
    await mPage.getByRole('button', { name: 'Aa', exact: true }).click();
    await mPage.waitForSelector('text=共读方式（按章开放）');
    const diff = await mPage.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
    assert.ok(diff <= 1, `Mobile overflow: ${diff}px`);
    await mPage.screenshot({ path: path.join(OUT, 'phase4-modes-mobile.png') });
    checks.push(`mobile-390-no-overflow-ok (diff=${diff}px)`);

    // 6. P4A-03: Invite modal draft reset & existing space echo
    const secondImp = await (await fetch(`${base}/api/reading/books/import`, {
      method: 'POST', headers: { Authorization: `Bearer ${token}` },
      body: (() => { const f = new FormData(); f.append('file', new Blob(['第一章 新书\n新书正文。'], { type: 'text/plain' }), 'p4a03-second.txt'); return f; })(),
    })).json();
    const sPage = await ctx.newPage();
    sPage.on('pageerror', (e) => errors.push(`p4a03:${e.message}`));
    await sPage.goto(`${base}/#/reading`, { waitUntil: 'networkidle' });
    const card2 = sPage.locator('.rr-book-card', { hasText: secondImp.book.title }).first();
    await card2.getByRole('button', { name: '共读空间设置' }).click();
    await sPage.getByRole('button', { name: '各自读' }).click();
    await sPage.getByLabel(/允许他超前阅读/).click();
    await sPage.getByLabel(/自由阅读许可/).click();
    await sPage.getByRole('button', { name: '取消' }).click();
    // Reopen -> must reset to 陪我读 and both checkboxes unchecked
    await card2.getByRole('button', { name: '共读空间设置' }).click();
    assert.equal(await sPage.getByRole('button', { name: '陪我读' }).evaluate((el) => el.classList.contains('is-active')), true, 'boundary_mode did not reset to 陪我读');
    assert.equal(await sPage.getByLabel(/允许他超前阅读/).count(), 0, 'allow_ahead checkbox must be hidden in 陪我读');
    assert.equal(await sPage.getByLabel(/自由阅读许可/).isChecked(), false, 'free_reading draft leaked after cancel');
    await sPage.getByRole('button', { name: '取消' }).click();
    // Open invite modal on existing space (set earlier to independent + allow_ahead + free_reading_enabled) -> must echo
    const card1 = sPage.locator('.rr-book-card', { hasText: imp.book.title }).first();
    await card1.getByRole('button', { name: '共读空间设置' }).click();
    await sPage.waitForSelector('text=当前已存在共读空间');
    assert.equal(await sPage.getByLabel(/允许他超前阅读/).isChecked(), true, 'existing allow_ahead not echoed');
    assert.equal(await sPage.getByLabel(/自由阅读许可/).isChecked(), true, 'existing free_reading not echoed');
    await sPage.getByRole('button', { name: '取消' }).click();
    await sPage.close();
    checks.push('p4a03-invite-reset-and-echo-ok');

    // 7. P4A-04: open returns 503 -> body readable, honest hint + retry, server empty; retry syncs; late chapter load after exit does NOT open
    const sp2 = (await apiJson(base, `/api/reading/books/${secondImp.book.id}/spaces/invite`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ persona_id: 'p-soren' }),
    })).json.space.id;
    const fPage = await ctx.newPage();
    fPage.on('pageerror', (e) => errors.push(`p4a04:${e.message}`));
    let failFirstOpen = true;
    await fPage.route(`**/api/reading/spaces/${sp2}/chapters/*/open`, async (route) => {
      if (failFirstOpen) {
        failFirstOpen = false;
        await route.fulfill({ status: 503, contentType: 'application/json', body: JSON.stringify({ error: { message: '模拟开放同步暂不可用' } }) });
        return;
      }
      await route.continue();
    });
    await fPage.goto(`${base}/#/reading?space=${encodeURIComponent(sp2)}&book=${encodeURIComponent(secondImp.book.id)}`, { waitUntil: 'networkidle' });
    await fPage.waitForSelector('text=新书正文。');
    await fPage.waitForSelector('text=本章开放未同步');
    const hintText = await fPage.locator('.rr-topbar-title small').textContent();
    assert.ok(!hintText.includes('打开一章，他就能看到整章'), `False opened hint shown on 503: ${hintText}`);
    assert.deepEqual((await apiJson(base, `/api/reading/spaces/${sp2}/opened-chapters`)).json.opened_chapters, []);
    await fPage.getByRole('button', { name: '重试同步' }).click();
    await fPage.waitForSelector('text=打开一章，他就能看到整章');
    assert.deepEqual((await apiJson(base, `/api/reading/spaces/${sp2}/opened-chapters`)).json.opened_chapters, [0]);
    await fPage.close();

    // Late chapter fetch after exiting reader must NOT send POST /open
    const thirdImp = await (await fetch(`${base}/api/reading/books/import`, {
      method: 'POST', headers: { Authorization: `Bearer ${token}` },
      body: (() => { const f = new FormData(); f.append('file', new Blob(['第一章 迟到\n迟到正文。'], { type: 'text/plain' }), 'p4a04-late.txt'); return f; })(),
    })).json();
    const sp3 = (await apiJson(base, `/api/reading/books/${thirdImp.book.id}/spaces/invite`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ persona_id: 'p-soren' }),
    })).json.space.id;
    const lPage = await ctx.newPage();
    let lateOpenCalls = 0;
    lPage.on('request', (req) => { if (req.url().includes(`/spaces/${sp3}/chapters/`) && req.url().endsWith('/open')) lateOpenCalls += 1; });
    await lPage.route(`**/api/reading/spaces/${sp3}/chapters/0`, async (route) => {
      await sleep(700);
      await route.continue().catch(() => {});
    });
    await lPage.goto(`${base}/#/reading?space=${encodeURIComponent(sp3)}&book=${encodeURIComponent(thirdImp.book.id)}`);
    await sleep(150);
    await lPage.getByRole('button', { name: '返回书架' }).click();
    await sleep(900);
    assert.equal(lateOpenCalls, 0, 'Late chapter fetch after leaving reader must NOT fire open');
    assert.deepEqual((await apiJson(base, `/api/reading/spaces/${sp3}/opened-chapters`)).json.opened_chapters, []);
    await lPage.close();
    checks.push('p4a04-503-retry-and-exit-guard-ok');

    assert.equal(errors.length, 0, errors.join('; '));
    const report = { ok: true, checks, errors };
    fs.writeFileSync(path.join(OUT, 'phase4-browser-report.json'), JSON.stringify(report, null, 2));
    console.log(JSON.stringify(report, null, 2));
  } finally {
    await browser.close();
    apiProc.kill('SIGTERM');
    mockModel.close();
    fs.rmSync(tmpRoot, { recursive: true, force: true });
  }
})().catch((e) => {
  console.error(e);
  process.exit(1);
});
