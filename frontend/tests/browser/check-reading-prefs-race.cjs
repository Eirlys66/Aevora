// Isolated Chromium regression for REF-02: rapid preferences switches with forced delayed/out-of-order responses + reload recovery.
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
const OUT = process.env.AEVORA_QA_OUT || path.join(REPO, 'audit/20261226-reading-ref0102');
fs.mkdirSync(OUT, { recursive: true });

const tmpRoot = fs.mkdtempSync(path.join(os.tmpdir(), 'aevora-reading-prefs-'));
const token = 'reading-prefs-race-2026';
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
  try { json = JSON.parse(text); } catch { /* ignore */ }
  return { status: res.status, json, text };
}

(async () => {
  const port = await getFreePort();
  const base = `http://127.0.0.1:${port}`;
  const dbPath = path.join(tmpRoot, 'aevora.db');
  const readingDir = path.join(tmpRoot, 'reading');
  fs.mkdirSync(readingDir, { recursive: true });

  const bootCode = `
from pathlib import Path
from app.db import init_db
init_db(Path(${JSON.stringify(dbPath)}))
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

  try {
    let ready = false;
    for (let i = 0; i < 40; i++) {
      try { if ((await apiJson(base, '/api/health')).status === 200) { ready = true; break; } } catch {}
      await sleep(250);
    }
    assert.ok(ready, apiLogs);

    const form = new FormData();
    form.append('file', new Blob(['第一章 夜行\n' + '窗外灯影绵长，铁路穿过夜色。'.repeat(25)], { type: 'text/plain' }), 'prefs-race.txt');
    const imp = await (await fetch(`${base}/api/reading/books/import`, {
      method: 'POST', headers: { Authorization: `Bearer ${token}` }, body: form,
    })).json();
    const bookId = imp.book.id;
    const spaceId = imp.book.active_space_id || imp.book.spaces[0].id;

    const ctx = await browser.newContext({ viewport: { width: 1280, height: 800 } });
    await ctx.addInitScript((tk) => {
      window.sessionStorage.setItem('aevora_access_token', tk);
      window.localStorage.setItem('aevora_theme', 'light');
    }, token);
    const page = await ctx.newPage();
    page.on('pageerror', (e) => errors.push(e.message));

    // Inject artificial delay on PUT /api/reading/preferences/* (1st request delayed 350ms, later requests 10ms)
    let putCount = 0;
    let maxConcurrent = 0;
    let activePuts = 0;
    await page.route('**/api/reading/preferences/*', async (route) => {
      if (route.request().method() !== 'PUT') {
        await route.continue();
        return;
      }
      putCount += 1;
      activePuts += 1;
      if (activePuts > maxConcurrent) maxConcurrent = activePuts;
      const delay = putCount === 1 ? 350 : 10;
      await sleep(delay);
      try {
        await route.continue();
      } finally {
        activePuts -= 1;
      }
    });

    await page.goto(`${base}/#/reading?space=${encodeURIComponent(spaceId)}&book=${encodeURIComponent(bookId)}`, { waitUntil: 'networkidle' });
    await page.locator('.rr-para').first().waitFor({ state: 'visible' });
    await page.getByRole('button', { name: 'Aa' }).click();
    await page.locator('.rr-side-panel').waitFor({ state: 'visible' });

    // Rapid back-to-back clicks without waiting between them
    await page.locator('.rr-side-panel button', { hasText: '翻页' }).click();
    await page.locator('.rr-side-panel button', { hasText: '双页' }).click();
    await page.locator('.rr-side-panel button', { hasText: '余烬' }).click();
    await page.locator('.rr-side-panel input[type="range"]').first().fill('24');

    // Wait for delayed first request + coalesced follow-up request to settle
    await sleep(900);

    const emberBg = await page.evaluate(() => getComputedStyle(document.querySelector('.rr-paper-stage')).backgroundColor);
    assert.equal(emberBg, 'rgb(33, 25, 23)', `Expected Ember #211917 after delayed responses, got ${emberBg}`);
    assert.equal(maxConcurrent, 1, `Expected serialized preference saves (maxConcurrent=1), got ${maxConcurrent}`);

    // Verify backend persisted ALL four changes
    const saved = (await apiJson(base, `/api/reading/preferences/${encodeURIComponent(bookId)}`)).json.preferences;
    assert.equal(saved.theme_key, 'ember');
    assert.equal(saved.layout_mode, 'paged');
    assert.equal(saved.page_columns, 2);
    assert.equal(saved.font_size, 24);

    // Reload page and confirm full recovery from backend
    await page.reload({ waitUntil: 'networkidle' });
    await page.locator('.rr-para').first().waitFor({ state: 'visible' });
    const reloadedBg = await page.evaluate(() => getComputedStyle(document.querySelector('.rr-paper-stage')).backgroundColor);
    const isTwoCol = await page.evaluate(() => document.querySelector('.rr-paper-content')?.classList.contains('is-two-col') === true);
    const fontSize = await page.evaluate(() => getComputedStyle(document.querySelector('.rr-paper-stage')).getPropertyValue('--lamp-size').trim());
    assert.equal(reloadedBg, 'rgb(33, 25, 23)', `Reloaded theme mismatch: ${reloadedBg}`);
    assert.equal(isTwoCol, true, 'Reloaded layout should remain paged 2-col');
    assert.equal(fontSize, '24px', `Reloaded font size mismatch: ${fontSize}`);
    await page.screenshot({ path: path.join(OUT, 'prefs-race-reloaded-ember.png') });

    await ctx.close();
    assert.deepEqual(errors, [], `Browser errors: ${errors.join('; ')}`);

    const report = { ok: true, putCount, maxConcurrent, saved, reloadedBg, isTwoCol, fontSize };
    fs.writeFileSync(path.join(OUT, 'prefs_race_report.json'), JSON.stringify(report, null, 2));
    console.log('REF-02 PREFS RACE BROWSER CHECK PASSED:', JSON.stringify(report));
  } finally {
    await browser.close();
    apiProc.kill('SIGTERM');
    fs.writeFileSync(path.join(OUT, 'prefs_race_api.log'), apiLogs);
    fs.rmSync(tmpRoot, { recursive: true, force: true });
  }
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
