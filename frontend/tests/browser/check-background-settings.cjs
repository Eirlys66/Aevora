// Real ChatSettings, synthetic HTTP persistence and failures; no production data.
const { chromium, expect } = require('playwright/test');
const { build } = require('esbuild');
const http = require('node:http'), path = require('node:path'), fs = require('node:fs');
const assert = require('node:assert/strict');
const OUT = path.resolve(process.env.AEVORA_QA_OUT || 'audit/20261210-background-switches');

(async () => {
  fs.mkdirSync(OUT, { recursive: true });
  const compiled = await build({ stdin: { resolveDir: path.resolve(__dirname, '../..'), loader: 'tsx', contents: `
    import React from 'react'; import {createRoot} from 'react-dom/client';
    import ChatSettings from './src/components/ChatSettings';
    import './src/components/DailyChat.css';
    import PersonaActivitySetting from './src/components/PersonaActivitySetting';
    function Harness() {
      const [persona, setPersona] = React.useState({ id: "p1", label: "测试人格" });
      const activity = <PersonaActivitySetting persona={persona} changed={(id, enabled) =>
        setPersona({ ...persona, activity_enabled: enabled })} />;
      return <ChatSettings activity={activity} onClose={()=>{}} onModels={()=>{}} onTools={()=>{}}
      conversationName="测试会话" modeName="保留模式" memoryControls={null}/>;
    }
    createRoot(document.getElementById('root')).render(<Harness/>);
  ` }, bundle: true, write: false, jsx: 'automatic', format: 'iife', loader: { '.css': 'empty' } });
  const server = http.createServer((req, res) => {
    res.setHeader('Content-Type', req.url === '/app.js' ? 'text/javascript' : 'text/html');
    res.end(req.url === '/app.js' ? compiled.outputFiles[0].contents : '<meta name="viewport" content="width=device-width, initial-scale=1"><div id="root"></div><script src="/app.js"></script>');
  });
  let browser;
  const errors = [], patches = [];
  let settings = { cognition_review_enabled: false, nightly_consolidation_enabled: true };
  let failRead = false, failSave = false, release;
  try {
    await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
    browser = await chromium.launch({ headless: true, args: ['--no-sandbox'] });
    const page = await browser.newPage({ viewport: { width: 390, height: 844 } });
    page.on('pageerror', error => errors.push(String(error)));
    await page.route('**/api/daily/background/settings', async route => {
      if (route.request().method() === 'GET') {
        return route.fulfill({ status: failRead ? 503 : 200, json: failRead ? { error: { message: '读取失败' } } : settings });
      }
      patches.push(route.request().postDataJSON());
      if (failSave) return route.fulfill({ status: 503, json: { error: { message: '保存失败，请重试' } } });
      await new Promise(resolve => { release = resolve; });
      settings = { ...settings, ...patches.at(-1) };
      return route.fulfill({ json: settings });
    });
    const url = 'http://127.0.0.1:' + server.address().port;
    await page.goto(url);
    let busy = true;
    await page.route('**/api/daily/personas/p1/activity', route => {
      assert.equal(route.request().method(), 'PUT');
      const { enabled } = route.request().postDataJSON();
      return busy ? route.fulfill({status:409,json:{error:{message:'正在进行记忆整理'}}})
        : route.fulfill({json:{persona_id:'p1', activity_enabled:enabled}});
    });
    const pause = page.getByText('暂停人格', { exact: true });
    page.once('dialog', d => d.accept());
    await pause.click();
    await expect(page.getByRole('alert')).toContainText('正在进行记忆整理');
    busy = false;
    page.once('dialog', d => d.accept());
    await pause.click();
    await page.getByText('恢复运行', {exact:true}).click();
    await expect(pause).toBeVisible();
    const review = page.getByRole('switch', { name: '是否开启月度认知整理', exact: true });
    const nightly = page.getByRole('switch', { name: '是否开启夜间整理', exact: true });
    await expect(review).toBeEnabled();
    await expect(review).toHaveAttribute('aria-checked', 'false');
    await expect(nightly).toHaveAttribute('aria-checked', 'true');
    await review.click();
    await expect(review).toBeDisabled(); await expect(nightly).toBeDisabled();
    await expect(review).toHaveAttribute('aria-checked', 'false');
    await expect.poll(() => !!release).toBe(true); release(); release = undefined;
    await expect(review).toHaveAttribute('aria-checked', 'true');
    assert.deepEqual(patches[0], { cognition_review_enabled: true });
    await page.reload(); await expect(review).toHaveAttribute('aria-checked', 'true');
    failSave = true; await nightly.click();
    await expect(page.getByRole('alert')).toContainText('保存失败');
    await expect(nightly).toHaveAttribute('aria-checked', 'true');
    failSave = false; await nightly.click();
    await expect.poll(() => !!release).toBe(true); release(); release = undefined;
    await expect(nightly).toHaveAttribute('aria-checked', 'false');
    await expect(review).toHaveAttribute('aria-checked', 'true');
    failRead = true; await page.reload();
    await expect(review).toBeDisabled();
    await expect(page.getByRole('alert')).toContainText('无法读取');
    failRead = false; await page.getByRole('button', { name: '重试', exact: true }).click();
    await expect(review).toBeEnabled();
    await expect(nightly).toHaveAttribute('aria-checked', 'false');
    await expect(page.getByRole('switch', { name: /自然唤醒/ })).toHaveCount(0);
    const personas = ['甲', '乙'].map(label => ({ persona_id: label, label, timezone: 'Asia/Shanghai',
      natural_wake_enabled: false, natural_wake_probability: .2, natural_check_interval_minutes: 15,
      cooldown_minutes: 120, natural_wake_limit: 5, scheduled_wake_limit: 20, quiet_hours_enabled: true, quiet_start: '23:00', quiet_end: '08:00' }));
    await page.route('**/api/daily/autonomy/settings*', route => {
      const req = route.request();
      if (req.method() === 'GET') return route.fulfill({ json: personas });
      const target = personas.find(p => p.persona_id === new URL(req.url()).searchParams.get('persona_id'));
      if (failSave) return route.fulfill({ status: 503, json: { error: { message: '保存失败' } } });
      Object.assign(target, req.postDataJSON());
      return route.fulfill({ json: target });
    });
    const open = page.getByText('自主唤醒与安静时段');
    await open.click();
    const a = page.getByRole('region', { name: '甲' });
    const b = page.getByRole('region', { name: '乙' });
    const toggle = a.getByRole('switch', { name: '自然唤醒' });
    failSave = true; await toggle.click();
    await expect(a.getByRole('alert')).toContainText('保存失败');
    await expect(toggle).toHaveAttribute('aria-checked', 'false');
    failSave = false; await toggle.click();
    await expect(toggle).toHaveAttribute('aria-checked', 'true');
    await a.getByLabel(/每次唤醒概率/).fill('75');
    await a.getByLabel(/检查间隔/).fill('8');
    await a.getByLabel(/唤醒后冷却/).fill('50');
    await a.getByLabel(/自然唤醒每日上限/).fill('9');
    const scheduled = a.getByLabel(/预约唤醒每日上限/);
    await scheduled.fill('100');
    assert.equal(await scheduled.evaluate(input => input.validity.rangeOverflow), true);
    await scheduled.fill('99');
    await a.getByLabel('开始时间').fill('21:15');
    await a.getByText('保存参数').click();
    await expect(a.getByRole('status')).toContainText('设置已保存');
    await page.reload(); await open.click();
    await expect(a.getByLabel(/每次唤醒概率/)).toHaveValue('75');
    await expect(scheduled).toHaveValue('99');
    await expect(b.getByLabel(/预约唤醒每日上限/)).toHaveValue('20');
    await expect(a.getByLabel('开始时间')).toHaveValue('21:15');
    await expect(b.getByLabel('开始时间')).toHaveValue('23:00');
    await expect(b.getByRole('switch', { name: '自然唤醒' })).toHaveAttribute('aria-checked', 'false');
    assert.equal(personas[0].natural_check_interval_minutes, 8);
    assert.equal(personas[0].cooldown_minutes, 50);
    assert.equal(personas[0].natural_wake_limit, 9);
    assert.equal(personas[1].natural_wake_probability, .2);
    assert.deepEqual(errors, []);
    fs.writeFileSync(path.join(OUT, 'switch-browser.json'), JSON.stringify({ checks: 8, errors, patches }, null, 2));
    console.log('后台开关与人格唤醒8组通过，含忙时拒绝和暂停恢复、状态读取、保存中防重、确认后回显、刷新保留、失败保留／重试、读取失败／重试、双人格独立保存。');
  } finally {
    if (release) release();
    await browser?.close(); server.closeAllConnections(); await new Promise(resolve => server.close(resolve));
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
