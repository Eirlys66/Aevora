// Isolated Chromium acceptance for Phase A1 (批注体验优化 A1: 选得准，看得清)
// Covers all 12 acceptance items on desktop 1280x860 and simulated mobile 390x844
// across Light (parchment), Dark (pine), and Ember (余烬) themes.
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
const OUT = process.env.AEVORA_QA_OUT || path.join(REPO, 'audit/20261230-reading-a1-annotation');
fs.mkdirSync(OUT, { recursive: true });

const tmpRoot = fs.mkdtempSync(path.join(os.tmpdir(), 'aevora-reading-a1-'));
const token = 'reading-a1-token-2026';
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

function runPy(code) {
  return new Promise((resolve, reject) => {
    let out = '', err = '';
    const p = spawn(PYTHON, ['-c', code], { cwd: BACKEND, env: { ...process.env, PYTHONPATH: BACKEND } });
    p.stdout.on('data', (d) => out += d);
    p.stderr.on('data', (d) => err += d);
    p.on('exit', (c) => c === 0 ? resolve(out.trim()) : reject(new Error(`py failed (${c}): ${err}\n${out}`)));
  });
}

async function selectInPara(page, paraSelector, startOff, endOff, trigger = 'mouseup') {
  await page.evaluate(({ sel, s, e, trig }) => {
    const para = document.querySelector(sel);
    if (!para) throw new Error(`Paragraph not found: ${sel}`);
    const walker = document.createTreeWalker(para, NodeFilter.SHOW_TEXT);
    const nodes = [];
    let n;
    while ((n = walker.nextNode())) {
      if (n.parentElement && n.parentElement.closest('.rr-partner-marker')) continue;
      nodes.push(n);
    }
    function locate(off) {
      let rem = off;
      for (const node of nodes) {
        const len = node.textContent.length;
        if (rem <= len) return { node, off: rem };
        rem -= len;
      }
      const last = nodes[nodes.length - 1];
      return { node: last, off: last.textContent.length };
    }
    const a = locate(s);
    const b = locate(e);
    const range = document.createRange();
    range.setStart(a.node, a.off);
    range.setEnd(b.node, b.off);
    const ws = window.getSelection();
    ws.removeAllRanges();
    ws.addRange(range);
    if (trig === 'mouseup') {
      para.dispatchEvent(new MouseEvent('mouseup', { bubbles: true }));
    } else if (trig === 'selectionchange') {
      document.dispatchEvent(new Event('selectionchange'));
    }
  }, { sel: paraSelector, s: startOff, e: endOff, trig: trigger });
}

async function selectAcrossParas(page, startSel, startOff, endSel, endOff) {
  await page.evaluate(({ s1, o1, s2, o2 }) => {
    function locate(paraSel, off) {
      const para = document.querySelector(paraSel);
      const walker = document.createTreeWalker(para, NodeFilter.SHOW_TEXT);
      let rem = off, n;
      while ((n = walker.nextNode())) {
        if (n.parentElement && n.parentElement.closest('.rr-partner-marker')) continue;
        if (rem <= n.textContent.length) return { node: n, off: rem, para };
        rem -= n.textContent.length;
      }
      throw new Error(`Offset out of range in ${paraSel}`);
    }
    const a = locate(s1, o1);
    const b = locate(s2, o2);
    const range = document.createRange();
    range.setStart(a.node, a.off);
    range.setEnd(b.node, b.off);
    const ws = window.getSelection();
    ws.removeAllRanges();
    ws.addRange(range);
    b.para.dispatchEvent(new MouseEvent('mouseup', { bubbles: true }));
  }, { s1: startSel, o1: startOff, s2: endSel, o2: endOff });
}

async function getCharCenter(page, paraSelector, charOffset) {
  return page.evaluate(({ sel, off }) => {
    const para = document.querySelector(sel);
    if (!para) throw new Error(`Paragraph not found: ${sel}`);
    const walker = document.createTreeWalker(para, NodeFilter.SHOW_TEXT);
    let rem = off, n;
    while ((n = walker.nextNode())) {
      if (n.parentElement && n.parentElement.closest('.rr-partner-marker')) continue;
      const len = n.textContent.length;
      if (rem < len) {
        const range = document.createRange();
        range.setStart(n, rem);
        range.setEnd(n, rem + 1);
        const r = range.getBoundingClientRect();
        return { x: r.left + r.width / 2, y: r.top + r.height / 2, ch: n.textContent[rem] };
      }
      rem -= len;
    }
    throw new Error(`Offset ${off} out of range in ${sel}`);
  }, { sel: paraSelector, off: charOffset });
}

async function getHighlightCount(base, spaceId) {
  const res = await apiJson(base, `/api/reading/spaces/${spaceId}/highlights`);
  assert.equal(res.status, 200);
  return (res.json.highlights || []).length;
}

(async () => {
  const port = await getFreePort();
  const base = `http://127.0.0.1:${port}`;
  const dbPath = path.join(tmpRoot, 'aevora.db');
  const readingDir = path.join(tmpRoot, 'reading');
  fs.mkdirSync(readingDir, { recursive: true });

  await runPy(`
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
`);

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
    assert.ok(ready, `API failed to start:\n${apiLogs}`);

    const bookText = [
      '第一章 夜行列车',
      '',
      '汽笛在雾色深处响过一遍，月台上的暖灯把木质长椅照得发亮。列车慢慢驶出站台，车窗外是连绵起伏的远山与细碎星光，车厢里安静得能听见纸页翻动的声音。',
      '',
      '第二段接着讲窗边的茶杯。杯口升起淡淡的热气，在黄铜台灯下弯成一道柔软的弧线，让人忍不住想在这里停笔，记下这一个安宁而清澈的夜晚。',
      '',
      '第三段用来验证正常滚动、长引用折叠以及跨段和跨页续选。' + '夜色穿过玻璃轻轻落在书页边缘，'.repeat(65),
    ].join('\n');

    const imp = new FormData();
    imp.append('title', '夜行列车随笔');
    imp.append('author', '林晚');
    imp.append('file', new Blob([bookText], { type: 'text/plain' }), 'night-train.txt');
    const b = (await apiJson(base, '/api/reading/books/import', { method: 'POST', body: imp })).json.book;
    const sp = (await apiJson(base, `/api/reading/books/${b.id}/spaces/invite`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ persona_id: 'p-soren', boundary_mode: 'accompany' }),
    })).json.space.id;

    // 1. Desktop 1280x860
    const ctx = await browser.newContext({ viewport: { width: 1280, height: 860 } });
    await ctx.addInitScript((tk) => {
      window.sessionStorage.setItem('aevora_access_token', tk);
      window.localStorage.setItem('aevora_theme', 'light');
    }, token);
    const page = await ctx.newPage();
    page.on('pageerror', (e) => errors.push(`pageerror: ${e.message}`));
    page.on('console', (m) => { if (m.type() === 'error') errors.push(`console.error: ${m.text()}`); });

    await page.goto(`${base}/#/reading?space=${sp}&book=${b.id}`, { waitUntil: 'networkidle' });
    await page.locator('.rr-para').nth(1).waitFor({ state: 'visible' });

    // Check 1: 普通阅读直接选文 + 预览 + 字数与引用
    assert.equal(await getHighlightCount(base, sp), 0);
    await selectInPara(page, '.rr-para:nth-of-type(2)', 0, 20);
    await page.locator('.rr-selection-bar').waitFor({ state: 'visible' });
    await page.locator('[data-preview="true"]').first().waitFor({ state: 'visible' });
    assert.ok((await page.locator('.rr-selection-count').innerText()).includes('已选 20 字'));
    checks.push('1. normal reading direct selection + live preview + char count ok');

    // Check 7: 取消恢复原文，数据库无写入
    await page.getByRole('button', { name: '取消', exact: true }).click();
    assert.equal(await page.locator('[data-preview="true"]').count(), 0);
    assert.equal(await page.locator('.rr-selection-bar').count(), 0);
    assert.equal(await getHighlightCount(base, sp), 0);
    checks.push('7. cancel restores clean body text with zero DB writes ok');

    // Check 2: 手动进入和退出批注模式
    const penBtn = page.getByRole('button', { name: '划线', exact: true });
    assert.equal(await penBtn.getAttribute('aria-pressed'), 'false');
    await penBtn.click();
    assert.equal(await penBtn.getAttribute('aria-pressed'), 'true');
    await page.locator('.rr-annotate-banner').waitFor({ state: 'visible' });
    const cursorVal = await page.locator('.rr-paper-scroll.is-annotating .rr-paper-content').evaluate((el) => getComputedStyle(el).cursor);
    assert.equal(cursorVal, 'text', `Expected cursor: text in annotation mode, got ${cursorVal}`);
    await page.screenshot({ path: path.join(OUT, 'a1-desktop-annotate-mode.png'), fullPage: false });
    checks.push('2. enter annotation mode + persistent banner + cursor:text ok');

    // Check 4 & 5 & 6: 切换三种线型/颜色、输入框获焦选区仍可见、调整选区保留已输入批注
    await selectInPara(page, '.rr-para:nth-of-type(2)', 0, 22);
    await page.locator('.rr-selection-bar').waitFor({ state: 'visible' });
    await page.getByRole('button', { name: '写批注', exact: true }).click();
    const ta = page.locator('.rr-selection-bar textarea');
    await ta.click();
    await ta.fill('这一句写得很安静，不要因为调整选区而丢掉。');
    // 确认输入框获焦、原生 selection 折叠后正文预览仍存在
    assert.ok(await page.locator('[data-preview="true"]').count() >= 1, 'Preview vanished after textarea focus!');
    await page.screenshot({ path: path.join(OUT, 'a1-desktop-preview-highlight.png'), fullPage: false });

    // 切换下划线 + 松青
    await page.getByRole('button', { name: /下划线/ }).click();
    await page.getByRole('button', { name: '颜色 松青' }).click();
    assert.equal(await page.getByRole('button', { name: /下划线/ }).getAttribute('aria-pressed'), 'true');
    assert.equal(await page.getByRole('button', { name: '颜色 松青' }).getAttribute('aria-pressed'), 'true');
    assert.equal(await page.locator('[data-preview="true"]').first().getAttribute('data-preview-style'), 'underline');
    assert.equal(await page.locator('[data-preview="true"]').first().getAttribute('data-preview-color'), 'sage');
    await page.screenshot({ path: path.join(OUT, 'a1-desktop-preview-underline.png'), fullPage: false });

    // 切换波浪线 + 陶红
    await page.getByRole('button', { name: /波浪线/ }).click();
    await page.getByRole('button', { name: '颜色 陶红' }).click();
    assert.equal(await page.locator('[data-preview="true"]').first().getAttribute('data-preview-style'), 'wavy');
    assert.equal(await page.locator('[data-preview="true"]').first().getAttribute('data-preview-color'), 'clay');
    assert.equal(await getHighlightCount(base, sp), 0, 'Preview must not write to DB!');
    await page.screenshot({ path: path.join(OUT, 'a1-desktop-preview-wavy.png'), fullPage: false });
    checks.push('4&5. live line-style/color preview + textarea focus keeps preview + zero DB write ok');

    // Check 6: 模拟手柄调整选区 (selectionchange)，确认字数更新且批注不丢失
    await selectInPara(page, '.rr-para:nth-of-type(2)', 0, 30, 'selectionchange');
    await sleep(220);
    assert.ok((await page.locator('.rr-selection-count').innerText()).includes('已选 30 字'));
    assert.equal(await ta.inputValue(), '这一句写得很安静，不要因为调整选区而丢掉。', 'Note was cleared on selection adjust!');
    checks.push('6. adjusting selection updates quote/count while preserving typed note ok');

    // Check 3 & 8: 连续保存两条，验证仍在批注模式；刷新验证样式和位置持久化
    await page.locator('.rr-selection-bar button.is-primary', { hasText: '保存' }).click();
    await sleep(250);
    assert.equal(await penBtn.getAttribute('aria-pressed'), 'true', 'Should remain in annotation mode after saving');
    assert.equal(await getHighlightCount(base, sp), 1);

    // 跨段连续第二条
    await selectAcrossParas(page, '.rr-para:nth-of-type(3)', 4, '.rr-para:nth-of-type(4)', 14);
    await page.locator('.rr-selection-bar').waitFor({ state: 'visible' });
    await page.getByRole('button', { name: /高亮/ }).click();
    await page.getByRole('button', { name: '颜色 雾蓝' }).click();
    await page.locator('.rr-selection-bar button.is-primary', { hasText: '保存' }).click();
    await sleep(250);
    assert.equal(await getHighlightCount(base, sp), 2);

    // 退出批注模式
    await page.locator('.rr-annotate-done').click();
    assert.equal(await penBtn.getAttribute('aria-pressed'), 'false');
    assert.equal(await page.locator('.rr-annotate-banner').count(), 0);
    checks.push('3&9a. continuous multi-highlight + cross-paragraph + exit annotation mode ok');

    // 刷新后核对样式和位置
    await page.reload({ waitUntil: 'networkidle' });
    await page.locator('.rr-hl.style-wavy').first().waitFor({ state: 'visible' });
    assert.ok((await page.locator('.rr-hl.style-wavy').count()) >= 1);
    checks.push('8. saved wavy highlight persists accurately after reload ok');

    // Check 10: 点击已有划线查看讨论抽屉
    await page.locator('.rr-hl.style-wavy').first().click();
    await page.getByRole('dialog', { name: /划线与讨论/ }).waitFor({ state: 'visible' });
    await page.getByText('这一句写得很安静，不要因为调整选区而丢掉。').waitFor({ state: 'visible' });
    await page.getByRole('button', { name: '收起侧栏' }).click();
    checks.push('10. clicking existing highlight opens discussion drawer ok');

    // Check 9b & 11: 长引用展开/收起 + 翻页模式批注禁用点击翻页热区 + 跨页续选
    await selectInPara(page, '.rr-para:nth-of-type(4)', 0, 95);
    await page.locator('.rr-selection-bar').waitFor({ state: 'visible' });
    await page.getByRole('button', { name: '查看全文' }).click();
    assert.equal(await page.getByRole('button', { name: '收起' }).getAttribute('aria-expanded'), 'true');
    await page.getByRole('button', { name: '取消', exact: true }).click();

    // 切到深色 pine 主题截图
    await apiJson(base, `/api/reading/preferences/${b.id}`, {
      method: 'PUT', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ theme_key: 'pine' }),
    });
    await page.reload({ waitUntil: 'networkidle' });
    await page.locator('.rr-para').nth(1).waitFor({ state: 'visible' });
    await selectInPara(page, '.rr-para:nth-of-type(2)', 32, 54);
    await page.locator('.rr-selection-bar').waitFor({ state: 'visible' });
    await page.getByRole('button', { name: /高亮/ }).click();
    await page.getByRole('button', { name: '颜色 黄铜' }).click();
    await page.screenshot({ path: path.join(OUT, 'a1-dark-pine-preview.png'), fullPage: false });
    await page.getByRole('button', { name: '取消', exact: true }).click();

    // Check 13 (复审问题 1): 真实 Playwright 鼠标连续拖选 + 中途停顿 350ms + 继续拖动 + 松开
    const p2Text = await page.locator('.rr-para:nth-of-type(2)').innerText();
    assert.ok(p2Text.length >= 60, `Expected long paragraph for real mouse drag test, got ${p2Text.length}`);
    const ptStart = await getCharCenter(page, '.rr-para:nth-of-type(2)', 3);
    const ptMid = await getCharCenter(page, '.rr-para:nth-of-type(2)', 11);
    const ptEnd = await getCharCenter(page, '.rr-para:nth-of-type(2)', 19);
    await page.mouse.move(ptStart.x, ptStart.y);
    await page.mouse.down();
    await page.mouse.move(ptMid.x, ptMid.y, { steps: 6 });
    await sleep(350);
    // 拖动尚未松开期间不得提前切分正文节点渲染预览
    assert.equal(await page.locator('[data-preview="true"]').count(), 0, 'Must NOT rebuild body DOM preview mid-drag!');
    await page.mouse.move(ptEnd.x, ptEnd.y, { steps: 6 });
    await page.mouse.up();
    await page.locator('.rr-selection-bar').waitFor({ state: 'visible' });
    await page.locator('[data-preview="true"]').first().waitFor({ state: 'visible' });
    const dragCountText = await page.locator('.rr-selection-count').innerText();
    const dragMatch = dragCountText.match(/已选\s*(\d+)\s*字/);
    assert.ok(dragMatch, `Unexpected selection count text: ${dragCountText}`);
    const dragLen = Number(dragMatch[1]);
    assert.ok(dragLen >= 13 && dragLen <= 19, `Real mouse drag with pause produced wrong length ${dragLen} (expected ~16, paragraph len=${p2Text.length})`);
    await page.getByRole('button', { name: '取消', exact: true }).click();
    checks.push(`real-mouse-drag-with-350ms-pause ok (selected=${dragLen} chars vs para=${p2Text.length})`);

    // 切到余烬 ember 主题 + 翻页模式验证 tap-zone 在批注模式下不拦截
    await apiJson(base, `/api/reading/preferences/${b.id}`, {
      method: 'PUT', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ theme_key: 'ember', layout_mode: 'paged', page_columns: 1 }),
    });
    await page.reload({ waitUntil: 'networkidle' });
    await page.locator('.rr-para').nth(1).waitFor({ state: 'visible' });
    assert.equal(await page.locator('.rr-tap-zone').count(), 2, 'Tap zones should exist in normal paged mode');
    await page.getByRole('button', { name: '划线', exact: true }).click();
    assert.equal(await page.locator('.rr-tap-zone').count(), 0, 'Tap zones must be hidden in annotation mode');
    await selectInPara(page, '.rr-para:nth-of-type(2)', 32, 54);
    await page.locator('.rr-selection-bar').waitFor({ state: 'visible' });
    await page.getByRole('button', { name: /波浪线/ }).click();
    await page.getByRole('button', { name: '颜色 陶红' }).click();
    await page.screenshot({ path: path.join(OUT, 'a1-ember-preview.png'), fullPage: false });
    await page.getByRole('button', { name: '取消', exact: true }).click();
    await page.locator('.rr-annotate-done').click();
    assert.equal(await page.locator('.rr-tap-zone').count(), 2, 'Tap zones restore after exiting annotation mode');

    // Check 14 (复审问题 2): 取消跨页续选清空旧批注；正常跨页续选保留输入
    await selectInPara(page, '.rr-para:nth-of-type(2)', 0, 12);
    await page.locator('.rr-selection-bar').waitFor({ state: 'visible' });
    await page.getByRole('button', { name: '写批注', exact: true }).click();
    await page.locator('.rr-selection-bar textarea').fill('已取消的旧跨页批注');
    await page.getByRole('button', { name: '跨页续选' }).click();
    await page.waitForSelector('text=已固定跨页划线起点');
    await page.getByRole('button', { name: '取消续选' }).click();
    await selectInPara(page, '.rr-para', 0, 10);
    await page.locator('.rr-selection-bar').waitFor({ state: 'visible' });
    await page.getByRole('button', { name: '写批注', exact: true }).click();
    assert.equal(await page.locator('.rr-selection-bar textarea').inputValue(), '', 'Cancelled cross-page draft leaked into new selection!');
    // 正常跨页续选：翻回第 1 页再点「跨页续选」到第 2 页完成，确认批注文字保留
    await page.getByRole('button', { name: '取消', exact: true }).click();
    await page.getByRole('button', { name: '上一页' }).first().click();
    await page.locator('.rr-para').nth(1).waitFor({ state: 'visible' });
    await selectInPara(page, '.rr-para:nth-of-type(2)', 0, 12);
    await page.locator('.rr-selection-bar').waitFor({ state: 'visible' });
    await page.getByRole('button', { name: '写批注', exact: true }).click();
    await page.locator('.rr-selection-bar textarea').fill('正常跨页保留批注');
    await page.getByRole('button', { name: '跨页续选' }).click();
    await page.waitForSelector('text=已固定跨页划线起点');
    await page.locator('.rr-para').first().waitFor({ state: 'visible' });
    await selectInPara(page, '.rr-para', 0, 12);
    await page.locator('.rr-selection-bar').waitFor({ state: 'visible' });
    if ((await page.locator('.rr-selection-bar textarea').count()) === 0) {
      await page.getByRole('button', { name: /写批注/ }).click();
    }
    assert.equal(await page.locator('.rr-selection-bar textarea').inputValue(), '正常跨页保留批注', 'Normal cross-page continuation lost typed note!');
    await page.getByRole('button', { name: '取消', exact: true }).click();
    checks.push('cross-page cancel clears draft & normal continuation preserves note ok');
    checks.push('11&12. long quote expand + pine/ember previews + paged tap-zone guard ok');

    // 恢复浅色，测试模拟手机 390x844
    await apiJson(base, `/api/reading/preferences/${b.id}`, {
      method: 'PUT', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ theme_key: 'parchment', layout_mode: 'scroll' }),
    });
    const mCtx = await browser.newContext({ viewport: { width: 390, height: 844 }, hasTouch: true });
    await mCtx.addInitScript((tk) => {
      window.sessionStorage.setItem('aevora_access_token', tk);
      window.localStorage.setItem('aevora_theme', 'light');
    }, token);
    const mPage = await mCtx.newPage();
    mPage.on('pageerror', (e) => errors.push(`mobile pageerror: ${e.message}`));
    mPage.on('console', (m) => { if (m.type() === 'error') errors.push(`mobile console.error: ${m.text()}`); });
    await mPage.goto(`${base}/#/reading?space=${sp}&book=${b.id}`, { waitUntil: 'networkidle' });
    await mPage.locator('.rr-para').nth(1).waitFor({ state: 'visible' });
    await mPage.getByRole('button', { name: '划线', exact: true }).click();
    await selectInPara(mPage, '.rr-para:nth-of-type(2)', 32, 54);
    await mPage.locator('.rr-selection-bar').waitFor({ state: 'visible' });
    await mPage.getByRole('button', { name: /下划线/ }).click();
    await mPage.getByRole('button', { name: '颜色 黄铜' }).click();
    await sleep(200);
    const diff = await mPage.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
    assert.ok(diff <= 2, `Mobile 390px overflow: ${diff}px`);
    await mPage.screenshot({ path: path.join(OUT, 'a1-mobile-390-preview.png'), fullPage: false });
    checks.push(`simulated mobile 390x844 layout & no-overflow ok (diff=${diff}px)`);

    assert.deepEqual(errors, [], `Browser errors:\n${errors.join('\n')}`);
    console.log(JSON.stringify({ ok: true, checks, outDir: OUT }, null, 2));
  } finally {
    await browser.close();
    apiProc.kill('SIGTERM');
    await sleep(300);
    fs.rmSync(tmpRoot, { recursive: true, force: true });
  }
})().catch((e) => {
  console.error(e);
  process.exit(1);
});
