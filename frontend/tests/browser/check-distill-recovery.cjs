// Isolated Playwright regression suite for 4B-2: decoupled manual reconciliation & send-blocked distillation recovery.
const {chromium, expect} = require('playwright/test');
const http = require('node:http'), fs = require('node:fs'), path = require('node:path'), assert = require('node:assert/strict');

const DIST = path.resolve(process.argv[2] || process.env.AEVORA_QA_DIST || path.join(__dirname, '../../dist'));
const OUT = path.resolve(process.argv[3] || process.env.AEVORA_QA_OUT || fs.mkdtempSync(path.join(require('node:os').tmpdir(), 'aevora-distill-recovery-')));
fs.mkdirSync(OUT, {recursive: true});

const MIME = {
  '.html': 'text/html; charset=utf-8', '.js': 'application/javascript; charset=utf-8',
  '.css': 'text/css; charset=utf-8', '.svg': 'image/svg+xml', '.png': 'image/png',
  '.webp': 'image/webp', '.woff2': 'font/woff2', '.json': 'application/json',
};

function createRecoveryFixture() {
  const iso = '2026-12-12T12:00:00Z';
  const persona = {
    id: 'p', label: '合成人格', ai_persona: '', user_persona: '',
    ai_persona_sections: {}, user_persona_sections: {},
    ai_persona_resident: {}, user_persona_resident: {},
    system_prompt: '', prompt_enabled: true, status: 'active',
    created_at: iso, updated_at: iso,
  };
  const convs = [
    {id: 'ca', persona_id: 'p', title: '会话A', retain_count: 40, distill_mode: 'retain', created_at: iso, updated_at: iso},
    {id: 'cb', persona_id: 'p', title: '会话B', retain_count: 40, distill_mode: 'manual', created_at: iso, updated_at: iso},
  ];
  const state = {};
  const reset = () => {
    state.reqs = [];
    state.distillRuns = [];
    state.turnStarts = [];
    state.failManualRun = false;
    state.failSendRun = false;
    state.requireDistill = false;
    state.assetSeq = 0;
    state.latestBatch = {id: 'hist-b1', status: 'succeeded', message_count: 10, remainder_messages: 0, attempt_count: 1};
    state.holdStatus = false;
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
      if (ep === '/api/daily/personas/p/conversations') return sendJson(res, {conversations: convs});
      if (ep === '/api/daily/personas/p/home-card') return sendJson(res, {card: null});

      if (ep.endsWith('/distillations/latest')) {
        const snap = {
          mode: 'retain', retain_count: 40, idle_minutes: 20, idle_min_messages: 10,
          idle_seconds: 0, idle_anchor_at: null, idle_reason: null, auto_paused: false,
          auto_error: null, distillation_running: false, undistilled_messages: 12,
          undistilled_completed_messages: 12, pending_messages: 12,
          latest_batch: state.latestBatch,
          capacity: {estimated_tokens: 4000, display_limit: 32000, percent: 12, count_triggered: false, stale_after_distillation: false, measured_at: iso},
          tool_warnings: [],
        };
        if (state.holdStatus) {
          state.heldStatus.push((custom) => sendJson(res, custom || snap));
          return;
        }
        return sendJson(res, snap);
      }

      if (ep.endsWith('/distillations') && req.method === 'POST') {
        const body = JSON.parse(raw || '{}');
        const intent = body.intent || 'auto';
        state.distillRuns.push({intent, at: Date.now()});
        if (intent === 'manual' && state.failManualRun) {
          return sendJson(res, {error: {code: 'manual_timeout', message: '合成手动整理无回执'}}, 504);
        }
        if (intent !== 'manual' && state.failSendRun) {
          return sendJson(res, {error: {code: 'send_distill_fail', message: '合成发送前整理失败'}}, 503);
        }
        return sendJson(res, {status: 'succeeded', message_count: 8, remainder_messages: 0});
      }

      if (ep.includes('/assets') && req.method === 'POST') {
        state.assetSeq += 1;
        const a = {id: `asset-${state.assetSeq}`, kind: 'file', original_filename: `f-${state.assetSeq}.txt`, size_bytes: 4};
        return sendJson(res, {asset: a, ...a});
      }

      if (ep.endsWith('/turns/start') && req.method === 'POST') {
        const body = JSON.parse(raw || '{}');
        state.turnStarts.push({
          hasKey: Boolean(body.idempotency_key),
          keyHash: body.idempotency_key ? String(body.idempotency_key).length : 0,
          sameKeyAsFirst: state.turnStarts.length === 0 ? true : body.idempotency_key === state._firstKey,
          skip: Boolean(body.skip_distillation_check),
          assetIds: body.asset_ids || [],
        });
        if (state.turnStarts.length === 1) state._firstKey = body.idempotency_key;
        if (state.requireDistill && !body.skip_distillation_check) {
          return sendJson(res, {error: {code: 'distillation_required', message: '发送前需整理', detail: {}}}, 409);
        }
        return sendJson(res, {
          turn_id: `t-${state.turnStarts.length}`, attempt_id: `a-${state.turnStarts.length}`,
          conversation_id: 'ca', state: 'completed', turn_status: 'completed', seq: 1, min_seq: 0,
          display_mode: 'streaming', stop_reason: null,
          segments: [{model_request_id: 'mr1', text: '合成短回复', phase: 'answer'}],
          tools: [], retained: true, cancel_requested: false,
          user_message_id: `u-${state.turnStarts.length}`, assistant_message_id: `asst-${state.turnStarts.length}`, error: null,
        });
      }

      const mMsgs = ep.match(/^\/api\/daily\/conversations\/([^/]+)\/messages$/);
      if (mMsgs) {
        const cid = mMsgs[1];
        return sendJson(res, {
          messages: [
            {id: `${cid}-m1`, conversation_id: cid, turn_id: `${cid}-t1`, role: 'user', content: `${cid} 问`, created_at: iso, assets: []},
            {id: `${cid}-m2`, conversation_id: cid, turn_id: `${cid}-t1`, role: 'assistant', content: `${cid} 答`, created_at: iso, assets: []},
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
    start: () => new Promise(r => server.listen(0, '127.0.0.1', () => r(`http://127.0.0.1:${server.address().port}`))),
    close: () => new Promise(r => server.close(r)),
  };
}

async function triggerManualUnknown(page, fix) {
  fix.state.failManualRun = true;
  await page.locator('.chat-memory-summary').click();
  await page.getByRole('button', {name: /立即整理|手动整理|整理记忆/}).first().click();
  await expect(page.locator('.daily-manual-check')).toBeVisible();
}

(async () => {
  const fix = createRecoveryFixture();
  const baseUrl = await fix.start();
  const browser = await chromium.launch({headless: true, args: ['--no-sandbox']});
  const checks = [];

  try {
    // 3A: Direct send succeeds while manual reconciliation is pending -> independent read-only check stays available & only sends GETs
    {
      fix.reset();
      const ctx = await browser.newContext({viewport: {width: 390, height: 844}});
      const page = await ctx.newPage();
      await page.goto(`${baseUrl}/#/daily/p?conversation=ca`, {waitUntil: 'networkidle'});
      await page.locator('#msg-ca-m2').waitFor({state: 'visible'});
      await triggerManualUnknown(page, fix);

      // Direct send succeeds
      await page.getByRole('textbox', {name: '消息内容'}).fill('直接发送成功');
      await page.getByRole('button', {name: '发送'}).click();
      await page.waitForTimeout(250);

      // Independent manual check banner MUST remain visible with read-only button
      await expect(page.locator('.daily-manual-check')).toBeVisible();
      const checkBtn = page.locator('.daily-manual-check').getByRole('button', {name: '刷新整理状态'});
      await expect(checkBtn).toBeVisible();

      // Click read-only check -> MUST NOT POST distillations or turns/start!
      const reqsBefore = fix.state.reqs.length;
      const runsBefore = fix.state.distillRuns.length;
      fix.state.latestBatch = {id: 'new-b2', status: 'succeeded', message_count: 6, remainder_messages: 0, attempt_count: 1};
      await checkBtn.click();
      await expect(page.locator('.daily-manual-check')).toHaveCount(0);
      const newReqs = fix.state.reqs.slice(reqsBefore);
      assert.ok(newReqs.every(r => r.method === 'GET'), `read-only check must only GET: ${JSON.stringify(newReqs)}`);
      assert.equal(fix.state.distillRuns.length, runsBefore, 'read-only check must not re-run distillation');
      await ctx.close();
      checks.push('3A: 直接发送成功后保留独立只读核对入口，点击核对仅发GET不自动重做');
    }

    // 3B: Send-blocked distill failure while manual check pending -> decoupled banners, retry-send & skip-chat both work with ordered attachments & same idempotency key
    {
      fix.reset();
      const ctx = await browser.newContext({viewport: {width: 390, height: 844}});
      const page = await ctx.newPage();
      await page.goto(`${baseUrl}/#/daily/p?conversation=ca`, {waitUntil: 'networkidle'});
      await page.locator('#msg-ca-m2').waitFor({state: 'visible'});
      await triggerManualUnknown(page, fix);

      // Attach 2 ordered files + send -> 409 DistillationRequired -> auto distill fails (503)
      fix.state.requireDistill = true;
      fix.state.failSendRun = true;
      await page.locator('input[type="file"]').first().setInputFiles([
        {name: 'first.txt', mimeType: 'text/plain', buffer: Buffer.from('a')},
        {name: 'second.txt', mimeType: 'text/plain', buffer: Buffer.from('b')},
      ]);
      await page.getByRole('textbox', {name: '消息内容'}).fill('带附件发送遇整理失败');
      await page.getByRole('button', {name: '发送'}).click();
      await expect(page.locator('.daily-send-distill-failure')).toBeVisible();
      await expect(page.locator('.daily-manual-check')).toBeVisible();
      await expect(page.getByRole('textbox', {name: '消息内容'})).toHaveValue('带附件发送遇整理失败');

      // Verify separate buttons & counts: 1 manual run, 1 auto run
      assert.equal(fix.state.distillRuns.filter(r => r.intent === 'manual').length, 1);
      assert.equal(fix.state.distillRuns.filter(r => r.intent === 'auto').length, 1);
      const retrySendBtn = page.locator('.daily-send-distill-failure').getByRole('button', {name: '重试整理并发送'});
      const skipBtn = page.locator('.daily-send-distill-failure').getByRole('button', {name: '本次暂时继续聊天'});
      await expect(retrySendBtn).toBeVisible();
      await expect(skipBtn).toBeVisible();

      // Click "重试整理并发送" (let auto-distill succeed and turn succeed after distill!)
      fix.state.failSendRun = false;
      // After auto-distill succeeds, second /turns/start should pass
      let startCallsAfterRetry = 0;
      const origRequire = fix.state.requireDistill;
      // Click retry -> 1st /turns/start returns 409 -> auto distill succeeds -> 2nd /turns/start needs requireDistill=false
      // Simulate by flipping requireDistill=false once auto distill runs!
      const pollFlip = setInterval(() => {
        if (fix.state.distillRuns.filter(r => r.intent === 'auto').length >= 2) {
          fix.state.requireDistill = false;
          clearInterval(pollFlip);
        }
      }, 10);
      await retrySendBtn.click();
      await expect(page.locator('.daily-send-distill-failure')).toHaveCount(0, {timeout: 5000});
      clearInterval(pollFlip);

      // Verify: manual check banner STILL present (not cleared by send!), manual runs still 1, auto runs now 2, ordered assets & SAME idempotency key!
      await expect(page.locator('.daily-manual-check')).toBeVisible();
      assert.equal(fix.state.distillRuns.filter(r => r.intent === 'manual').length, 1);
      assert.equal(fix.state.distillRuns.filter(r => r.intent === 'auto').length, 2);
      assert.ok(fix.state.turnStarts.length >= 2);
      assert.ok(fix.state.turnStarts.every(t => t.sameKeyAsFirst), 'retry-send must reuse same idempotency key');
      assert.deepEqual(fix.state.turnStarts[fix.state.turnStarts.length - 1].assetIds, ['asset-1', 'asset-2']);
      await ctx.close();
      checks.push('3B-retry: 手动待核对与发送前整理失败解耦，重试整理并发送复用同幂等键与有序附件且不清手动核对');
    }

    // 3B-skip + Interleaved race: old manual check resolves AFTER new send failure -> must NOT clear or overwrite send failure!
    {
      fix.reset();
      const ctx = await browser.newContext({viewport: {width: 390, height: 844}});
      const page = await ctx.newPage();
      await page.goto(`${baseUrl}/#/daily/p?conversation=ca`, {waitUntil: 'networkidle'});
      await page.locator('#msg-ca-m2').waitFor({state: 'visible'});
      await triggerManualUnknown(page, fix);

      // Start read-only manual check and HOLD its status GET
      fix.state.holdStatus = true;
      await page.locator('.daily-manual-check').getByRole('button', {name: '刷新整理状态'}).click();
      await expect.poll(() => fix.state.heldStatus.length).toBe(1);
      const releaseOldCheck = fix.state.heldStatus.splice(0);
      fix.state.holdStatus = false;

      // While old manual check is in-flight, send message -> 409 -> send-distill fails!
      fix.state.requireDistill = true;
      fix.state.failSendRun = true;
      await page.getByRole('textbox', {name: '消息内容'}).fill('交错测试草稿');
      await page.getByRole('button', {name: '发送'}).click();
      await expect(page.locator('.daily-send-distill-failure')).toBeVisible();

      // Now release old manual check (even returning a succeeded batch!) -> MUST NOT clear or overwrite .daily-send-distill-failure!
      releaseOldCheck.forEach(fn => fn({
        mode: 'retain', retain_count: 40, idle_minutes: 20, idle_min_messages: 10,
        idle_seconds: 0, idle_anchor_at: null, idle_reason: null, auto_paused: false,
        auto_error: null, distillation_running: false, undistilled_messages: 0,
        undistilled_completed_messages: 0, pending_messages: 0,
        latest_batch: {id: 'new-b3', status: 'succeeded', message_count: 5, remainder_messages: 0, attempt_count: 1},
        capacity: null, tool_warnings: [],
      }));
      await page.waitForTimeout(200);
      await expect(page.locator('.daily-send-distill-failure')).toBeVisible();
      await expect(page.locator('.daily-send-distill-failure')).toContainText('合成发送前整理失败');

      // Now click "本次暂时继续聊天" -> succeeds with skip_distillation=true & same key!
      await page.locator('.daily-send-distill-failure').getByRole('button', {name: '本次暂时继续聊天'}).click();
      await expect(page.locator('.daily-send-distill-failure')).toHaveCount(0);
      const lastStart = fix.state.turnStarts[fix.state.turnStarts.length - 1];
      assert.equal(lastStart.skip, true);
      assert.equal(lastStart.sameKeyAsFirst, true);

      // Conversation switch isolation: switch to cb clears any banners
      await page.getByRole('button', {name: '打开会话列表'}).click();
      await page.locator('button.chat-conversation', {hasText: '会话B'}).click();
      await page.locator('#msg-cb-m2').waitFor({state: 'visible'});
      await expect(page.locator('.daily-manual-check')).toHaveCount(0);
      await expect(page.locator('.daily-send-distill-failure')).toHaveCount(0);
      await ctx.close();
      checks.push('3B-interleave/skip: 旧核对返回不清除或覆盖新发送失败，暂时继续聊天保留同幂等键，切会话隔离');
    }
  } finally {
    await browser.close();
    await fix.close();
  }

  fs.writeFileSync(path.join(OUT, 'recovery-results.json'), JSON.stringify({passed: checks.length, checks, errors: []}, null, 2));
  console.log(JSON.stringify({passed: checks.length, checks, errors: []}, null, 2));
})();