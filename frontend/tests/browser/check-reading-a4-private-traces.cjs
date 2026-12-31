// Isolated Chromium acceptance for Phase A4 (他的私人批注存在感与章节统计)
// Covers book detail traces card + clickable private note chapter breakdown, TOC badges (omitted when 0),
// subtle chapter-end hint, live refresh after delete & visibility toggle, zero secret leak in API/DOM,
// Ember theme, and simulated 390x844 mobile zero horizontal overflow.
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
const OUT = process.env.AEVORA_QA_OUT || path.join(REPO, 'audit/20261231-reading-a4-private-traces');
fs.mkdirSync(OUT, { recursive: true });

const tmpRoot = fs.mkdtempSync(path.join(os.tmpdir(), 'aevora-reading-a4-'));
const token = 'reading-a4-token-2026';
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

(async () => {
  const port = await getFreePort();
  const base = `http://127.0.0.1:${port}`;
  const dbPath = path.join(tmpRoot, 'aevora.db');
  const readingDir = path.join(tmpRoot, 'reading');
  const SECRET_1 = 'A4_BROWSER_SECRET_CH0';
  const SECRET_2 = 'A4_BROWSER_SECRET_CH2_AHEAD';
  const SECRET_Q2 = '只有超前读到第三章才看的秘密句子';

  await runPy(`
from contextlib import closing
from pathlib import Path
from app.clock import utcnow_iso
from app.db import connect, init_db
db = Path(${JSON.stringify(dbPath)})
init_db(db)
now = utcnow_iso()
with closing(connect(db)) as c:
    c.execute("INSERT OR IGNORE INTO daily_personas (id, label, ai_persona, created_at, updated_at) VALUES ('p-soren', '索伦', '温柔细致的共读旅伴', ?, ?)", (now, now))
    c.execute("INSERT INTO meta (key, value, updated_at) VALUES ('daily_home_soren', 'p-soren', ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (now,))
    c.commit()
`);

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
      AEVORA_DEBUG: '0',
    },
  });
  let apiLogs = '';
  apiProc.stdout.on('data', (d) => apiLogs += d);
  apiProc.stderr.on('data', (d) => apiLogs += d);

  const browser = await chromium.launch();
  const errors = [];
  const checks = [];
  const seenApiBodies = [];

  try {
    let ready = false;
    for (let i = 0; i < 60; i++) {
      try {
        const r = await fetch(`${base}/api/health`, { headers: { Authorization: `Bearer ${token}` } });
        if (r.ok) { ready = true; break; }
      } catch {}
      await sleep(250);
    }
    assert.ok(ready, `API failed to start:\n${apiLogs}`);

    const bookText = [
      '第一章 雨夜',
      '',
      '雨点敲打车窗，共享划线纯文字一句。共享批注带想法一句。私人批注第一条原句。私人批注第二条原句。',
      '',
      '第二章 离开',
      '',
      '这一章只有一次共享讨论，没有留下任何私人批注。',
      '',
      '第三章 未寄出的信',
      '',
      `${SECRET_Q2}。`,
    ].join('\n');

    const imp = new FormData();
    imp.append('title', '雨夜回程');
    imp.append('author', '沈行');
    imp.append('file', new Blob([bookText], { type: 'text/plain' }), 'rainy-return.txt');
    const b = (await apiJson(base, '/api/reading/books/import', { method: 'POST', body: imp })).json.book;
    const sp = (await apiJson(base, `/api/reading/books/${b.id}/spaces/invite`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ persona_id: 'p-soren', boundary_mode: 'independent', allow_ahead: true, free_reading_enabled: true }),
    })).json.space.id;

    assert.equal((await apiJson(base, `/api/reading/spaces/${sp}/chapters/0/open`, { method: 'POST' })).status, 200);
    assert.equal((await apiJson(base, `/api/reading/spaces/${sp}/chapters/1/open`, { method: 'POST' })).status, 200);

    const idsJson = await runPy(`
import json
from pathlib import Path
from app.config import Settings
from app.services import reading_tools
s = Settings(root=Path(${JSON.stringify(tmpRoot)}), db_path=Path(${JSON.stringify(dbPath)}), projects_dir=Path(${JSON.stringify(tmpRoot)})/'p', artifacts_dir=Path(${JSON.stringify(tmpRoot)})/'a', daily_media_dir=Path(${JSON.stringify(tmpRoot)})/'m', owner_id='owner', owner_display_name='旅人', owner_timezone='Asia/Shanghai', api_host='127.0.0.1', api_port=0, worker_id='w', frontend_dist=Path(${JSON.stringify(DIST)}), debug=False, api_token=${JSON.stringify(token)}, max_upload_bytes=25000000, daily_media_max_request_bytes=40000000, daily_media_image_estimated_tokens=1024, reading_data_dir=Path(${JSON.stringify(readingDir)}))
reading_tools.execute_tool(s, 'p-soren', 'reading_create_highlight', {'space_id': ${JSON.stringify(sp)}, 'chapter_index': 0, 'quote_text': '共享划线纯文字一句'})
reading_tools.execute_tool(s, 'p-soren', 'reading_create_highlight', {'space_id': ${JSON.stringify(sp)}, 'chapter_index': 0, 'quote_text': '共享批注带想法一句', 'note_text': '雨水声很好听', 'is_excerpt': True})
p1 = reading_tools.execute_tool(s, 'p-soren', 'reading_create_highlight', {'space_id': ${JSON.stringify(sp)}, 'chapter_index': 0, 'quote_text': '私人批注第一条原句', 'note_text': ${JSON.stringify(SECRET_1)}, 'visibility': 'private'})['highlight']
p2 = reading_tools.execute_tool(s, 'p-soren', 'reading_create_highlight', {'space_id': ${JSON.stringify(sp)}, 'chapter_index': 0, 'quote_text': '私人批注第二条原句', 'note_text': '第二条待删除私批', 'visibility': 'private'})['highlight']
reading_tools.execute_tool(s, 'p-soren', 'reading_create_highlight', {'space_id': ${JSON.stringify(sp)}, 'chapter_index': 1, 'quote_text': '只有一次共享讨论', 'note_text': '这一站安静下来'})
p3 = reading_tools.execute_tool(s, 'p-soren', 'reading_create_highlight', {'space_id': ${JSON.stringify(sp)}, 'chapter_index': 2, 'quote_text': ${JSON.stringify(SECRET_Q2)}, 'note_text': ${JSON.stringify(SECRET_2)}, 'visibility': 'private'})['highlight']
print(json.dumps({'p1': p1['id'], 'p2': p2['id'], 'p3': p3['id']}))
`);
    const ids = JSON.parse(idsJson);

    const ctx = await browser.newContext({ viewport: { width: 1280, height: 860 } });
    await ctx.addInitScript((tk) => {
      window.sessionStorage.setItem('aevora_access_token', tk);
      window.localStorage.setItem('aevora_theme', 'light');
    }, token);
    const page = await ctx.newPage();
    page.on('pageerror', (e) => errors.push(`pageerror: ${e.message}`));
    page.on('console', (m) => { if (m.type() === 'error') errors.push(`console.error: ${m.text()}`); });
    page.on('response', async (res) => {
      if (res.url().includes('/api/reading/') && res.headers()['content-type']?.includes('json')) {
        try { seenApiBodies.push(await res.text()); } catch {}
      }
    });

    // 1. 书架 -> 书籍详情弹窗「他的阅读痕迹」+ 点击展开私人批注章节分布
    await page.goto(`${base}/#/reading`, { waitUntil: 'networkidle' });
    await page.locator('.rr-book-card', { hasText: '雨夜回程' }).getByRole('button', { name: '信息', exact: true }).click();
    const card = page.locator('.rr-traces-card');
    await card.waitFor({ state: 'visible' });
    const labels = (await card.locator('.rr-traces-label').allInnerTexts()).map((s) => s.replace('🔒', '').trim());
    assert.deepEqual(labels, ['共享划线', '共享批注', '私人批注', '共享摘抄'], `Unexpected labels: ${JSON.stringify(labels)}`);
    const vals = await card.locator('.rr-traces-val').allInnerTexts();
    assert.deepEqual(vals, ['3', '2', '3', '1'], `Expected traces [3,2,3,1], got ${JSON.stringify(vals)}`);
    await card.locator('.rr-traces-cell.is-clickable').click();
    const chList = card.locator('[data-testid="private-note-chapters"]');
    await chList.waitFor({ state: 'visible' });
    const chTxt = await chList.innerText();
    assert.ok(chTxt.includes('第一章 雨夜') && chTxt.includes('2 条'));
    assert.ok(chTxt.includes('第三章 未寄出的信') && chTxt.includes('1 条'));
    assert.ok(!chTxt.includes('第二章 离开'));
    assert.ok(!chTxt.includes(SECRET_1) && !chTxt.includes(SECRET_2) && !chTxt.includes(SECRET_Q2));
    await page.screenshot({ path: path.join(OUT, 'a4-desktop-book-detail.png'), fullPage: false });
    checks.push('1. book detail traces card [3,2,3,1] & private chapter breakdown ok');

    // 关闭弹窗，进入共读空间阅读器
    await page.getByRole('button', { name: '取消', exact: true }).click();
    await page.goto(`${base}/#/reading?space=${sp}&book=${b.id}`, { waitUntil: 'networkidle' });
    const hint = page.locator('[data-testid="chapter-private-note-hint"]');
    await hint.waitFor({ state: 'visible' });
    assert.ok((await hint.innerText()).includes('他在这一章留下了 2 条私人批注。'));
    await page.screenshot({ path: path.join(OUT, 'a4-desktop-chapter-end.png'), fullPage: false });

    // 2. 打开目录：第一章有 讨论 1 + 🔒 2；第二章仅 讨论 1（无锁）；第三章仅 🔒 1
    await page.getByRole('button', { name: '目录', exact: true }).click();
    const tocItems = page.locator('.rr-side-body .rr-list-item');
    await tocItems.nth(2).waitFor({ state: 'visible' });
    const t0 = await tocItems.nth(0).innerText();
    const t1 = await tocItems.nth(1).innerText();
    const t2 = await tocItems.nth(2).innerText();
    assert.ok(t0.includes('讨论 1') && t0.includes('🔒 2'), `Unexpected ch0 toc: ${t0}`);
    assert.ok(t1.includes('讨论 1') && !t1.includes('🔒'), `Ch1 must not show lock: ${t1}`);
    assert.ok(!t2.includes('讨论') && t2.includes('🔒 1'), `Unexpected ch2 toc: ${t2}`);
    await page.screenshot({ path: path.join(OUT, 'a4-desktop-toc.png'), fullPage: false });

    const reopenToc = async () => {
      if (await page.locator('.rr-side-panel').count() > 0) {
        await page.getByRole('button', { name: '收起侧栏', exact: true }).click();
      }
      await page.getByRole('button', { name: '目录', exact: true }).click();
      await tocItems.nth(0).waitFor({ state: 'visible' });
      await page.waitForTimeout(250);
    };

    // 3a. 停留在第一章不切换：删除 1 条私人批注（2 -> 1），重新打开目录确认目录与章末提示同步减为 1
    await runPy(`
from pathlib import Path
from app.config import Settings
from app.services import reading_highlights, reading_permissions
s = Settings(root=Path(${JSON.stringify(tmpRoot)}), db_path=Path(${JSON.stringify(dbPath)}), projects_dir=Path(${JSON.stringify(tmpRoot)})/'p', artifacts_dir=Path(${JSON.stringify(tmpRoot)})/'a', daily_media_dir=Path(${JSON.stringify(tmpRoot)})/'m', owner_id='owner', owner_display_name='旅人', owner_timezone='Asia/Shanghai', api_host='127.0.0.1', api_port=0, worker_id='w', frontend_dist=Path(${JSON.stringify(DIST)}), debug=False, api_token=${JSON.stringify(token)}, max_upload_bytes=25000000, daily_media_max_request_bytes=40000000, daily_media_image_estimated_tokens=1024, reading_data_dir=Path(${JSON.stringify(readingDir)}))
reading_highlights.delete_highlight(s, ${JSON.stringify(ids.p2)}, reading_permissions.persona_reader('p-soren'))
`);
    await reopenToc();
    assert.ok((await tocItems.nth(0).innerText()).includes('🔒 1'), 'Expected ch0 toc updated to 🔒 1');
    assert.ok((await hint.innerText()).includes('他在这一章留下了 1 条私人批注。'), 'Expected ch0 chapter-end hint synced to 1');

    // 3b. 停留在第一章不切换：新增 1 条私人批注（1 -> 2），重新打开目录确认目录与章末提示同步增为 2
    const addedPrivId = await runPy(`
from pathlib import Path
from app.config import Settings
from app.services import reading_tools
s = Settings(root=Path(${JSON.stringify(tmpRoot)}), db_path=Path(${JSON.stringify(dbPath)}), projects_dir=Path(${JSON.stringify(tmpRoot)})/'p', artifacts_dir=Path(${JSON.stringify(tmpRoot)})/'a', daily_media_dir=Path(${JSON.stringify(tmpRoot)})/'m', owner_id='owner', owner_display_name='旅人', owner_timezone='Asia/Shanghai', api_host='127.0.0.1', api_port=0, worker_id='w', frontend_dist=Path(${JSON.stringify(DIST)}), debug=False, api_token=${JSON.stringify(token)}, max_upload_bytes=25000000, daily_media_max_request_bytes=40000000, daily_media_image_estimated_tokens=1024, reading_data_dir=Path(${JSON.stringify(readingDir)}))
h = reading_tools.execute_tool(s, 'p-soren', 'reading_create_highlight', {'space_id': ${JSON.stringify(sp)}, 'chapter_index': 0, 'quote_text': '雨点敲打车窗', 'note_text': 'A4_SYNC_ADDED_SECRET', 'visibility': 'private'})['highlight']
print(h['id'])
`);
    await reopenToc();
    assert.ok((await tocItems.nth(0).innerText()).includes('🔒 2'), 'Expected ch0 toc updated to 🔒 2');
    assert.ok((await hint.innerText()).includes('他在这一章留下了 2 条私人批注。'), 'Expected ch0 chapter-end hint synced to 2');

    // 3c. 停留在第一章不切换：删除新增私人批注 + 另一条改为共享（2 -> 0），目录变为 讨论 2 无锁且章末提示消失
    await runPy(`
from pathlib import Path
from app.config import Settings
from app.services import reading_highlights, reading_permissions
s = Settings(root=Path(${JSON.stringify(tmpRoot)}), db_path=Path(${JSON.stringify(dbPath)}), projects_dir=Path(${JSON.stringify(tmpRoot)})/'p', artifacts_dir=Path(${JSON.stringify(tmpRoot)})/'a', daily_media_dir=Path(${JSON.stringify(tmpRoot)})/'m', owner_id='owner', owner_display_name='旅人', owner_timezone='Asia/Shanghai', api_host='127.0.0.1', api_port=0, worker_id='w', frontend_dist=Path(${JSON.stringify(DIST)}), debug=False, api_token=${JSON.stringify(token)}, max_upload_bytes=25000000, daily_media_max_request_bytes=40000000, daily_media_image_estimated_tokens=1024, reading_data_dir=Path(${JSON.stringify(readingDir)}))
p = reading_permissions.persona_reader('p-soren')
reading_highlights.delete_highlight(s, ${JSON.stringify(addedPrivId)}, p)
reading_highlights.update_highlight(s, ${JSON.stringify(ids.p1)}, p, {'visibility': 'space'})
`);
    await reopenToc();
    const t0After = await tocItems.nth(0).innerText();
    assert.ok(t0After.includes('讨论 2') && !t0After.includes('🔒'), `Expected ch0 updated to 讨论 2 without lock: ${t0After}`);
    assert.equal(await page.locator('[data-testid="chapter-private-note-hint"]').count(), 0, 'Chapter-end hint must hide when count reaches 0');

    // 切换到第二章（无私人批注）：章末提示必须保持不显示
    await tocItems.nth(1).click();
    await page.getByText('这一章只有一次共享讨论').waitFor({ state: 'visible' });
    assert.equal(await page.locator('[data-testid="chapter-private-note-hint"]').count(), 0);
    checks.push('2&3. TOC badges & same-chapter live sync (2->1->2->0) on delete/add/private->shared ok');

    // 4. 余烬主题章末提示（切回第 3 章打开先看 1 条私人批注）
    await apiJson(base, `/api/reading/preferences/${b.id}`, {
      method: 'PUT', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ theme_key: 'ember' }),
    });
    await page.reload({ waitUntil: 'networkidle' });
    await page.getByRole('button', { name: '目录', exact: true }).click();
    await page.locator('.rr-side-body .rr-list-item').nth(2).click();
    await page.locator('[data-testid="chapter-private-note-hint"]').waitFor({ state: 'visible' });
    await page.screenshot({ path: path.join(OUT, 'a4-ember-chapter-end.png'), fullPage: false });

    // 5. 模拟移动端 390x844 书籍详情展开状态无水平溢出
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
    await mPage.goto(`${base}/#/reading`, { waitUntil: 'networkidle' });
    await mPage.locator('.rr-book-card', { hasText: '雨夜回程' }).getByRole('button', { name: '信息', exact: true }).click();
    await mPage.locator('.rr-traces-cell.is-clickable').click();
    await mPage.locator('[data-testid="private-note-chapters"]').waitFor({ state: 'visible' });
    const diff = await mPage.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
    assert.ok(diff <= 2, `Mobile detail overflow: ${diff}px`);
    await mPage.screenshot({ path: path.join(OUT, 'a4-mobile-390-detail.png'), fullPage: false });
    checks.push(`4. ember chapter-end hint & mobile 390x844 detail ok (diff=${diff}px)`);

    // 6. 校验全部拦截到的用户侧 API 响应均未包含未公开的私人批注正文（ids.p1 已改为共享所以只校验仍为私人的 p2/p3）
    const joined = seenApiBodies.join('\n');
    assert.ok(!joined.includes('第二条待删除私批') && !joined.includes('A4_SYNC_ADDED_SECRET'), 'Deleted private note leaked in API response');
    assert.ok(!joined.includes(SECRET_2), 'Active private note leaked in API response');
    assert.ok(!joined.includes(ids.p3), 'Private note id leaked in API response');
    checks.push('5. zero private content/id leaked across all intercepted user API responses ok');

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
