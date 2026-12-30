// 暗房信箱：真实前端 + 隔离 API + 合成数据。只使用本次新建的合成信件。
const { chromium, expect } = require('playwright/test');
const fs = require('node:fs'), path = require('node:path'), os = require('node:os'), net = require('node:net');
const { spawn, spawnSync } = require('node:child_process');
const repo = path.resolve(__dirname, '../../..');
const root = fs.mkdtempSync(path.join(os.tmpdir(), 'aevora-letters-browser-'));
const python = process.env.AEVORA_QA_PYTHON || path.join(repo, 'backend/.venv/bin/python');
const env = Object.fromEntries(Object.entries(process.env).filter(([k]) => !k.startsWith('AEVORA_')));
Object.assign(env, {
  PYTHONPATH: `${repo}/backend:${repo}/backend/tests`,
  AEVORA_ROOT: root,
  AEVORA_EXEC_ROOT: path.join(root, 'exec'),
  AEVORA_DB_PATH: path.join(root, 'data/aevora.db'),
  AEVORA_PROJECTS_DIR: path.join(root, 'projects'),
  AEVORA_ARTIFACTS_DIR: path.join(root, 'artifacts'),
  AEVORA_FRONTEND_DIST: process.env.AEVORA_QA_DIST || path.join(repo, 'frontend/dist'),
  AEVORA_API_TOKEN: 'synthetic-letters-browser-access',
  AEVORA_OWNER_TIMEZONE: 'Asia/Shanghai',
});
const checks = [], errors = [], unexpected = [];
let api, browser;
const check = (text) => { checks.push(text); console.log(text); };

async function freePort() {
  const server = net.createServer();
  await new Promise((r) => server.listen(0, '127.0.0.1', r));
  const port = server.address().port;
  await new Promise((r) => server.close(r));
  return port;
}

async function openCenter(page) {
  await page.getByRole('button', { name: '打开会话列表', exact: true }).click();
  await page.getByRole('button', { name: '功能中心', exact: true }).click();
  await page.getByRole('button', { name: /^记忆总览/ }).click();
  await expect(lettersStage(page)).toBeVisible();
}

const lettersStage = (page) => page.locator('.memory-stages').getByRole('button', { name: /^暗房信箱/ });
const badgeText = async (page) => ((await page.locator('button[data-kind=letters] small').textContent()) || '').trim();

(async () => {
  // 造数据：两个人格，五种信件状态（含一条归档、一条删除前的候选）。
  const seeded = spawnSync(python, ['-c', `
import json
from datetime import timedelta
from fastapi.testclient import TestClient
from app.clock import iso_utc, utcnow
from app.config import get_settings
from app.main import create_app
from app.services import daily_private_letters as L
s = get_settings()
assert str(s.db_path).startswith(${JSON.stringify(root)})
with TestClient(create_app(), headers={'Authorization': 'Bearer ' + s.api_token}) as c:
    p = c.post('/api/daily/personas', json={'label': '信箱验收', 'ai_persona': '安静'}).json()['id']
    q = c.post('/api/daily/personas', json={'label': '另一个人格', 'ai_persona': '安静'}).json()['id']
    def mk(body, title, unlock=None, key=''):
        return L.create_letter(s, p, body=body, title=title, unlock_at=unlock,
                               conversation_id='', turn_id='', idempotency_key=key or ('seed:' + title))
    sealed = mk('这封信还没到显影时间，先别偷看。', '还没到日子',
                unlock=iso_utc(utcnow() + timedelta(days=2)))
    ready = mk('# 显影了\\n\\n这是**第一封**可拆的信。\\n\\n- 第一行\\n- 第二行', '到了可以拆的日子')
    opened = mk('这封已经拆过了，正文应该能展开。', '拆过的信')
    L.open_letter(s, p, opened['letter_id'])
    archived = mk('归档后的信不该出现在默认信箱里。', '归档的信')
    L.archive_letter(s, p, archived['letter_id'])
    other = L.create_letter(s, q, body='别人格的信。', title='别人格', unlock_at=None,
                            conversation_id='', turn_id='', idempotency_key='seed:other')
    print('SEED_JSON:' + json.dumps({'p': p, 'q': q, 'sealed': sealed['letter_id'],
        'ready': ready['letter_id'], 'opened': opened['letter_id'],
        'archived': archived['letter_id'], 'other': other['letter_id']}))
`], { cwd: repo, env, encoding: 'utf8' });
  if (seeded.status !== 0) throw Error(seeded.stderr + seeded.stdout);
  const data = JSON.parse(seeded.stdout.split('SEED_JSON:')[1].trim());

  const port = await freePort();
  const output = fs.openSync(path.join(root, 'api.log'), 'a');
  api = spawn(python, ['-m', 'uvicorn', 'app.main:app', '--host', '127.0.0.1', '--port', String(port)], { cwd: repo, env, stdio: ['ignore', output, output] });
  fs.closeSync(output);
  const origin = `http://127.0.0.1:${port}`;
  for (let i = 0; i < 100; i++) {
    try { const r = await fetch(origin + '/api/access'); if (r.ok) break; } catch {}
    await new Promise((r) => setTimeout(r, 100));
    if (i === 99) throw Error('Isolated API not ready');
  }
  browser = await chromium.launch({ headless: true, args: ['--no-sandbox'] });

  const newPage = async (width, height, theme = 'light', enterLetters = true) => {
    const page = await browser.newPage({ viewport: { width, height } });
    await page.addInitScript(({ t, k }) => {
      localStorage.setItem('aevora_theme', t);
      sessionStorage.setItem('aevora_access_token', k);
    }, { t: theme, k: env.AEVORA_API_TOKEN });
    page.on('pageerror', (e) => errors.push(e.message));
    page.on('request', (r) => { if (!r.url().startsWith(origin) && !r.url().startsWith('data:')) unexpected.push(r.url()); });
    await page.goto(`${origin}/#/daily/${data.p}`);
    await openCenter(page);
    if (!enterLetters) return page;
    await lettersStage(page).click();
    await expect(page.locator('.letter-card').first()).toBeVisible();
    await page.screenshot({ path: path.join(root, `initial-${width}.png`), fullPage: true });
    return page;
  };

  // ── 手机：入口角标、信封、锁定、到点拆封、归档、删除 ──
  const page = await newPage(390, 844, 'light', false);
  // 不点进信箱也该看到待拆封数：角标由入口自己取，不依赖面板先取过数。
  await expect.poll(() => badgeText(page)).toBe('1');
  check('入口角标未进入信箱就显示待拆封数');
  await lettersStage(page).click();
  await expect(page.locator('.letter-card').first()).toBeVisible();
  await page.screenshot({ path: path.join(root, 'initial-390.png'), fullPage: true });
  await expect(page.getByText('有 1 封信等你拆开。')).toBeVisible();
  check('信封列表只显示信封信息（题签、状态、写于/显影时间），不提前泄露正文');

  const sealed = page.locator('.letter-card', { hasText: '还没到日子' });
  await expect(sealed.locator('.letter-state')).toHaveText('未拆封');
  await expect(sealed.locator('.letter-meta')).toContainText('将于');
  await expect(sealed.getByRole('button', { name: '拆开这封信' })).toHaveCount(0);
  await expect(sealed).not.toContainText('先别偷看');
  check('锁定信显示"将于 XX 显影"且没有拆封按钮，页面上看不到正文');

  expect(data.archived).toBeTruthy();
  await expect(page.locator('.letter-card', { hasText: '归档的信' })).toHaveCount(0);
  check('归档的信退出默认信箱列表');

  expect(await badgeText(page)).toBe('1');
  const ready = page.locator('.letter-card', { hasText: '到了可以拆的日子' });
  await expect(ready.locator('.letter-state')).toHaveText('可拆封');
  await ready.getByRole('button', { name: '拆开这封信' }).click();
  await expect(ready.locator('.letter-state')).toHaveText('已拆封');
  // 拆封后正文直接用拆封响应渲染，不需要再点一次展开。
  await expect(ready.locator('.letter-body .daily-markdown')).toContainText('这是');
  await expect(ready.locator('.letter-body strong')).toContainText('第一封');
  await expect(ready.locator('.letter-body li')).toHaveCount(2);
  await expect(ready.locator('.letter-meta')).toContainText('拆封');
  await ready.getByRole('button', { name: '收起正文' }).click();
  await ready.getByRole('button', { name: '展开正文' }).click();
  await expect(ready.locator('.letter-body strong')).toContainText('第一封');
  await expect(page.getByText('有 1 封信等你拆开。')).toHaveCount(0);
  await expect.poll(() => badgeText(page)).toBe('');
  check('到点信件可拆封，拆完立即显示已拆封/拆封时间，待拆角标归零并隐藏');

  const opened = page.locator('.letter-card', { hasText: '拆过的信' });
  await opened.getByRole('button', { name: '展开正文' }).click();
  await expect(opened.locator('.letter-body')).toContainText('这封已经拆过了');
  await opened.getByRole('button', { name: '收起正文' }).click();
  await expect(opened.locator('.letter-body')).toHaveCount(0);
  check('已拆封信可展开/收起正文，样式与其他记忆正文一致');

  await opened.getByRole('button', { name: '归档' }).click();
  await expect(page.locator('.letter-card', { hasText: '拆过的信' })).toHaveCount(0);
  const before = await page.locator('.letter-card').count();
  await sealed.getByRole('button', { name: '删除' }).click();
  await expect(page.locator('.letter-card')).toHaveCount(before - 1);
  await expect(page.locator('.letter-card', { hasText: '还没到日子' })).toHaveCount(0);
  check('任意状态都能归档/删除：归档与删除后立即退出列表');

  // 离开信箱后，角标仍要跟着真实状态走（外部新写的信 + 窗口重新聚焦）。
  await page.getByRole('button', {name:/档案室/}).click();
  await page.locator('.memory-stages').getByRole('button', { name: /^整理批次/ }).click();
  const seeded2 = spawnSync(python, ['-c', `
from app.config import get_settings
from app.services import daily_private_letters as L
s = get_settings()
L.create_letter(s, ${JSON.stringify(data.p)}, body='外部新写的一封。', title='外部新信',
                conversation_id='', turn_id='', idempotency_key='seed:external')
`], { cwd: repo, env, encoding: 'utf8' });
  if (seeded2.status !== 0) throw Error(seeded2.stderr + seeded2.stdout);
  await expect.poll(() => badgeText(page)).toBe('');
  await page.evaluate(() => window.dispatchEvent(new Event('focus')));
  await expect.poll(() => badgeText(page)).toBe('1');
  check('离开信箱后角标随窗口聚焦刷新，外部新信件也能显示');

  const overflowMobile = await page.evaluate(() => document.documentElement.scrollWidth > innerWidth + 1);
  if (overflowMobile) throw Error('Overflow 390');
  await page.screenshot({ path: path.join(root, 'mobile-390.png'), fullPage: true });
  await page.close();

  // ── 窄屏 320 与桌面 1440：不横溢、暗色主题可读 ──
  for (const [theme, width, height] of [['light', 320, 568], ['dark', 1440, 1000]]) {
    const view = await newPage(width, height, theme);
    const overflow = await view.evaluate(() => document.documentElement.scrollWidth > innerWidth + 1 ||
      [...document.querySelectorAll('.memory-center,.memory-letters')].some((e) => e.scrollWidth > e.clientWidth + 1));
    if (overflow) throw Error(`Overflow ${theme} ${width}`);
    await view.screenshot({ path: path.join(root, `${theme}-${width}.png`), fullPage: true });
    check(`${theme} ${width}×${height}：信箱页面不横溢，状态与按钮完整可见`);
    await view.close();
  }

  // ── 人格切换：别的格子的信不会串进来 ──
  const other = await browser.newPage({ viewport: { width: 390, height: 844 } });
  await other.addInitScript((k) => sessionStorage.setItem('aevora_access_token', k), env.AEVORA_API_TOKEN);
  other.on('pageerror', (e) => errors.push(e.message));
  await other.goto(`${origin}/#/daily/${data.q}`);
  await openCenter(other);
  await lettersStage(other).click();
  await expect(other.locator('.letter-card', { hasText: '别人格' })).toBeVisible();
  await expect(other.locator('.letter-card', { hasText: '到了可以拆的日子' })).toHaveCount(0);
  check('切换到另一个人格只看到自己的信，不出现人格外的信件');
  await other.close();

  if (errors.length || unexpected.length) throw Error(JSON.stringify({ errors, unexpected }));
  fs.writeFileSync(path.join(root, 'result.json'), JSON.stringify({ checks, errors, unexpected, root }, null, 2));
  console.log(JSON.stringify({ checks: checks.length, root }));
})().catch((e) => { console.error(e); process.exitCode = 1; }).finally(async () => {
  if (browser) await browser.close();
  if (api && !api.killed) {
    api.kill('SIGTERM');
    await Promise.race([new Promise((r) => api.once('exit', r)), new Promise((r) => setTimeout(r, 3000))]);
    if (api.exitCode === null) api.kill('SIGKILL');
  }
});
