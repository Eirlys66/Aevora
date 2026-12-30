// Isolated Chromium acceptance for Phase 4D (including P4D-01..06 wrap-up):
// - Real reader foreground reading duration flush (NO pre-seeded activity rows!)
// - Real persona reading_read_range / reading_update_progress(mark_round_completed) / reading_add_memorial_item
// - Reread Round 2 preserves historical「第一本共同读完的书」badge
// - Memorial page Book A/B draft isolation & delayed detail fetch race guard
// - Source picker + jump back to reader
// - Markdown export preview (threads, invitation responses, stats) + real file download + .zip warning
// - 390px mobile zero-overflow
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
const OUT = process.env.AEVORA_QA_OUT || path.join(REPO, 'audit/20261227-reading-phase4d-memorial');
fs.mkdirSync(OUT, { recursive: true });

const tmpRoot = fs.mkdtempSync(path.join(os.tmpdir(), 'aevora-reading-p4d-'));
const token = 'reading-p4d-token-2026';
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
  const checks = [];

  try {
    let ready = false;
    for (let i = 0; i < 40; i++) {
      try { if ((await apiJson(base, '/api/health')).status === 200) { ready = true; break; } } catch {}
      await sleep(250);
    }
    assert.ok(ready, `API failed to start:\n${apiLogs}`);

    // 导入两本书（A 与 B），零预填阅读时长、零预填完成记录！
    const impA = new FormData();
    impA.append('title', '雾中车站');
    impA.append('author', '林晚');
    impA.append('file', new Blob(['第一章 站台\n\n汽笛响过，月台上的灯缓缓亮起。列车停在雾里，安静等待出发。'], { type: 'text/plain' }), 'fog.txt');
    const bA = (await apiJson(base, '/api/reading/books/import', { method: 'POST', body: impA })).json.book;
    const spA = (await apiJson(base, `/api/reading/books/${bA.id}/spaces/invite`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ persona_id: 'p-soren', boundary_mode: 'accompany' }),
    })).json.space.id;

    const impB = new FormData();
    impB.append('title', '海边灯塔');
    impB.append('author', '程远');
    impB.append('file', new Blob(['第一章 潮声\n\n灯塔每隔三秒掠过海面一次，照亮远方的浪花。'], { type: 'text/plain' }), 'tower.txt');
    const bB = (await apiJson(base, '/api/reading/books/import', { method: 'POST', body: impB })).json.book;
    const spB = (await apiJson(base, `/api/reading/books/${bB.id}/spaces/invite`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ persona_id: 'p-soren', boundary_mode: 'accompany' }),
    })).json.space.id;

    // 仅种一条邀请与一条后台整理记录，阅读时长与完成记录全部由真实阅读器操作与真实人格工具产生！
    const setupOut = await runPy(`
from contextlib import closing
from pathlib import Path
import json
from app.config import Settings
from app.db import connect, tx
from app.services import reading_invitations, reading_organizer
s = Settings(root=Path(${JSON.stringify(tmpRoot)}), db_path=Path(${JSON.stringify(dbPath)}), projects_dir=Path(${JSON.stringify(tmpRoot)})/'p', artifacts_dir=Path(${JSON.stringify(tmpRoot)})/'a', daily_media_dir=Path(${JSON.stringify(tmpRoot)})/'m', owner_id='owner', owner_display_name='旅人', owner_timezone='Asia/Shanghai', api_host='127.0.0.1', api_port=0, worker_id='w', frontend_dist=Path(${JSON.stringify(DIST)}), debug=False, api_token=${JSON.stringify(token)}, max_upload_bytes=25000000, daily_media_max_request_bytes=40000000, daily_media_image_estimated_tokens=1024, reading_data_dir=Path(${JSON.stringify(readingDir)}))
with closing(connect(s.db_path)) as c, tx(c):
    vr = c.execute("SELECT current_version_id FROM reading_books WHERE id = ?", (${JSON.stringify(bA.id)},)).fetchone()[0]
    reading_organizer.record_engagement(c, space_id=${JSON.stringify(spA)}, book_id=${JSON.stringify(bA.id)}, version_id=vr, round_number=1, actor_kind="system", actor_id="org", engagement_kind="organized", chapter_index=0, target_kind="chapter_summary", target_id="sum_0")
inv = reading_invitations.send_invitation(s, book_id=${JSON.stringify(bA.id)}, persona_id="p-soren", sender_kind="user", sender_id="owner", invitation_text="纪念互链邀请", post_to_chat=False)
reading_invitations.respond_invitation(s, inv["id"], actor_kind="persona", actor_id="p-soren", action="accepted", note="好呀，一起翻开第一章")
print(json.dumps({"inv_id": inv["id"]}))
`);
    assert.ok(JSON.parse(setupOut).inv_id);

    const ctx = await browser.newContext({ viewport: { width: 1280, height: 860 }, acceptDownloads: true });
    await ctx.addInitScript((tk) => {
      window.sessionStorage.setItem('aevora_access_token', tk);
      window.localStorage.setItem('aevora_theme', 'light');
    }, token);
    const page = await ctx.newPage();
    page.on('pageerror', (e) => errors.push(`pageerror: ${e.message}`));
    page.on('console', (m) => { if (m.type() === 'error') errors.push(`console.error: ${m.text()}`); });

    const activityPosts = [];
    page.on('request', (req) => {
      if (req.method() === 'POST' && req.url().includes('/activity')) {
        activityPosts.push(req.postDataJSON());
      }
    });

    // 1. P4C-05: 书架推荐表单可选关联书架书籍
    await page.goto(`${base}/#/reading?persona=p-soren`, { waitUntil: 'networkidle' });
    await page.getByLabel('关联书架书籍').selectOption(bA.id);
    assert.equal(await page.getByPlaceholder('推荐书名').inputValue(), '雾中车站');
    checks.push('P4C-05 shelf recommendation optional book link ok');

    // 2. P4D-02 真实阅读器前台停留计时 -> 返回书架自动上报 activity
    await page.goto(`${base}/#/reading?space=${spA}&book=${bA.id}`, { waitUntil: 'networkidle' });
    await page.locator('.rr-para').first().waitFor({ state: 'visible' });
    await sleep(2200);
    await page.getByRole('button', { name: '返回书架' }).click();
    await sleep(600);
    assert.ok(activityPosts.length >= 1, `Expected real activity POST from reader, got ${activityPosts.length}`);
    assert.ok(activityPosts.some((p) => Number(p.active_seconds) >= 1), `Expected active_seconds >= 1, got ${JSON.stringify(activityPosts)}`);
    checks.push(`P4D-02 real reader foreground duration flushed: ${JSON.stringify(activityPosts)}`);

    // 3. 在同一本书建立一条共享划线、一条公开回复、以及触发真实人格工具：
    //    reading_read_range / reading_update_progress(mark_round_completed=True) / reading_add_memorial_item
    await runPy(`
from pathlib import Path
from app.config import Settings
from app.services import reading_highlights, reading_permissions, reading_reader, reading_threads, reading_tools, reading_journal
s = Settings(root=Path(${JSON.stringify(tmpRoot)}), db_path=Path(${JSON.stringify(dbPath)}), projects_dir=Path(${JSON.stringify(tmpRoot)})/'p', artifacts_dir=Path(${JSON.stringify(tmpRoot)})/'a', daily_media_dir=Path(${JSON.stringify(tmpRoot)})/'m', owner_id='owner', owner_display_name='旅人', owner_timezone='Asia/Shanghai', api_host='127.0.0.1', api_port=0, worker_id='w', frontend_dist=Path(${JSON.stringify(DIST)}), debug=False, api_token=${JSON.stringify(token)}, max_upload_bytes=25000000, daily_media_max_request_bytes=40000000, daily_media_image_estimated_tokens=1024, reading_data_dir=Path(${JSON.stringify(readingDir)}))
owner = reading_permissions.owner_reader('owner')
persona = reading_permissions.persona_reader('p-soren')
reading_permissions.record_chapter_opened(s, ${JSON.stringify(spA)}, 0, owner)
p0 = reading_reader.get_chapter(s, ${JSON.stringify(spA)}, 0, owner)['paragraphs'][0]
hl = reading_highlights.create_highlight(s, ${JSON.stringify(spA)}, owner, {
    'start_para_index': p0['para_index'], 'start_char_offset': 0,
    'end_para_index': p0['para_index'], 'end_char_offset': 6,
    'visibility': 'space', 'note_text': '开篇站台灯光',
})
reading_threads.add_reply(s, hl['id'], persona, body='灯亮起来的时候很温柔')
reading_tools.execute_tool(s, 'p-soren', 'reading_read_range', {'space_id': ${JSON.stringify(spA)}, 'chapter_index': 0})
reading_tools.execute_tool(s, 'p-soren', 'reading_update_progress', {
    'space_id': ${JSON.stringify(spA)}, 'chapter_index': 0, 'para_index': 0,
    'mark_round_completed': True, 'completion_note': '我读完第一轮了',
})
reading_tools.execute_tool(s, 'p-soren', 'reading_add_memorial_item', {
    'space_id': ${JSON.stringify(spA)}, 'kind': 'one_liner', 'title': '伙伴的话',
    'body': '雾里等车的那一段让我记很久。', 'source_kind': 'highlight', 'source_id': hl['id'],
})
reading_journal.create_journal(s, ${JSON.stringify(spA)}, owner, {
    'title': '雾站夜记', 'body': '汽笛散开后，这一篇手记必须能从回到来源直接打开正文。', 'visibility': 'space',
})
`);

    // 读者观察同一轮手记及真实前情投影，不直接写入摘要或活动记录。
    await page.goto(`${base}/#/reading?space=${spA}&book=${bA.id}`, { waitUntil: 'networkidle' });
    await page.reload({ waitUntil: "networkidle" });
    await page.getByRole('button', {name: '续读', exact: true}).click();
    await page.getByRole('tab', {name: '续读与摘要'}).click();
    const incremental = page.getByRole('checkbox', {name: '允许本轮自动整理阶段和讨论'});
    await incremental.waitFor();
    assert.ok(!await incremental.isChecked() && await incremental.isDisabled());
    await page.getByText(/可能增加多次调用费用/).waitFor();
    await page.getByRole('tab', {name: '书籍记忆'}).click();
    const index = page.locator('.rr-memory-index');
    await index.getByRole('searchbox').fill('雾站夜记');
    await index.getByText(/我 · 雾站夜记/).click();
    await index.getByText(/汽笛散开后/).waitFor();
    await index.getByRole('button', {name: '上下文预览'}).click();
    await index.getByText(/汽笛散开后/).waitFor();
    await page.setViewportSize({ width: 390, height: 844 });
    await page.screenshot({path: path.join(OUT, 'book-memory.png')});
    assert.ok(await index.evaluate(el => el.scrollWidth <= el.clientWidth + 1));
    await page.setViewportSize({ width: 1280, height: 860 });
    await page.getByRole('button', {name: '收起侧栏'}).click();
    await page.getByRole('button', {name: '返回书架'}).click();
    checks.push('Book memory index, search and persona resume preview passed');

    async function openFirstBookMemorial() {
      await page.getByRole('button', { name: '我们读过的书' }).click();
      // 两本书可在同一秒导入，当前默认选中项取决于书架排序。
      await page.getByRole('button', { name: /《雾中车站》/ }).click();
      await page.getByRole('heading', { name: '《雾中车站》' }).waitFor({ state: 'visible' });
    }

    // 4. 打开「我们读过的书」纪念页，验证：
    //    - 伙伴自愿留下的纪念条目可见
    //    - 用户标记读完 -> 「第一本共同读完的书」
    //    - P4D-03 开启第 2 轮重读后「第一本共同读完的书」仍保留
    await openFirstBookMemorial();
    await page.getByText('雾里等车的那一段让我记很久。').waitFor({ state: 'visible' });
    await page.getByRole('button', { name: '标记我已读完' }).click();
    await page.getByText('第一本共同读完的书').waitFor({ state: 'visible' });

    // 开启第 2 轮重读并刷新确认第一本共同读完徽章保留
    await runPy(`
from pathlib import Path
from app.config import Settings
from app.services import reading_journal, reading_permissions
s = Settings(root=Path(${JSON.stringify(tmpRoot)}), db_path=Path(${JSON.stringify(dbPath)}), projects_dir=Path(${JSON.stringify(tmpRoot)})/'p', artifacts_dir=Path(${JSON.stringify(tmpRoot)})/'a', daily_media_dir=Path(${JSON.stringify(tmpRoot)})/'m', owner_id='owner', owner_display_name='旅人', owner_timezone='Asia/Shanghai', api_host='127.0.0.1', api_port=0, worker_id='w', frontend_dist=Path(${JSON.stringify(DIST)}), debug=False, api_token=${JSON.stringify(token)}, max_upload_bytes=25000000, daily_media_max_request_bytes=40000000, daily_media_image_estimated_tokens=1024, reading_data_dir=Path(${JSON.stringify(readingDir)}))
reading_journal.start_reread_round(s, ${JSON.stringify(spA)}, reading_permissions.owner_reader('owner'), confirm=True)
`);
    await page.reload({ waitUntil: 'networkidle' });
    await openFirstBookMemorial();
    await page.getByText('第一本共同读完的书').waitFor({ state: 'visible' });
    await page.getByText('第 2 轮重读中').waitFor({ state: 'visible' });
    checks.push('P4D-03 persona tool completion + reread preserves first joint book badge');

    // 5. P4D-06 来源选择 + 添加条目 + 回到来源跳转验证
    const srcSelect = page.getByLabel('关联来源');
    await srcSelect.locator('option[value^="highlight:"]').first().waitFor({ state: 'attached' });
    const optVals = await srcSelect.locator('option').evaluateAll((els) => els.map((e) => e.value));
    const hlOpt = optVals.find((v) => v.startsWith('highlight:'));
    assert.ok(hlOpt, `Expected highlight option in source picker, got ${JSON.stringify(optVals)}`);
    await srcSelect.selectOption(hlOpt);
    await page.getByPlaceholder('标题（可选）').fill('开篇站台');
    await page.getByPlaceholder('写下你们明确说过或选定的内容…').fill('汽笛声很安静，下次还想再翻。');
    await page.getByRole('button', { name: '添加条目' }).click();
    await page.getByText('汽笛声很安静，下次还想再翻。').waitFor({ state: 'visible' });
    await page.screenshot({ path: path.join(OUT, 'memorial-desktop.png'), fullPage: false });

    // 验证「回到来源」能跳回阅读器
    await page.getByRole('button', { name: '回到来源' }).first().click();
    await page.locator('.rr-para').first().waitFor({ state: 'visible' });

    // P4D-06 补验：关联手记后点击「回到来源」应直接打开对应手记并展示标题与正文
    await page.getByRole('button', { name: '返回书架' }).click();
    await openFirstBookMemorial();
    const srcSelectJ = page.getByLabel('关联来源');
    await srcSelectJ.locator('option[value^="journal:"]').first().waitFor({ state: 'attached' });
    const jVals = await srcSelectJ.locator('option').evaluateAll((els) => els.map((e) => e.value));
    const jOpt = jVals.find((v) => v.startsWith('journal:'));
    assert.ok(jOpt, `Expected journal option in source picker, got ${JSON.stringify(jVals)}`);
    await srcSelectJ.selectOption(jOpt);
    await page.getByPlaceholder('标题（可选）').fill('手记直达验证');
    await page.getByPlaceholder('写下你们明确说过或选定的内容…').fill('点这里应直接看到手记全文');
    await page.getByRole('button', { name: '添加条目' }).click();
    const jCard = page.locator('.mem-entry', { hasText: '点这里应直接看到手记全文' });
    await jCard.waitFor({ state: 'visible' });
    await jCard.getByRole('button', { name: '回到来源' }).click();
    await page.getByRole('dialog', { name: '续读与记忆' }).waitFor({ state: 'visible' });
    await page.getByText('雾站夜记').waitFor({ state: 'visible' });
    await page.getByText('汽笛散开后，这一篇手记必须能从回到来源直接打开正文。').waitFor({ state: 'visible' });
    await page.getByText('已定位').waitFor({ state: 'visible' });
    checks.push('P4D-06 source picker + highlight jump + journal exact deep-link ok');

    // 6. P4D-04 跨书草稿隔离与迟到响应保护
    await page.getByRole('button', { name: '返回书架' }).click();
    await openFirstBookMemorial();
    await page.getByPlaceholder('写下你们明确说过或选定的内容…').fill('雾中车站草稿_A_DRAFT');
    await page.getByRole('button', { name: /《海边灯塔》/ }).click();
    await page.getByRole('heading', { name: '《海边灯塔》' }).waitFor({ state: 'visible' });
    assert.equal(await page.getByPlaceholder('写下你们明确说过或选定的内容…').inputValue(), '', 'Draft from Book A leaked into Book B!');
    await page.getByPlaceholder('写下你们明确说过或选定的内容…').fill('海边灯塔自己的笔记_B');
    await page.getByRole('button', { name: '添加条目' }).click();
    await page.getByText('海边灯塔自己的笔记_B').waitFor({ state: 'visible' });
    assert.equal(await page.getByText('雾中车站草稿_A_DRAFT').count(), 0);

    // 延迟返回测试：对雾中车站详情请求注入延迟，先切 A 再迅速切回 B，确认迟到 A 响应不覆盖 B
    await page.route(`**/api/reading/spaces/${spA}/memorial*`, async (route) => {
      await sleep(500);
      await route.continue();
    });
    await page.getByRole('button', { name: /《雾中车站》/ }).click();
    await sleep(60);
    await page.getByRole('button', { name: /《海边灯塔》/ }).click();
    await sleep(700);
    await page.getByRole('heading', { name: '《海边灯塔》' }).waitFor({ state: 'visible' });
    assert.equal(await page.getByRole('heading', { name: '《雾中车站》' }).count(), 0);
    await page.unroute(`**/api/reading/spaces/${spA}/memorial*`);
    checks.push('P4D-04 cross-book draft isolation and delayed response guard ok');

    // 7. 统计与日历（来自真实阅读器时长 + 真实人格工具调用）
    await page.getByRole('tab', { name: '统计与日历' }).click();
    await page.getByText('共同阅读日历（无排名 · 无打卡）').waitFor({ state: 'visible' });
    assert.equal(await page.getByText('阅读会话').count(), 0, 'Inaccurate session count should be removed');
    await page.getByText('精读章节 1 章').waitFor({ state: 'visible' });
    await page.getByText('共同阅读', { exact: false }).first().waitFor({ state: 'visible' });
    await page.getByText('后台整理（不计入共同阅读）').waitFor({ state: 'visible' });
    await page.getByText('第一本共同读完').waitFor({ state: 'visible' });
    await page.screenshot({ path: path.join(OUT, 'stats-desktop.png'), fullPage: false });
    checks.push('P4D-02/03 stats & joint calendar from real interactions ok');

    // 8. P4D-01 导出预览（含讨论回复、邀请回应、阅读统计）+ 下载文件 + .zip 私密提示
    await page.getByRole('tab', { name: '导出与备份' }).click();
    await page.getByRole('button', { name: '生成导出预览' }).click();
    const pre = page.locator('.mem-export-pre');
    await pre.waitFor({ state: 'visible' });
    const mdText = await pre.innerText();
    assert.ok(mdText.includes('灯亮起来的时候很温柔'), 'Markdown export missing discussion reply');
    assert.ok(mdText.includes('好呀，一起翻开第一章'), 'Markdown export missing invitation response');
    assert.ok(mdText.includes('阅读记录与统计'), 'Markdown export missing stats section');

    const [download] = await Promise.all([
      page.waitForEvent('download'),
      page.getByRole('button', { name: '下载导出文件' }).click(),
    ]);
    assert.ok(download.suggestedFilename().endsWith('.md'), `Unexpected download filename: ${download.suggestedFilename()}`);
    await page.getByText(/涵盖全部人格的书目、进度、私密内容/).waitFor({ state: 'visible' });
    checks.push('P4D-01 markdown completeness, file download, and zip privacy notice ok');

    // 9. 390px 手机零溢出截图
    await page.getByRole('tab', { name: '纪念页' }).click();
    await page.setViewportSize({ width: 390, height: 844 });
    await sleep(250);
    const diff = await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
    assert.ok(diff <= 2, `mobile memorial overflow: ${diff}px`);
    await page.screenshot({ path: path.join(OUT, 'memorial-mobile-390.png'), fullPage: false });
    checks.push(`Phase 4D mobile 390px no-overflow ok (diff=${diff}px)`);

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
