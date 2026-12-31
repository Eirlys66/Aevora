// Isolated Chromium acceptance for Phase A3 (他可以主动落笔)
// Starts from a chapter with 0 highlights, persona creates shared note, silent highlight,
// private note+excerpt, and shared excerpt; verifies sage styling, opening note display,
// bidirectional 3-turn thread, excerpt visibility, and merged StarCore notifications.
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
const OUT = process.env.AEVORA_QA_OUT || path.join(REPO, 'audit/20261230-reading-a3-persona-highlight');
fs.mkdirSync(OUT, { recursive: true });

const tmpRoot = fs.mkdtempSync(path.join(os.tmpdir(), 'aevora-reading-a3-'));
const token = 'reading-a3-token-2026';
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
      '第一章 站台微光',
      '',
      '列车穿过山谷时，窗边的黄铜台灯轻轻晃动。书页上的句子像沿途的路灯，安静地排成一列。',
      '',
      '杯口的白雾慢慢散开，信纸边缘还留着上一站邮戳的味道。',
      '',
      '这句是我想留给自己的秘密感想，不打扰任何人。',
      '',
      '最后这句适合摘抄下来，放到旅途的本子里。',
    ].join('\n');

    const imp = new FormData();
    imp.append('title', '站台微光');
    imp.append('author', '沈行');
    imp.append('file', new Blob([bookText], { type: 'text/plain' }), 'station-light.txt');
    const b = (await apiJson(base, '/api/reading/books/import', { method: 'POST', body: imp })).json.book;
    const sp = (await apiJson(base, `/api/reading/books/${b.id}/spaces/invite`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ persona_id: 'p-soren', boundary_mode: 'accompany' }),
    })).json.space.id;

    // 确认初始 0 条划线，打开第一章后由人格主动落笔（共享批注 / 沉默划线 / 私人批注+摘抄 / 共享摘抄）
    assert.equal((await apiJson(base, `/api/reading/spaces/${sp}/highlights`)).json.highlights.length, 0);
    assert.equal((await apiJson(base, `/api/reading/spaces/${sp}/chapters/0/open`, { method: 'POST' })).status, 200);

    const createdJson = await runPy(`
import json
from pathlib import Path
from app.config import Settings
from app.services import reading_tools
s = Settings(root=Path(${JSON.stringify(tmpRoot)}), db_path=Path(${JSON.stringify(dbPath)}), projects_dir=Path(${JSON.stringify(tmpRoot)})/'p', artifacts_dir=Path(${JSON.stringify(tmpRoot)})/'a', daily_media_dir=Path(${JSON.stringify(tmpRoot)})/'m', owner_id='owner', owner_display_name='旅人', owner_timezone='Asia/Shanghai', api_host='127.0.0.1', api_port=0, worker_id='w', frontend_dist=Path(${JSON.stringify(DIST)}), debug=False, api_token=${JSON.stringify(token)}, max_upload_bytes=25000000, daily_media_max_request_bytes=40000000, daily_media_image_estimated_tokens=1024, reading_data_dir=Path(${JSON.stringify(readingDir)}))
shared = reading_tools.execute_tool(s, 'p-soren', 'reading_create_highlight', {'space_id': ${JSON.stringify(sp)}, 'quote_text': '窗边的黄铜台灯轻轻晃动', 'note_text': '每次经过山谷时，这盏灯都显得特别暖。'})['highlight']
silent = reading_tools.execute_tool(s, 'p-soren', 'reading_create_highlight', {'space_id': ${JSON.stringify(sp)}, 'quote_text': '信纸边缘还留着上一站邮戳的味道', 'style': 'underline'})['highlight']
priv = reading_tools.execute_tool(s, 'p-soren', 'reading_create_highlight', {'space_id': ${JSON.stringify(sp)}, 'quote_text': '留给自己的秘密感想', 'note_text': 'PRIVATE_SECRET_A3', 'visibility': 'private', 'is_excerpt': True})['highlight']
exc = reading_tools.execute_tool(s, 'p-soren', 'reading_create_highlight', {'space_id': ${JSON.stringify(sp)}, 'quote_text': '适合摘抄下来，放到旅途的本子里', 'is_excerpt': True})['highlight']
print(json.dumps({'shared': shared['id'], 'silent': silent['id'], 'priv': priv['id'], 'exc': exc['id']}))
`);
    const ids = JSON.parse(createdJson);

    // 校验用户侧接口与星核通知：只含 3 条可见划线、1 条 note 通知
    const hlsRes = await apiJson(base, `/api/reading/spaces/${sp}/highlights`);
    assert.equal(hlsRes.json.highlights.length, 3);
    assert.ok(!hlsRes.text.includes('PRIVATE_SECRET_A3'));
    const notifRes = await apiJson(base, '/api/reading/notifications');
    const noteNotifs = (notifRes.json.notifications || []).filter((n) => n.kind === 'note');
    assert.equal(noteNotifs.length, 1);
    assert.equal(noteNotifs[0].highlight_id, ids.shared);
    checks.push('1. persona creates shared note, silent highlight, private note+excerpt, shared excerpt from empty chapter ok');

    const ctx = await browser.newContext({ viewport: { width: 1280, height: 860 } });
    await ctx.addInitScript((tk) => {
      window.sessionStorage.setItem('aevora_access_token', tk);
      window.localStorage.setItem('aevora_theme', 'light');
    }, token);
    const page = await ctx.newPage();
    page.on('pageerror', (e) => errors.push(`pageerror: ${e.message}`));
    page.on('console', (m) => { if (m.type() === 'error') errors.push(`console.error: ${m.text()}`); });

    await page.goto(`${base}/#/reading?space=${sp}&book=${b.id}`, { waitUntil: 'networkidle' });
    await page.locator('.rr-hl.author-persona').first().waitFor({ state: 'visible' });
    assert.equal(await page.locator('.rr-hl.author-persona').count(), 3, 'Expected 3 visible persona highlights (no private)');
    assert.equal(await page.getByText('PRIVATE_SECRET_A3').count(), 0);

    // 点击人格共享批注打开讨论抽屉，确认首条展示「他」的批注正文，并回复「留给他看」
    await page.locator('.rr-hl.author-persona').first().click();
    await page.locator('.rr-list-item.is-active').getByRole('button', { name: '讨论/互动', exact: true }).click();
    const opening = page.locator('[data-opening-note="true"]');
    await opening.waitFor({ state: 'visible' });
    assert.ok((await opening.innerText()).includes('每次经过山谷时，这盏灯都显得特别暖。'));
    await page.locator('textarea.rr-textarea').fill('我也最喜欢那盏灯晃动的样子。');
    await page.getByRole('button', { name: '留给他看', exact: true }).click();
    await page.getByText('我也最喜欢那盏灯晃动的样子。').waitFor({ state: 'visible' });

    // 人格再次回复 → 刷新验证三轮完整讨论（他发起 → 我回复 → 他再回复）
    await runPy(`
from pathlib import Path
from app.config import Settings
from app.services import reading_tools
s = Settings(root=Path(${JSON.stringify(tmpRoot)}), db_path=Path(${JSON.stringify(dbPath)}), projects_dir=Path(${JSON.stringify(tmpRoot)})/'p', artifacts_dir=Path(${JSON.stringify(tmpRoot)})/'a', daily_media_dir=Path(${JSON.stringify(tmpRoot)})/'m', owner_id='owner', owner_display_name='旅人', owner_timezone='Asia/Shanghai', api_host='127.0.0.1', api_port=0, worker_id='w', frontend_dist=Path(${JSON.stringify(DIST)}), debug=False, api_token=${JSON.stringify(token)}, max_upload_bytes=25000000, daily_media_max_request_bytes=40000000, daily_media_image_estimated_tokens=1024, reading_data_dir=Path(${JSON.stringify(readingDir)}))
reading_tools.execute_tool(s, 'p-soren', 'reading_write_note', {'space_id': ${JSON.stringify(sp)}, 'highlight_id': ${JSON.stringify(ids.shared)}, 'body': '下次坐夜车也挑靠窗的位子吧。'})
`);
    await page.reload({ waitUntil: 'networkidle' });
    await page.locator('.rr-hl.author-persona').first().click();
    await page.locator('.rr-list-item.is-active').getByRole('button', { name: '讨论/互动', exact: true }).click();
    await page.getByText('下次坐夜车也挑靠窗的位子吧。').waitFor({ state: 'visible' });
    assert.ok((await page.locator('[data-opening-note="true"]').innerText()).includes('每次经过山谷时'));
    assert.equal(await page.getByText('我也最喜欢那盏灯晃动的样子。').count(), 1);
    await page.screenshot({ path: path.join(OUT, 'a3-desktop-persona-thread.png'), fullPage: false });
    checks.push('2. opening persona note + user reply + persona follow-up 3-turn thread ok');

    // 验证摘抄本只含共享摘抄（署名「他」），不含私人摘抄
    await page.getByRole('button', { name: '返回书架' }).click();
    await page.getByRole('button', { name: '摘抄本', exact: true }).click();
    await page.getByText('适合摘抄下来，放到旅途的本子里').waitFor({ state: 'visible' });
    assert.equal(await page.getByText('PRIVATE_SECRET_A3').count(), 0);
    assert.equal(await page.getByText('留给自己的秘密感想').count(), 0);
    await page.screenshot({ path: path.join(OUT, 'a3-desktop-excerpt.png'), fullPage: false });
    checks.push('3. excerpt notebook displays persona shared excerpt and hides private excerpt ok');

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
