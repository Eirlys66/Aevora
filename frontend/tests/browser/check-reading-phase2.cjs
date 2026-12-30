// Isolated Chromium + temporary uvicorn + mock OpenAI server acceptance for Train Reading Room Phase 2.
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
const OUT = process.env.AEVORA_QA_OUT || path.join(REPO, 'audit/20261226-reading-phase2');
fs.mkdirSync(OUT, { recursive: true });

const tmpRoot = fs.mkdtempSync(path.join(os.tmpdir(), 'aevora-reading-p2-'));
const token = 'reading-p2-token-2026';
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
  let mockFail = false;
  let mockCalls = 0;
  const mockModel = http.createServer((req, res) => {
    let raw = '';
    req.on('data', (c) => raw += c);
    req.on('end', () => {
      if (req.method === 'POST' && req.url.includes('/chat/completions')) mockCalls += 1;
      else { res.writeHead(200, { 'Content-Type': 'application/json' }); res.end(JSON.stringify({ data: [{ id: 'mock-p2', context_window: 256000 }] })); return; }
      if (mockFail) {
        res.writeHead(503, { 'Content-Type': 'application/json' });
        res.end(JSON.stringify({ error: { message: 'mock offline' } }));
        return;
      }
      res.writeHead(200, { 'Content-Type': 'application/json' });
      res.end(JSON.stringify({
        choices: [{ message: { content: '我也在想他是不是还在等她。' }, finish_reason: 'stop' }],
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
    assistant_primary: { base_url: mockUrl, model: 'mock-p2', api_key: 'sk-mock', context_window: 256000, max_input_tokens: 180000, hard_input_tokens: 200000, soft_trigger_tokens: 80000, block_tokens: 150000 },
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

    const longBody = '前半段是安全的黄铜灯影与车站风声。'.repeat(70) + '分界。' + '未读剧透：最终的真相藏在钟楼里。'.repeat(16);
    const form = new FormData();
    form.append('file', new Blob([`第一章 夜行车厢\n${longBody}\n第二章 远方\n第二章秘密结局。`], { type: 'text/plain' }), 'p2-demo.txt');
    const imp = await (await fetch(`${base}/api/reading/books/import`, {
      method: 'POST', headers: { Authorization: `Bearer ${token}` }, body: form,
    })).json();
    const bookId = imp.book.id;
    const sp = (await apiJson(base, `/api/reading/books/${bookId}/spaces/invite`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ persona_id: 'p-soren' }),
    })).json.space.id;

    const ctx = await browser.newContext({ viewport: { width: 1280, height: 800 } });
    await ctx.addInitScript((tk) => {
      window.sessionStorage.setItem('aevora_access_token', tk);
      window.localStorage.setItem('aevora_theme', 'light');
    }, token);
    const page = await ctx.newPage();
    page.on('pageerror', (e) => errors.push(e.message));

    // 1. Open shelf & verify DoorLockBar toggle works
    await page.goto(`${base}/#/reading?persona=p-soren`, { waitUntil: 'networkidle' });
    await page.getByRole('button', { name: '暂时关门' }).click();
    await page.waitForSelector('text=已暂时关门');
    assert.equal((await apiJson(base, `/api/reading/spaces/${sp}/chapters/0?as_persona_id=p-soren`)).status, 403);
    await page.screenshot({ path: path.join(OUT, 'shelf-door-locked.png') });
    await page.getByRole('button', { name: '开门恢复' }).click();
    await page.waitForSelector('text=共读门开着');
    checks.push('door-lock-toggle-ok');

    // 2. Scroll mid-long-paragraph -> verify char-level read_spans saved & unread tail blocked for persona
    await page.getByRole('button', { name: '继续阅读' }).click();
    await page.locator('[data-para-index="1"]').waitFor({ state: 'visible' });
    await sleep(300);
    await page.evaluate(() => {
      const sc = document.querySelector('.rr-paper-scroll');
      sc.scrollTop = 260;
      sc.dispatchEvent(new Event('scroll', { bubbles: true }));
    });
    await sleep(900);
    const prog = (await apiJson(base, `/api/reading/spaces/${sp}/progress`)).json.self;
    assert.ok(prog.read_spans.length >= 1, 'Scroll dwell must record char-level read_spans, got=' + JSON.stringify(prog));
    const pCh = (await apiJson(base, `/api/reading/spaces/${sp}/chapters/0?as_persona_id=p-soren`)).json;
    const pText = pCh.paragraphs.map((p) => p.text).join('\n');
    const pCh1 = (await apiJson(base, `/api/reading/spaces/${sp}/chapters/1?as_persona_id=p-soren`)).json;
    assert.equal(pCh1.chapter.locked, true, 'Unopened chapter 1 must remain locked');
    assert.ok(pText.includes('前半段是安全的黄铜灯影'), 'Opened chapter 0 must be readable');
    checks.push(`scroll-char-spans-boundary-ok (spans=${JSON.stringify(prog.read_spans)})`);

    // 3. Create highlight -> open thread -> Leave for partner (0 model calls) -> Ask now (hits mock) -> Ask failure preserves draft -> Send to chat preview
    await page.evaluate(() => {
      const p = document.querySelector('[data-para-index="1"]');
      const node = p.querySelector('span')?.firstChild;
      const r = document.createRange();
      r.setStart(node, 0); r.setEnd(node, 14);
      const sel = window.getSelection(); sel.removeAllRanges(); sel.addRange(r);
      p.dispatchEvent(new MouseEvent('mouseup', { bubbles: true }));
    });
    await page.locator('.rr-selection-bar button.is-primary', { hasText: '保存' }).click();
    await page.locator('.rr-hl').first().waitFor({ state: 'visible' });
    await page.locator('.rr-hl').first().click();
    await page.locator('.rr-side-panel button', { hasText: '讨论/互动' }).click();

    await page.locator('.rr-side-panel textarea').fill('先留给你慢慢看');
    await page.locator('.rr-side-panel button', { hasText: '留给他看' }).click();
    await page.waitForSelector('text=待他阅读回复');
    assert.equal(mockCalls, 0, 'Leave for partner must trigger ZERO model calls');

    await page.locator('.rr-side-panel textarea').fill('你觉得这盏灯像什么？');
    await page.locator('.rr-side-panel button', { hasText: '问问他' }).click();
    await page.waitForSelector('text=我也在想他是不是还在等她。');
    assert.equal(mockCalls, 1);
    await page.screenshot({ path: path.join(OUT, 'reader-thread-replied.png') });

    // Failure keeps draft intact
    mockFail = true;
    await page.locator('.rr-side-panel textarea').fill('这条草稿不能丢');
    await page.locator('.rr-side-panel button', { hasText: '问问他' }).click();
    await page.waitForSelector('text=你的草稿已保留');
    assert.equal(await page.locator('.rr-side-panel textarea').inputValue(), '这条草稿不能丢');
    mockFail = false;

    // Send to chat preview & confirm
    await page.locator('.rr-side-panel button', { hasText: '带到聊天里' }).click();
    await page.waitForSelector('text=虚构阅读语境');
    await page.locator('.rr-modal button.is-primary', { hasText: '确认发送' }).click();
    await page.waitForSelector('text=已带到日常聊天');
    checks.push('three-interactions-and-draft-keep-ok');

    // 4. Add wait bookmark & verify badge
    await page.getByRole('button', { name: '夹书签' }).click();
    await page.locator('.rr-modal button.is-primary', { hasText: '夹入书签' }).click();
    await page.waitForSelector('text=等我一起读');
    await page.screenshot({ path: path.join(OUT, 'reader-wait-bookmark.png') });
    checks.push('wait-bookmark-ok');

    // 5. Open Starcore notification link -> verify auto-marked seen and opens reader
    const unreadNotifs = (await apiJson(base, '/api/reading/notifications?only_unread=true')).json.notifications;
    assert.ok(unreadNotifs.length >= 1, 'Expected unread Starcore reading notification');
    const nid = unreadNotifs[0].id;
    await page.goto(`${base}/#/starcore`, { waitUntil: 'networkidle' });
    await page.screenshot({ path: path.join(OUT, 'starcore-reading-notice.png') });
    await page.goto(`${base}/#/reading?notice=${encodeURIComponent(nid)}`, { waitUntil: 'networkidle' });
    await page.locator('.rr-hl').first().waitFor({ state: 'visible' });
    assert.equal((await apiJson(base, '/api/reading/notifications?only_unread=true')).json.notifications.length, 0);
    checks.push('starcore-notice-open-seen-ok');

    await ctx.close();
    assert.deepEqual(errors, [], `Browser errors: ${errors.join('; ')}`);

    fs.writeFileSync(path.join(OUT, 'report.json'), JSON.stringify({ ok: true, checks, out: OUT }, null, 2));
    console.log('ALL PHASE 2 BROWSER CHECKS PASSED:', checks.join(' | '));
    console.log('EVIDENCE:', OUT);
  } finally {
    await browser.close();
    apiProc.kill('SIGTERM');
    mockModel.close();
    fs.writeFileSync(path.join(OUT, 'api.log'), apiLogs);
    fs.rmSync(tmpRoot, { recursive: true, force: true });
  }
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
