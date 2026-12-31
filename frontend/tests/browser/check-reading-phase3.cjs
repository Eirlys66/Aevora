// Isolated Chromium + temporary uvicorn + dual mock OpenAI server acceptance for Train Reading Room Phase 3.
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
const OUT = process.env.AEVORA_QA_OUT || path.join(REPO, 'audit/20261227-reading-phase3');
fs.mkdirSync(OUT, { recursive: true });

const tmpRoot = fs.mkdtempSync(path.join(os.tmpdir(), 'aevora-reading-p3-'));
const token = 'reading-p3-token-2026';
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
  const modelCalls = [];
  let orgFailOnce = false;
  const mockModel = http.createServer((req, res) => {
    let raw = '';
    req.on('data', (c) => raw += c);
    req.on('end', () => {
      if (req.method !== 'POST' || !req.url.includes('/chat/completions')) {
        res.writeHead(200, { 'Content-Type': 'application/json' });
        res.end(JSON.stringify({ data: [{ id: 'mock-org-p3', context_window: 256000 }, { id: 'mock-main-p3', context_window: 256000 }] }));
        return;
      }
      const body = JSON.parse(raw || '{}');
      modelCalls.push(body.model);
      if (body.model === 'mock-org-p3') {
        if (orgFailOnce) { orgFailOnce = false; res.writeHead(503, { 'Content-Type': 'application/json' }); res.end(JSON.stringify({ error: { message: 'mock transient timeout' } })); return; }
        res.writeHead(200, { 'Content-Type': 'application/json' });
        res.end(JSON.stringify({
          model: 'mock-org-p3',
          choices: [{ message: { content: JSON.stringify({
            summary: '顾舟在车站以列车员身份与林岚初遇。',
            key_points: ['车站初遇'],
            facts: [{ entity_kind: 'character', entity_name: '顾舟', fact_key: '身份', fact_value: '普通列车员', source_excerpt: '顾舟只是普通列车员' }],
          }) }, finish_reason: 'stop' }],
        }));
      } else {
        res.writeHead(200, { 'Content-Type': 'application/json' });
        res.end(JSON.stringify({
          model: 'mock-main-p3',
          choices: [{ message: { content: '窗外的信号灯一闪一闪，我记下这一刻的微光。' }, finish_reason: 'stop' }],
        }));
      }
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
    assistant_primary: { base_url: mockUrl, model: 'mock-main-p3', api_key: 'sk-main', context_window: 256000, max_input_tokens: 180000, hard_input_tokens: 200000, soft_trigger_tokens: 80000, block_tokens: 150000 },
    reading_processing: { base_url: mockUrl, model: 'mock-org-p3', api_key: 'sk-org', context_window: 256000, max_input_tokens: 64000, hard_input_tokens: 80000, soft_trigger_tokens: 32000, block_tokens: 48000 },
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

    const ch0Body = '林岚在车站遇到顾舟，顾舟只是普通列车员。车灯照亮了湿漉漉的站台。';
    const ch1Body = '第二章远行的列车穿过夜色，隐藏着后来的秘密。';
    const form = new FormData();
    form.append('file', new Blob([`第一章 启程\n${ch0Body}\n第二章 夜行\n${ch1Body}`], { type: 'text/plain' }), 'p3-demo.txt');
    const imp = await (await fetch(`${base}/api/reading/books/import`, {
      method: 'POST', headers: { Authorization: `Bearer ${token}` }, body: form,
    })).json();
    const bookId = imp.book.id;
    const sp = (await apiJson(base, `/api/reading/books/${bookId}/spaces/invite`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ persona_id: 'p-soren' }),
    })).json.space.id;

    // 标记第一章已读并添加一条第 1 轮划线+事后批注
    const ch0 = (await apiJson(base, `/api/reading/spaces/${sp}/chapters/0`)).json;
    const p1 = ch0.paragraphs[1];
    await apiJson(base, `/api/reading/spaces/${sp}/progress`, {
      method: 'PUT', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ chapter_index: 0, para_index: p1.para_index, char_offset: p1.text.length, read_spans: [[0, 0, p1.para_index, p1.text.length]], mark_read: true, expected_revision: 0 }),
    });
    const hlResp = (await apiJson(base, `/api/reading/spaces/${sp}/highlights`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ start_para_index: p1.para_index, start_char_offset: 0, end_para_index: p1.para_index, end_char_offset: 6, visibility: 'space', note_text: '第一轮事后笔记剧透' }),
    }));
    assert.equal(hlResp.status, 201, hlResp.text);
    const hl = hlResp.json.highlight || hlResp.json;
    const annRes = await apiJson(base, `/api/reading/highlights/${hl.id}/replies`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ body: '第一轮事后讨论剧透', interaction_mode: 'note', visibility: 'space' }),
    });
    assert.equal(annRes.status, 201, annRes.text);

    const ctx = await browser.newContext({ viewport: { width: 1280, height: 800 } });
    await ctx.addInitScript((tk) => {
      window.sessionStorage.setItem('aevora_access_token', tk);
      window.localStorage.setItem('aevora_theme', 'light');
    }, token);
    const page = await ctx.newPage();
    page.on('pageerror', (e) => errors.push(e.message));

    await page.goto(`${base}/#/reading?persona=p-soren`, { waitUntil: 'networkidle' });
    await page.getByRole('button', { name: '继续阅读' }).click();
    await page.getByRole('button', { name: '续读', exact: true }).click();
    await page.getByRole('dialog', { name: '续读与记忆' }).waitFor({ state: 'visible' });

    // 1. Confirm first-time disclosure & generate chapter summary
    await page.getByRole('button', { name: '确认并启用阅读整理' }).click();
    await page.getByRole('button', { name: '整理第 1 章' }).waitFor({ state: 'visible' });
    await page.getByRole('button', { name: '整理第 1 章' }).click();
    await page.waitForSelector('text=顾舟在车站以列车员身份与林岚初遇');
    assert.ok(modelCalls.includes('mock-org-p3'), 'Summary must hit reading_processing model');
    checks.push('disclosure-and-summary-ok');

    // 2. Verify fact badge & manual summary edit
    await page.waitForSelector('text=v1 · 第1章');
    await page.getByRole('button', { name: '人工修正' }).first().click();
    await page.locator('.rr-mem-card textarea').first().fill('人工编辑后的第一章摘要');
    await page.getByRole('button', { name: '保存修正' }).click();
    await page.waitForSelector('text=已人工修正');
    await page.waitForSelector('text=人工编辑后的第一章摘要');
    // 2b. Stage summary UI: generate, edit, regenerate
    await page.getByRole('button', { name: '生成阶段摘要' }).click();
    await page.getByRole('button', { name: '编辑阶段' }).waitFor({ state: 'visible' });
    await page.getByRole('button', { name: '编辑阶段' }).click();
    await page.locator('.rr-mem-card textarea').first().fill('人工修订阶段摘要');
    await page.getByRole('button', { name: '保存阶段修正' }).click();
    await page.waitForSelector('text=人工修订阶段摘要');
    await page.getByRole('button', { name: '重新整理阶段' }).click();
    await page.waitForSelector('text=顾舟在车站以列车员身份与林岚初遇');
    checks.push('stage-summary-ui-ok');

    // 2c. Auto-organize opt-in: default OFF -> enable -> user read queues 0 -> partner read queues 1 -> fail once -> retry succeeds
    const toggle = page.locator('.rr-mem-row').filter({hasText: '他读完一章后自动整理'}).getByRole('checkbox');
    assert.equal(await toggle.isChecked(), false, 'Auto-organize must default OFF');
    await toggle.click();
    await page.waitForSelector('text=已开启');
    assert.equal(await page.getByRole('checkbox', {name: '允许本轮自动整理阶段和讨论'}).isChecked(), false);
    await apiJson(base, `/api/reading/spaces/${sp}/chapters/1/open`, { method: 'POST' });
    const ch1 = (await apiJson(base, `/api/reading/spaces/${sp}/chapters/1`)).json;
    const p1e = ch1.paragraphs[ch1.paragraphs.length - 1];
    const curProg = (await apiJson(base, `/api/reading/spaces/${sp}/progress`)).json.self;
    await apiJson(base, `/api/reading/spaces/${sp}/progress`, {
      method: 'PUT', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ chapter_index: 1, para_index: p1e.para_index, char_offset: p1e.text.length, read_spans: [[ch1.paragraphs[0].para_index, 0, p1e.para_index, p1e.text.length]], mark_read: true, expected_revision: curProg.revision }),
    });
    await page.getByRole('tab', { name: '阅读手记' }).click();
    await page.getByRole('tab', { name: '续读与摘要' }).click();
    await page.waitForSelector('text=待处理 0');
    const partnerCh1 = await apiJson(base, `/api/reading/spaces/${sp}/chapters/1?as_persona_id=p-soren`);
    assert.equal(partnerCh1.status, 200, partnerCh1.text);
    await page.getByRole('tab', { name: '阅读手记' }).click();
    await page.getByRole('tab', { name: '续读与摘要' }).click();
    await page.waitForSelector('text=待处理 1');
    orgFailOnce = true;
    await page.getByRole('button', { name: '整理待处理章节' }).click();
    await page.getByRole('button', { name: '重试第 2 章' }).waitFor({ state: 'visible' });
    await page.getByRole('button', { name: '重试第 2 章' }).click();
    await page.waitForSelector('text=已完成 1');
    checks.push('auto-organize-opt-in-fail-retry-ok');

    await page.screenshot({ path: path.join(OUT, 'phase3-resume-summary.png') });
    checks.push('fact-badge-and-manual-edit-ok');

    // 3. Switch to Journal tab: create user journal & generate persona journal (main chat model)
    await page.getByRole('tab', { name: '阅读手记' }).click();
    await page.getByPlaceholder('标题（可选）').fill('车窗笔记');
    await page.getByPlaceholder('记录此刻的想法（与日常长期记忆完全隔离）').fill('我的第一篇阅读手记。');
    await page.getByRole('button', { name: '保存手记' }).click();
    await page.waitForSelector('text=我的第一篇阅读手记。');
    const [pjResp] = await Promise.all([
      page.waitForResponse((r) => r.url().includes('/journals/generate-persona')),
      page.getByRole('button', { name: '让共读伙伴写手记' }).click(),
    ]);
    assert.equal(pjResp.status(), 200, 'generate-persona failed: ' + pjResp.status() + ' ' + (await pjResp.text()));
    await page.waitForSelector('text=窗外的信号灯一闪一闪');
    assert.ok(modelCalls.includes('mock-main-p3'), 'Persona journal must hit assistant_primary model');
    await page.screenshot({ path: path.join(OUT, 'phase3-journals.png') });
    checks.push('user-and-persona-journal-ok');

    // 4. Switch to Reread tab: start Round 2 reread, verify aged annotations default hidden then expandable
    await page.getByRole('tab', { name: '重读与岁月' }).click();
    await page.getByRole('button', { name: '开启新一轮重读' }).click();
    await page.getByRole('button', { name: '确认重读' }).click();
    await page.waitForSelector('text=第 2 轮 · 进行中');
    await page.waitForSelector('text=往轮摘句已收起');
    const bodyHidden = await page.locator('.rr-side-panel').innerText();
    assert.ok(!bodyHidden.includes('第一轮事后笔记剧透'), 'Prior hindsight note must be hidden by default');
    assert.ok(!bodyHidden.includes('第一轮事后讨论剧透'), 'Prior hindsight reply must be hidden by default');
    await page.getByRole('button', { name: '展开往轮批注' }).click();
    await page.waitForSelector('text=第一轮事后讨论剧透');
    await page.screenshot({ path: path.join(OUT, 'phase3-reread-aged.png') });
    checks.push('reread-and-aged-annotations-ok');

    // 5. Mobile 390px viewport overflow check
    const mCtx = await browser.newContext({ viewport: { width: 390, height: 844 } });
    await mCtx.addInitScript((tk) => {
      window.sessionStorage.setItem('aevora_access_token', tk);
      window.localStorage.setItem('aevora_theme', 'light');
    }, token);
    const mPage = await mCtx.newPage();
    mPage.on('pageerror', (e) => errors.push(`mobile:${e.message}`));
    await mPage.goto(`${base}/#/reading?persona=p-soren`, { waitUntil: 'networkidle' });
    await mPage.getByRole('button', { name: '继续阅读' }).click();
    await mPage.getByRole('button', { name: '续读', exact: true }).click();
    await mPage.getByRole('dialog', { name: '续读与记忆' }).waitFor({ state: 'visible' });
    const overflow = await mPage.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
    assert.ok(overflow <= 1, `Mobile horizontal overflow detected: ${overflow}px`);
    await mPage.screenshot({ path: path.join(OUT, 'phase3-mobile-390.png') });
    checks.push(`mobile-390-no-overflow-ok (diff=${overflow}px)`);

    assert.equal(errors.length, 0, `Page errors: ${errors.join('; ')}`);
    const report = { ok: true, checks, modelCalls, errors };
    fs.writeFileSync(path.join(OUT, 'phase3-browser-report.json'), JSON.stringify(report, null, 2));
    console.log(JSON.stringify(report, null, 2));
  } finally {
    await browser.close();
    apiProc.kill('SIGTERM');
    mockModel.close();
    fs.rmSync(tmpRoot, { recursive: true, force: true });
  }
})().catch((e) => {
  console.error(e);
  process.exit(1);
});
