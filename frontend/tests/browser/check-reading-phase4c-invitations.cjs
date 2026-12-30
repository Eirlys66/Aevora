// Isolated Chromium acceptance for Phase 4C (bidirectional co-reading invitation cards & ledger) + P4B-06.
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
const OUT = process.env.AEVORA_QA_OUT || path.join(REPO, 'audit/20261227-reading-phase4c-invitations');
fs.mkdirSync(OUT, { recursive: true });

const tmpRoot = fs.mkdtempSync(path.join(os.tmpdir(), 'aevora-reading-p4c-'));
const token = 'reading-p4c-token-2026';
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
    let out = '';
    let err = '';
    const p = spawn(PYTHON, ['-c', code], {
      cwd: BACKEND,
      env: { ...process.env, PYTHONPATH: BACKEND },
    });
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
    c.execute("INSERT INTO daily_personas (id, label, ai_persona, created_at, updated_at) VALUES ('p-lin', '林野', '安静旅伴', ?, ?)", (now, now))
    c.execute("INSERT INTO meta (key, value, updated_at) VALUES ('daily_home_soren', 'p-soren', ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (now,))
    c.execute("INSERT INTO daily_conversations (id, persona_id, title, created_at, updated_at) VALUES ('conv-soren-1', 'p-soren', '晚班车厢闲聊', ?, ?)", (now, now))
    c.execute("INSERT INTO daily_conversations (id, persona_id, title, created_at, updated_at) VALUES ('conv-lin-1', 'p-lin', '林野的车厢', ?, ?)", (now, now))
    c.commit()
`);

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
  let blockLin = true;
  let blockLinLedger = false;
  const checks = [];

  try {
    let ready = false;
    for (let i = 0; i < 40; i++) {
      try { if ((await apiJson(base, '/api/health')).status === 200) { ready = true; break; } } catch {}
      await sleep(250);
    }
    assert.ok(ready, `API did not start:\n${apiLogs}`);

    // 导入两本测试书
    const f1 = new FormData();
    f1.append('file', new Blob(['第一章 雨夜月台\n灯火映在湿润的铁轨上，远处的列车鸣响了汽笛。'], { type: 'text/plain' }), 'night-train.txt');
    const b1 = (await (await fetch(`${base}/api/reading/books/import`, { method: 'POST', headers: { Authorization: `Bearer ${token}` }, body: f1 })).json()).book;
    await apiJson(base, `/api/reading/books/${b1.id}`, {
      method: 'PATCH', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ title: '夜行列车手记', author: '周行' }),
    });

    const f2 = new FormData();
    f2.append('file', new Blob(['第一章 冬日雪笺\n壁炉里的松木轻轻劈啪作响。'], { type: 'text/plain' }), 'winter-letter.txt');
    const b2 = (await (await fetch(`${base}/api/reading/books/import`, { method: 'POST', headers: { Authorization: `Bearer ${token}` }, body: f2 })).json()).book;
    await apiJson(base, `/api/reading/books/${b2.id}`, {
      method: 'PATCH', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ title: '冬日书简', author: '沈知' }),
    });

    // 预置 Soren 自主阅读策略（开启、4次、25000字）与一本书的共读空间，以及林野默认策略（关闭、3次、30000字）
    await apiJson(base, `/api/reading/autonomy/policies/p-soren`, {
      method: 'PUT', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ enabled: true, daily_session_limit: 4, daily_char_limit: 25000 }),
    });
    await apiJson(base, `/api/reading/autonomy/policies/p-lin`, {
      method: 'PUT', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ enabled: false, daily_session_limit: 3, daily_char_limit: 30000 }),
    });

    const ctx = await browser.newContext({ viewport: { width: 1280, height: 860 } });
    const page = await ctx.newPage();
    page.on('pageerror', (err) => errors.push(`pageerror: ${err.message}`));
    page.on('console', (msg) => { if (msg.type() === 'error' && !((blockLin || blockLinLedger) && msg.text().includes('503'))) errors.push(`console.error: ${msg.text()}`); });

    await page.addInitScript((tok) => {
      window.sessionStorage.setItem('aevora_access_token', tok);
      window.localStorage.setItem('aevora_theme', 'light');
    }, token);

    // ------------------------------------------------------------
    // P4B-06: 切换人格且加载 503 失败时，不能保留旧表单并误覆盖新人格
    // ------------------------------------------------------------
    await page.route('**/api/reading/autonomy/policies/p-lin', async (route) => {
      if (blockLin && route.request().method() === 'GET') {
        await route.fulfill({ status: 503, contentType: 'application/json', body: JSON.stringify({ detail: '模拟配置服务暂不可用' }) });
        return;
      }
      await route.continue();
    });

    await page.goto(`${base}/#/reading?persona=p-soren`, { waitUntil: 'networkidle' });
    await page.getByRole('button', { name: '自主阅读与额度' }).click();
    await page.getByRole('button', { name: '保存自主阅读设置' }).waitFor({ state: 'visible' });

    // 修改草稿为 5 次
    const sessionInput = page.getByLabel('每日会话上限');
    await sessionInput.fill('5');

    // 切换到林野（GET 返回 503）
    await page.getByLabel('选择人格').selectOption('p-lin');
    await page.getByText(/已停用编辑，避免误改他人配置/).waitFor({ state: 'visible' });
    assert.equal(await page.getByRole('button', { name: '保存自主阅读设置' }).count(), 0, 'P4B-06: failed load must hide save button');

    // 验证后端林野配置未被篡改
    const linCheck = (await apiJson(base, '/api/reading/autonomy/policies/p-lin')).json.policy;
    assert.equal(linCheck.enabled, false);
    assert.equal(linCheck.daily_session_limit, 3);
    assert.equal(linCheck.daily_char_limit, 30000);

    // 解除拦截并重试，验证林野真实配置正常加载
    blockLin = false;
    await page.getByRole('button', { name: '重试' }).click();
    await page.getByRole('button', { name: '保存自主阅读设置' }).waitFor({ state: 'visible' });
    assert.equal(await page.getByLabel('每日会话上限').inputValue(), '3');
    await page.unroute('**/api/reading/autonomy/policies/p-lin');
    checks.push('P4B-06 passed: persona switch 503 clears/disables old form and protects target persona');

    // ------------------------------------------------------------
    // Phase 4C: 日常聊天双向邀请卡片（浅色、深色、390px 手机）
    // ------------------------------------------------------------
    await page.goto(`${base}/#/daily/p-soren?conversation=conv-soren-1`, { waitUntil: 'networkidle' });
    await page.getByLabel('添加附件').click();
    await page.getByRole('button', { name: '发送共读邀请' }).click();
    const dlg = page.getByRole('dialog', { name: '发送共读邀请' });
    await dlg.waitFor({ state: 'visible' });
    await dlg.locator('select').first().selectOption(b1.id);
    await dlg.locator('textarea').fill('周末夜车很安静，要不要一起翻开《夜行列车手记》？');
    await dlg.getByRole('button', { name: '预览邀请笺' }).click();
    await dlg.getByText(/发送邀请本身不会授予正文访问权/).waitFor({ state: 'visible' });
    await dlg.getByRole('button', { name: '确认寄出' }).click();
    await page.locator('.ric-card').first().waitFor({ state: 'visible' });

    // 后端模拟人格先对第一封选「改天再读」，再反向为同一本书发新邀请，并为第二本书发一封待婉拒邀请
    const idsJson = await runPy(`
import json
from pathlib import Path
from app.config import Settings
from app.services import reading_invitations, reading_spaces
s = Settings(
    root=Path(${JSON.stringify(tmpRoot)}),
    db_path=Path(${JSON.stringify(dbPath)}),
    projects_dir=Path(${JSON.stringify(tmpRoot)}) / "p",
    artifacts_dir=Path(${JSON.stringify(tmpRoot)}) / "a",
    daily_media_dir=Path(${JSON.stringify(tmpRoot)}) / "m",
    owner_id="owner", owner_display_name="旅人", owner_timezone="Asia/Shanghai",
    api_host="127.0.0.1", api_port=0, worker_id="w",
    frontend_dist=Path(${JSON.stringify(DIST)}), debug=False, api_token=${JSON.stringify(token)},
    max_upload_bytes=25*1024*1024, daily_media_max_request_bytes=40*1024*1024,
    daily_media_image_estimated_tokens=1024, reading_data_dir=Path(${JSON.stringify(readingDir)}),
)
first = reading_invitations.list_invitations(s, persona_id="p-soren")["invitations"][0]
reading_invitations.respond_invitation(s, first["id"], actor_kind="persona", actor_id="p-soren", action="later", note="这几天在整理车厢笔记，改天一定陪你读。")
inv_b1_p = reading_invitations.send_invitation(s, book_id=${JSON.stringify(b1.id)}, persona_id="p-soren", sender_kind="persona", sender_id="p-soren", invitation_text="雨声刚好停下来了，轮到我把《夜行列车手记》推到你面前——现在一起读第一章吗？", conversation_id="conv-soren-1")
reading_spaces.create_recommendation(s, title="冬日书简", book_id=${JSON.stringify(b2.id)}, to_kind="persona", to_id="p-soren")
inv_b2_p = reading_invitations.send_invitation(s, book_id=${JSON.stringify(b2.id)}, persona_id="p-soren", sender_kind="persona", sender_id="p-soren", invitation_text="这本《冬日书简》很适合冷天，顺手也放在桌边。", conversation_id="conv-soren-1")
print(json.dumps({"inv1": first["id"], "inv_b1_p": inv_b1_p["id"], "inv_b2_p": inv_b2_p["id"]}))
`);
    const ids = JSON.parse(idsJson);

    await page.reload({ waitUntil: 'networkidle' });
    await page.locator(`.ric-card[data-invitation-id="${ids.inv_b1_p}"]`).waitFor({ state: 'visible' });
    assert.equal(await page.locator('.ric-card').count(), 3, 'should render 3 invitation cards in chat');
    await page.screenshot({ path: path.join(OUT, 'chat-cards-light-desktop.png'), fullPage: false });

    // 深色主题截图
    await page.evaluate(() => {
      document.documentElement.setAttribute('data-aevora-theme', 'dark');
      window.localStorage.setItem('aevora_theme', 'dark');
      window.dispatchEvent(new Event('aevora:theme'));
    });
    await sleep(250);
    await page.screenshot({ path: path.join(OUT, 'chat-cards-dark-desktop.png'), fullPage: false });

    // 切回浅色并打开 390px 手机视口回应
    await page.evaluate(() => {
      document.documentElement.setAttribute('data-aevora-theme', 'light');
      window.localStorage.setItem('aevora_theme', 'light');
      window.dispatchEvent(new Event('aevora:theme'));
    });
    await page.setViewportSize({ width: 390, height: 844 });
    await sleep(200);
    const mobileChatOverflow = await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
    assert.ok(mobileChatOverflow <= 2, `mobile chat overflow: ${mobileChatOverflow}px`);
    await page.screenshot({ path: path.join(OUT, 'chat-cards-mobile-390.png'), fullPage: false });

    // 手机内回应：接受 inv_b1_p，婉拒 inv_b2_p，点击引用聊聊
    const c1 = page.locator(`.ric-card[data-invitation-id="${ids.inv_b1_p}"]`);
    const message = page.locator('.daily-message').filter({has:c1});
    await message.getByRole('button', { name: '更多消息操作' }).click();
    const menu = page.getByRole('dialog', { name: '消息操作' });
    assert.equal(await menu.getByRole('button', { name: /编辑并重发|重新生成/ }).count(), 0);
    await menu.getByRole('button', { name: '删除', exact: true }).click();
    await menu.getByText(/删除聊天消息不会撤回邀请/).waitFor({state:'visible'});
    await menu.getByRole('button', { name: '取消' }).click();
    checks.push('Invitation deletion explains ledger retention without offering ordinary regeneration');
    await c1.getByLabel('回应留言').fill('好呀，我们现在就打开。');
    await c1.getByRole('button', { name: '一起读吧' }).click();
    await c1.getByRole('button', { name: '打开这本书' }).waitFor({ state: 'visible' });

    const c2 = page.locator(`.ric-card[data-invitation-id="${ids.inv_b2_p}"]`);
    await c2.getByRole('button', { name: '婉拒' }).click();
    await c2.getByText('已婉拒').waitFor({ state: 'visible' });

    await c1.getByRole('button', { name: '引用聊聊' }).click();
    await page.locator('.message-draft-bar').waitFor({ state: 'visible' });
    checks.push('Phase 4C chat cards passed: preview/send, bidirectional 3 cards, light/dark/390px, accept/decline/quote');

    // ------------------------------------------------------------
    // Phase 4C: 独立页面「共读邀请簿」（桌面 + 详情 + 390px + 隔离 + 回收站）
    // ------------------------------------------------------------
    await page.setViewportSize({ width: 1280, height: 860 });
    await c1.getByRole('button', { name: '查看邀请簿' }).click();
    await page.getByRole('heading', { name: '共读邀请簿' }).waitFor({ state: 'visible' });
    await page.getByText('这本书的往来（2 封）').waitFor({ state: 'visible' });
    await page.screenshot({ path: path.join(OUT, 'ledger-desktop.png'), fullPage: false });

    // 筛选/搜索验证
    await page.getByRole('tab', { name: '发出的' }).click();
    await sleep(200);
    assert.equal(await page.locator('.il-item').count(), 1);
    await page.getByRole('tab', { name: /全部/ }).click();
    await page.getByLabel('搜索邀请记录').fill('夜行列车');
    await sleep(250);
    assert.equal(await page.locator('.il-item').count(), 2);
    await page.getByLabel('搜索邀请记录').fill('');
    await sleep(250);
    await page.locator('.il-detail-col').screenshot({ path: path.join(OUT, 'ledger-detail-desktop.png') });

    // 手机 390px 邀请簿截图
    await page.setViewportSize({ width: 390, height: 844 });
    await page.evaluate(() => { const s = document.querySelector('.rr-scroll'); if (s) s.scrollTop = 0; window.scrollTo(0, 0); });
    await sleep(200);
    const mobileLedgerOverflow = await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
    assert.ok(mobileLedgerOverflow <= 2, `mobile ledger overflow: ${mobileLedgerOverflow}px`);
    await page.screenshot({ path: path.join(OUT, 'ledger-mobile-390.png'), fullPage: false });

    // 验证「回到当时的聊天」回跳
    await page.setViewportSize({ width: 1280, height: 860 });
    await page.getByRole('button', { name: '回到当时的聊天' }).click();
    await page.locator(`.ric-card[data-invitation-id="${ids.inv_b1_p}"]`).waitFor({ state: 'visible' });


    // ------------------------------------------------------------
    // P4C-03: 跨邀请草稿隔离 + 同书往来实时同步 + 切换人格列表 GET 503 隔离与重试
    // ------------------------------------------------------------
    const p4c03IdsJson = await runPy(`
import json
from pathlib import Path
from app.config import Settings
from app.services import reading_invitations
s = Settings(
    root=Path(${JSON.stringify(tmpRoot)}), db_path=Path(${JSON.stringify(dbPath)}),
    projects_dir=Path(${JSON.stringify(tmpRoot)}) / "p", artifacts_dir=Path(${JSON.stringify(tmpRoot)}) / "a",
    daily_media_dir=Path(${JSON.stringify(tmpRoot)}) / "m", owner_id="owner", owner_display_name="旅人",
    owner_timezone="Asia/Shanghai", api_host="127.0.0.1", api_port=0, worker_id="w",
    frontend_dist=Path(${JSON.stringify(DIST)}), debug=False, api_token=${JSON.stringify(token)},
    max_upload_bytes=25*1024*1024, daily_media_max_request_bytes=40*1024*1024,
    daily_media_image_estimated_tokens=1024, reading_data_dir=Path(${JSON.stringify(readingDir)}),
)
a = reading_invitations.send_invitation(s, book_id=${JSON.stringify(b1.id)}, persona_id="p-soren", sender_kind="persona", sender_id="p-soren", invitation_text="甲书待回应测试信", conversation_id="conv-soren-1")
b = reading_invitations.send_invitation(s, book_id=${JSON.stringify(b2.id)}, persona_id="p-soren", sender_kind="persona", sender_id="p-soren", invitation_text="乙书待回应测试信", conversation_id="conv-soren-1")
print(json.dumps({"a": a["id"], "b": b["id"]}))
`);
    const p4c03Ids = JSON.parse(p4c03IdsJson);

    // 打开邀请簿，在甲书输入回应草稿不提交 -> 切乙书验证草稿清空 -> 点改天再读验证乙书回应为空
    await page.goto(`${base}/#/reading?persona=p-soren&view=invitations&invitation=${p4c03Ids.a}`, { waitUntil: 'networkidle' });
    await page.locator(`.il-detail-col .ric-card[data-invitation-id="${p4c03Ids.a}"]`).waitFor({ state: 'visible' });
    await page.locator('.il-detail-col').getByLabel('回应留言').fill('甲书草稿绝不串到乙书');
    await page.locator('.il-item', { hasText: '乙书待回应测试信' }).click();
    await page.locator(`.il-detail-col .ric-card[data-invitation-id="${p4c03Ids.b}"]`).waitFor({ state: 'visible' });
    assert.equal(await page.locator('.il-detail-col').getByLabel('回应留言').inputValue(), '', 'P4C-03: draft leaked across invitations!');
    await page.locator('.il-detail-col').getByRole('button', { name: '改天再读', exact: true }).click();
    await page.locator(`.il-detail-col .ric-card[data-invitation-id="${p4c03Ids.b}"]`).locator('.ric-status.is-later').waitFor({ state: 'visible' });
    const bAfter = (await apiJson(base, `/api/reading/invitations/${p4c03Ids.b}?persona_id=p-soren`)).json.invitation;
    assert.equal(bAfter.latest_response_note, '', 'P4C-03: draft from book A was written to book B!');

    // 同书往来同步刷新：切回甲书点改天再读，断言下方「这本书的往来」对应条目立即变为「改天再读」
    await page.locator('.il-item', { hasText: '甲书待回应测试信' }).click();
    await page.locator(`.il-detail-col .ric-card[data-invitation-id="${p4c03Ids.a}"]`).waitFor({ state: 'visible' });
    await page.locator('.il-detail-col').getByRole('button', { name: '改天再读', exact: true }).click();
    await page.locator(`.il-detail-col .ric-card[data-invitation-id="${p4c03Ids.a}"]`).locator('.ric-status.is-later').waitFor({ state: 'visible' });
    const currentHistText = await page.locator('.il-history-item.is-current').innerText();
    assert.ok(currentHistText.includes('改天再读'), `P4C-03: book history item did not sync status: ${currentHistText}`);

    // 切换人格时模拟邀请列表 GET 503：旧列表/计数清空，显示重试，解除后可恢复
    blockLinLedger = true;
    await page.route('**/api/reading/invitations*', async (route) => {
      if (blockLinLedger && route.request().method() === 'GET' && route.request().url().includes('persona_id=p-lin')) {
        await route.fulfill({ status: 503, contentType: 'application/json', body: JSON.stringify({ detail: '模拟邀请簿服务暂不可用' }) });
        return;
      }
      await route.continue();
    });
    await page.getByLabel('选择往来人格').selectOption('p-lin');
    await page.getByText(/无法加载当前人格的邀请记录/).waitFor({ state: 'visible' });
    assert.equal(await page.locator('.il-item').count(), 0, 'P4C-03: previous persona invitations stayed visible on 503!');
    assert.ok((await page.getByRole('tab', { name: /全部/ }).innerText()).includes('(0)'), 'P4C-03: previous persona counts stayed visible on 503!');
    blockLinLedger = false;
    await page.getByRole('button', { name: '重试' }).click();
    await page.getByText(/还没有符合条件的共读邀请/).waitFor({ state: 'visible' });
    await page.unroute('**/api/reading/invitations*');
    checks.push('P4C-03 passed: draft isolation, book history sync, persona switch 503 clears list/counts and allows retry');

    // 切换另一人格验证隔离（林野看不到鸯青的邀请）
    await page.goto(`${base}/#/reading?persona=p-lin&view=invitations`, { waitUntil: 'networkidle' });
    await page.getByText(/还没有符合条件的共读邀请/).waitFor({ state: 'visible' });


    // ------------------------------------------------------------
    // P4C-03 补验：迟到的回应不得覆盖当前正在查看的另一封详情与草稿
    // P4C-04：101 封较新邀请存在时，旧信深链仍准确加载旧信，且列表支持「加载更多」
    // ------------------------------------------------------------
    const lateIdsJson = await runPy(`
import json
from contextlib import closing
from pathlib import Path
from app.config import Settings
from app.db import connect, tx
from app.services import reading_invitations
s = Settings(
    root=Path(${JSON.stringify(tmpRoot)}), db_path=Path(${JSON.stringify(dbPath)}),
    projects_dir=Path(${JSON.stringify(tmpRoot)}) / "p", artifacts_dir=Path(${JSON.stringify(tmpRoot)}) / "a",
    daily_media_dir=Path(${JSON.stringify(tmpRoot)}) / "m", owner_id="owner", owner_display_name="旅人",
    owner_timezone="Asia/Shanghai", api_host="127.0.0.1", api_port=0, worker_id="w",
    frontend_dist=Path(${JSON.stringify(DIST)}), debug=False, api_token=${JSON.stringify(token)},
    max_upload_bytes=25*1024*1024, daily_media_max_request_bytes=40*1024*1024,
    daily_media_image_estimated_tokens=1024, reading_data_dir=Path(${JSON.stringify(readingDir)}),
)
old_inv = reading_invitations.send_invitation(s, book_id=${JSON.stringify(b1.id)}, persona_id="p-soren", sender_kind="persona", sender_id="p-soren", invitation_text="最早的那封深链旧信_OLD_101", post_to_chat=False)
late_a = reading_invitations.send_invitation(s, book_id=${JSON.stringify(b1.id)}, persona_id="p-soren", sender_kind="persona", sender_id="p-soren", invitation_text="迟到响应测试甲信", post_to_chat=False)
late_b = reading_invitations.send_invitation(s, book_id=${JSON.stringify(b2.id)}, persona_id="p-soren", sender_kind="persona", sender_id="p-soren", invitation_text="迟到响应测试乙信", post_to_chat=False)
with closing(connect(s.db_path)) as c, tx(c):
    c.execute("UPDATE reading_invitations SET created_at = '2025-01-01T00:00:00Z' WHERE id = ?", (old_inv["id"],))
    c.execute("UPDATE reading_invitations SET created_at = '2026-12-28T00:00:01Z' WHERE id IN (?, ?)", (late_a["id"], late_b["id"]))
    snap = json.dumps({"book_id_ref": ${JSON.stringify(b1.id)}, "title": "夜行列车手记", "author": "周行", "version_number": 1, "has_cover": False}, ensure_ascii=False)
    rows = [
        (f"rinv_p4c04_{i}", ${JSON.stringify(b1.id)}, None, "p-soren", "persona", "p-soren", "user", "owner",
         "pending", f"填充较新邀请_{i}", snap, None, None, None, None, None, None, "2026-12-27T23:59:59Z", "2026-12-27T23:59:59Z")
        for i in range(101)
    ]
    c.executemany("INSERT INTO reading_invitations VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
print(json.dumps({"old_inv": old_inv["id"], "late_a": late_a["id"], "late_b": late_b["id"]}))
`);
    const lateIds = JSON.parse(lateIdsJson);

    // P4C-04: 深链打开不在首屏 100 条内的旧信
    await page.goto(`${base}/#/reading?persona=p-soren&view=invitations&invitation=${lateIds.old_inv}`, { waitUntil: 'networkidle' });
    await page.locator(`.il-detail-col .ric-card[data-invitation-id="${lateIds.old_inv}"]`).waitFor({ state: 'visible' });
    await page.locator('.il-detail-col').getByText('最早的那封深链旧信_OLD_101').first().waitFor({ state: 'visible' });
    const initialListCount = await page.locator('.il-item').count();
    assert.equal(initialListCount, 100, `P4C-04: expected first page 100, got ${initialListCount}`);
    await page.getByRole('button', { name: '加载更多' }).click();
    await page.waitForFunction(() => document.querySelectorAll('.il-item').length > 100);
    checks.push('P4C-04 passed: deep-link beyond first 100 loads exact old invitation and load-more appends next page');

    // P4C-03 补验: 延迟甲信 POST /respond，切到乙信输入草稿，放行甲响应后详情必须仍停在乙且乙草稿保留
    let releaseLateA = null;
    await page.route(`**/api/reading/invitations/${lateIds.late_a}/respond`, async (route) => {
      await new Promise((resolve) => { releaseLateA = resolve; });
      await route.continue();
    });
    await page.goto(`${base}/#/reading?persona=p-soren&view=invitations&invitation=${lateIds.late_a}`, { waitUntil: 'networkidle' });
    await page.locator(`.il-detail-col .ric-card[data-invitation-id="${lateIds.late_a}"]`).waitFor({ state: 'visible' });
    await page.locator('.il-detail-col').getByRole('button', { name: '改天再读', exact: true }).click();
    await sleep(150);
    // 立即切换到乙信并输入草稿
    await page.locator('.il-item', { hasText: '迟到响应测试乙信' }).click();
    await page.locator(`.il-detail-col .ric-card[data-invitation-id="${lateIds.late_b}"]`).waitFor({ state: 'visible' });
    await page.locator('.il-detail-col').getByLabel('回应留言').fill('乙信正在输入的草稿不能丢');
    assert.ok(releaseLateA, 'P4C-03 follow-up: respond route was not intercepted');
    releaseLateA();
    await sleep(400);
    assert.equal(await page.locator(`.il-detail-col .ric-card[data-invitation-id="${lateIds.late_b}"]`).count(), 1, 'P4C-03 follow-up: late response switched detail back to A!');
    assert.equal(await page.locator('.il-detail-col').getByLabel('回应留言').inputValue(), '乙信正在输入的草稿不能丢', 'P4C-03 follow-up: draft on B was wiped by late response of A!');
    await page.unroute(`**/api/reading/invitations/${lateIds.late_a}/respond`);
    checks.push('P4C-03 follow-up passed: delayed response on A does not hijack detail or wipe draft on B');

    // 移入回收站后核验失效提示与禁用按钮
    const trashRes = await apiJson(base, `/api/reading/books/${b1.id}/trash`, { method: 'POST' });
    assert.equal(trashRes.status, 200, `trash failed: ${trashRes.status} ${trashRes.text}`);
    await page.goto(`${base}/#/reading?persona=p-soren&view=invitations&invitation=${ids.inv_b1_p}`, { waitUntil: 'networkidle' });
    await page.getByText(/已移入回收站/).first().waitFor({ state: 'visible' });
    assert.equal(await page.locator('.il-detail-col').getByRole('button', { name: '打开这本书' }).isDisabled(), true);

    checks.push('Phase 4C ledger passed: deep link, filters, search, multi-round history, back-to-chat, 390px, persona isolation, trashed book disabled');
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

