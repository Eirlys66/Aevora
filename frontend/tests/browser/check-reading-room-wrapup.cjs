// Comprehensive Chromium acceptance covering ALL 8 exit criteria for Train Reading Room Phase 1 wrap-up.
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
const OUT = process.env.AEVORA_QA_OUT || path.join(REPO, 'audit/20261226-reading-phase1-wrapup');
fs.mkdirSync(OUT, { recursive: true });

const tmpRoot = fs.mkdtempSync(path.join(os.tmpdir(), 'aevora-reading-wrapup-'));
const token = 'reading-wrapup-token-2026';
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
      try {
        const r = await apiJson(base, '/api/health');
        if (r.status === 200) { ready = true; break; }
      } catch { /* wait */ }
      await sleep(250);
    }
    assert.ok(ready, `API failed to start:\n${apiLogs}`);

    // Build a 16-chapter book with an oversized paragraph (>1000 chars) + multi-paragraph text + reparse marker
    const chLines = [];
    chLines.push('### 第1章 超长段与跨页测试');
    const longUnit = '窗外的列车🚂缓缓驶过暮色，e\u0301 带着旧纸与松针的味道，远处信号灯在薄雾里闪着温和的黄铜光芒。';
    chLines.push('长段起点：' + longUnit.repeat(24) + '长段终点。');
    chLines.push('第一自然段：他是不是还在等她？站台灯影拉得很长。');
    chLines.push('第二自然段：旧木长椅上留着半杯已经微凉的茶。');
    chLines.push('第三自然段：十天后的雨夜里，这枚黄铜书签仍夹在原处。');
    for (let p = 1; p <= 8; p++) {
      chLines.push(`过渡段${p}：车厢轻轻摇晃，纸页上的字行与灯影一同呼吸着。`);
    }
    for (let c = 2; c <= 16; c++) {
      chLines.push(`### 第${c}章 站台第${c}站`);
      chLines.push(`第${c}章第一段：沿途风雪渐小，列车准点停靠。`);
      chLines.push(`第${c}章第二段：这里藏着关键词第${c}站台。`);
    }
    const bookText = chLines.join('\n');
    const form = new FormData();
    form.append('file', new Blob([bookText], { type: 'text/plain' }), 'wrapup-16ch.txt');
    form.append('chapter_pattern', '^###\\s+.*$');
    const impRes = await fetch(`${base}/api/reading/books/import`, {
      method: 'POST',
      headers: { Authorization: `Bearer ${token}` },
      body: form,
    });
    const impJson = await impRes.json();
    assert.equal(impJson.status, 'created');
    const bookId = impJson.book.id;

    // Invite BOTH personas -> two isolated co-read spaces
    const spA = (await apiJson(base, `/api/reading/books/${bookId}/spaces/invite`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ persona_id: 'p-soren' }),
    })).json.space.id;
    const spB = (await apiJson(base, `/api/reading/books/${bookId}/spaces/invite`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ persona_id: 'p-astar' }),
    })).json.space.id;

    // --- Criterion 1 & 2: Mobile scroll mid-long-paragraph auto-saves char_offset > 0, desktop resumes exact spot ---
    const mCtx = await browser.newContext({ viewport: { width: 390, height: 844 }, hasTouch: true });
    await mCtx.addInitScript((tk) => {
      window.sessionStorage.setItem('aevora_access_token', tk);
      window.localStorage.setItem('aevora_theme', 'light');
    }, token);
    const mPage = await mCtx.newPage();
    mPage.on('pageerror', (e) => errors.push(`mobile: ${e.message}`));

    await mPage.goto(`${base}/#/reading?space=${encodeURIComponent(spA)}&book=${encodeURIComponent(bookId)}`, { waitUntil: 'networkidle' });
    await mPage.locator('[data-para-index="1"]').waitFor({ state: 'visible' });

    // Scroll deep into the middle of the oversized paragraph (para_index = 1)
    await mPage.evaluate(() => {
      const sc = document.querySelector('.rr-paper-scroll');
      sc.scrollTop = 620;
      sc.dispatchEvent(new Event('scroll', { bubbles: true }));
    });
    await sleep(900);
    await mPage.screenshot({ path: path.join(OUT, 'mobile-scroll-mid-para.png') });
    await mPage.getByRole('button', { name: '返回书架' }).click();
    await sleep(400);
    const pAfterScroll = (await apiJson(base, `/api/reading/spaces/${spA}/progress`)).json.self;
    assert.ok(pAfterScroll, 'Scroll progress must be saved');
    assert.equal(pAfterScroll.para_index, 1, `Expected para_index=1, got ${pAfterScroll.para_index}`);
    assert.ok(pAfterScroll.char_offset > 30, `Expected mid-paragraph char_offset > 30, got ${pAfterScroll.char_offset}`);
    // Phase 2 task 1: scroll records exact char-level read_spans up to offset only (never unread tail or later chapters)
    assert.ok(pAfterScroll.read_spans.length === 1 && pAfterScroll.read_spans[0][2] === 1 && pAfterScroll.read_spans[0][3] === pAfterScroll.char_offset);
    checks.push(`C1-mobile-scroll-mid-para-saved (offset=${pAfterScroll.char_offset})`);
    await mCtx.close();

    // --- Desktop resumes exact mid-paragraph offset + tests C2 (resize/2-col/drawer), C3/C4 (jump Ch15 no pre-mark), C6 (fast 5x page turn), C7 (real cross-page + 3-para + overlap highlight) ---
    const dCtx = await browser.newContext({ viewport: { width: 1280, height: 800 } });
    await dCtx.addInitScript((tk) => {
      window.sessionStorage.setItem('aevora_access_token', tk);
      window.localStorage.setItem('aevora_theme', 'light');
    }, token);
    const dPage = await dCtx.newPage();
    dPage.on('pageerror', (e) => errors.push(`desktop: ${e.message}`));

    await dPage.goto(`${base}/#/reading?space=${encodeURIComponent(spA)}&book=${encodeURIComponent(bookId)}`, { waitUntil: 'networkidle' });
    await dPage.locator('[data-para-index="1"]').waitFor({ state: 'visible' });
    await sleep(300);
    const desktopScrollTop = await dPage.evaluate(() => document.querySelector('.rr-paper-scroll').scrollTop);
    assert.ok(desktopScrollTop > 120, `Desktop must restore scrolled position inside long para, got scrollTop=${desktopScrollTop}`);
    checks.push(`C1-desktop-restored-scrollTop=${Math.round(desktopScrollTop)}`);

    // C3 & C4: Jump to Chapter 15 via TOC -> chapters 1..14 MUST stay unread!
    await dPage.getByRole('button', { name: '目录' }).click();
    await dPage.locator('.rr-side-panel .rr-list-item', { hasText: '第15章' }).click();
    await sleep(350);
    const progCh15 = (await apiJson(base, `/api/reading/spaces/${spA}/progress`)).json.self;
    assert.equal(progCh15.chapter_index, 14);
    assert.deepEqual(progCh15.read_ranges, pAfterScroll.read_ranges, 'Jumping to Ch15 must NOT expand read_ranges past actually scrolled Ch1 prefix');
    checks.push('C3-C4-jump-ch15-zero-premark-ok');

    // Back to Chapter 1, enable paged mode + 2 columns + Ember theme + font size 24
    await dPage.locator('.rr-side-panel .rr-list-item', { hasText: '第1章' }).click();
    await sleep(250);
    await dPage.getByRole('button', { name: 'Aa' }).click();
    await dPage.locator('.rr-side-panel button', { hasText: '翻页' }).click();
    await dPage.locator('.rr-side-panel button', { hasText: '双页' }).click();
    await dPage.locator('.rr-side-panel button', { hasText: '余烬' }).click();
    await dPage.locator('.rr-side-panel input[type="range"]').first().fill('24');
    await sleep(300);
    await dPage.getByRole('button', { name: '收起侧栏' }).click();
    const totalPagesText = await dPage.locator('.rr-reader-footer span').textContent();
    assert.ok(totalPagesText.includes('/'), `Expected paged indicator, got ${totalPagesText}`);
    checks.push(`C2-reflow-paged-ember-2col (${totalPagesText.trim()})`);

    // C7a: Cross-page highlight via "跨页续选" button
    await dPage.evaluate(() => {
      const paras = Array.from(document.querySelectorAll('[data-para-index]'));
      const last = paras[paras.length - 1];
      const textNode = last.querySelector('span')?.firstChild;
      const range = document.createRange();
      const s = Math.max(0, textNode.textContent.length - 8);
      range.setStart(textNode, s);
      range.setEnd(textNode, textNode.textContent.length);
      const sel = window.getSelection();
      sel.removeAllRanges();
      sel.addRange(range);
      last.dispatchEvent(new MouseEvent('mouseup', { bubbles: true }));
    });
    await dPage.locator('.rr-selection-bar').waitFor({ state: 'visible' });
    await dPage.getByRole('button', { name: '跨页续选' }).click();
    await dPage.waitForSelector('text=已固定跨页划线起点');
    await sleep(200);
    // Select end on next page
    await dPage.evaluate(() => {
      const first = document.querySelector('[data-para-index]');
      const textNode = first.querySelector('span')?.firstChild;
      const range = document.createRange();
      range.setStart(textNode, 0);
      range.setEnd(textNode, Math.min(12, textNode.textContent.length));
      const sel = window.getSelection();
      sel.removeAllRanges();
      sel.addRange(range);
      first.dispatchEvent(new MouseEvent('mouseup', { bubbles: true }));
    });
    await dPage.locator('.rr-selection-bar').waitFor({ state: 'visible' });
    await dPage.locator('.rr-selection-bar button.is-primary', { hasText: '保存' }).click();
    await sleep(300);
    const hlList = (await apiJson(base, `/api/reading/spaces/${spA}/highlights`)).json.highlights;
    assert.ok(hlList.length === 1, 'Expected cross-page highlight saved');
    await dPage.screenshot({ path: path.join(OUT, 'desktop-cross-page-highlight.png') });
    checks.push('C7a-cross-page-highlight-ok');

    // C6: Rapid 5x "下一页" clicks preserve final page without losing updates or 409 error
    const startPageFooter = await dPage.locator('.rr-reader-footer span').textContent();
    for (let i = 0; i < 5; i++) {
      await dPage.locator('.rr-reader-footer button', { hasText: '下一页' }).click();
    }
    await sleep(800);
    const endPageFooter = await dPage.locator('.rr-reader-footer span').textContent();
    assert.notEqual(endPageFooter, startPageFooter);
    const rapidProg = (await apiJson(base, `/api/reading/spaces/${spA}/progress`)).json.self;
    assert.ok(rapidProg.read_ranges.length >= 1, 'Leaving pages should record actual read ranges');
    checks.push(`C6-rapid-5x-turn-ok (${endPageFooter.trim()})`);

    // Verify conflict banner is NOT shown on rapid self-turns
    assert.equal(await dPage.locator('text=其他设备已更新阅读位置').count(), 0);

    // C7b: Seed overlapping persona highlight in DB & verify overlap rendering
    const seedHlCode = `
from contextlib import closing
from pathlib import Path
from app.clock import utcnow_iso
from app.db import connect
from app.services.reading_anchors import quote_digest
db = Path(${JSON.stringify(dbPath)})
now = utcnow_iso()
with closing(connect(db)) as c:
    h = c.execute("SELECT * FROM reading_highlights WHERE space_id=?", (${JSON.stringify(spA)},)).fetchone()
    c.execute(
        "INSERT INTO reading_highlights (id, space_id, book_id, version_id, round_number, author_kind, author_id, style, color_key, is_excerpt, visibility, chapter_index, start_para_index, start_char_offset, end_para_index, end_char_offset, quote_text, quote_sha256, note_text, anchor_status, created_at, updated_at) "
        "VALUES ('hl-persona-ov', ?, ?, ?, 1, 'persona', 'p-soren', 'underline', 'sage', 1, 'space', ?, ?, ?, ?, ?, ?, ?, '重叠批注', 'exact', ?, ?)",
        (h['space_id'], h['book_id'], h['version_id'], h['chapter_index'], h['start_para_index'], h['start_char_offset'], h['end_para_index'], h['end_char_offset'], h['quote_text'], quote_digest(h['quote_text']), now, now),
    )
    c.commit()
`;
    const seed = spawn(PYTHON, ['-c', seedHlCode], { cwd: BACKEND, env: { ...process.env, PYTHONPATH: BACKEND } });
    await new Promise((resolve, reject) => seed.on('exit', (c) => c === 0 ? resolve() : reject(new Error('seed failed'))));

    // Jump back to highlight & verify overlap class rendered
    await dPage.getByRole('button', { name: '批注' }).click();
    await dPage.locator('.rr-side-panel button', { hasText: '定位原句' }).first().click();
    await sleep(300);
    const hasOverlap = await dPage.locator('.rr-hl.is-overlap').count();
    assert.ok(hasOverlap >= 1, 'Overlapping user + persona highlight must render .is-overlap');
    await dPage.screenshot({ path: path.join(OUT, 'desktop-overlap-ember.png') });
    checks.push(`C7b-overlap-highlight-ok (spans=${hasOverlap})`);

    // C5: Reparse with chapter_pattern removing ### splits (collapsing into 1 chapter) -> verify highlight & progress stay valid!
    const reparseRes = await apiJson(base, `/api/reading/books/${bookId}/reparse`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ chapter_pattern: '^NOMATCH_CHAPTER_PATTERN$' }),
    });
    assert.equal(reparseRes.status, 200);
    assert.ok(reparseRes.json.progress_relocation.exact + reparseRes.json.progress_relocation.relocated >= 1);
    const hlAfterReparse = (await apiJson(base, `/api/reading/spaces/${spA}/highlights`)).json.highlights;
    assert.ok(hlAfterReparse.every((h) => h.anchor_status === 'exact' || h.anchor_status === 'relocated'));
    checks.push('C5-reparse-progress-and-highlights-aligned');

    // C8: Dual-persona full isolation matrix (excerpts, search, chapters, progress)
    assert.equal((await apiJson(base, `/api/reading/excerpts?as_persona_id=p-astar`)).json.excerpts.length, 0);
    assert.equal((await apiJson(base, `/api/reading/excerpts?space_id=${spA}&as_persona_id=p-astar`)).status, 403);
    assert.equal((await apiJson(base, `/api/reading/spaces/${spA}/search?q=站台&as_persona_id=p-astar`)).status, 403);
    assert.equal((await apiJson(base, `/api/reading/spaces/${spA}/chapters/0?as_persona_id=p-astar`)).status, 403);
    assert.equal((await apiJson(base, `/api/reading/spaces/${spB}/chapters/0?as_persona_id=p-astar`)).status, 200);
    checks.push('C8-dual-persona-isolation-matrix-ok');

    await dCtx.close();
    assert.deepEqual(errors, [], `Browser errors: ${errors.join('; ')}`);

    fs.writeFileSync(path.join(OUT, 'report.json'), JSON.stringify({ ok: true, checks, out: OUT }, null, 2));
    console.log('ALL 8 WRAP-UP ACCEPTANCE CHECKS PASSED:', checks.join(' | '));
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
