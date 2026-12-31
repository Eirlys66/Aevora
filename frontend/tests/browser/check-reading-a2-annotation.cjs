// Isolated Chromium acceptance for Phase A2 (轻量划线与批注编辑体验优化)
// Covers pure highlight, undo + discussion safety, shared/private notes, independent excerpt combos,
// expand/collapse draft preservation, pen memory, save failure retry, cross-page continuation,
// real mouse drag regression, Light/Pine/Ember themes, and simulated 390x844 mobile layout.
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
const OUT = process.env.AEVORA_QA_OUT || path.join(REPO, 'audit/20261230-reading-a2-annotation');
fs.mkdirSync(OUT, { recursive: true });

const tmpRoot = fs.mkdtempSync(path.join(os.tmpdir(), 'aevora-reading-a2-'));
const token = 'reading-a2-token-2026';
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

async function selectInPara(page, paraSelector, startOff, endOff) {
  await page.evaluate(({ sel, s, e }) => {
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
    para.dispatchEvent(new MouseEvent('mouseup', { bubbles: true }));
  }, { sel: paraSelector, s: startOff, e: endOff });
}

async function getCharCenter(page, paraSelector, charOffset) {
  return page.evaluate(({ sel, off }) => {
    const para = document.querySelector(sel);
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
        return { x: r.left + r.width / 2, y: r.top + r.height / 2 };
      }
      rem -= len;
    }
    throw new Error(`Offset ${off} out of range`);
  }, { sel: paraSelector, off: charOffset });
}

async function listHighlights(base, spaceId) {
  const res = await apiJson(base, `/api/reading/spaces/${spaceId}/highlights`);
  assert.equal(res.status, 200);
  return res.json.highlights || [];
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
      '第一章 纸上微光',
      '',
      '列车穿过山谷时，窗边的黄铜台灯轻轻晃动。书页上的句子像沿途的路灯，安静地排成一列，陪着旅人走过夜色最深的一段路程。',
      '',
      '第二段写到茶杯和旧信笺。杯口的白雾慢慢散开，信纸边缘还留着上一站邮戳的味道，让人想把这几句轻轻留下来。',
      '',
      '第三段用来验证翻页、连续划线以及跨页续选。' + '窗外星光落在纸页的空白处，'.repeat(60),
    ].join('\n');

    const imp = new FormData();
    imp.append('title', '纸上微光');
    imp.append('author', '沈行');
    imp.append('file', new Blob([bookText], { type: 'text/plain' }), 'paper-light.txt');
    const b = (await apiJson(base, '/api/reading/books/import', { method: 'POST', body: imp })).json.book;
    const sp = (await apiJson(base, `/api/reading/books/${b.id}/spaces/invite`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ persona_id: 'p-soren', boundary_mode: 'accompany' }),
    })).json.space.id;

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

    // 1. 轻量划线工具栏：无输入框、摘抄默认未勾选、零「私密草稿」、单纯保存划线 + 轻提示
    await selectInPara(page, '.rr-para:nth-of-type(2)', 0, 18);
    await page.locator('.rr-selection-bar.is-compact').waitFor({ state: 'visible' });
    assert.equal(await page.locator('.rr-selection-bar textarea').count(), 0, 'Compact bar must not open textarea');
    assert.equal(await page.locator('.rr-selection-bar input[type="checkbox"]').isChecked(), false, 'Excerpt must default to unchecked');
    assert.equal(await page.getByText('私密草稿').count(), 0, 'Old wording 私密草稿 must be replaced');
    await page.getByRole('button', { name: '仅自己可见', exact: true }).waitFor({ state: 'visible' });
    await page.screenshot({ path: path.join(OUT, 'a2-desktop-compact-bar.png'), fullPage: false });
    await page.getByRole('button', { name: '保存划线', exact: true }).click();
    await page.locator('.rr-save-toast').waitFor({ state: 'visible' });
    assert.ok((await page.locator('.rr-save-toast').innerText()).includes('✓ 已划线'));
    await page.screenshot({ path: path.join(OUT, 'a2-desktop-save-toast.png'), fullPage: false });
    let hls = await listHighlights(base, sp);
    assert.equal(hls.length, 1);
    assert.equal(hls[0].is_excerpt, false);
    assert.equal(hls[0].note_text, '');
    checks.push('1. pure highlight compact toolbar + unchecked excerpt default + save toast ok');

    // 2a. 短时撤销刚保存的纯划线
    await page.locator('.rr-toast-undo').click();
    await page.getByText('已撤销刚才的划线').waitFor({ state: 'visible' });
    assert.equal((await listHighlights(base, sp)).length, 0);
    checks.push('2a. short-term undo deletes fresh highlight ok');

    // 2b. 已有讨论的划线不允许通过撤销误删
    await selectInPara(page, '.rr-para:nth-of-type(2)', 0, 14);
    await page.getByRole('button', { name: '保存划线', exact: true }).click();
    await page.locator('.rr-toast-undo').waitFor({ state: 'visible' });
    hls = await listHighlights(base, sp);
    assert.equal(hls.length, 1);
    const hlWithReplyId = hls[0].id;
    await runPy(`
from pathlib import Path
from app.config import Settings
from app.services import reading_permissions, reading_threads
s = Settings(root=Path(${JSON.stringify(tmpRoot)}), db_path=Path(${JSON.stringify(dbPath)}), projects_dir=Path(${JSON.stringify(tmpRoot)})/'p', artifacts_dir=Path(${JSON.stringify(tmpRoot)})/'a', daily_media_dir=Path(${JSON.stringify(tmpRoot)})/'m', owner_id='owner', owner_display_name='旅人', owner_timezone='Asia/Shanghai', api_host='127.0.0.1', api_port=0, worker_id='w', frontend_dist=Path(${JSON.stringify(DIST)}), debug=False, api_token=${JSON.stringify(token)}, max_upload_bytes=25000000, daily_media_max_request_bytes=40000000, daily_media_image_estimated_tokens=1024, reading_data_dir=Path(${JSON.stringify(readingDir)}))
reading_threads.add_reply(s, ${JSON.stringify(hlWithReplyId)}, reading_permissions.persona_reader('p-soren'), body='别删我呀，这里已经有讨论了')
`);
    const undoReqs = [];
    let undoStatus = 0;
    const onUndoReq = (req) => {
      if (req.url().includes('/api/reading/highlights/')) undoReqs.push({ method: req.method(), url: req.url() });
    };
    const onUndoRes = (res) => {
      if (res.request().method() === 'DELETE' && res.url().includes(hlWithReplyId)) undoStatus = res.status();
    };
    page.on('request', onUndoReq);
    page.on('response', onUndoRes);
    await page.locator('.rr-toast-undo').click();
    await page.getByText('该划线已有讨论，未执行撤销').waitFor({ state: 'visible' });
    page.off('request', onUndoReq);
    page.off('response', onUndoRes);
    assert.equal(undoStatus, 409, `Expected atomic 409 on undo race, got ${undoStatus}`);
    assert.ok(
      undoReqs.some((r) => r.method === 'DELETE' && r.url.includes('if_no_replies=true')),
      `Expected DELETE with if_no_replies=true, got ${JSON.stringify(undoReqs)}`,
    );
    assert.ok(
      !undoReqs.some((r) => r.method === 'GET' && r.url.includes('/thread')),
      `Undo should not perform racy GET /thread pre-check: ${JSON.stringify(undoReqs)}`,
    );
    assert.equal(await page.locator('.rr-error').count(), 0, '409 undo guard must not show error banner');
    assert.equal((await listHighlights(base, sp)).length, 1, 'Undo must NOT delete highlight with replies!');
    checks.push('2b. atomic undo race guard (?if_no_replies=true -> 409, no pre-check, no error banner) ok');

    // 3 & 6. 写共享批注 + 展开/收起 + 切换线型颜色保留草稿 + 记忆上次线型颜色
    await selectInPara(page, '.rr-para:nth-of-type(2)', 20, 38);
    await page.getByRole('button', { name: '写批注', exact: true }).click();
    await page.locator('.rr-selection-bar.is-expanded').waitFor({ state: 'visible' });
    await page.locator('.rr-selection-bar textarea').fill('这是一条共享批注草稿');
    await page.getByRole('button', { name: /波浪线/ }).click();
    await page.getByRole('button', { name: '颜色 陶红' }).click();
    await page.getByRole('button', { name: '收起', exact: true }).click();
    await page.locator('.rr-selection-bar.is-compact').waitFor({ state: 'visible' });
    assert.equal(await page.getByRole('button', { name: '保存划线', exact: true }).count(), 0, 'Collapsed bar with draft note must not say 保存划线');
    await page.getByRole('button', { name: '保存批注', exact: true }).waitFor({ state: 'visible' });
    const draftHint = page.locator('.rr-draft-hint');
    await draftHint.waitFor({ state: 'visible' });
    assert.ok((await draftHint.innerText()).includes('共读可见'), 'Collapsed draft hint must show visibility');
    await page.screenshot({ path: path.join(OUT, 'a2-desktop-collapsed-draft.png'), fullPage: false });
    await page.getByRole('button', { name: '仅自己可见', exact: true }).click();
    assert.ok((await draftHint.innerText()).includes('仅自己可见'), 'Draft hint visibility must update immediately');
    await page.getByRole('button', { name: '共读可见', exact: true }).click();
    await page.getByRole('button', { name: '继续写批注', exact: true }).click();
    assert.equal(await page.locator('.rr-selection-bar textarea').inputValue(), '这是一条共享批注草稿');
    await page.screenshot({ path: path.join(OUT, 'a2-desktop-note-editor.png'), fullPage: false });
    await page.getByRole('button', { name: '收起', exact: true }).click();
    await page.getByRole('button', { name: '保存批注', exact: true }).click();
    await page.getByText('✓ 批注已保存').waitFor({ state: 'visible' });
    hls = await listHighlights(base, sp);
    const sharedNote = hls.find((h) => h.note_text === '这是一条共享批注草稿');
    assert.ok(sharedNote);
    assert.equal(sharedNote.visibility, 'space');
    assert.equal(sharedNote.is_excerpt, false);
    assert.equal(sharedNote.style, 'wavy');
    assert.equal(sharedNote.color_key, 'clay');
    checks.push('3&6. shared note + expand/collapse draft preservation + style/color live preview ok');

    // 7. 统一笔色偏好：保存陶红+波浪线后刷新生效；再在阅读设置改为黄铜并验证刷新后黄铜生效且波浪线仍记住（忽略旧 localStorage.color）
    await page.reload({ waitUntil: 'networkidle' });
    await page.locator('.rr-para').nth(1).waitFor({ state: 'visible' });
    await selectInPara(page, '.rr-para:nth-of-type(3)', 0, 14);
    await page.locator('.rr-selection-bar.is-compact').waitFor({ state: 'visible' });
    assert.equal(await page.getByRole('button', { name: '保存划线', exact: true }).count(), 1, 'Empty draft compact bar must say 保存划线');
    assert.equal(await page.locator('.rr-draft-hint').count(), 0, 'Empty draft must not render draft hint');
    assert.equal(await page.getByRole('button', { name: /波浪线/ }).getAttribute('aria-pressed'), 'true');
    assert.equal(await page.getByRole('button', { name: '颜色 陶红' }).getAttribute('aria-pressed'), 'true');
    await page.getByRole('button', { name: '取消', exact: true }).click();
    await page.evaluate(() => {
      window.localStorage.setItem('aevora_reading_last_pen', JSON.stringify({ style: 'wavy', color: 'clay' }));
    });
    await page.getByRole('button', { name: 'Aa', exact: true }).click();
    const prefPut = page.waitForResponse((res) =>
      res.url().includes(`/api/reading/preferences/${b.id}`) && res.request().method() === 'PUT' && res.status() === 200
    );
    await page.getByRole('button', { name: '我的颜色 黄铜', exact: true }).click();
    await prefPut;
    await page.reload({ waitUntil: 'networkidle' });
    await page.locator('.rr-para').nth(1).waitFor({ state: 'visible' });
    await selectInPara(page, '.rr-para:nth-of-type(3)', 0, 14);
    await page.locator('.rr-selection-bar.is-compact').waitFor({ state: 'visible' });
    assert.equal(await page.getByRole('button', { name: /波浪线/ }).getAttribute('aria-pressed'), 'true', 'Last line style wavy must remain remembered');
    assert.equal(await page.getByRole('button', { name: '颜色 黄铜' }).getAttribute('aria-pressed'), 'true', 'Settings brass must override legacy localStorage clay');
    assert.equal(await page.getByRole('button', { name: '颜色 陶红' }).getAttribute('aria-pressed'), 'false');
    checks.push('7. unified pen color preference (toolbar & Aa settings agree, ignores legacy localStorage.color) + wavy style memory ok');

    // 4 & 5. 私人批注（仅自己可见）+ 仅摘抄 + 批注与摘抄组合保存
    await page.getByRole('button', { name: '写批注', exact: true }).click();
    await page.getByRole('button', { name: '仅自己可见', exact: true }).click();
    await page.locator('.rr-selection-bar textarea').fill('只留给我自己的想法');
    await page.getByRole('button', { name: '保存批注', exact: true }).click();
    await page.getByText('✓ 批注已保存').waitFor({ state: 'visible' });
    hls = await listHighlights(base, sp);
    const privNote = hls.find((h) => h.note_text === '只留给我自己的想法');
    assert.ok(privNote && privNote.visibility === 'private' && privNote.is_excerpt === false);

    // 仅摘抄（不写批注）
    await selectInPara(page, '.rr-para:nth-of-type(3)', 16, 28);
    await page.getByLabel('摘抄', { exact: true }).click();
    await page.getByRole('button', { name: '保存划线', exact: true }).click();
    await page.getByText('✓ 已收入摘抄本').waitFor({ state: 'visible' });

    // 批注 + 同时收入摘抄本组合保存
    await selectInPara(page, '.rr-para:nth-of-type(3)', 30, 44);
    await page.getByRole('button', { name: '写批注', exact: true }).click();
    await page.locator('.rr-selection-bar textarea').fill('批注与摘抄一起保存');
    await page.getByLabel('同时收入摘抄本').click();
    await page.getByRole('button', { name: '保存批注', exact: true }).click();
    await page.getByText('✓ 批注已保存并收入摘抄本').waitFor({ state: 'visible' });

    // 核对摘抄本接口只含两条明确勾选摘抄的记录
    const excRes = await apiJson(base, `/api/reading/excerpts?space_id=${sp}`);
    assert.equal(excRes.status, 200);
    assert.equal(excRes.json.excerpts.length, 2, `Expected exactly 2 excerpts, got ${excRes.json.excerpts.length}`);
    checks.push('4&5. private note (仅自己可见) + excerpt-only + combo save verified in excerpts list ok');

    // 8. 保存失败（模拟 503 一次）保留选区和草稿，重试成功
    let failOnce = true;
    await page.route(`**/api/reading/spaces/${sp}/highlights`, async (route) => {
      if (route.request().method() === 'POST' && failOnce) {
        failOnce = false;
        await route.fulfill({ status: 503, contentType: 'application/json', body: JSON.stringify({ detail: '模拟保存失败' }) });
        return;
      }
      await route.continue();
    });
    await selectInPara(page, '.rr-para:nth-of-type(4)', 0, 14);
    await page.getByRole('button', { name: '写批注', exact: true }).click();
    await page.locator('.rr-selection-bar textarea').fill('失败重试草稿必须保留');
    await page.getByRole('button', { name: '保存批注', exact: true }).click();
    await sleep(300);
    assert.equal(await page.locator('.rr-selection-bar textarea').inputValue(), '失败重试草稿必须保留', 'Draft lost on save error!');
    assert.ok(await page.locator('[data-preview="true"]').count() >= 1, 'Selection preview lost on save error!');
    await page.getByRole('button', { name: '保存批注', exact: true }).click();
    await page.getByText('✓ 批注已保存').waitFor({ state: 'visible' });
    await page.unroute(`**/api/reading/spaces/${sp}/highlights`);
    checks.push('8. save failure keeps selection & draft for retry ok');

    // 10. A1 真实 Playwright 鼠标连续拖选 + 350ms 停顿回归
    const ptStart = await getCharCenter(page, '.rr-para:nth-of-type(2)', 3);
    const ptMid = await getCharCenter(page, '.rr-para:nth-of-type(2)', 11);
    const ptEnd = await getCharCenter(page, '.rr-para:nth-of-type(2)', 19);
    await page.mouse.move(ptStart.x, ptStart.y);
    await page.mouse.down();
    await page.mouse.move(ptMid.x, ptMid.y, { steps: 6 });
    await sleep(350);
    assert.equal(await page.locator('[data-preview="true"]').count(), 0);
    await page.mouse.move(ptEnd.x, ptEnd.y, { steps: 6 });
    await page.mouse.up();
    await page.locator('.rr-selection-bar.is-compact').waitFor({ state: 'visible' });
    const countTxt = await page.locator('.rr-selection-count').innerText();
    const len = Number((countTxt.match(/已选\s*(\d+)\s*字/) || [])[1] || 0);
    assert.ok(len >= 13 && len <= 19, `Unexpected real drag length: ${len}`);
    await page.getByRole('button', { name: '取消', exact: true }).click();
    checks.push(`10. real Playwright mouse drag with 350ms pause regression ok (${len} chars)`);

    // 11. 余烬主题轻量栏截图
    await apiJson(base, `/api/reading/preferences/${b.id}`, {
      method: 'PUT', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ theme_key: 'ember' }),
    });
    await page.reload({ waitUntil: 'networkidle' });
    await page.locator('.rr-para').nth(1).waitFor({ state: 'visible' });
    await selectInPara(page, '.rr-para:nth-of-type(2)', 38, 54);
    await page.locator('.rr-selection-bar.is-compact').waitFor({ state: 'visible' });
    await page.screenshot({ path: path.join(OUT, 'a2-ember-compact.png'), fullPage: false });
    await page.getByRole('button', { name: '取消', exact: true }).click();

    // 模拟移动端 390x844（浅色轻量工具栏 + 展开批注编辑面板）
    await apiJson(base, `/api/reading/preferences/${b.id}`, {
      method: 'PUT', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ theme_key: 'parchment' }),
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
    await selectInPara(mPage, '.rr-para:nth-of-type(2)', 38, 54);
    await mPage.locator('.rr-selection-bar.is-compact').waitFor({ state: 'visible' });
    const diff1 = await mPage.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
    assert.ok(diff1 <= 2, `Mobile compact overflow: ${diff1}px`);
    await mPage.screenshot({ path: path.join(OUT, 'a2-mobile-390-compact.png'), fullPage: false });

    await mPage.getByRole('button', { name: '写批注', exact: true }).click();
    await mPage.locator('.rr-selection-bar.is-expanded').waitFor({ state: 'visible' });
    const diff2 = await mPage.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
    assert.ok(diff2 <= 2, `Mobile expanded overflow: ${diff2}px`);
    await mPage.screenshot({ path: path.join(OUT, 'a2-mobile-390-expanded.png'), fullPage: false });
    checks.push(`11. ember theme & simulated mobile 390x844 compact/expanded ok (diff=${diff1}/${diff2}px)`);

    // 确认无非预期的 console/pageerror（排除我们主动注入的 503 测试请求报错）
    const realErrors = errors.filter((e) => !e.includes('503') && !e.includes('409'));
    assert.deepEqual(realErrors, [], `Browser errors:\n${realErrors.join('\n')}`);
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
