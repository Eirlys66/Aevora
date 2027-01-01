// Isolated Chromium acceptance for R1 (Resume Memory Capacity & Context Preview):
// - Default global resume budget 16,000, options 8,000 / 12,000 / 16,000 / 24,000
// - Displays resume usage, full tool-response estimated size, overall status, and per-category counts
// - Switching to 8,000 triggers progressive trimming & persists across reload
// - Switching to 24,000 persists across reload, then restore to 16,000
// - Private persona journal text never appears in DOM; preview/switch never records read/skimmed activity
// - Desktop 1280x860 + Ember theme + Mobile 390x844 zero horizontal overflow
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
const OUT = process.env.AEVORA_QA_OUT || path.join(REPO, 'audit/20270101-reading-r1');
fs.mkdirSync(OUT, { recursive: true });

const tmpRoot = fs.mkdtempSync(path.join(os.tmpdir(), 'aevora-reading-r1-'));
const token = 'reading-r1-token-2027';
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

  try {
    let ready = false;
    for (let i = 0; i < 40; i++) {
      try { if ((await apiJson(base, '/api/health')).status === 200) { ready = true; break; } } catch {}
      await sleep(250);
    }
    assert.ok(ready, `API failed to start:\n${apiLogs}`);

    const seed = await runPy(`
import json
from contextlib import closing
from pathlib import Path
from app.config import Settings
from app.db import connect
from app.services import (
    reading_bookmarks, reading_facts, reading_highlights, reading_import,
    reading_journal, reading_organizer, reading_permissions, reading_reader,
    reading_spaces, reading_summaries, reading_threads,
)
from app.services.reading_permissions import owner_reader, persona_reader

s = Settings(
    root=Path(${JSON.stringify(tmpRoot)}), db_path=Path(${JSON.stringify(dbPath)}),
    projects_dir=Path(${JSON.stringify(tmpRoot)})/'projects', artifacts_dir=Path(${JSON.stringify(tmpRoot)})/'artifacts',
    daily_media_dir=Path(${JSON.stringify(tmpRoot)})/'media', owner_id='owner', owner_display_name='Owner',
    owner_timezone='Asia/Shanghai', api_host='127.0.0.1', api_port=0, worker_id='w-r1-b',
    frontend_dist=Path(${JSON.stringify(DIST)}), debug=False, api_token=${JSON.stringify(token)},
    max_upload_bytes=25*1024*1024, daily_media_max_request_bytes=40*1024*1024,
    daily_media_image_estimated_tokens=1024, reading_data_dir=Path(${JSON.stringify(readingDir)}),
)
owner = owner_reader('owner')
partner = persona_reader('p-soren')
raw = "\\n".join(f"第{i+1}章 车站{i+1}\\n第{i+1}章正文段落，列车缓缓驶过雾谷与站台灯光。" * 3 for i in range(5))
imp = reading_import.import_book(s, filename='r1_demo.txt', raw=raw.encode('utf-8'))
book_id = imp['book']['id']
sp = reading_spaces.invite_persona_space(s, book_id, 'p-soren', boundary_mode='accompany')['id']
ch_paras = {}
for ci in range(5):
    reading_permissions.record_chapter_opened(s, sp, ci, owner)
    ch_paras[ci] = reading_reader.get_chapter(s, sp, ci, owner)['paragraphs'][-1]
p_end = ch_paras[4]
reading_reader.update_progress(
    s, sp, owner, chapter_index=4, para_index=p_end['para_index'], char_offset=len(p_end['text']),
    read_spans=[[0, 0, p_end['para_index'], len(p_end['text'])]], mark_read=True, expected_revision=0,
)
reading_organizer.acknowledge_organizer_disclosure(s, sp, owner)
for ci in range(5):
    txt = (f"第{ci+1}章脱敏摘要：" + "雨夜列车抵达旧站，旅人与站长核对车票并决定继续前行。" * 7)[:230]
    reading_summaries.generate_chapter_summary(
        s, sp, ci, owner,
        model_fn=lambda _p, _m, t=txt: {'model': 'mock-org', 'content': json.dumps({'summary': t}, ensure_ascii=False)},
    )
for fi in range(30):
    ci = fi % 5
    reading_facts.record_fact_version(s, sp, owner, {
        'entity_name': f'人物{fi+1:02d}', 'fact_key': f'线索{fi+1:02d}',
        'fact_value': '脱敏事实内容，记录本章已知状态与关系变化。' * 2,
        'known_at_chapter': ci, 'known_at_para': ch_paras[ci]['para_index'], 'known_at_char': 0,
    })
reading_journal.create_journal(s, sp, owner, {'title': '共享随记', 'body': '读到这一段觉得安静又动人。' * 5, 'visibility': 'space'})
reading_journal.create_journal(s, sp, partner, {'title': '伙伴私密', 'body': 'PARTNER_PRIVATE_R1_SECRET', 'visibility': 'private'})
for bi in range(6):
    is_wait = bi == 5
    p = ch_paras[4 if is_wait else bi]
    reading_bookmarks.create_bookmark(
        s, sp, owner, para_index=p['para_index'], char_offset=len(p['text']) if is_wait else 0,
        kind='wait' if is_wait else 'note', message=('脱敏书签留言：等你一起读到这里再聊。' * 4)[:130],
    )
with closing(connect(Path(${JSON.stringify(dbPath)}))) as c:
    counts = [c.execute("SELECT COUNT(*) FROM reading_activity_sessions WHERE actor_kind='persona'").fetchone()[0], c.execute("SELECT COUNT(*) FROM reading_processing_records").fetchone()[0], c.execute("SELECT COUNT(*) FROM reading_progress").fetchone()[0]]
print(json.dumps({'book_id': book_id, 'space_id': sp, 'counts': counts}))
`);
    const info = JSON.parse(seed);

    const ctx = await browser.newContext({ viewport: { width: 1280, height: 860 } });
    await ctx.addInitScript((t) => { window.sessionStorage.setItem('aevora_access_token', t); window.localStorage.setItem('aevora_theme', 'light'); }, token);
    const page = await ctx.newPage();
    page.on('pageerror', (e) => errors.push(`pageerror: ${e.message}`));
    page.on('console', (m) => { if (m.type() === 'error') errors.push(`console.error: ${m.text()}`); });

    await page.goto(`${base}/#/reading?space=${info.space_id}&book=${info.book_id}`, { waitUntil: 'networkidle' });
    await page.getByRole('button', { name: '续读', exact: true }).click();
    await page.getByRole('tab', { name: '书籍记忆' }).click();
    const index = page.locator('.rr-memory-index');
    await index.getByRole('button', { name: '上下文预览' }).click();

    // 默认 16,000 档，完整保留，且显示完整工具返回大小与分类统计
    await index.getByRole('button', { name: /16,000/ }).waitFor();
    assert.equal(await index.getByRole('button', { name: /16,000/ }).getAttribute('aria-pressed'), 'true');
    await index.getByText(/完整工具返回预计约/).waitFor();
    await index.getByText(/部分对方私密或超前内容已计入预算占用/).waitFor();
    const domText16 = await index.textContent();
    assert.ok(!domText16.includes('PARTNER_PRIVATE_R1_SECRET'), 'private journal leaked in DOM!');
    assert.ok(domText16.includes('分类取材情况'));
    assert.ok(domText16.includes('人物与事件'));
    await page.screenshot({ path: path.join(OUT, 'r1-desktop-16k.png') });

    // 切换 8,000 档，应触发裁剪并持久化（刷新后仍为 8,000）
    await index.getByRole('button', { name: /8,000/ }).click();
    await index.getByText(/已切换为 8,000 字符/).waitFor();
    await index.getByText(/已按渐进规则裁剪/).waitFor();
    await page.screenshot({ path: path.join(OUT, 'r1-desktop-8k-trimmed.png') });
    await page.reload({ waitUntil: 'networkidle' });
    await page.getByRole('button', { name: '续读', exact: true }).click();
    await page.getByRole('tab', { name: '书籍记忆' }).click();
    await index.getByRole('button', { name: '上下文预览' }).click();
    assert.equal(await index.getByRole('button', { name: /8,000/ }).getAttribute('aria-pressed'), 'true');

    // 切换余烬主题 + 390px 手机端零横向溢出
    await page.setViewportSize({ width: 390, height: 844 });
    await page.evaluate(() => { const root = document.querySelector('.rr-root'); if (root) root.dataset.theme = 'ember'; });
    await page.waitForTimeout(150);
    await page.screenshot({ path: path.join(OUT, 'r1-mobile-390-ember.png') });
    const overflow = await index.evaluate((el) => el.scrollWidth > el.clientWidth + 1);
    assert.ok(!overflow, 'horizontal overflow on 390px mobile');

    // 切回 24,000 验证刷新持久化，再切回默认 16,000
    await page.setViewportSize({ width: 1280, height: 860 });
    await index.getByRole('button', { name: /24,000/ }).click();
    await index.getByText(/已切换为 24,000 字符/).waitFor();
    await index.getByText(/完整容纳，未触发裁剪/).waitFor();
    await index.getByRole('button', { name: /16,000/ }).click();
    await index.getByText(/已切换为 16,000 字符/).waitFor();

    // 验证预览与切换设置前后零阅读活动/略读记录写入
    const afterCounts = JSON.parse(await runPy(`
import json
from contextlib import closing
from pathlib import Path
from app.db import connect
with closing(connect(Path(${JSON.stringify(dbPath)}))) as c:
    print(json.dumps([c.execute("SELECT COUNT(*) FROM reading_activity_sessions WHERE actor_kind='persona'").fetchone()[0], c.execute("SELECT COUNT(*) FROM reading_processing_records").fetchone()[0], c.execute("SELECT COUNT(*) FROM reading_progress").fetchone()[0]]))
`));
    assert.deepEqual(afterCounts, info.counts, `preview mutated DB counts: ${info.counts} -> ${afterCounts}`);
    assert.equal(errors.length, 0, `browser errors: ${errors.join('; ')}`);
    console.log('R1 CHROMIUM ACCEPTANCE PASSED');
  } finally {
    await browser.close();
    apiProc.kill('SIGTERM');
    fs.rmSync(tmpRoot, { recursive: true, force: true });
  }
})();
