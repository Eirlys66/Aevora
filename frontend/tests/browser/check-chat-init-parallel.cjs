const {chromium, expect} = require('playwright/test');
const http = require('node:http'), fs = require('node:fs'), path = require('node:path'), assert = require('node:assert/strict');
const {createFixture} = require('./chat-refresh-fixture.cjs');

const DIST_AFTER = path.resolve(process.env.AEVORA_QA_DIST || path.resolve(__dirname, '../../dist'));
const DIST_BEFORE = process.env.AEVORA_QA_DIST_BEFORE ? path.resolve(process.env.AEVORA_QA_DIST_BEFORE) : null;
const OUT = process.env.AEVORA_QA_OUT || fs.mkdtempSync(path.join(require('node:os').tmpdir(), 'aevora-chat-init-parallel-'));
fs.mkdirSync(OUT, {recursive: true});

function createMultiPersonaFixture(dist) {
  const base = createFixture(dist);
  const iso = '2026-12-12T00:00:00Z';
  const personas = [
    {id: 'p', label: '合成人格A', ai_persona: '', user_persona: '', status: 'active', created_at: iso, updated_at: iso},
    {id: 'p2', label: '合成人格B', ai_persona: '', user_persona: '', status: 'active', created_at: iso, updated_at: iso},
  ];
  const p2Convs = [{id: 'p2c', persona_id: 'p2', title: 'B会话', retain_count: 40, distill_mode: 'manual', created_at: iso, updated_at: iso}];
  const orig = base.server.listeners('request')[0];
  base.server.removeAllListeners('request');
  const ext = {tokenRequired: false, emptyConvs: false, failPersonas: false, failPConvs: false, customHold: new Map(), heldByKey: new Map()};
  const holdOrSend = (key, fn) => {
    if (ext.customHold.get(key)) {
      if (!ext.heldByKey.has(key)) ext.heldByKey.set(key, []);
      ext.heldByKey.get(key).push(fn);
      return;
    }
    setTimeout(fn, base.state.delay);
  };
  const sendJson = (res, val, code = 200) => {
    if (res.destroyed) return;
    res.writeHead(code, {'Content-Type': 'application/json'});
    res.end(JSON.stringify(val));
  };
  base.server.on('request', (req, res) => {
    const url = new URL(req.url, 'http://localhost');
    const ep = url.pathname;
    if (ep === '/api/access') {
      base.state.reads.push({path: ep, query: '', method: req.method, at: Date.now()});
      return holdOrSend('access', () => sendJson(res, {token_required: ext.tokenRequired}));
    }
    if (ep === '/api/daily/personas') {
      base.state.reads.push({path: ep, query: '', method: req.method, at: Date.now()});
      return holdOrSend('personas', () => ext.failPersonas
        ? sendJson(res, {error: {code: 'personas_err', message: '合成人格列表失败'}}, 503)
        : sendJson(res, {personas}));
    }
    if (ep === '/api/daily/personas/p/conversations') {
      base.state.reads.push({path: ep, query: '', method: req.method, at: Date.now()});
      const failNow = ext.failPConvs;
      const emptyNow = ext.emptyConvs;
      return holdOrSend('convs:p', () => failNow
        ? sendJson(res, {error: {code: 'convs_err', message: '合成会话列表失败'}}, 503)
        : sendJson(res, {conversations: emptyNow ? [] : [
            {id: 'long', persona_id: 'p', title: '长会话', retain_count: 40, distill_mode: 'manual', created_at: iso, updated_at: iso},
            {id: 'short', persona_id: 'p', title: '短会话', retain_count: 40, distill_mode: 'manual', created_at: iso, updated_at: iso},
          ]}));
    }
    if (ep === '/api/daily/personas/p2/conversations') {
      base.state.reads.push({path: ep, query: '', method: req.method, at: Date.now()});
      return holdOrSend('convs:p2', () => sendJson(res, {conversations: p2Convs}));
    }
    if (ep === '/api/daily/personas/nonexistent/conversations') {
      base.state.reads.push({path: ep, query: '', method: req.method, at: Date.now()});
      return holdOrSend('convs:nonexistent', () => sendJson(res, {error: {code: 'not_found', message: '人格不存在'}}, 404));
    }
    if (ep === '/api/daily/conversations/p2c/messages') {
      base.state.reads.push({path: ep, query: url.search, method: req.method, at: Date.now()});
      return setTimeout(() => sendJson(res, {
        messages: [{id: 'p2c-m0', conversation_id: 'p2c', turn_id: 'p2t0', role: 'assistant', content: '人格B消息', created_at: iso, assets: []}],
        has_older: false, has_newer: false,
      }), base.state.delay);
    }
    return orig(req, res);
  });
  const release = (key) => { const list = ext.heldByKey.get(key) || []; ext.heldByKey.set(key, []); list.forEach(fn => fn()); return list.length; };
  return {...base, ext, release};
}

(async () => {
  const browser = await chromium.launch({headless: true, args: ['--no-sandbox']});
  const checks = [], errors = [];

  try {
    // 0. Pre-change vs Post-change deterministic parallel contrast
    if (DIST_BEFORE) {
      const fBefore = createMultiPersonaFixture(DIST_BEFORE);
      const bBefore = await fBefore.start();
      const ctx = await browser.newContext({viewport: {width: 390, height: 844}});
      const page = await ctx.newPage();
      fBefore.ext.customHold.set('personas', true);
      await page.goto(bBefore + '/#/daily/p?conversation=short');
      await expect.poll(() => (fBefore.ext.heldByKey.get('personas') || []).length).toBe(1);
      await page.waitForTimeout(120);
      const convsBefore = fBefore.state.reads.filter(r => r.path === '/api/daily/personas/p/conversations').length;
      assert.equal(convsBefore, 0, '改前挂起personas时不应提前发conversations');
      fBefore.release('personas');
      await ctx.close();
      await fBefore.close();
      checks.push('改前对照：挂起personas时conversations尚未发出');
    }

    const f = createMultiPersonaFixture(DIST_AFTER);
    const base = await f.start();
    const attachErrorCatch = (page) => {
      page.on('pageerror', e => errors.push('pageerror:' + e.message));
      page.addInitScript(() => {
        window.__unhandled = [];
        window.addEventListener('unhandledrejection', e => window.__unhandled.push(String(e.reason)));
      });
    };

    try {
      // 1a. Hold personas, verify conversations ALREADY fired; release conversations first -> NO messages until personas resolves!
      {
        const ctx = await browser.newContext({viewport: {width: 390, height: 844}});
        const page = await ctx.newPage();
        attachErrorCatch(page);
        f.state.reads.length = 0;
        f.ext.customHold.set('personas', true);
        f.ext.customHold.set('convs:p', true);
        await page.goto(base + '/#/daily/p?conversation=short');
        await expect.poll(() => (f.ext.heldByKey.get('personas') || []).length).toBe(1);
        await expect.poll(() => (f.ext.heldByKey.get('convs:p') || []).length).toBe(1);
        // Release conversations first while personas is still held
        f.release('convs:p');
        await page.waitForTimeout(150);
        assert.equal(f.state.reads.filter(r => r.path.endsWith('/messages')).length, 0, 'personas未校验完成前不得发messages');
        assert.equal(await page.locator('.daily-message').count(), 0, 'personas未校验完成前不得渲染正文');
        // Now release personas
        f.release('personas');
        await expect(page.locator('#msg-short-m19')).toBeVisible();
        assert.equal(f.state.reads.filter(r => r.path === '/api/daily/personas').length, 1);
        assert.equal(f.state.reads.filter(r => r.path === '/api/daily/personas/p/conversations').length, 1);
        assert.equal(f.state.reads.filter(r => r.path === '/api/daily/conversations/short/messages').length, 1);
        assert.deepEqual(await page.evaluate(() => window.__unhandled), []);
        await ctx.close();
        f.ext.customHold.clear();
        checks.push('改后并行发出、先放行conversations时校验前无messages无正文、放行后各仅1次');
      }

      // 1b. Reverse release order (personas first, conversations second)
      {
        const ctx = await browser.newContext({viewport: {width: 390, height: 844}});
        const page = await ctx.newPage();
        attachErrorCatch(page);
        f.state.reads.length = 0;
        f.ext.customHold.set('personas', true);
        f.ext.customHold.set('convs:p', true);
        await page.goto(base + '/#/daily/p?conversation=short');
        await expect.poll(() => (f.ext.heldByKey.get('personas') || []).length).toBe(1);
        await expect.poll(() => (f.ext.heldByKey.get('convs:p') || []).length).toBe(1);
        f.release('personas');
        await page.waitForTimeout(100);
        assert.equal(f.state.reads.filter(r => r.path.endsWith('/messages')).length, 0);
        f.release('convs:p');
        await expect(page.locator('#msg-short-m19')).toBeVisible();
        assert.equal(f.state.reads.filter(r => r.path === '/api/daily/personas/p/conversations').length, 1);
        await ctx.close();
        f.ext.customHold.clear();
        checks.push('反向放行（personas先、conversations后）正常完成且不重复请求');
      }

      // 1c. Auth failure (token_required=true, no token) -> ZERO daily reads
      {
        const ctx = await browser.newContext({viewport: {width: 390, height: 844}});
        const page = await ctx.newPage();
        attachErrorCatch(page);
        f.state.reads.length = 0;
        f.ext.tokenRequired = true;
        await page.goto(base + '/#/daily/p?conversation=short');
        await page.waitForTimeout(200);
        assert.equal(f.state.reads.filter(r => r.path.startsWith('/api/daily/')).length, 0, '鉴权未通过不得触发任何日常读取');
        f.ext.tokenRequired = false;
        await ctx.close();
        checks.push('鉴权失败不触发日常数据读取');
      }

      // 2a. Invalid persona + conversations fails first -> main invalid-persona error shown, no unhandled rejection
      {
        const ctx = await browser.newContext({viewport: {width: 390, height: 844}});
        const page = await ctx.newPage();
        attachErrorCatch(page);
        f.ext.customHold.set('personas', true);
        await page.goto(base + '/#/daily/nonexistent');
        await expect.poll(() => (f.ext.heldByKey.get('personas') || []).length).toBe(1);
        await page.waitForTimeout(100); // conversations 404 already resolved first
        f.release('personas');
        await expect(page.getByText('这个人格入口不存在或已不可用')).toBeVisible();
        assert.deepEqual(await page.evaluate(() => window.__unhandled), []);
        await ctx.close();
        f.ext.customHold.clear();
        checks.push('无效人格且会话先404报错时仍显示主入口错误且无未处理拒绝');
      }

      // 2b. Personas read fails + conversations delayed & fails late -> shows personas error immediately, late error ignored
      {
        const ctx = await browser.newContext({viewport: {width: 390, height: 844}});
        const page = await ctx.newPage();
        attachErrorCatch(page);
        f.ext.failPersonas = true;
        f.ext.failPConvs = true;
        f.ext.customHold.set('convs:p', true);
        await page.goto(base + '/#/daily/p');
        await expect(page.getByText('合成人格列表失败')).toBeVisible();
        f.release('convs:p');
        await page.waitForTimeout(150);
        await expect(page.getByText('合成人格列表失败')).toBeVisible();
        await expect(page.getByText('合成会话列表失败')).toHaveCount(0);
        assert.deepEqual(await page.evaluate(() => window.__unhandled), []);
        f.ext.failPersonas = false;
        f.ext.failPConvs = false;
        f.ext.customHold.clear();
        await ctx.close();
        checks.push('人格读取失败不等慢会话请求且迟到失败不覆盖主错误');
      }

      // 2c. Valid persona + conversations fails -> real error, then re-enter recovers & clears error
      {
        const ctx = await browser.newContext({viewport: {width: 390, height: 844}});
        const page = await ctx.newPage();
        attachErrorCatch(page);
        f.ext.failPConvs = true;
        await page.goto(base + '/#/daily/p');
        await expect(page.getByText('合成会话列表失败')).toBeVisible();
        f.ext.failPConvs = false;
        await page.goto(base + '/#/daily/p?conversation=short');
        await expect(page.locator('#msg-short-m19')).toBeVisible();
        await expect(page.getByText('合成会话列表失败')).toHaveCount(0);
        await ctx.close();
        checks.push('会话列表失败显示真实错误且重新进入可恢复并清除旧错');
      }

      // 2d. Empty conversations list is NOT an error
      {
        const ctx = await browser.newContext({viewport: {width: 390, height: 844}});
        const page = await ctx.newPage();
        attachErrorCatch(page);
        f.ext.emptyConvs = true;
        await page.goto(base + '/#/daily/p');
        await page.waitForTimeout(200);
        await expect(page.locator('.error-banner, [role="alert"]').filter({hasText: '失败'})).toHaveCount(0);
        f.ext.emptyConvs = false;
        await ctx.close();
        checks.push('空会话列表不当作失败');
      }

      // 2e. Rapid A -> B -> A with old A requests failing late -> no error banner pollution
      {
        const ctx = await browser.newContext({viewport: {width: 390, height: 844}});
        const page = await ctx.newPage();
        attachErrorCatch(page);
        let releaseFirstA = null;
        let pConvsCount = 0;
        await page.route('**/api/daily/personas/p/conversations', async (route) => {
          pConvsCount += 1;
          if (pConvsCount === 1) {
            await new Promise((resolve) => { releaseFirstA = resolve; });
            return route.fulfill({
              status: 503,
              contentType: 'application/json',
              body: JSON.stringify({error: {code: 'convs_err', message: '合成会话列表失败'}}),
            });
          }
          return route.continue();
        });
        await page.goto(base + '/#/daily/p?conversation=short');
        await expect.poll(() => Boolean(releaseFirstA)).toBe(true);
        await page.goto(base + '/#/daily/p2');
        await expect(page.getByText('人格B消息')).toBeVisible();
        await page.goto(base + '/#/daily/p?conversation=short');
        await expect(page.locator('#msg-short-m19')).toBeVisible();
        releaseFirstA(); // release old A's 503 failure AFTER B->A has already loaded!
        await page.waitForTimeout(150);
        await expect(page.getByText('合成会话列表失败')).toHaveCount(0);
        await expect(page.locator('#msg-short-m19')).toBeVisible();
        assert.deepEqual(await page.evaluate(() => window.__unhandled), []);
        await ctx.close();
        checks.push('快速A->B->A后旧A迟到失败不污染当前会话和父级错误提示');
      }

      // 3. Selection priority (foreign conv -> lastId -> first) & sessionStorage unavailable & around jump smoke
      {
        const ctx = await browser.newContext({viewport: {width: 390, height: 844}});
        const page = await ctx.newPage();
        attachErrorCatch(page);
        await page.addInitScript(() => {
          sessionStorage.setItem('aevora_chat_last:p', 'short');
        });
        await page.goto(base + '/#/daily/p?conversation=foreign_conv_id');
        await expect(page.locator('#msg-short-m19')).toBeVisible();
        await ctx.close();
        checks.push('无效/他人格指定会话ID回退到该人格上次会话');
      }
      {
        const ctx = await browser.newContext({viewport: {width: 390, height: 844}});
        const page = await ctx.newPage();
        attachErrorCatch(page);
        await page.addInitScript(() => {
          const origGet = Storage.prototype.getItem;
          const origSet = Storage.prototype.setItem;
          Storage.prototype.getItem = function (k) {
            if (String(k).startsWith('aevora_chat_last:')) throw new DOMException('blocked', 'SecurityError');
            return origGet.call(this, k);
          };
          Storage.prototype.setItem = function (k, v) {
            if (String(k).startsWith('aevora_chat_last:')) throw new DOMException('blocked', 'SecurityError');
            return origSet.call(this, k, v);
          };
        });
        await page.goto(base + '/#/daily/p');
        await expect(page.locator('#msg-long-m2001')).toBeVisible();
        await ctx.close();
        checks.push('sessionStorage不可用时仍能正常打开并选默认首项');
      }
      {
        const ctx = await browser.newContext({viewport: {width: 390, height: 844}});
        const page = await ctx.newPage();
        attachErrorCatch(page);
        await page.goto(base + '/#/daily/p?conversation=long&message=long-m100');
        await expect(page.locator('#msg-long-m100')).toBeVisible();
        await ctx.close();
        checks.push('around定位跳转冒烟正常');
      }
    } finally {
      await f.close();
    }
  } finally {
    await browser.close();
  }

  assert.deepEqual(errors, []);
  fs.writeFileSync(path.join(OUT, 'correctness-results.json'), JSON.stringify({checks, errors}, null, 2));
  console.log(JSON.stringify({passed: checks.length, errors}));
})().catch(e => { console.error(e); process.exitCode = 1; });