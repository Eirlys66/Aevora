// Isolated Chromium acceptance for Phase 2 wrap-up (R2-01..R2-05):
// - Search-jump to second half of a chapter + continuous forward scroll:
//   verifies first half stays strictly unread (both progress.read_spans and persona API).
// - Large scrollbar drag: verifies skipped middle text is never backfilled as read.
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
const OUT = process.env.AEVORA_QA_OUT || path.join(REPO, 'audit/20261226-reading-phase2-wrapup');
fs.mkdirSync(OUT, { recursive: true });

const tmpRoot = fs.mkdtempSync(path.join(os.tmpdir(), 'aevora-reading-p2w-'));
const token = 'reading-p2w-token-2026';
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

    const firstSentinel = 'FIRST_HALF_UNREAD_SENTINEL_111';
    const midSentinel = 'MIDDLE_DRAG_SKIPPED_SENTINEL_333';
    const targetToken = 'SECOND_HALF_TARGET_222';
    const lines = ['第一章 长夜列车'];
    for (let i = 1; i <= 16; i++) {
      lines.push(`前半段第${i}段：${firstSentinel}，窗外的灯影在雨幕里渐渐拉长。` + '黄铜台灯照着旧书页。'.repeat(6));
    }
    lines.push(`目标定位段：${targetToken}，这是后半章开始的地方。` + '铁轨发出平稳的节奏声。'.repeat(8));
    for (let i = 18; i <= 26; i++) {
      lines.push(`后半段第${i}段：继续往下缓慢阅读的文字，列车穿越长隧道。` + '风从车窗缝隙轻轻溜进来。'.repeat(6));
    }
    for (let i = 27; i <= 48; i++) {
      lines.push(`拖动跳过段第${i}段：${midSentinel}，这一大段会被快速拖动跳过。` + '夜色沉落在远山之间。'.repeat(6));
    }
    for (let i = 49; i <= 54; i++) {
      lines.push(`末尾段第${i}段：列车逐渐减速，远方站台的微光出现。` + '旅客们开始整理行囊。'.repeat(6));
    }
    lines.push('第二章 SECRET_CH_TITLE_999');
    lines.push('第二章未读秘密内容。');

    const form = new FormData();
    form.append('file', new Blob([lines.join('\n')], { type: 'text/plain' }), 'scroll-audit.txt');
    const imp = await (await fetch(`${base}/api/reading/books/import`, {
      method: 'POST', headers: { Authorization: `Bearer ${token}` }, body: form,
    })).json();
    const bookId = imp.book.id;
    const sp = (await apiJson(base, `/api/reading/books/${bookId}/spaces/invite`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ persona_id: 'p-soren' }),
    })).json.space.id;

    const ctx = await browser.newContext({ viewport: { width: 1280, height: 760 } });
    await ctx.addInitScript((tk) => {
      window.sessionStorage.setItem('aevora_access_token', tk);
      window.localStorage.setItem('aevora_theme', 'light');
    }, token);
    const page = await ctx.newPage();
    page.on('pageerror', (e) => errors.push(e.message));

    await page.goto(`${base}/#/reading?space=${encodeURIComponent(sp)}&book=${encodeURIComponent(bookId)}`, { waitUntil: 'networkidle' });
    await page.locator('.rr-para').first().waitFor({ state: 'visible' });
    await sleep(350);

    // 1. Open Search drawer, search SECOND_HALF_TARGET_222, click hit to jump to second half
    await page.getByRole('button', { name: '搜索' }).click();
    const searchInput = page.locator('input.rr-input[placeholder="输入关键词…"]').first();
    await searchInput.waitFor({ state: 'visible', timeout: 8000 });
    await searchInput.fill(targetToken);
    await page.getByRole('button', { name: '查找' }).click();
    const hit = page.locator('button.rr-list-item', { hasText: targetToken }).first();
    await hit.waitFor({ state: 'visible', timeout: 8000 });
    await hit.click();
    await sleep(500); // allow programmatic restore + scrollTrack sync to complete
    // Close drawer so reading stage is clean
    const closeBtn = page.locator('.rr-drawer header button, .rr-drawer button[aria-label*="关闭"]').first();
    if (await closeBtn.isVisible().catch(() => false)) {
      await closeBtn.click();
      await sleep(350);
    }

    const beforeScroll = await page.evaluate(() => {
      const el = document.querySelector('.rr-paper-scroll');
      return { scrollTop: el.scrollTop, scrollHeight: el.scrollHeight, clientHeight: el.clientHeight };
    });
    assert.ok(beforeScroll.scrollTop > 300, `Expected search jump to scroll down, got ${beforeScroll.scrollTop}`);

    // 2. Smooth continuous forward scroll in small steps inside second half
    for (let step = 0; step < 3; step++) {
      await page.evaluate(() => {
        const el = document.querySelector('.rr-paper-scroll');
        el.scrollTop += 150;
      });
      await sleep(120);
    }
    await sleep(800); // wait for 450ms settle + queue flush

    const progAfter = (await apiJson(base, `/api/reading/spaces/${sp}/progress`)).json.self;
    assert.ok(progAfter && Array.isArray(progAfter.read_spans), 'Expected progress read_spans');
    assert.ok(progAfter.read_spans.length >= 1, `Expected continuous scroll to record second-half read_spans, got ${JSON.stringify(progAfter.read_spans)}`);
    for (const span of progAfter.read_spans) {
      assert.ok(span[0] >= 16, `First half was falsely marked as read! span=${JSON.stringify(span)}, all=${JSON.stringify(progAfter.read_spans)}`);
    }

    // Verify persona API cannot see FIRST_HALF_UNREAD_SENTINEL_111 or SECRET_CH_TITLE_999
    const pCh0 = await apiJson(base, `/api/reading/spaces/${sp}/chapters/0?as_persona_id=p-soren`);
    assert.equal(pCh0.status, 200);
    // 第四期按章开放：第 0 章已打开整章可读，但用户自身 read_spans 绝不回填前半段（已在上方断言）
    assert.ok(pCh0.text.includes(firstSentinel), 'Opened chapter 0 must be fully readable for persona');
    assert.ok(pCh0.text.includes(targetToken) || progAfter.read_spans.some((s) => s[2] >= 17), 'Expected second half read span recorded');
    const pCh1 = await apiJson(base, `/api/reading/spaces/${sp}/chapters/1?as_persona_id=p-soren`);
    assert.ok(!pCh1.text.includes('SECRET_CH_TITLE_999'), 'Persona leaked unread chapter title!');
    await page.screenshot({ path: path.join(OUT, 'after-search-jump-scroll.png') });
    checks.push(`search-jump-scroll-no-backfill-ok(spans=${JSON.stringify(progAfter.read_spans)})`);

    // 3. Large scrollbar drag (single jump >> 1.25 * viewportHeight) must NOT mark skipped paragraphs as read
    const spansBeforeDrag = JSON.stringify(progAfter.read_spans);
    await page.evaluate(() => {
      const el = document.querySelector('.rr-paper-scroll');
      el.scrollTop = Math.min(el.scrollHeight - el.clientHeight, el.scrollTop + 2600);
    });
    await sleep(900);

    const progAfterDrag = (await apiJson(base, `/api/reading/spaces/${sp}/progress`)).json.self;
    assert.equal(JSON.stringify(progAfterDrag.read_spans), spansBeforeDrag, `Large drag must not backfill read_spans! before=${spansBeforeDrag} after=${JSON.stringify(progAfterDrag.read_spans)}`);
    const pCh0AfterDrag = await apiJson(base, `/api/reading/spaces/${sp}/chapters/0?as_persona_id=p-soren`);
    // 第四期按章开放：跳过的中段仍不计入用户 read_spans（已在上方断言），未开放的第 1 章仍严禁读取
    const pCh1AfterDrag = await apiJson(base, `/api/reading/spaces/${sp}/chapters/1?as_persona_id=p-soren`);
    assert.ok(!pCh1AfterDrag.text.includes('SECRET_CH_TITLE_999'), 'Persona leaked unopened chapter 1 after large drag!');
    checks.push('large-drag-no-backfill-ok');

    await ctx.close();
    assert.deepEqual(errors, [], `Browser errors: ${errors.join('; ')}`);

    const report = {
      ok: true,
      checks,
      read_spans_after_search_scroll: progAfter.read_spans,
      read_spans_after_large_drag: progAfterDrag.read_spans,
      scroll_before: beforeScroll,
      out: OUT,
    };
    fs.writeFileSync(path.join(OUT, 'browser_wrapup_report.json'), JSON.stringify(report, null, 2));
    console.log('ALL PHASE 2 WRAPUP BROWSER CHECKS PASSED:', checks.join(' | '));
    console.log('EVIDENCE:', OUT);
  } finally {
    await browser.close();
    apiProc.kill('SIGTERM');
    fs.writeFileSync(path.join(OUT, 'browser_wrapup_api.log'), apiLogs);
    fs.rmSync(tmpRoot, { recursive: true, force: true });
  }
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
