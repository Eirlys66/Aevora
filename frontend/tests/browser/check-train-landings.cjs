// Static build + synthetic APIs only; no running service, database or model calls.
const { chromium, expect } = require('playwright/test');
const http = require('node:http'), fs = require('node:fs'), path = require('node:path'), os = require('node:os'), assert = require('node:assert/strict');
const DIST = path.resolve(process.env.AEVORA_QA_DIST || path.join(__dirname, '../../dist'));
const OUT = process.env.AEVORA_QA_OUT || fs.mkdtempSync(path.join(os.tmpdir(), 'aevora-train-'));
fs.mkdirSync(OUT, { recursive: true });
const checks = [], errors = [], missing = [], unknownAPI = [];
const now = new Date().toISOString();
const makePersona = (id, label) => ({ id, label, ai_persona: '', user_persona: '', core_revision: 1, status: 'active', created_at: now, updated_at: now });
let personas = [makePersona('soren-test', '鸯青'), makePersona('astar-test', '溯光'), makePersona('other-test', '已有朋友')];
let bindings = { soren: 'soren-test', astar: 'astar-test' }, failLoad = false, failSave = false, saves = [];
const counts = { reply: { total: 5, unread: 2 }, action: { total: 3, unread: 3 }, recovered: { total: 0, unread: 0 } };
const server = http.createServer((req, res) => {
  const urlPath = decodeURIComponent(new URL(req.url, 'http://local').pathname);
  const file = path.resolve(DIST, '.' + (urlPath === '/' ? '/index.html' : urlPath));
  if (!file.startsWith(DIST + path.sep) || !fs.existsSync(file) || fs.statSync(file).isDirectory()) { res.writeHead(404).end(); return; }
  const mime = { '.html': 'text/html', '.js': 'text/javascript', '.css': 'text/css', '.webp': 'image/webp', '.svg': 'image/svg+xml', '.woff2': 'font/woff2', '.ttf': 'font/ttf' };
  res.writeHead(200, { 'Content-Type': mime[path.extname(file)] || 'application/octet-stream' }); fs.createReadStream(file).pipe(res);
});
let browser;
async function loadedArt(page) {
  await page.evaluate(async () => {
    await document.fonts.ready;
    await Promise.all([...document.querySelectorAll('.train-art img')].map(img => img.decode()));
  });
}
async function noOverflow(page) {
  const dimensions = await page.evaluate(() => [...document.querySelectorAll('main'), document.documentElement].map(el => ({ client: el.clientWidth, scroll: el.scrollWidth })));
  dimensions.forEach(({ client, scroll }) => assert(scroll <= client + 1, `${scroll}px > ${client}px`));
}
async function captureLanding(page, filename) {
  // Expand only for the exported image: fullPage alone crops an internally scrolling main.
  const original = await page.locator('main').evaluate(el => {
    const states = [];
    for (let node = el; node; node = node.parentElement) {
      states.push({ css: node.style.cssText, scroll: node.scrollTop });
      Object.assign(node.style, { height: 'auto', minHeight: '100dvh', overflow: 'visible', flex: 'none' });
    }
    return states;
  });
  try { await page.screenshot({ path: path.join(OUT, filename), fullPage: true }); }
  finally { await page.locator('main').evaluate((el, states) => {
    let node = el;
    for (const state of states) { node.style.cssText = state.css; node.scrollTop = state.scroll; node = node.parentElement; }
  }, original); }
}
(async () => {
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  const base = `http://127.0.0.1:${server.address().port}`;
  browser = await chromium.launch({ headless: true, args: ['--no-sandbox'] });
  async function setup(width, height, theme = 'light') {
    const context = await browser.newContext({ viewport: { width, height }, hasTouch: width < 500, isMobile: width < 500, reducedMotion: 'reduce' });
    await context.addInitScript(theme => { if (!localStorage.getItem('aevora_theme')) localStorage.setItem('aevora_theme', theme); }, theme);
    const page = await context.newPage();
    page.on('pageerror', err => errors.push(err.message));
    page.on('response', res => { if (res.status() >= 400 && !res.url().includes('/api/')) missing.push(`${res.status()} ${res.url()}`); });
    await page.route('**/api/**', async route => {
      const req = route.request(), endpoint = new URL(req.url()).pathname.replace(/^\/api/, ''), method = req.method();
      let body;
      if (endpoint === '/access') body = { token_required: false };
      else if (endpoint === '/starcore/counts') body = counts;
      else if (endpoint === '/daily/personas' && method === 'POST') {
        saves.push(req.postDataJSON());
        if (failSave) { await route.fulfill({ status: 503, json: { error: { code: 'synthetic_failure', message: '合成测试：保存失败，请重试' } } }); return; }
        body = makePersona('created-test', saves.at(-1).label); personas.push(body); bindings[saves.at(-1).home_card] = body.id;
      }
      else if (endpoint === '/daily/personas') {
        if (failLoad) { await route.fulfill({ status: 503, json: { error: { code: 'synthetic_failure', message: '合成测试：读取失败' } } }); return; }
        body = { personas };
      }
      else if (/^\/daily\/home-cards\/(soren|astar)$/.test(endpoint) && method === 'PUT') {
        const data = req.postDataJSON(); saves.push(data); bindings[endpoint.split('/').at(-1)] = data.persona_id; body = { bindings };
      }
      else if (endpoint === '/daily/home-cards') body = { bindings };
      else if (endpoint.endsWith('/conversations')) body = { conversations: [] };
      else if (endpoint.endsWith('/album')) body = { items: [], total: 0, page: 1, page_size: 30 };
      else if (endpoint.endsWith('/emotion-cards/unattached')) body = { cards: [], count: 0 };
      else { unknownAPI.push(`${method} ${endpoint}`); body = {}; }
      await route.fulfill({ status: 200, json: body });
    });
    return { page, context };
  }
  for (const [width, height] of [[390, 844], [320, 568], [768, 1024], [1440, 1000]]) {
    for (const theme of ['light', 'dark']) {
      const { page, context } = await setup(width, height, theme);
      await page.goto(`${base}/#/home`); await expect(page.locator(`.welcome-train-${theme}`)).toBeVisible(); await loadedArt(page); await noOverflow(page);
      await expect(page.locator('.welcome-starcore-action')).toContainText('2 条未读回复 · 3 项待处理');
      await expect(page.locator('.train-signal.is-lit')).toHaveCount(1);
      assert.equal(await page.locator('.welcome-lettering, .welcome-portal-moon').count(), 0);
      assert((await page.locator('.train-art img').getAttribute('src')).endsWith('1440.webp'));
      assert((await page.locator('.train-art img').evaluate(img => img.currentSrc)).endsWith(width <= 680 ? '720.webp' : '1440.webp'));
      assert((await page.locator('.train-art img').evaluate(img => img.currentSrc)).includes(`/train-${theme}/welcome-hero-`));
      await captureLanding(page, `welcome-${theme}-${width}.png`);
      await page.locator('.welcome-portal-daily').click(); await expect(page.locator(`.daily-train-${theme}`)).toBeVisible();
      await expect(page.locator('.daily-home-card:enabled')).toHaveCount(2); await loadedArt(page); await noOverflow(page);
      assert.equal(await page.locator('.daily-home-portrait').count(), 0);
      const artwork = await page.locator('.daily-train-scene img').evaluateAll(images => images.map(img => ({ path: new URL(img.currentSrc).pathname, filter: getComputedStyle(img).filter })));
      assert.deepEqual(artwork.map(img => img.path), ['soren', 'astar'].map(name => `/train-${theme}/${name}-carriage-${width <= 680 ? 720 : 1440}.webp`));
      assert(artwork.every(img => img.filter === 'none'), 'dedicated artwork must not receive the fallback night filter');
      await expect(page.locator('.train-art-night-grade')).toHaveCount(0);
      // Text/control groups must fit within the window's blank left panel, including narrow phones.
      const groups = await page.locator('.daily-home-card').evaluateAll(cards => cards.map(card => {
        const bounds = card.getBoundingClientRect();
        const elements = [...card.querySelector('.daily-home-card-copy').children].filter(el => getComputedStyle(el).display !== 'none');
        const boxes = elements.map(el => el.getBoundingClientRect()).sort((a, b) => a.y - b.y);
        return { inside: boxes.every(b => b.left >= bounds.left && b.right <= bounds.left + bounds.width * .36 && b.bottom <= bounds.bottom), overlap: boxes.some((b, i) => i && b.top < boxes[i - 1].bottom - 1) };
      }));
      groups.forEach(group => { assert(group.inside, 'copy must fit blank panel'); assert(!group.overlap, 'copy must not overlap'); });
      await captureLanding(page, `personas-${theme}-${width}.png`);
      await page.locator('.daily-home-function').last().scrollIntoViewIfNeeded();
      await expect(page.locator('.daily-home-function').last()).toBeInViewport();
      checks.push(`${width}×${height}: ${theme} welcome/personas, correct responsive artwork without fallback filter, live counts, readable non-overlapping copy and no horizontal overflow`);
      await context.close();
    }
  }
  const { page, context } = await setup(390, 844);
  await page.goto(`${base}/#/home`);
  counts.reply.unread = 0; counts.action.total = 0;
  await page.evaluate(() => window.dispatchEvent(new Event('aevora-notifications-changed')));
  await expect(page.locator('.welcome-starcore-action')).toContainText('0 条未读回复 · 0 项待处理');
  await expect(page.locator('.train-signal.is-lit')).toHaveCount(0);
  checks.push('signal lamp and HTML counts update from actual notifications without fabricated unread state');
  await page.getByRole('button', { name: '外观', exact: true }).click();
  await page.screenshot({ path: path.join(OUT, 'appearance-light-390.png') });
  await page.getByRole('switch', { name: '深色模式' }).click();
  await expect(page.locator('.welcome-train-light')).toHaveCount(0);
  await page.keyboard.press('Escape'); await expect(page.locator('.welcome-train-dark')).toBeVisible(); await loadedArt(page);
  await expect(page.locator('.train-welcome-hero img')).toHaveAttribute('src', '/train-dark/welcome-hero-1440.webp');
  await captureLanding(page, 'welcome-dark-390.png');
  await page.locator('.welcome-portal-daily').click(); await expect(page.locator('.daily-home-card:enabled')).toHaveCount(2);
  await expect(page.locator('.daily-train-dark')).toBeVisible(); await loadedArt(page);
  await expect(page.locator('.daily-home-card-soren img').first()).toHaveAttribute('src', '/train-dark/soren-carriage-1440.webp');
  await expect(page.locator('.daily-home-card-astar img').first()).toHaveAttribute('src', '/train-dark/astar-carriage-1440.webp');
  for (const [label, id] of [['鸯青 Soren', 'soren-test'], ['溯光 Astar', 'astar-test']]) {
    await page.getByRole('button', { name: `${label}，进入对话`, exact: true }).click();
    await expect(page).toHaveURL(new RegExp(`#/daily/${id}$`)); await expect(page.locator('.daily-train')).toHaveCount(0);
    await page.goto(`${base}/#/daily`); await expect(page.locator('.daily-home-card:enabled')).toHaveCount(2); await loadedArt(page);
  }
  await captureLanding(page, 'personas-dark-390.png');
  await page.getByRole('link', { name: '返回欢迎页' }).click();
  await page.getByRole('button', { name: '外观', exact: true }).click(); await page.getByRole('switch', { name: '深色模式' }).press('Enter'); await page.keyboard.press('Escape');
  await page.reload(); await expect(page.locator('.welcome-train-light')).toBeVisible();
  await page.locator('.welcome-portal-creation').click(); await expect(page.getByRole('dialog', { name: '施工中' })).toBeVisible(); await page.keyboard.press('Escape');
  await expect(page.locator('.welcome-portal-work')).toHaveAttribute('href', '#/workspace');
  await expect(page.locator('.welcome-starcore')).toHaveAttribute('href', '#/starcore');
  checks.push('appearance mouse/keyboard and reload persistence; dedicated dark hero/personas and both chat destinations; construction modal and existing links retained');
  await page.locator('.welcome-portal-daily').click();
  await page.getByRole('button', { name: '鸯青 Soren，进入对话', exact: true }).click();
  await expect(page).toHaveURL(/#\/daily\/soren-test$/); await expect(page.locator('.daily-train-light')).toHaveCount(0);
  await page.goto(`${base}/#/daily`); await page.getByRole('link', { name: '相册', exact: true }).click();
  await expect(page.locator('.daily-home-is-album')).toBeVisible(); assert.equal(await page.locator('.daily-train-light').count(), 0);
  await page.getByRole('link', { name: '返回日常区' }).click(); await page.getByRole('button', { name: '预留功能 1，施工中', exact: true }).click();
  await expect(page.getByRole('dialog', { name: '施工中' })).toBeVisible(); await page.keyboard.press('Escape');
  checks.push('bound persona opens existing chat; album/back and reserved modal remain functional without light-style leakage');
  bindings = { soren: null, astar: null }; await page.reload();
  await page.getByRole('button', { name: '鸯青 Soren，创建或绑定人格', exact: true }).click();
  const dialog = page.getByRole('dialog', { name: '初次相遇' });
  await page.screenshot({ path: path.join(OUT, 'first-meeting-light-390.png') });
  await dialog.getByLabel('人格名称', { exact: true }).fill('新的阿青'); failSave = true;
  await dialog.getByRole('button', { name: '创建并进入对话' }).click(); await expect(dialog.getByRole('alert')).toContainText('保存失败');
  failSave = false; await dialog.getByRole('button', { name: '创建并进入对话' }).click(); await expect(page).toHaveURL(/#\/daily\/created-test$/);
  assert.equal(saves[1].home_card, 'soren'); assert.equal(saves[1].label, '新的阿青');
  await page.goto(`${base}/#/daily`); await page.getByRole('button', { name: '溯光 Astar，创建或绑定人格', exact: true }).click();
  await dialog.getByRole('button', { name: '绑定已有', exact: true }).click(); await dialog.getByLabel('选择要绑定的人格').selectOption('other-test');
  await dialog.getByRole('button', { name: '绑定并进入对话' }).click(); await expect(page).toHaveURL(/#\/daily\/other-test$/); assert.equal(bindings.astar, 'other-test');
  checks.push('unbound create/error/retry and bind-existing use original payloads and enter correct persona');
  failLoad = true; await page.goto(`${base}/#/daily`); await expect(page.locator('.daily-home-card:disabled')).toHaveCount(2);
  failLoad = false; await page.getByRole('button', { name: '重新加载', exact: true }).click(); await expect(page.locator('.daily-home-card:enabled')).toHaveCount(2);
  checks.push('load failure keeps cards disabled and explicit retry restores both entries');
  await context.close();
  assert.deepEqual(errors, []); assert.deepEqual(missing, []); assert.deepEqual(unknownAPI, []);
  fs.writeFileSync(path.join(OUT, 'result.json'), JSON.stringify({ checks, errors, missing, unknownAPI }, null, 2));
  console.log(JSON.stringify({ out: OUT, checks: checks.length, errors, missing, unknownAPI }, null, 2));
})().catch(error => { console.error(error.stack); console.error({ errors, missing, unknownAPI }); process.exitCode = 1; }).finally(async () => { if (browser) await browser.close(); server.closeAllConnections(); await new Promise(resolve => server.close(resolve)); });
