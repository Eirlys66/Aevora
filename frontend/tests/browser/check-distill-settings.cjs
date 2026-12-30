// Isolated Playwright regression suite for 4B-1: distillation settings save & stale-response isolation.
const {chromium, expect} = require('playwright/test');
const http = require('node:http'), fs = require('node:fs'), path = require('node:path'), assert = require('node:assert/strict');

const DIST = path.resolve(process.argv[2] || process.env.AEVORA_QA_DIST || path.join(__dirname, '../../dist'));
const OUT = path.resolve(process.argv[3] || process.env.AEVORA_QA_OUT || fs.mkdtempSync(path.join(require('node:os').tmpdir(), 'aevora-distill-settings-')));
fs.mkdirSync(OUT, {recursive: true});

const MIME = {
  '.html': 'text/html; charset=utf-8', '.js': 'application/javascript; charset=utf-8',
  '.css': 'text/css; charset=utf-8', '.svg': 'image/svg+xml', '.png': 'image/png',
  '.webp': 'image/webp', '.woff2': 'font/woff2', '.json': 'application/json',
};

function createSettingsFixture() {
  const iso = '2026-12-12T12:00:00Z';
  const persona = {
    id: 'p', label: '合成人格', ai_persona: '', user_persona: '',
    ai_persona_sections: {}, user_persona_sections: {},
    ai_persona_resident: {}, user_persona_resident: {},
    system_prompt: '', prompt_enabled: true, status: 'active',
    created_at: iso, updated_at: iso,
  };
  const makeConv = (id, title, mode, retain = 40, im = null, ic = null) => ({
    id, persona_id: 'p', title, retain_count: retain, distill_mode: mode,
    distill_idle_minutes: im, distill_idle_min_messages: ic, created_at: iso, updated_at: iso,
  });
  const makeStatus = (conv, overrides = {}) => ({
    mode: conv.distill_mode, retain_count: conv.retain_count,
    idle_minutes: conv.distill_idle_minutes ?? 20, idle_min_messages: conv.distill_idle_min_messages ?? 10,
    idle_seconds: 0, idle_anchor_at: conv.distill_mode === 'idle' ? iso : null, idle_reason: null,
    auto_paused: false, auto_error: null, distillation_running: false,
    undistilled_messages: 12, undistilled_completed_messages: 12, pending_messages: 12,
    latest_batch: {id: 'hist-b1', status: 'succeeded', message_count: 10, remainder_messages: 0, attempt_count: 1},
    capacity: {estimated_tokens: 4000, display_limit: 32000, percent: 12, count_triggered: false, stale_after_distillation: false, measured_at: iso},
    tool_warnings: [], ...overrides,
  });

  const state = {};
  const reset = () => {
    state.convs = {
      ca: makeConv('ca', '会话A', 'retain', 40, null, null),
      cb: makeConv('cb', '会话B', 'manual', 40, null, null),
    };
    state.statusOverrides = {ca: {}, cb: {pending_messages: 5, undistilled_messages: 5, undistilled_completed_messages: 5}};
    state.reqs = [];
    state.failPatch = false;
    state.dropPatchSocket = false;
    state.holdPatch = false;
    state.heldPatch = [];
    state.failStatusFor = new Set();
    state.holdStatusFor = new Set();
    state.heldStatus = [];
  };
  reset();

  const sendJson = (res, val, code = 200) => {
    if (res.destroyed || res.writableEnded) return;
    res.writeHead(code, {'Content-Type': 'application/json', 'Cache-Control': 'no-store'});
    res.end(JSON.stringify(val));
  };

  const server = http.createServer(async (req, res) => {
    const u = new URL(req.url, 'http://localhost');
    const ep = u.pathname;
    if (ep.startsWith('/api/')) {
      let raw = '';
      if (req.method !== 'GET' && req.method !== 'HEAD') {
        req.setEncoding('utf8');
        for await (const c of req) raw += c;
      }
      state.reqs.push({method: req.method, path: ep, at: Date.now()});

      if (ep === '/api/access') return sendJson(res, {token_required: false});
      if (ep === '/api/daily/home-cards') return sendJson(res, {bindings: {soren: 'p', astar: null}});
      if (ep === '/api/daily/personas') return sendJson(res, {personas: [persona]});
      if (ep === '/api/daily/personas/p/conversations') return sendJson(res, {conversations: [state.convs.ca, state.convs.cb]});
      if (ep === '/api/daily/personas/p/home-card') return sendJson(res, {card: null});

      const mPatch = ep.match(/^\/api\/daily\/conversations\/([^/]+)$/);
      if (mPatch && req.method === 'PATCH') {
        const cid = mPatch[1];
        const body = JSON.parse(raw || '{}');
        const respondOk = () => {
          const c = state.convs[cid];
          if (body.distill_mode) c.distill_mode = body.distill_mode;
          if (body.retain_count != null) c.retain_count = body.retain_count;
          if (body.distill_idle_minutes != null) c.distill_idle_minutes = body.distill_idle_minutes;
          if (body.distill_idle_min_messages != null) c.distill_idle_min_messages = body.distill_idle_min_messages;
          sendJson(res, c);
        };
        const respondFail = (msg = '合成设置写入失败') => sendJson(res, {error: {code: 'settings_err', message: msg}}, 503);
        if (state.dropPatchSocket) {
          // Simulate backend applied change, then connection dropped before receipt reached browser!
          const c = state.convs[cid];
          if (body.distill_mode) c.distill_mode = body.distill_mode;
          if (body.distill_idle_minutes != null) c.distill_idle_minutes = body.distill_idle_minutes;
          if (body.distill_idle_min_messages != null) c.distill_idle_min_messages = body.distill_idle_min_messages;
          req.socket.destroy();
          return;
        }
        if (state.holdPatch) {
          state.heldPatch.push({cid, respondOk, respondFail});
          return;
        }
        if (state.failPatch) return respondFail();
        return respondOk();
      }

      const mStatus = ep.match(/^\/api\/daily\/conversations\/([^/]+)\/distillations\/latest$/);
      if (mStatus) {
        const cid = mStatus[1];
        const snap = makeStatus(state.convs[cid], state.statusOverrides[cid] || {});
        const respondOk = (custom) => sendJson(res, custom || snap);
        const respondFail = (msg = '合成状态读取失败') => sendJson(res, {error: {code: 'status_err', message: msg}}, 503);
        if (state.holdStatusFor.has(cid)) {
          state.heldStatus.push({cid, snap, respondOk, respondFail});
          return;
        }
        if (state.failStatusFor.has(cid)) return respondFail();
        return respondOk();
      }

      const mMsgs = ep.match(/^\/api\/daily\/conversations\/([^/]+)\/messages$/);
      if (mMsgs) {
        const cid = mMsgs[1];
        return sendJson(res, {
          messages: [
            {id: `${cid}-m1`, conversation_id: cid, turn_id: `${cid}-t1`, role: 'user', content: `${cid} 问题`, created_at: iso, assets: []},
            {id: `${cid}-m2`, conversation_id: cid, turn_id: `${cid}-t1`, role: 'assistant', content: `${cid} 回复`, created_at: iso, assets: []},
          ],
          has_older: false, has_newer: false,
        });
      }
      if (ep.endsWith('/context-notice')) return sendJson(res, {notice: null});
      if (ep.endsWith('/turns/current')) return sendJson(res, {stream: null});
      if (ep.endsWith('/tool-status')) return sendJson(res, {approvals: [], pending_count: 0, server_time: iso});
      if (ep.endsWith('/emotion-cards/unattached')) return sendJson(res, {cards: [], count: 0});
      if (ep.endsWith('/seen')) return sendJson(res, {ok: true});
      return sendJson(res, {});
    }
    const fp = path.join(DIST, ep === '/' ? '/index.html' : ep);
    if (fs.existsSync(fp) && fs.statSync(fp).isFile()) {
      res.writeHead(200, {'Content-Type': MIME[path.extname(fp)] || 'application/octet-stream'});
      fs.createReadStream(fp).pipe(res);
    } else { res.writeHead(404); res.end(); }
  });

  return {
    state, reset,
    patchCount: () => state.reqs.filter(r => r.method === 'PATCH').length,
    start: () => new Promise(r => server.listen(0, '127.0.0.1', () => r(`http://127.0.0.1:${server.address().port}`))),
    close: () => new Promise(r => server.close(r)),
  };
}

async function openMemorySettings(page) {
  const sum = page.locator('.chat-memory-summary');
  if ((await sum.getAttribute('aria-expanded')) !== 'true') await sum.click();
  await page.getByRole('button', {name: /设置|调整/}).first().click();
  await page.getByLabel('整理方式').waitFor({state: 'visible', timeout: 5000});
}

async function closeSettings(page) {
  for (let i = 0; i < 4; i++) {
    if (!(await page.locator('[role="dialog"]').count())) break;
    await page.keyboard.press('Escape');
    await page.waitForTimeout(80);
  }
}

async function snap(page) {
  return page.evaluate(() => ({
    topMode: document.querySelector('.chat-memory-top strong')?.textContent?.trim() || null,
    topDetail: document.querySelector('.chat-memory-bottom span')?.textContent?.trim() || null,
    notices: Array.from(document.querySelectorAll('.daily-distill-notice, .chat-memory-controls [role="status"]')).map(x => x.textContent.trim()),
    alerts: Array.from(document.querySelectorAll('[role="alert"], .error-banner')).map(x => x.textContent.trim()),
  }));
}

(async () => {
  const fix = createSettingsFixture();
  const baseUrl = await fix.start();
  const browser = await chromium.launch({headless: true, args: ['--no-sandbox']});
  const checks = [];

  try {
    // 1A: PATCH succeeds (retain->idle), GET status fails -> saved receipt + topMode=空闲整理 + read-only refresh recovers with PATCH=1!
    {
      fix.reset();
      const ctx = await browser.newContext({viewport: {width: 390, height: 844}});
      const page = await ctx.newPage();
      await page.goto(`${baseUrl}/#/daily/p?conversation=ca`, {waitUntil: 'networkidle'});
      await page.locator('#msg-ca-m2').waitFor({state: 'visible'});
      await openMemorySettings(page);
      await page.getByLabel('整理方式').selectOption('idle');
      await page.getByLabel('空闲时长（分钟）').fill('25');
      await page.getByLabel('至少积累消息数').fill('12');
      fix.state.failStatusFor.add('ca');
      await page.getByRole('button', {name: '保存整理设置'}).click();
      await page.waitForTimeout(200);

      const s1 = await snap(page);
      assert.equal(s1.topMode, '空闲整理', 'top bar must reflect saved mode immediately');
      assert.ok(!s1.topDetail.includes('近期保留'), 'stale retain stats must be invalidated');
      assert.ok(s1.notices.some(n => n.includes('已保存；空闲时间从现在重新开始计算')), 'save receipt must be shown');
      assert.ok(s1.notices.some(n => n.includes('状态刷新失败')), 'status refresh failure notice must be shown');
      assert.deepEqual(s1.alerts, [], 'no misleading global save error');
      assert.equal(fix.patchCount(), 1);

      // Recover via read-only refresh button (must NOT send a second PATCH!)
      fix.state.failStatusFor.delete('ca');
      await page.locator('.chat-memory-controls').getByRole('button', {name: '只读刷新状态'}).click();
      await page.waitForTimeout(200);
      const s2 = await snap(page);
      assert.equal(s2.topMode, '空闲整理');
      assert.ok(s2.topDetail.includes('25 分钟'), `expected fresh 25m countdown, got ${s2.topDetail}`);
      assert.ok(!s2.notices.some(n => n.includes('状态刷新失败')), 'refresh failure notice cleared');
      assert.equal(fix.patchCount(), 1, 'read-only refresh must keep total PATCH=1');
      await ctx.close();
      checks.push('1A: 写成功但状态读失败立即确认保存、清空旧模式统计、只读刷新恢复且累计PATCH=1');
    }

    // 1B: Explicit PATCH failure (503) vs Unknown receipt (socket drop)
    {
      fix.reset();
      const ctx = await browser.newContext({viewport: {width: 390, height: 844}});
      const page = await ctx.newPage();
      await page.goto(`${baseUrl}/#/daily/p?conversation=ca`, {waitUntil: 'networkidle'});
      await page.locator('#msg-ca-m2').waitFor({state: 'visible'});
      await openMemorySettings(page);
      await page.getByLabel('整理方式').selectOption('idle');
      fix.state.failPatch = true;
      await page.getByRole('button', {name: '保存整理设置'}).click();
      await page.waitForTimeout(200);
      const sErr = await snap(page);
      assert.equal(sErr.topMode, '保留整理');
      assert.ok(sErr.alerts.some(a => a.includes('合成设置写入失败')));
      assert.ok(!sErr.notices.some(n => n.includes('回执不明')));
      assert.equal(fix.patchCount(), 1);

      // Now test unknown receipt (network abort after server applied idle)
      fix.state.failPatch = false;
      let abortedOnce = false;
      await page.route('**/api/daily/conversations/ca', (route) => {
        if (route.request().method() === 'PATCH' && !abortedOnce) {
          abortedOnce = true;
          fix.state.convs.ca.distill_mode = 'idle';
          return route.abort('failed');
        }
        return route.continue();
      });
      await page.getByRole('button', {name: '保存整理设置'}).click();
      await page.waitForTimeout(250);
      const sUnk = await snap(page);
      assert.ok(sUnk.notices.some(n => n.includes('回执不明')), 'must distinguish unknown receipt');
      assert.equal(abortedOnce, true);
      const patchesBeforeReadOnly = fix.patchCount();
      // Read-only refresh confirms idle without another PATCH!
      await page.locator('.chat-memory-controls').getByRole('button', {name: '只读刷新状态'}).click();
      await page.waitForTimeout(200);
      const sRec = await snap(page);
      assert.equal(sRec.topMode, '空闲整理');
      assert.equal(fix.patchCount(), patchesBeforeReadOnly, 'read-only check after unknown receipt must not send extra PATCH');
      await ctx.close();
      checks.push('1B: 区分显式写失败与回执不明，不自动重写，回执不明可通过只读刷新确认');
    }

    // 1C + 1D: Both succeed & mid-save number edit preserves new draft (35) while server saved 25
    {
      fix.reset();
      const ctx = await browser.newContext({viewport: {width: 390, height: 844}});
      const page = await ctx.newPage();
      await page.goto(`${baseUrl}/#/daily/p?conversation=ca`, {waitUntil: 'networkidle'});
      await page.locator('#msg-ca-m2').waitFor({state: 'visible'});
      await openMemorySettings(page);
      await page.getByLabel('整理方式').selectOption('idle');
      await page.getByLabel('空闲时长（分钟）').fill('25');
      fix.state.holdPatch = true;
      await page.getByRole('button', {name: '保存整理设置'}).click();
      await expect.poll(() => fix.state.heldPatch.length).toBe(1);
      await page.getByLabel('空闲时长（分钟）').fill('35');
      fix.state.holdPatch = false;
      fix.state.heldPatch.splice(0).forEach(h => h.respondOk());
      await page.waitForTimeout(200);
      assert.equal(fix.state.convs.ca.distill_idle_minutes, 25);
      assert.equal(await page.getByLabel('空闲时长（分钟）').inputValue(), '35');
      const sOk = await snap(page);
      assert.equal(sOk.topMode, '空闲整理');
      assert.ok(sOk.topDetail.includes('25 分钟'));
      await ctx.close();
      checks.push('1C/1D: 两步均成功生效且保存等待中修改数字保留新草稿35不覆盖');
    }

    // 2A & 2B: Hold A's GET (and separately PATCH) -> A->B -> release A success & failure -> B untouched
    for (const phase of ['GET', 'PATCH']) {
      for (const outcome of ['ok', 'fail']) {
        fix.reset();
        const ctx = await browser.newContext({viewport: {width: 390, height: 844}});
        const page = await ctx.newPage();
        await page.goto(`${baseUrl}/#/daily/p?conversation=ca`, {waitUntil: 'networkidle'});
        await page.locator('#msg-ca-m2').waitFor({state: 'visible'});
        await openMemorySettings(page);
        await page.getByLabel('整理方式').selectOption('idle');
        if (phase === 'GET') fix.state.holdStatusFor.add('ca');
        else fix.state.holdPatch = true;
        await page.getByRole('button', {name: '保存整理设置'}).click();
        if (phase === 'GET') await expect.poll(() => fix.state.heldStatus.length).toBe(1);
        else await expect.poll(() => fix.state.heldPatch.length).toBe(1);
        const heldG = fix.state.heldStatus.splice(0);
        const heldP = fix.state.heldPatch.splice(0);
        fix.state.holdStatusFor.delete('ca');
        fix.state.holdPatch = false;

        await closeSettings(page);
        await page.getByRole('button', {name: '打开会话列表'}).click();
        await page.locator('button.chat-conversation', {hasText: '会话B'}).click();
        await page.locator('#msg-cb-m2').waitFor({state: 'visible'});
        await page.waitForTimeout(120);

        if (phase === 'GET') heldG.forEach(h => outcome === 'ok' ? h.respondOk() : h.respondFail('A迟到GET失败'));
        else heldP.forEach(h => outcome === 'ok' ? h.respondOk() : h.respondFail('A迟到PATCH失败'));
        await page.waitForTimeout(200);

        const sb = await snap(page);
        assert.equal(sb.topMode, '手动整理', `B mode polluted (${phase}/${outcome})`);
        assert.equal(sb.topDetail, '待整理 5 条', `B detail polluted (${phase}/${outcome})`);
        assert.deepEqual(sb.notices, [], `B notice polluted (${phase}/${outcome})`);
        assert.deepEqual(sb.alerts, [], `B alert polluted (${phase}/${outcome})`);
        await ctx.close();
      }
    }
    checks.push('2A/2B: A->B后释放旧A挂起的PATCH/GET成功与失败均不污染B');

    // 2C: A -> B -> A (fresh A loads manual) -> release old A's held GET/PATCH -> fresh A untouched
    {
      fix.reset();
      const ctx = await browser.newContext({viewport: {width: 390, height: 844}});
      const page = await ctx.newPage();
      await page.goto(`${baseUrl}/#/daily/p?conversation=ca`, {waitUntil: 'networkidle'});
      await page.locator('#msg-ca-m2').waitFor({state: 'visible'});
      await openMemorySettings(page);
      await page.getByLabel('整理方式').selectOption('idle');
      fix.state.holdStatusFor.add('ca');
      await page.getByRole('button', {name: '保存整理设置'}).click();
      await expect.poll(() => fix.state.heldStatus.length).toBe(1);
      const staleA = fix.state.heldStatus.splice(0);
      fix.state.holdStatusFor.delete('ca');

      await closeSettings(page);
      await page.getByRole('button', {name: '打开会话列表'}).click();
      await page.locator('button.chat-conversation', {hasText: '会话B'}).click();
      await page.locator('#msg-cb-m2').waitFor({state: 'visible'});
      fix.state.convs.ca.distill_mode = 'manual';
      await page.getByRole('button', {name: '打开会话列表'}).click();
      await page.locator('button.chat-conversation', {hasText: '会话A'}).click();
      await page.locator('#msg-ca-m2').waitFor({state: 'visible'});
      await page.waitForTimeout(150);

      // Release stale A's old 'idle' GET!
      staleA.forEach(h => h.respondOk());
      await page.waitForTimeout(200);
      const sa = await snap(page);
      assert.equal(sa.topMode, '手动整理', 'A->B->A stale GET must not overwrite fresh manual mode');
      assert.deepEqual(sa.notices, [], 'A->B->A stale GET must not inject old notice');
      await ctx.close();
      checks.push('2C: A->B->A会话进入代次隔离，旧A迟到响应不覆盖新进入的A');
    }

    // 2D: Exit (onBack) while A's GET & PATCH held -> release failure -> zero home alert
    {
      fix.reset();
      const ctx = await browser.newContext({viewport: {width: 390, height: 844}});
      const page = await ctx.newPage();
      await page.goto(`${baseUrl}/#/daily/p?conversation=ca`, {waitUntil: 'networkidle'});
      await page.locator('#msg-ca-m2').waitFor({state: 'visible'});
      await openMemorySettings(page);
      await page.getByLabel('整理方式').selectOption('idle');
      fix.state.holdPatch = true;
      await page.getByRole('button', {name: '保存整理设置'}).click();
      await expect.poll(() => fix.state.heldPatch.length).toBe(1);
      const staleP = fix.state.heldPatch.splice(0);
      fix.state.holdPatch = false;

      await closeSettings(page);
      await page.getByRole('button', {name: '关闭会话，返回日常区'}).click();
      await page.waitForTimeout(120);
      staleP.forEach(h => h.respondFail('退出后迟到失败'));
      await page.waitForTimeout(200);
      const homeAlerts = await page.evaluate(() => Array.from(document.querySelectorAll('[role="alert"], .error-banner')).map(x => x.textContent.trim()));
      assert.deepEqual(homeAlerts, [], 'unmounted save failure must not pollute daily home');
      await ctx.close();
      checks.push('2D: 退出会话后旧保存迟到失败不污染日常区主页');
    }

    // 2E: Same conversation out-of-order: newer status read (manual) finishes BEFORE older save GET (idle)
    {
      fix.reset();
      const ctx = await browser.newContext({viewport: {width: 390, height: 844}});
      const page = await ctx.newPage();
      await page.goto(`${baseUrl}/#/daily/p?conversation=ca`, {waitUntil: 'networkidle'});
      await page.locator('#msg-ca-m2').waitFor({state: 'visible'});
      await openMemorySettings(page);
      await page.getByLabel('整理方式').selectOption('idle');

      let releaseOldSaveGet = null;
      let interceptedSaveGet = false;
      await page.route('**/api/daily/conversations/ca/distillations/latest', async (route) => {
        if (!interceptedSaveGet) {
          interceptedSaveGet = true;
          await new Promise((resolve) => { releaseOldSaveGet = resolve; });
          return route.fulfill({
            status: 200,
            contentType: 'application/json',
            body: JSON.stringify({
              mode: 'idle', retain_count: 40, idle_minutes: 20, idle_min_messages: 10,
              idle_seconds: 0, idle_anchor_at: '2026-12-12T12:00:00Z', idle_reason: null,
              auto_paused: false, auto_error: null, distillation_running: false,
              undistilled_messages: 12, undistilled_completed_messages: 12, pending_messages: 12,
              latest_batch: null, capacity: null, tool_warnings: [],
            }),
          });
        }
        return route.continue();
      });

      await page.getByRole('button', {name: '保存整理设置'}).click();
      await expect.poll(() => Boolean(releaseOldSaveGet)).toBe(true);

      fix.state.convs.ca.distill_mode = 'manual';
      await closeSettings(page);
      await page.evaluate(() => document.dispatchEvent(new Event('visibilitychange')));
      await page.waitForTimeout(250);
      const sNew = await snap(page);
      assert.equal(sNew.topMode, '手动整理', 'newer visibility refresh must load manual');

      releaseOldSaveGet();
      await page.waitForTimeout(200);
      const sAfterOld = await snap(page);
      assert.equal(sAfterOld.topMode, '手动整理', 'older save GET must not overwrite newer status');
      await ctx.close();
      checks.push('2E: 同会话较新状态先到、旧保存GET后到不倒退覆盖');
    }
  } finally {
    await browser.close();
    await fix.close();
  }

  fs.writeFileSync(path.join(OUT, 'settings-results.json'), JSON.stringify({passed: checks.length, checks, errors: []}, null, 2));
  console.log(JSON.stringify({passed: checks.length, checks, errors: []}, null, 2));
})();