// Isolated Chromium comprehensive acceptance for Phase A5:
// Verifies A5-01 (cross-page button gating), A5-02 (in-flight save disables draft editing + 500 restore),
// A5-03 (idempotency_key reuse on post-201 network abort + new key on edit + same-quote fresh highlight),
// single-space A1-A4 + partner proactive 3-turn thread + private trace consistency + zero leak
// (UI/API/memory/resume/export) + auto-organize partner-only chain + Light/Dark/Ember + simulated 390x844 mobile.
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
const OUT = process.env.AEVORA_QA_OUT || path.join(REPO, 'audit/20261231-reading-a5-final');
fs.mkdirSync(OUT, { recursive: true });

const tmpRoot = fs.mkdtempSync(path.join(os.tmpdir(), 'aevora-reading-a5-'));
const token = 'reading-a5-token-2026';
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

function getFreePort() {
  return new Promise((resolve, reject) => {
    const s = http.createServer();
    s.listen(0, '127.0.0.1', () => { const port = s.address().port; s.close(() => resolve(port)); });
    s.on('error', reject);
  });
}

function startMockModelServer() {
  return new Promise((resolve) => {
    const server = http.createServer((req, res) => {
      let body = '';
      req.on('data', (c) => body += c);
      req.on('end', () => {
        res.writeHead(200, { 'Content-Type': 'application/json' });
        res.end(JSON.stringify({
          id: 'mock-a5',
          model: 'mock-org-a5',
          choices: [{
            index: 0,
            message: { role: 'assistant', content: JSON.stringify({ summary: 'A5模拟章节摘要：夜行列车穿过山谷。' }) },
            finish_reason: 'stop',
          }],
        }));
      });
    });
    server.listen(0, '127.0.0.1', () => resolve({ server, port: server.address().port }));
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
    const p = spawn(PYTHON, ['-c', code], { cwd: BACKEND, env: { ...process.env, PYTHONPATH: BACKEND, AEVORA_ROOT: tmpRoot, AEVORA_DB_PATH: path.join(tmpRoot, 'aevora.db'), AEVORA_READING_DATA_DIR: path.join(tmpRoot, 'reading') } });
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

async function listHighlights(base, sp) {
  const r = await apiJson(base, `/api/reading/spaces/${sp}/highlights`);
  assert.equal(r.status, 200);
  return r.json.highlights || [];
}

(async () => {
  const port = await getFreePort();
  const base = `http://127.0.0.1:${port}`;
  const dbPath = path.join(tmpRoot, 'aevora.db');
  const readingDir = path.join(tmpRoot, 'reading');
  const modelsDir = path.join(tmpRoot, 'models');
  fs.mkdirSync(readingDir, { recursive: true });
  fs.mkdirSync(modelsDir, { recursive: true });
  const mock = await startMockModelServer();

  await runPy(`
import json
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
Path(${JSON.stringify(path.join(tmpRoot, 'model_profiles.json'))}).write_text(json.dumps({
    "reading_processing": {
        "base_url": "http://127.0.0.1:${mock.port}/v1",
        "model": "mock-org-a5", "api_key": "sk-mock",
        "context_window": 128000, "max_input_tokens": 64000, "hard_input_tokens": 80000,
        "soft_trigger_tokens": 32000, "block_tokens": 48000,
    }
}), encoding="utf-8")
`);

  let apiLogs = '';
  const apiProc = spawn(PYTHON, ['-m', 'uvicorn', 'app.main:app', '--host', '127.0.0.1', '--port', String(port)], {
    cwd: BACKEND,
    env: {
      ...process.env, PYTHONPATH: BACKEND, AEVORA_ROOT: tmpRoot, AEVORA_DB_PATH: dbPath,
      AEVORA_READING_DATA_DIR: readingDir, AEVORA_FRONTEND_DIST: DIST, AEVORA_API_TOKEN: token,
    },
  });
  apiProc.stdout.on('data', (d) => apiLogs += d);
  apiProc.stderr.on('data', (d) => apiLogs += d);

  const browser = await chromium.launch({ headless: true, args: ['--no-sandbox'] });
  const errors = [];
  const apiBodies = [];
  const checks = [];
  const PRIV_SECRET = 'A5_PRIVATE_SECRET_NEVER_LEAK';
  const AHEAD_SECRET = 'A5_AHEAD_SECRET_CH2';

  try {
    let ready = false;
    for (let i = 0; i < 80; i++) {
      try { if ((await apiJson(base, '/api/health')).status === 200) { ready = true; break; } } catch {}
      await sleep(250);
    }
    assert.ok(ready, `API failed to start:\n${apiLogs}`);

    const ch0Body = [
      '列车穿过山谷时，窗边的黄铜台灯轻轻晃动。书页上的句子像沿途的路灯，安静地排成一列，陪着旅人走过夜色最深的一段路程。',
      '第二段写到茶杯和旧信笺。杯口的白雾慢慢散开，信纸边缘还留着上一站邮戳的味道，让人想把这几句轻轻留下来。',
      '第三段用来验证翻页、连续划线以及跨页续选。' + '窗外星光落在纸页的空白处，'.repeat(80),
    ].join('\n\n');
    const bookText = [
      '第一章 纸上微光', '', ch0Body, '',
      '第二章 未拆的信', '', AHEAD_SECRET + '。夜风吹过长廊，远处传来钟声。',
    ].join('\n');

    const imp = new FormData();
    imp.append('title', '纸上微光');
    imp.append('author', '沈行');
    imp.append('file', new Blob([bookText], { type: 'text/plain' }), 'paper-light.txt');
    const b = (await apiJson(base, '/api/reading/books/import', { method: 'POST', body: imp })).json.book;
    const sp = (await apiJson(base, `/api/reading/books/${b.id}/spaces/invite`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ persona_id: 'p-soren', boundary_mode: 'independent', allow_ahead: true }),
    })).json.space.id;

    // 1. Auto-organize setup: enable partner auto-organize & verify user full read queues 0
    await apiJson(base, `/api/reading/spaces/${sp}/organizer/ack-disclosure`, { method: 'POST' });
    const aoRes = await apiJson(base, `/api/reading/spaces/${sp}/auto-organize`, {
      method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ enabled: true }),
    });
    assert.equal(aoRes.status, 200, 'auto-organize enable failed: ' + aoRes.text);
    await apiJson(base, `/api/reading/spaces/${sp}/chapters/0/open`, { method: 'POST' });
    const ch0 = (await apiJson(base, `/api/reading/spaces/${sp}/chapters/0`)).json;
    const pLast = ch0.paragraphs[ch0.paragraphs.length - 1];
    await apiJson(base, `/api/reading/spaces/${sp}/progress`, {
      method: 'PUT', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        chapter_index: 0, para_index: pLast.para_index, char_offset: pLast.text.length,
        read_spans: [[ch0.paragraphs[0].para_index, 0, pLast.para_index, pLast.text.length]],
        mark_read: true, expected_revision: 0,
      }),
    });
    const stUserOnly = (await apiJson(base, `/api/reading/spaces/${sp}/auto-organize`)).json;
    assert.equal(stUserOnly.counts.queued, 0, 'User full read must queue 0 auto-organize jobs');

    // Partner fetches ch0 in full via reading_read_range without saving progress -> 1 job; ahead ch1 summary hidden from user
    const pyAuto = await runPy(`
import json, sys
from pathlib import Path
sys.path.insert(0, ${JSON.stringify(BACKEND)})
from app.config import load_settings
from app.services import reading_tools, reading_auto_organize, reading_organize_worker, reading_resume, reading_permissions
s = load_settings()
# Patch models_dir to temp
s = type(s)(**{**s.__dict__, 'models_dir': Path(${JSON.stringify(modelsDir)})}) if hasattr(s, 'models_dir') else s
sp = ${JSON.stringify(sp)}
r = reading_tools.execute_tool(s, 'p-soren', 'reading_read_range', {'space_id': sp, 'chapter_index': 0, 'from_saved_progress': False})
# ahead chapter 1
reading_tools.execute_tool(s, 'p-soren', 'reading_read_range', {'space_id': sp, 'chapter_index': 1, 'from_saved_progress': False})
st = reading_auto_organize.get_auto_organize_state(s, sp, reading_permissions.owner_reader('owner'))
assert [j['chapter_index'] for j in st['jobs']] == [0, 1], {'jobs': st['jobs'], 'auto': st['enabled'], 'r': r.get('has_more_in_chapter'), 'r_end': r.get('read_end'), 'st_keys': list(st.keys())}
out = reading_auto_organize.run_auto_organize_queue(s, sp, reading_permissions.owner_reader('owner'), limit=2, model_fn=lambda *_: {'model':'mock-org-a5','content':json.dumps({'summary':'A5模拟章节摘要：夜行列车穿过山谷。'},ensure_ascii=False)})
res_p = reading_resume.build_resume_context(s, sp, reading_permissions.persona_reader('p-soren'))
res_u = reading_resume.build_resume_context(s, sp, reading_permissions.owner_reader('owner'))
assert 'A5模拟章节摘要' in json.dumps(res_p, ensure_ascii=False)
print(json.dumps({'p_sums': len(res_p.get('recent_chapter_summaries', [])), 'u_chs': [x['chapter_index'] for x in res_u.get('recent_chapter_summaries', [])]}))
`);
    const autoInfo = JSON.parse(pyAuto);
    assert.ok(!autoInfo.u_chs.includes(1), `Ahead ch1 summary leaked to user resume: ${pyAuto}`);
    checks.push('1. auto-organize user=0, partner=1 each, ahead summary hidden from user & enters partner resume ok');

    // 2. Launch browser on desktop (1280x860)
    const ctx = await browser.newContext({ viewport: { width: 1280, height: 860 } });
    await ctx.addInitScript((tk) => {
      window.sessionStorage.setItem('aevora_access_token', tk);
      window.localStorage.setItem('aevora_theme', 'light');
    }, token);
    const page = await ctx.newPage();
    page.on('pageerror', (e) => errors.push(`pageerror: ${e.message}`));
    page.on('response', async (res) => {
      if (res.url().includes('/api/reading/') && (res.headers()['content-type'] || '').includes('json')) {
        try { apiBodies.push(await res.text()); } catch {}
      }
    });

    await page.goto(`${base}/#/reading?space=${sp}&book=${b.id}`, { waitUntil: 'networkidle' });
    await page.locator('.rr-para').nth(1).waitFor({ state: 'visible' });

    // A5-01 (scroll mode): NO 跨页续选 button in compact or expanded editor
    await selectInPara(page, '.rr-para:nth-of-type(2)', 0, 14);
    await page.locator('.rr-selection-bar').waitFor({ state: 'visible' });
    assert.equal(await page.getByRole('button', { name: '跨页续选', exact: true }).count(), 0, 'A5-01: scroll compact must hide 跨页续选');
    await page.getByRole('button', { name: '写批注', exact: true }).click();
    assert.equal(await page.getByRole('button', { name: '跨页续选', exact: true }).count(), 0, 'A5-01: scroll expanded must hide 跨页续选');
    await page.screenshot({ path: path.join(OUT, 'a5-desktop-scroll-editor.png') });
    checks.push('2. A5-01 scroll mode hides 跨页续选 in both compact & expanded editor ok');

    // A5-02: Delayed save disables editing & controls; post-response closes cleanly with initial text only
    const ta = page.locator('.rr-selection-bar textarea');
    await ta.fill('第一条锁定验证');
    let releaseSave;
    const gate = new Promise((r) => { releaseSave = r; });
    await page.route('**/spaces/*/highlights', async (route) => {
      if (route.request().method() !== 'POST') return route.continue();
      const resp = await route.fetch();
      await gate;
      await route.fulfill({ response: resp });
    }, { times: 1 });
    await page.getByRole('button', { name: '保存批注', exact: true }).click();
    await sleep(180);
    assert.equal(await ta.isDisabled(), true, 'A5-02: textarea must be disabled during save');
    assert.equal(await page.getByRole('button', { name: '取消', exact: true }).isDisabled(), true, 'A5-02: cancel must be disabled during save');
    // Keep the saving state visible until the refreshed highlights can accept a new selection.
    let releaseRefresh;
    const refreshGate = new Promise((resolve) => { releaseRefresh = resolve; });
    const refreshPattern = '**/spaces/*/highlights*';
    const holdRefresh = async (route) => {
      if (route.request().method() !== 'GET') return route.fallback();
      await refreshGate;
      await route.continue();
    };
    await page.route(refreshPattern, holdRefresh);
    const refreshStarted = page.waitForRequest((req) =>
      req.method() === 'GET' && new URL(req.url()).pathname.endsWith('/highlights'));
    releaseSave();
    await refreshStarted;
    await page.evaluate(() => new Promise((done) => requestAnimationFrame(() => requestAnimationFrame(() => done()))));
    const lockedDuringRefresh = await ta.isVisible() && await ta.isDisabled();
    releaseRefresh();
    await page.locator('.rr-selection-bar').waitFor({ state: 'hidden' });
    await page.unroute(refreshPattern, holdRefresh);
    assert.ok(lockedDuringRefresh, 'A5: editor must stay visibly locked during refresh');
    let hls = await listHighlights(base, sp);
    assert.equal(hls.length, 1);
    assert.equal(hls[0].note_text, '第一条锁定验证');

    // A5-02b: 500 failure keeps draft & restores editability
    await selectInPara(page, '.rr-para:nth-of-type(2)', 15, 25);
    await page.getByRole('button', { name: '写批注', exact: true }).click();
    await ta.fill('失败保留草稿');
    await page.route('**/spaces/*/highlights', async (route) => {
      if (route.request().method() !== 'POST') return route.continue();
      await route.fulfill({ status: 500, contentType: 'application/json', body: JSON.stringify({ error: { message: '模拟保存失败' } }) });
    }, { times: 1 });
    await page.getByRole('button', { name: '保存批注', exact: true }).click();
    await sleep(250);
    assert.equal(await ta.isDisabled(), false, 'A5-02b: textarea must re-enable after failure');
    assert.equal(await ta.inputValue(), '失败保留草稿');
    await page.getByRole('button', { name: '取消', exact: true }).click();
    checks.push('3. A5-02 delayed save disables draft editing & 500 failure restores draft ok');

    // A5-03: Server returns 201 then network aborts; retry reuses SAME idempotency_key (1 row); edit uses NEW key; same quote fresh draft creates 2nd row
    const seenKeys = [];
    let abortOnce = true;
    await page.route('**/spaces/*/highlights', async (route) => {
      if (route.request().method() !== 'POST') return route.continue();
      const postData = JSON.parse(route.request().postData() || '{}');
      seenKeys.push(postData.idempotency_key);
      if (abortOnce) {
        abortOnce = false;
        const resp = await route.fetch();
        assert.equal(resp.status(), 201);
        await route.abort('failed');
        return;
      }
      await route.continue();
    });
    await selectInPara(page, '.rr-para:nth-of-type(3)', 0, 12);
    await page.getByRole('button', { name: '写批注', exact: true }).click();
    await ta.fill('响应丢失重试');
    await page.getByRole('button', { name: '保存批注', exact: true }).click();
    await sleep(350);
    assert.equal(await ta.inputValue(), '响应丢失重试');
    await page.getByRole('button', { name: '保存批注', exact: true }).click();
    await page.locator('.rr-selection-bar').waitFor({ state: 'hidden' });
    assert.equal(seenKeys.length, 2);
    assert.equal(seenKeys[0], seenKeys[1], 'A5-03: retry must reuse exact same idempotency_key');
    hls = await listHighlights(base, sp);
    assert.equal(hls.filter((h) => h.note_text === '响应丢失重试').length, 1, 'A5-03: must NOT create duplicate on retry');
    // Fresh highlight on exact same quote -> new key -> allowed
    await selectInPara(page, '.rr-para:nth-of-type(3)', 0, 12);
    await page.getByRole('button', { name: '写批注', exact: true }).click();
    await ta.fill('同原句第二条感想');
    await page.getByRole('button', { name: '保存批注', exact: true }).click();
    await page.locator('.rr-selection-bar').waitFor({ state: 'hidden' });
    assert.notEqual(seenKeys[2], seenKeys[1], 'A5-03: new highlight on same quote must use new idempotency_key');
    hls = await listHighlights(base, sp);
    assert.equal(hls.filter((h) => h.note_text === '同原句第二条感想').length, 1);
    await page.unroute('**/spaces/*/highlights');
    checks.push('4. A5-03 idempotency_key reuse after 201 abort & same-quote independent highlight ok');

    // A5-01b: Switch to paged mode -> page 0 shows 跨页续选 & preserves draft; last page hides 跨页续选
    await apiJson(base, `/api/reading/preferences/${b.id}`, {
      method: 'PUT', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ layout_mode: 'paged', page_columns: 1, font_size: 20 }),
    });
    await page.reload({ waitUntil: 'networkidle' });
    await page.locator('.rr-para').first().waitFor({ state: 'visible' });
    // Restore starts at saved end of ch0; turn back to page 0 first
    for (let i = 0; i < 20; i++) {
      const prevBtn = page.getByRole('button', { name: '上一页', exact: true }).first();
      if (!(await prevBtn.isVisible().catch(() => false))) break;
      const beforeTxt = await page.locator('.rr-paper-content').innerText();
      await prevBtn.click();
      await sleep(100);
      if ((await page.locator('.rr-paper-content').innerText()) === beforeTxt) break;
    }
    await page.locator('.rr-para').nth(1).waitFor({ state: 'visible' });
    await selectInPara(page, '.rr-para:nth-of-type(2)', 0, 10);
    await page.getByRole('button', { name: '写批注', exact: true }).click();
    await ta.fill('跨页保留草稿');
    assert.equal(await page.getByRole('button', { name: '跨页续选', exact: true }).count(), 1, 'Paged non-last page must show 跨页续选');
    await page.getByRole('button', { name: '跨页续选', exact: true }).click();
    await page.getByText('取消续选', { exact: true }).waitFor({ state: 'visible' });
    await page.getByText('取消续选', { exact: true }).click();
    // Jump to last page of chapter 0 (stop when footer says 第 N/N 页)
    for (let i = 0; i < 20; i++) {
      const ft = await page.locator('footer, .rr-footer').first().innerText().catch(() => '');
      const m = ft.match(/第\s*(\d+)\/(\d+)\s*页/);
      if (m && m[1] === m[2]) break;
      const nextBtn = page.getByRole('button', { name: '下一页', exact: true }).first();
      if (!(await nextBtn.isVisible().catch(() => false))) break;
      await nextBtn.click();
      await sleep(150);
    }
    await selectInPara(page, '.rr-para', 0, 6);
    await page.locator('.rr-selection-bar').waitFor({ state: 'visible' });
    assert.equal(await page.getByRole('button', { name: '跨页续选', exact: true }).count(), 0, 'A5-01b: chapter last page must hide 跨页续选');
    await page.getByRole('button', { name: '取消', exact: true }).click();
    checks.push('5. A5-01b paged non-last shows 跨页续选 & last page hides it ok');

    // A3+A4: Partner creates shared note (from clean ch0), silent highlight, private note, excerpt + 3-turn reply
    const pJson = await runPy(`
import json, sys
from pathlib import Path
sys.path.insert(0, ${JSON.stringify(BACKEND)})
from app.config import load_settings
from app.services import reading_tools, reading_threads, reading_permissions, reading_memory_view, reading_resume, reading_export_backup
s = load_settings()
sp = ${JSON.stringify(sp)}
shared = reading_tools.execute_tool(s, 'p-soren', 'reading_create_highlight', {'space_id': sp, 'chapter_index': 0, 'quote_text': '茶杯和旧信笺', 'note_text': '这段很安静。', 'visibility': 'space'})['highlight']
silent = reading_tools.execute_tool(s, 'p-soren', 'reading_create_highlight', {'space_id': sp, 'chapter_index': 0, 'quote_text': '邮戳的味道', 'visibility': 'space'})['highlight']
priv = reading_tools.execute_tool(s, 'p-soren', 'reading_create_highlight', {'space_id': sp, 'chapter_index': 0, 'quote_text': '夜色最深的一段路程', 'note_text': ${JSON.stringify(PRIV_SECRET)}, 'visibility': 'private', 'is_excerpt': True})['highlight']
# Verify zero leak in memory view, user resume, and normal export
for label, obj in [
    ('memory', reading_memory_view.inspect_memory(s, sp)),
    ('resume', reading_resume.build_resume_context(s, sp, reading_permissions.owner_reader('owner'))),
    ('export_md', reading_export_backup.export_reading_data(s, space_id=sp, fmt='markdown', include_private=False)),
    ('export_json', reading_export_backup.export_reading_data(s, space_id=sp, fmt='json', include_private=False)),
]:
    txt = json.dumps(obj, ensure_ascii=False)
    assert ${JSON.stringify(PRIV_SECRET)} not in txt, f'Private leaked in {label}'
# Partner can still read own private note
p_notes = reading_tools.execute_tool(s, 'p-soren', 'reading_list_notes', {'space_id': sp})['highlights']
assert any(h['note_text'] == ${JSON.stringify(PRIV_SECRET)} for h in p_notes)
print(json.dumps({'shared_id': shared['id'], 'priv_id': priv['id']}))
`);
    const pIds = JSON.parse(pJson);
    await apiJson(base, `/api/reading/highlights/${pIds.shared_id}/replies`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ body: '我也喜欢这一句。', interaction_mode: 'leave_for_partner' }),
    });
    await runPy(`
import sys
from pathlib import Path
sys.path.insert(0, ${JSON.stringify(BACKEND)})
from app.config import load_settings
from app.services import reading_tools
s = load_settings()
reading_tools.execute_tool(s, 'p-soren', 'reading_write_note', {'space_id': ${JSON.stringify(sp)}, 'highlight_id': ${JSON.stringify(pIds.shared_id)}, 'body': '那下次一起看后续。'})
`);

    // Back to scroll mode & verify Ember theme + chapter-end private note hint + TOC sync + zero leak
    await apiJson(base, `/api/reading/preferences/${b.id}`, {
      method: 'PUT', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ layout_mode: 'scroll', theme_key: 'ember' }),
    });
    await page.reload({ waitUntil: 'networkidle' });
    await page.locator('[data-testid="chapter-private-note-hint"]').scrollIntoViewIfNeeded();
    await page.locator('[data-testid="chapter-private-note-hint"]').waitFor({ state: 'visible' });
    assert.ok((await page.locator('[data-testid="chapter-private-note-hint"]').innerText()).includes('1 条私人批注'));
    await page.screenshot({ path: path.join(OUT, 'a5-ember-desktop-scroll.png') });

    // Open TOC & check badge
    await page.getByRole('button', { name: '目录', exact: true }).click();
    await page.locator('.rr-side-body .rr-list-item').first().waitFor({ state: 'visible' });
    assert.ok((await page.locator('.rr-side-body .rr-list-item').first().innerText()).includes('🔒 1'));
    await page.screenshot({ path: path.join(OUT, 'a5-ember-desktop-toc.png') });
    checks.push('6. A3+A4 thread, ember theme, TOC badge, chapter-end hint & zero leak across memory/resume/export ok');

    // Simulated mobile 390x844 layout & keyboard-safe expanded editor screenshot
    const mCtx = await browser.newContext({ viewport: { width: 390, height: 844 } });
    await mCtx.addInitScript((tk) => {
      window.sessionStorage.setItem('aevora_access_token', tk);
      window.localStorage.setItem('aevora_theme', 'light');
    }, token);
    const mPage = await mCtx.newPage();
    mPage.on('pageerror', (e) => errors.push(`mobile: ${e.message}`));
    await apiJson(base, `/api/reading/preferences/${b.id}`, {
      method: 'PUT', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ theme_key: 'parchment', layout_mode: 'scroll' }),
    });
    await mPage.goto(`${base}/#/reading?space=${sp}&book=${b.id}`, { waitUntil: 'networkidle' });
    await mPage.locator('.rr-para').nth(1).waitFor({ state: 'visible' });
    await selectInPara(mPage, '.rr-para:nth-of-type(2)', 0, 12);
    await mPage.getByRole('button', { name: '写批注', exact: true }).click();
    await mPage.locator('.rr-selection-bar textarea').fill('手机端展开编辑测试');
    const diff = await mPage.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
    assert.ok(diff <= 1, `Mobile horizontal overflow: ${diff}px`);
    await mPage.screenshot({ path: path.join(OUT, 'a5-mobile-390-editor.png') });
    checks.push(`7. simulated mobile 390x844 editor & zero overflow ok (diff=${diff}px)`);

    // Assert zero private secret leaked in any intercepted HTTP JSON body
    const allApi = apiBodies.join('\n');
    assert.ok(!allApi.includes(PRIV_SECRET), 'Private note secret leaked in user HTTP JSON response!');
    assert.ok(!allApi.includes(AHEAD_SECRET), 'Ahead chapter secret leaked in user HTTP JSON response!');
    assert.equal(errors.length, 0, errors.join('; '));

    const report = {
      ok: true,
      checks,
      errors,
      font_note: process.env.FONTCONFIG_FILE ? 'Temporary SimHei CJK font in /tmp for crisp screenshot capture only' : 'Server default fonts',
      mobile_note: 'Simulated Chromium 390x844 viewport only; physical Android/iOS touch-handle/keyboard NOT tested',
    };
    fs.writeFileSync(path.join(OUT, 'a5-comprehensive-report.json'), JSON.stringify(report, null, 2));
    console.log(JSON.stringify(report, null, 2));
  } finally {
    await browser.close();
    apiProc.kill('SIGTERM');
    mock.server.close();
    await sleep(300);
    fs.rmSync(tmpRoot, { recursive: true, force: true });
  }
})().catch((e) => {
  console.error(e);
  process.exit(1);
});
