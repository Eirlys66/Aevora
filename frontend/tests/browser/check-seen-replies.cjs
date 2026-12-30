// Isolated Playwright test for 3B-2 useSeenReplies deduplication & incremental observer.
const {chromium, expect} = require('playwright/test');
const http = require('node:http'), fs = require('node:fs'), path = require('node:path'), assert = require('node:assert/strict');

const DIST = path.resolve(process.argv[2] || process.env.AEVORA_QA_DIST || path.join(__dirname, '../../dist'));
const OUT = path.resolve(process.argv[3] || process.env.AEVORA_QA_OUT || fs.mkdtempSync(path.join(require('node:os').tmpdir(), 'aevora-seen-replies-')));
fs.mkdirSync(OUT, {recursive: true});

const MIME = {
  '.html': 'text/html; charset=utf-8', '.js': 'application/javascript; charset=utf-8',
  '.css': 'text/css; charset=utf-8', '.svg': 'image/svg+xml', '.png': 'image/png',
  '.webp': 'image/webp', '.woff2': 'font/woff2', '.json': 'application/json',
};

function createSeenFixture() {
  const iso = '2026-12-12T12:00:00Z';
  const persona = {
    id: 'p', label: '合成人格', ai_persona: '', user_persona: '',
    ai_persona_sections: {}, user_persona_sections: {},
    ai_persona_resident: {}, user_persona_resident: {},
    system_prompt: '', prompt_enabled: true, status: 'active',
    created_at: iso, updated_at: iso,
  };
  const convs = [
    {id: 'c1', persona_id: 'p', title: '会话一', retain_count: 100, distill_mode: 'retain', created_at: iso, updated_at: iso},
    {id: 'c2', persona_id: 'p', title: '会话二', retain_count: 100, distill_mode: 'retain', created_at: iso, updated_at: iso},
  ];
  const makeMsgs = (cid, count) => Array.from({length: count}, (_, i) => ({
    id: `${cid}-m-${i}`, conversation_id: cid, turn_id: `${cid}-t-${Math.floor(i / 2)}`,
    role: i % 2 === 0 ? 'user' : 'assistant',
    content: `${cid} 第 ${i + 1} 条固定短消息。`, created_at: iso, assets: [],
  }));
  const msgsByConv = {c1: makeMsgs('c1', 640), c2: makeMsgs('c2', 12)};

  const state = {
    seenCalls: [],
    failNextSeen: false,
    holdSeen: false,
    heldSeenResolvers: [],
  };

  const server = http.createServer(async (req, res) => {
    const u = new URL(req.url, 'http://localhost');
    const ep = u.pathname;
    if (ep.startsWith('/api/')) {
      if (ep.endsWith('/seen')) {
        const cid = ep.split('/')[4];
        req.setEncoding('utf8');
        let raw = ''; for await (const c of req) raw += c;
        const body = JSON.parse(raw || '{}');
        const failNow = state.failNextSeen;
        const entry = {cid, ids: body.message_ids || [], at: Date.now(), failed: failNow, aborted: false};
        req.on('close', () => { if (!res.writableEnded) entry.aborted = true; });
        state.seenCalls.push(entry);
        const respond = () => {
          if (res.destroyed || res.writableEnded) return;
          if (failNow) {
            res.writeHead(503, {'Content-Type': 'application/json', 'Cache-Control': 'no-store'});
            res.end(JSON.stringify({error: {code: 'seen_err', message: '合成报读失败'}}));
          } else {
            res.writeHead(200, {'Content-Type': 'application/json', 'Cache-Control': 'no-store'});
            res.end(JSON.stringify({ok: true}));
          }
        };
        if (state.holdSeen) {
          state.heldSeenResolvers.push(respond);
          return;
        }
        return respond();
      }
      let value = {};
      if (ep === '/api/access') value = {token_required: false};
      else if (ep === '/api/daily/home-cards') value = {bindings: {soren: 'p', astar: null}};
      else if (ep === '/api/daily/personas') value = {personas: [persona]};
      else if (ep === '/api/daily/personas/p/conversations') value = {conversations: convs};
      else if (ep === '/api/daily/personas/p/home-card') value = {card: null};
      else if (ep.endsWith('/messages')) {
        const cid = ep.split('/')[4];
        const all = msgsByConv[cid] || [];
        const before = u.searchParams.get('before');
        if (before) {
          const idx = all.findIndex(m => m.id === before);
          const end = idx >= 0 ? idx : all.length;
          const start = Math.max(0, end - 40);
          value = {messages: all.slice(start, end), has_older: start > 0, has_newer: end < all.length};
        } else {
          const start = Math.max(0, all.length - 40);
          value = {messages: all.slice(start), has_older: start > 0, has_newer: false};
        }
      } else if (ep.endsWith('/context-notice')) value = {notice: null};
      else if (ep.endsWith('/distillations/latest')) value = {batch: null};
      else if (ep.endsWith('/turns/current')) value = {stream: null};
      else if (ep.endsWith('/tool-status')) value = {approvals: [], pending_count: 0, server_time: iso};
      else if (ep.endsWith('/emotion-cards/unattached')) value = {cards: [], count: 0};
      res.writeHead(200, {'Content-Type': 'application/json', 'Cache-Control': 'no-store'});
      res.end(JSON.stringify(value));
      return;
    }
    const fp = path.join(DIST, ep === '/' ? '/index.html' : ep);
    if (fs.existsSync(fp) && fs.statSync(fp).isFile()) {
      res.writeHead(200, {'Content-Type': MIME[path.extname(fp)] || 'application/octet-stream'});
      fs.createReadStream(fp).pipe(res);
    } else { res.writeHead(404); res.end(); }
  });

  return {
    state,
    reset() { state.seenCalls = []; state.failNextSeen = false; state.holdSeen = false; state.heldSeenResolvers = []; },
    releaseSeen() { const fns = state.heldSeenResolvers.splice(0); fns.forEach(fn => fn()); return fns.length; },
    start: () => new Promise(r => server.listen(0, '127.0.0.1', () => r(`http://127.0.0.1:${server.address().port}`))),
    close: () => new Promise(r => server.close(r)),
  };
}

async function instrumentIO(page) {
  await page.addInitScript(() => {
    window.__ioCreated = 0;
    window.__ioObserveCalls = 0;
    const OrigIO = window.IntersectionObserver;
    window.IntersectionObserver = function (cb, opts) {
      window.__ioCreated += 1;
      const inst = new OrigIO(cb, opts);
      const origObs = inst.observe.bind(inst);
      inst.observe = function (el) { window.__ioObserveCalls += 1; return origObs(el); };
      return inst;
    };
    window.IntersectionObserver.prototype = OrigIO.prototype;
  });
}

(async () => {
  const fix = createSeenFixture();
  const baseUrl = await fix.start();
  const browser = await chromium.launch({headless: true, args: ['--no-sandbox']});
  const checks = [];
  const metrics = {};

  try {
    // 1. Top-anchored pagination dedup + incremental observer scaling (1 -> 5 -> 15 pages)
    {
      fix.reset();
      const ctx = await browser.newContext({viewport: {width: 390, height: 844}, isMobile: true, hasTouch: true});
      const page = await ctx.newPage();
      await instrumentIO(page);
      await page.goto(`${baseUrl}/#/daily/p?conversation=c1`, {waitUntil: 'networkidle'});
      await page.locator('#msg-c1-m-639').waitFor({state: 'visible'});
      // Scroll to top of page 1 so c1-m-601, c1-m-603 are visible & acknowledged
      await page.evaluate(() => { document.querySelector('.daily-messages').scrollTop = 0; });
      await expect.poll(() => fix.state.seenCalls.filter(c => c.cid === 'c1' && !c.failed).length, {timeout: 3000}).toBeGreaterThanOrEqual(1);
      const ackedBefore = new Set(fix.state.seenCalls.flatMap(c => c.ids));
      assert.ok(ackedBefore.size >= 1, 'initial top messages must be acknowledged');
      const callsBefore = fix.state.seenCalls.length;
      const ioBeforeP2 = await page.evaluate(() => ({c: window.__ioCreated, o: window.__ioObserveCalls}));

      // Click "加载更早消息" (page 2) while anchored at c1-m-600..603
      await page.getByRole('button', {name: '加载更早消息'}).click();
      await page.waitForFunction(() => document.querySelectorAll('[id^="msg-"]').length >= 80);
      await page.waitForTimeout(900);
      const ioAfterP2 = await page.evaluate(() => ({c: window.__ioCreated, o: window.__ioObserveCalls}));
      const newIdsP2 = fix.state.seenCalls.slice(callsBefore).flatMap(c => c.ids);
      const dupesP2 = newIdsP2.filter(id => ackedBefore.has(id));
      assert.deepEqual(dupesP2, [], `already-acknowledged IDs must NOT be re-sent: ${dupesP2}`);
      assert.equal(ioAfterP2.c, ioBeforeP2.c, 'IntersectionObserver must NOT be rebuilt on pagination');
      assert.ok(ioAfterP2.o - ioBeforeP2.o <= 20, `expected incremental observe <=20, got ${ioAfterP2.o - ioBeforeP2.o}`);

      // Continue paginating to page 15 to verify O(delta) observe scaling
      let obsDeltaP5 = 0, obsDeltaP15 = 0;
      for (let p = 3; p <= 15; p++) {
        const prev = await page.locator('[id^="msg-"]').count();
        const o0 = await page.evaluate(() => window.__ioObserveCalls);
        await page.evaluate(() => { document.querySelector('.daily-messages').scrollTop = 0; });
        await page.getByRole('button', {name: '加载更早消息'}).click();
        await page.waitForFunction((n) => document.querySelectorAll('[id^="msg-"]').length > n, prev);
        const o1 = await page.evaluate(() => window.__ioObserveCalls);
        if (p === 5) obsDeltaP5 = o1 - o0;
        if (p === 15) obsDeltaP15 = o1 - o0;
      }
      const ioFinal = await page.evaluate(() => ({c: window.__ioCreated, o: window.__ioObserveCalls}));
      assert.equal(ioFinal.c, ioBeforeP2.c, 'IntersectionObserver must stay single instance across 15 pages');
      assert.ok(obsDeltaP5 <= 20 && obsDeltaP15 <= 20, `observe delta must stay <=20 (got p5=${obsDeltaP5}, p15=${obsDeltaP15})`);
      metrics.pagination = {
        ackedBefore: [...ackedBefore], newIdsP2, dupesP2,
        ioCreatedTotal: ioFinal.c, obsDeltaP2: ioAfterP2.o - ioBeforeP2.o, obsDeltaP5, obsDeltaP15,
      };
      await ctx.close();
      checks.push('顶部锚定翻页不重复报读已确认旧消息且15页全程零重建观察器(增量<=20)');
    }

    // 2. In-flight /seen request is NOT aborted when user paginates mid-flight
    {
      fix.reset();
      fix.state.holdSeen = true;
      const ctx = await browser.newContext({viewport: {width: 390, height: 844}, isMobile: true, hasTouch: true});
      const page = await ctx.newPage();
      await page.goto(`${baseUrl}/#/daily/p?conversation=c1`, {waitUntil: 'networkidle'});
      await page.locator('#msg-c1-m-639').waitFor({state: 'visible'});
      await page.evaluate(() => { document.querySelector('.daily-messages').scrollTop = 0; });
      await expect.poll(() => fix.state.heldSeenResolvers.length, {timeout: 3000}).toBe(1);
      // Paginate while /seen is still in-flight!
      await page.getByRole('button', {name: '加载更早消息'}).click();
      await page.waitForFunction(() => document.querySelectorAll('[id^="msg-"]').length >= 80);
      await page.waitForTimeout(150);
      assert.equal(fix.state.seenCalls[0].aborted, false, 'in-flight /seen request must NOT be aborted by pagination');
      fix.state.holdSeen = false;
      fix.releaseSeen();
      await page.waitForTimeout(900);
      const firstIds = new Set(fix.state.seenCalls[0].ids);
      const laterIds = fix.state.seenCalls.slice(1).flatMap(c => c.ids);
      assert.deepEqual(laterIds.filter(id => firstIds.has(id)), [], 'completed in-flight IDs must not be re-sent');
      await ctx.close();
      checks.push('翻页不取消在途已读请求，确认后不重复上报');
    }

    // 3. Failure does NOT mark acknowledged; retry succeeds and deduplicates thereafter
    {
      fix.reset();
      fix.state.failNextSeen = true;
      const ctx = await browser.newContext({viewport: {width: 390, height: 844}, isMobile: true, hasTouch: true});
      const page = await ctx.newPage();
      await page.goto(`${baseUrl}/#/daily/p?conversation=c1`, {waitUntil: 'networkidle'});
      await page.locator('#msg-c1-m-639').waitFor({state: 'visible'});
      await expect.poll(() => fix.state.seenCalls.length, {timeout: 3000}).toBe(1);
      assert.equal(fix.state.seenCalls[0].failed, true);
      const failedIds = fix.state.seenCalls[0].ids;
      assert.ok(failedIds.length > 0);
      fix.state.failNextSeen = false;
      // Trigger retry via focus/visibility or waiting for 3s retry timer
      await expect.poll(() => fix.state.seenCalls.filter(c => !c.failed).length, {timeout: 5000}).toBeGreaterThanOrEqual(1);
      const okCall = fix.state.seenCalls.find(c => !c.failed);
      assert.ok(failedIds.every(id => okCall.ids.includes(id)), 'failed IDs must be re-sent on retry');
      // After success, focus recovery must NOT re-send them
      const countAfterOk = fix.state.seenCalls.length;
      await page.evaluate(() => window.dispatchEvent(new Event('focus')));
      await page.waitForTimeout(850);
      assert.equal(fix.state.seenCalls.length, countAfterOk, 'focus recovery must not re-send already acknowledged IDs');
      await ctx.close();
      checks.push('已读请求失败不记入已确认，自动重试成功后再获焦点不重复报读');
    }

    // 4. Conversation switch isolation + late receipt from A does NOT pollute B
    {
      fix.reset();
      fix.state.holdSeen = true;
      const ctx = await browser.newContext({viewport: {width: 390, height: 844}, isMobile: true, hasTouch: true});
      const page = await ctx.newPage();
      await page.goto(`${baseUrl}/#/daily/p?conversation=c1`, {waitUntil: 'networkidle'});
      await page.locator('#msg-c1-m-639').waitFor({state: 'visible'});
      await expect.poll(() => fix.state.heldSeenResolvers.length, {timeout: 3000}).toBe(1);
      // Switch to c2 while c1's /seen is held
      fix.state.holdSeen = false;
      await page.goto(`${baseUrl}/#/daily/p?conversation=c2`, {waitUntil: 'networkidle'});
      await page.locator('#msg-c2-m-11').waitFor({state: 'visible'});
      fix.releaseSeen(); // release late c1 response
      await expect.poll(() => fix.state.seenCalls.some(c => c.cid === 'c2' && !c.failed), {timeout: 3000}).toBe(true);
      const c2Call = fix.state.seenCalls.find(c => c.cid === 'c2');
      assert.ok(c2Call.ids.every(id => id.startsWith('c2-')), 'c2 /seen must only contain c2 IDs');
      await ctx.close();
      checks.push('切换会话隔离已确认集合且旧会话迟到回执不污染新会话');
    }

    // 5. Modal overlay (<dialog open>) blocks reporting; closing reports unacknowledged only
    {
      fix.reset();
      const ctx = await browser.newContext({viewport: {width: 390, height: 844}, isMobile: true, hasTouch: true});
      const page = await ctx.newPage();
      await page.addInitScript(() => {
        document.addEventListener('DOMContentLoaded', () => {
          const dlg = document.createElement('dialog');
          dlg.setAttribute('open', '');
          dlg.id = 'test-blocker-dialog';
          document.body.appendChild(dlg);
        });
      });
      await page.goto(`${baseUrl}/#/daily/p?conversation=c2`, {waitUntil: 'networkidle'});
      await page.locator('#msg-c2-m-11').waitFor({state: 'visible'});
      await page.waitForTimeout(900);
      assert.equal(fix.state.seenCalls.length, 0, 'open dialog must block /seen reporting');
      await page.evaluate(() => {
        document.getElementById('test-blocker-dialog')?.remove();
        window.dispatchEvent(new Event('aevora-modal-changed'));
      });
      await expect.poll(() => fix.state.seenCalls.length, {timeout: 3000}).toBe(1);
      assert.ok(fix.state.seenCalls[0].ids.length > 0);
      // Dispatching aevora-modal-changed again must NOT re-send already acknowledged IDs
      await page.evaluate(() => window.dispatchEvent(new Event('aevora-modal-changed')));
      await page.waitForTimeout(850);
      assert.equal(fix.state.seenCalls.length, 1, 'subsequent modal-changed must not re-send acknowledged IDs');
      await ctx.close();
      checks.push('弹窗遮挡阻止报读，关闭恢复后仅报读未确认消息且不重复');
    }
  } finally {
    await browser.close();
    await fix.close();
  }

  fs.writeFileSync(path.join(OUT, 'seen-results.json'), JSON.stringify({passed: checks.length, checks, metrics, errors: []}, null, 2));
  console.log(JSON.stringify({passed: checks.length, checks, metrics, errors: []}, null, 2));
})();