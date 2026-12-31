// Isolated real-API + Chromium browser verification for Train Reading Room Phase 1.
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
const OUT = process.env.AEVORA_QA_OUT || path.join(REPO, 'audit/20261226-reading-phase1');
fs.mkdirSync(OUT, { recursive: true });

const tmpRoot = fs.mkdtempSync(path.join(os.tmpdir(), 'aevora-reading-qa-'));
const token = 'reading-qa-token-2026';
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

  // Bootstrap isolated DB + two personas
  const bootstrapCode = `
from contextlib import closing
from pathlib import Path
from app.clock import utcnow_iso
from app.db import connect, init_db
db = Path(${JSON.stringify(dbPath)})
init_db(db)
now = utcnow_iso()
with closing(connect(db)) as c:
    c.execute("INSERT INTO daily_personas (id, label, created_at, updated_at) VALUES ('p-soren', '鸯青', ?, ?)", (now, now))
    c.execute("INSERT INTO daily_personas (id, label, created_at, updated_at) VALUES ('p-astar', '溯光', ?, ?)", (now, now))
    c.execute("INSERT INTO meta (key, value, updated_at) VALUES ('daily_home_soren', 'p-soren', ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (now,))
    c.commit()
`;
  const boot = spawn(PYTHON, ['-c', bootstrapCode], { cwd: BACKEND, env: { ...process.env, PYTHONPATH: BACKEND } });
  await new Promise((resolve, reject) => {
    let err = '';
    boot.stderr.on('data', (d) => err += d);
    boot.on('exit', (code) => code === 0 ? resolve() : reject(new Error(`bootstrap failed: ${err}`)));
  });

  // Start isolated uvicorn serving both API and built dist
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
    // Wait for health
    let ready = false;
    for (let i = 0; i < 40; i++) {
      try {
        const r = await apiJson(base, '/api/health');
        if (r.status === 200) { ready = true; break; }
      } catch { /* wait */ }
      await sleep(250);
    }
    assert.ok(ready, `API failed to start:\n${apiLogs}`);
    checks.push('api-health-ok');

    // Create sample Chinese TXT file for import test
    const sampleTxtPath = path.join(tmpRoot, 'night-express.txt');
    const paras = [];
    paras.push('第一章 站台雾灯');
    paras.push('窗外的列车🚂缓缓驶过暮色，e\u0301 带着旧纸与松针的味道。他是不是还在等她？站台灯影拉得很长。');
    for (let i = 1; i <= 14; i++) {
      paras.push(`第${i}段细节：车厢里的黄铜壁灯晃出温和光晕，窗玻璃上凝着细碎水汽，远处信号灯由绿转暖。`);
    }
    paras.push('第二章 旧车票');
    paras.push('她从书页里夹出一枚旧车票，背面写着十天后的归期。');
    paras.push('这一章的结尾有检索关键词：星夜怀表。');
    fs.writeFileSync(sampleTxtPath, paras.join('\n'), 'utf-8');

    // --- Scenario 1: Mobile 390x844 ---
    const mCtx = await browser.newContext({ viewport: { width: 390, height: 844 }, hasTouch: true });
    await mCtx.addInitScript((tk) => {
      window.sessionStorage.setItem('aevora_access_token', tk);
      window.localStorage.setItem('aevora_theme', 'light');
    }, token);
    const mPage = await mCtx.newPage();
    mPage.on('pageerror', (e) => errors.push(`mobile pageerror: ${e.message}`));

    // Enter from Function Center
    await mPage.goto(`${base}/#/daily/p-soren`, { waitUntil: 'networkidle' });
    await mPage.getByRole('button', { name: '打开会话列表', exact: true }).click();
    await mPage.getByRole('button', { name: '功能中心' }).click();
    await mPage.locator('.fc-dock-pill', { hasText: '读书室' }).click();
    await mPage.locator('.rr-root').waitFor({ state: 'visible' });
    checks.push('enter-from-function-center-ok');

    // Verify no horizontal overflow on empty shelf
    const shelfOverflow = await mPage.evaluate(() => document.querySelector('.rr-root').scrollWidth > window.innerWidth + 1);
    assert.equal(shelfOverflow, false, 'Shelf must not overflow horizontally on mobile');
    await mPage.screenshot({ path: path.join(OUT, 'mobile-shelf-empty.png') });

    // Import Chinese TXT with preview
    await mPage.getByRole('button', { name: '导入第一本书' }).click();
    await mPage.locator('input[type="file"]').setInputFiles(sampleTxtPath);
    await mPage.waitForSelector('text=共 2 章');
    await mPage.screenshot({ path: path.join(OUT, 'mobile-import-preview.png') });
    await mPage.locator('.rr-modal button.is-primary', { hasText: '导入书籍' }).click();
    await mPage.locator('.rr-featured').waitFor({ state: 'visible' });
    await mPage.screenshot({ path: path.join(OUT, 'mobile-shelf-imported.png') });
    checks.push('mobile-txt-preview-import-ok');

    // Open reader, switch to paged mode & capture mobile screenshot
    await mPage.getByRole('button', { name: '继续阅读' }).click();
    await mPage.locator('[data-para-index="1"]').waitFor({ state: 'visible' });
    const readerOverflow = await mPage.evaluate(() => document.querySelector('.rr-root').scrollWidth > window.innerWidth + 1);
    assert.equal(readerOverflow, false, 'Reader must not overflow horizontally on mobile');

    // Select cross-sentence Chinese + emoji text and save highlight + excerpt
    await mPage.evaluate(() => {
      const p = document.querySelector('[data-para-index="1"]');
      const span = p.querySelector('span'); const node = span ? span.firstChild : p.firstChild;
      const text = node.textContent;
      const range = document.createRange();
      const s = text.indexOf('列车');
      const e = text.indexOf('？') + 1;
      range.setStart(node, s);
      range.setEnd(node, e);
      const sel = window.getSelection();
      sel.removeAllRanges();
      sel.addRange(range);
      p.dispatchEvent(new MouseEvent('mouseup', { bubbles: true }));
    });
    await mPage.locator('.rr-selection-bar').waitFor({ state: 'visible' });
    await mPage.getByRole('button', { name: '写批注', exact: true }).click();
    await mPage.locator('.rr-selection-bar textarea').fill('第一句留下的想法');
    await mPage.getByLabel('同时收入摘抄本').click();
    await mPage.locator('.rr-selection-bar button', { hasText: '波浪线' }).click();
    await mPage.locator('.rr-selection-bar button.is-primary', { hasText: '保存' }).click();
    await mPage.locator('.rr-hl').first().waitFor({ state: 'visible' });
    const hlText = await mPage.locator('.rr-hl').first().textContent();
    assert.ok(hlText.includes('列车🚂') && hlText.includes('他是不是还在等她？'), `Unexpected highlight text: ${hlText}`);
    await mPage.screenshot({ path: path.join(OUT, 'mobile-reader-light-highlight.png') });

    // Open bottom drawer and close it
    await mPage.locator('.rr-hl').first().click();
    await mPage.locator('.rr-side-panel').waitFor({ state: 'visible' });
    await mPage.screenshot({ path: path.join(OUT, 'mobile-reader-bottom-drawer.png') });
    await mPage.getByRole('button', { name: '收起侧栏' }).click();
    await mPage.locator('.rr-side-panel').waitFor({ state: 'hidden' });
    checks.push('mobile-highlight-and-drawer-ok');

    // Capture current space/book ids via API
    const booksRes = await apiJson(base, '/api/reading/books');
    const bookId = booksRes.json.books[0].id;
    const soloSpaceId = booksRes.json.books[0].spaces[0].id;

    // Verify private book isolation (p-astar cannot access)
    const denyRes = await apiJson(base, `/api/reading/spaces/${soloSpaceId}/toc?as_persona_id=p-astar`);
    assert.equal(denyRes.status, 403, 'Private book must reject persona access');
    checks.push('private-book-403-isolation-ok');

    await mCtx.close();

    // --- Scenario 2: Desktop 1280x800 ---
    const dCtx = await browser.newContext({ viewport: { width: 1280, height: 800 } });
    await dCtx.addInitScript((tk) => {
      window.sessionStorage.setItem('aevora_access_token', tk);
      window.localStorage.setItem('aevora_theme', 'light');
    }, token);
    const dPage = await dCtx.newPage();
    dPage.on('pageerror', (e) => errors.push(`desktop pageerror: ${e.message}`));

    await dPage.goto(`${base}/#/reading?space=${encodeURIComponent(soloSpaceId)}&book=${encodeURIComponent(bookId)}`, { waitUntil: 'networkidle' });
    await dPage.locator('.rr-hl').first().waitFor({ state: 'visible' });

    // Switch Aa -> Paged 2-col + font size 24 + Ember theme
    await dPage.getByRole('button', { name: 'Aa' }).click();
    await dPage.locator('.rr-side-panel').waitFor({ state: 'visible' });
    await dPage.locator('.rr-side-panel button', { hasText: '翻页' }).click();
    await dPage.locator('.rr-side-panel button', { hasText: '双页' }).click();
    await dPage.locator('.rr-side-panel button', { hasText: '余烬' }).click();
    await dPage.locator('.rr-side-panel input[type="range"]').first().fill('24');
    await sleep(300);
    const emberBg = await dPage.evaluate(() => getComputedStyle(document.querySelector('.rr-paper-stage')).backgroundColor);
    assert.equal(emberBg, 'rgb(33, 25, 23)', `Expected Ember paper #211917, got ${emberBg}`);
    await dPage.screenshot({ path: path.join(OUT, 'desktop-reader-ember-2col.png') });

    // Verify highlight still matches exact Chinese + emoji sentence after resize + 2-col reflow
    const hlDesktop = await dPage.locator('.rr-hl').first().textContent();
    assert.ok(hlDesktop.includes('列车🚂') && hlDesktop.includes('他是不是还在等她？'));

    // Also capture Train Night (Pine) theme
    await dPage.locator('.rr-side-panel button', { hasText: '松林' }).click();
    await sleep(150);
    await dPage.screenshot({ path: path.join(OUT, 'desktop-reader-night-pine.png') });
    await dPage.getByRole('button', { name: '收起侧栏' }).click();
    checks.push('desktop-reflow-ember-pine-ok');

    // Full-text search jumps to Chapter 2 WITHOUT marking skipped middle paragraphs as read
    await dPage.getByRole('button', { name: '搜索' }).click();
    await dPage.locator('.rr-side-panel input').fill('星夜怀表');
    await dPage.locator('.rr-side-panel button', { hasText: '查找' }).click();
    await dPage.locator('.rr-side-panel .rr-list-item', { hasText: '星夜怀表' }).click();
    await sleep(250);
    const progAfterSearch = await apiJson(base, `/api/reading/spaces/${soloSpaceId}/progress`);
    assert.deepEqual(progAfterSearch.json.self.read_ranges, [], 'Search jump must not mark skipped paragraphs read');
    checks.push('search-jump-preserves-unread-ok');

    // Excerpt notebook jumps back to exact sentence
    await dPage.getByRole('button', { name: '返回书架' }).click();
    await dPage.getByRole('button', { name: '摘抄本', exact: true }).click();
    await dPage.locator('.rr-list-item', { hasText: '列车🚂' }).waitFor({ state: 'visible' });
    await dPage.screenshot({ path: path.join(OUT, 'desktop-excerpts.png') });
    await dPage.getByRole('button', { name: '回到原句' }).click();
    await dPage.locator('.rr-hl').first().waitFor({ state: 'visible' });
    checks.push('excerpt-jump-back-ok');

    await dCtx.close();
    assert.deepEqual(errors, [], `Browser errors: ${errors.join('; ')}`);

    const report = { ok: true, checks, out: OUT };
    fs.writeFileSync(path.join(OUT, 'report.json'), JSON.stringify(report, null, 2));
    console.log('ALL READING ROOM PHASE 1 BROWSER CHECKS PASSED:', checks.join(' | '));
    console.log('EVIDENCE:', OUT);
  } finally {
    await browser.close();
    apiProc.kill('SIGTERM');
    fs.writeFileSync(path.join(OUT, 'api.log'), apiLogs);
    fs.rmSync(tmpRoot, { recursive: true, force: true });
  }
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
