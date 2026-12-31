// Isolated Chromium acceptance for Phase 4B: autonomy settings, quota caps, default OFF, door lock state, 390px mobile.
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
const OUT = process.env.AEVORA_QA_OUT || path.join(REPO, 'audit/20261227-reading-phase4b-autonomy');
fs.mkdirSync(OUT, { recursive: true });

const tmpRoot = fs.mkdtempSync(path.join(os.tmpdir(), 'aevora-reading-p4b-'));
const token = 'reading-p4b-token-2026';
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

function getFreePort() {
  return new Promise((resolve, reject) => {
    const s = http.createServer();
    s.listen(0, '127.0.0.1', () => { const port = s.address().port; s.close(() => resolve(port)); });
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
  const port = await getFreePort();
  const base = `http://127.0.0.1:${port}`;
  const dbPath = path.join(tmpRoot, 'aevora.db');
  const readingDir = path.join(tmpRoot, 'reading');
  fs.mkdirSync(readingDir, { recursive: true });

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
    env: { ...process.env, PYTHONPATH: BACKEND, AEVORA_ROOT: tmpRoot, AEVORA_DB_PATH: dbPath, AEVORA_READING_DATA_DIR: readingDir, AEVORA_FRONTEND_DIST: DIST, AEVORA_API_TOKEN: token },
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

    const form = new FormData();
    form.append('file', new Blob(['第一章 夜行\n车灯很静。'], { type: 'text/plain' }), 'p4b-demo.txt');
    const imp = await (await fetch(`${base}/api/reading/books/import`, { method: 'POST', headers: { Authorization: `Bearer ${token}` }, body: form })).json();
    await apiJson(base, `/api/reading/books/${imp.book.id}/spaces/invite`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ persona_id: 'p-soren', free_reading_enabled: true }),
    });

    const ctx = await browser.newContext({ viewport: { width: 1280, height: 800 } });
    await ctx.addInitScript((tk) => {
      window.sessionStorage.setItem('aevora_access_token', tk);
      window.localStorage.setItem('aevora_theme', 'light');
    }, token);
    const page = await ctx.newPage();
    page.on('pageerror', (e) => errors.push(e.message));

    await page.goto(`${base}/#/reading?persona=p-soren`, { waitUntil: 'networkidle' });
    await page.getByRole('button', { name: '自主阅读与额度' }).click();
    await page.waitForSelector('text=自主阅读与消费额度');

    // Default OFF checks
    const enableBox = page.getByLabel(/允许该人格在自然唤醒时自主阅读/);
    assert.equal(await enableBox.isChecked(), false, 'Autonomy policy must default OFF');
    await page.waitForSelector('text=自动处理待整理章节');
    const workerBox = page.getByLabel(/开启后自动处理已授权空间里的待整理章节/);
    assert.equal(await workerBox.isChecked(), false, 'Organize worker must default OFF');
    checks.push('defaults-off-ok');

    // P4B-03: dollar cap input hidden with honest note
    assert.equal(await page.getByLabel('每日费用上限 ($)').count(), 0, 'Inactive dollar cap input must be hidden');
    await page.waitForSelector('text=按美元金额计费上限暂未启用');
    checks.push('p4b03-inactive-cost-cap-hidden-ok');

    // P4B-04: unsaved policy draft survives toggling a single book permission
    await enableBox.click();
    await page.getByLabel('每日会话上限').fill('4');
    await page.getByLabel('每日正文字数上限').fill('25000');
    await page.locator('.rr-list-item input[type="checkbox"]').nth(1).click();
    await sleep(350);
    assert.equal(await enableBox.isChecked(), true, 'P4B-04: unsaved enabled flag lost on single-book toggle!');
    assert.equal(await page.getByLabel('每日会话上限').inputValue(), '4', 'P4B-04: unsaved session limit lost!');
    assert.equal(await page.getByLabel('每日正文字数上限').inputValue(), '25000', 'P4B-04: unsaved char limit lost!');
    checks.push('p4b04-draft-preserved-on-book-toggle-ok');

    // Save & verify persistence across reload
    await page.getByRole('button', { name: '保存自主阅读设置' }).click();
    await page.waitForSelector('text=已保存自主阅读设置与消费上限');

    await page.reload({ waitUntil: 'networkidle' });
    await page.getByRole('button', { name: '自主阅读与额度' }).click();
    await page.waitForSelector('text=自主阅读与消费额度');
    assert.equal(await page.getByLabel(/允许该人格在自然唤醒时自主阅读/).isChecked(), true);
    assert.equal(await page.getByLabel('每日会话上限').inputValue(), '4');
    assert.equal(await page.getByLabel('每日正文字数上限').inputValue(), '25000');
    checks.push('policy-save-reload-persist-ok');

    await page.screenshot({ path: path.join(OUT, 'phase4b-autonomy-desktop.png') });

    // Door lock reflects 关门暂停
    await apiJson(base, '/api/reading/door/lock', { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ reason: '测试关门' }) });
    await page.reload({ waitUntil: 'networkidle' });
    await page.getByRole('button', { name: '自主阅读与额度' }).click();
    await page.waitForSelector('text=关门暂停');
    checks.push('door-lock-badge-ok');

    // Mobile 390px overflow check
    const mCtx = await browser.newContext({ viewport: { width: 390, height: 844 } });
    await mCtx.addInitScript((tk) => { window.sessionStorage.setItem('aevora_access_token', tk); window.localStorage.setItem('aevora_theme', 'light'); }, token);
    const mPage = await mCtx.newPage();
    mPage.on('pageerror', (e) => errors.push(`mobile:${e.message}`));
    await mPage.goto(`${base}/#/reading?persona=p-soren`, { waitUntil: 'networkidle' });
    await mPage.getByRole('button', { name: '自主阅读与额度' }).click();
    await mPage.waitForSelector('text=自主阅读与消费额度');
    const diff = await mPage.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
    assert.ok(diff <= 1, `Mobile overflow: ${diff}px`);
    await mPage.screenshot({ path: path.join(OUT, 'phase4b-autonomy-mobile.png') });
    checks.push(`mobile-390-no-overflow-ok (diff=${diff}px)`);

    assert.equal(errors.length, 0, errors.join('; '));
    const report = { ok: true, checks, errors };
    fs.writeFileSync(path.join(OUT, 'phase4b-browser-report.json'), JSON.stringify(report, null, 2));
    console.log(JSON.stringify(report, null, 2));
  } finally {
    await browser.close();
    apiProc.kill('SIGTERM');
    fs.rmSync(tmpRoot, { recursive: true, force: true });
  }
})().catch((e) => {
  console.error(e);
  process.exit(1);
});
