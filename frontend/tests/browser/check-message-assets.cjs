// Real attachment component, isolated synthetic API. No running Aevora service.
const { chromium, expect } = require('playwright/test');
const { build } = require('esbuild');
const http = require('node:http');
const path = require('node:path');
const assert = require('node:assert/strict');

(async () => {
  const frontend = path.resolve(__dirname, '../..');
  const compiled = await build({
    stdin: { resolveDir: frontend, loader: 'tsx', contents: `
      import React from 'react';
      import {createRoot} from 'react-dom/client';
      import Assets from './src/components/MessageAssetList';
      import Album from './src/components/AlbumPanel';
      window.showAlbum=()=>root.render(<Album personaId="p1" conversations={[]} onJumpToMessage={(c,m)=>window.jump=[c,m]} onError={()=>{}}/>);
      const root=createRoot(document.getElementById('root'));
      window.showAssets=(persona='p1',id='image-1',name='图片')=>root.render(
        <Assets personaId={persona} assets={[{asset_id:id,kind:'image',original_filename:name,size_bytes:100}]}/>);
      window.clearAssets=()=>root.render(null);
      window.showAssets();
    ` }, bundle: true, write: false, jsx: 'automatic', format: 'iife', loader: { '.css': 'empty' },
  });
  const script = compiled.outputFiles[0].contents;
  const server = http.createServer((req, res) => {
    res.setHeader('Content-Type', req.url === '/app.js' ? 'application/javascript' : 'text/html');
    res.end(req.url === '/app.js' ? script : '<style>#root{margin-top:2000px;min-height:100px}button{width:120px;height:80px}</style><div id="root"></div><script src="/app.js"></script>');
  });
  let browser;
  const errors = [], requests = [];
  try {
    await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
    browser = await chromium.launch({ headless: true, args: ['--no-sandbox'] });
    const page = await browser.newPage({ viewport: { width: 390, height: 844 } });
    page.on('pageerror', error => errors.push(error.message));
    await page.addInitScript(() => {
      window.revoked=[];
      const revoke=URL.revokeObjectURL;
      URL.revokeObjectURL=url=>{window.revoked.push(url);revoke.call(URL,url);};
    });
    await page.route('**/api/daily/assets/**', async route => {
      requests.push(route.request().url());
      await route.fulfill({ status: 200, contentType: 'image/svg+xml', body: '<svg xmlns="http://www.w3.org/2000/svg" width="120" height="80"><rect width="120" height="80" fill="silver"/></svg>' });
    });
    await page.goto(`http://127.0.0.1:${server.address().port}`);
    await expect(page.locator('.daily-message-assets')).toBeAttached();
    await page.waitForTimeout(150);
    assert.equal(requests.length, 0, 'offscreen history must not fetch thumbnails');
    await page.locator('.daily-message-assets').scrollIntoViewIfNeeded();
    await expect(page.locator('img')).toBeVisible();
    assert.equal(requests.length, 1);
    const original = await page.locator('img').getAttribute('src');
    await page.evaluate(() => window.showAssets('p1','image-1','刷新后的文件名'));
    await expect(page.locator('img')).toHaveAttribute('alt', '刷新后的文件名');
    await page.waitForTimeout(150);
    assert.equal(requests.length, 1, 'cloned metadata must reuse the thumbnail');
    assert.equal(await page.locator('img').getAttribute('src'), original);
    await page.evaluate(() => window.showAssets('p2'));
    await expect.poll(() => requests.length).toBe(2);
    await expect(page.locator('img')).toBeVisible();
    assert(requests[1].includes('persona_id=p2'), 'persona change must request within the new scope');
    assert(await page.evaluate(url => window.revoked.includes(url), original));
    const second = await page.locator('img').getAttribute('src');
    await page.evaluate(() => window.clearAssets());
    await expect(page.locator('.daily-message-assets')).toHaveCount(0);
    assert(await page.evaluate(url => window.revoked.includes(url), second));
    await page.evaluate(() => { scrollTo(0,0);window.showAssets('p2','image-2'); });
    await expect(page.locator('.daily-message-assets')).toBeAttached();
    await page.evaluate(() => window.clearAssets());
    await page.evaluate(() => scrollTo(0,document.body.scrollHeight));
    await page.waitForTimeout(150);
    assert.equal(requests.length, 2, 'unmount must disconnect offscreen observation');
    await page.route('**/api/daily/personas/p1/album*', route => route.fulfill({ json: {
      total: 2, items: ['a','b'].map(id => ({
        id: 'same', binding_id: id, assistant_message_id: id, conversation_id: 'conv',
        origin: 'model_generated', mime_type: 'image/jpeg', size_bytes: 100, caption: '配文'+id,
        sent_at: '2026-12-16T00:00:00Z',
      })),
    }}));
    let saved, trials = 0;
    await page.route('**/api/daily/personas/p1/image-settings/preview', route => {
      assert.deepEqual(route.request().postDataJSON(), {preview_token:'ticket'+trials});
      trials++;
      return route.fulfill({json:{image:'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aK0sAAAAASUVORK5CYII=', elapsed_ms:1234, backup:trials===2}});
    });
    await page.route('**/api/daily/personas/p1/image-settings', route => {
      if (route.request().method() === 'PUT') saved = route.request().postDataJSON();
      return route.fulfill({json:{album:false,generate:false,wake:false,provider:'codex',
        daily_limit:3,base_url:'',model:'',cli_ready:true,backup_enabled:false,backup_limit:3,backup_used:Math.max(0,trials-1),codex_reset_at:null,has_key:!!saved,preview_token:'ticket'+trials,used_today:trials,...saved,api_key:undefined}});
    });
    await page.evaluate(() => window.showAlbum());
    await page.getByText('人格回看与生图').click();
    await page.getByLabel('允许人格回看自己的相册和随图原文').check();
    await page.getByLabel('生图来源').selectOption('images');
    await page.getByLabel('允许人格自主生成并发送图片').check();
    await page.getByLabel('接口根地址').fill('https://images.example.org/v1');
    await page.getByLabel('生图模型').fill('test');
    await page.getByLabel('API 密钥').fill('test-key');
    const preview = page.getByRole('button', {name:'试画一张'});
    await expect(preview).toBeDisabled();
    await page.getByText('保存图片设置').click();
    await expect(page.getByText('已保存，下轮生效')).toBeVisible();
    assert(saved.album && saved.generate && !saved.wake && saved.api_key === 'test-key');
    assert(!('preview_token' in saved));
    await expect(page.getByLabel('API 密钥')).toHaveValue('');
    page.once('dialog', dialog => dialog.dismiss());
    await preview.click();
    assert.equal(trials, 0);
    page.once('dialog', dialog => dialog.accept());
    await preview.click();
    await expect(page.getByText('试画成功（1.2 秒）')).toBeVisible();
    await expect(page.getByAltText('生图来源试画结果')).toBeVisible();
    await expect(page.getByText('今日 1 / 3')).toBeVisible();
    assert.equal(trials, 1);
    await page.getByLabel('生图来源').selectOption('codex');
    const fallback = page.getByLabel('Codex 额度用完后自动使用备用 API');
    await expect(fallback).not.toBeChecked();
    await fallback.check();
    await page.getByLabel('备用 API 每日上限').fill('1');
    await expect(preview).toBeDisabled();
    await page.getByText('保存图片设置').click();
    await expect(page.getByText('已保存，下轮生效')).toBeVisible();
    assert(saved.backup_enabled && saved.backup_limit === 1);
    assert(!('backup_used' in saved) && !('codex_reset_at' in saved));
    page.once('dialog', async dialog => {
      assert(dialog.message().includes('备用 API'));
      await dialog.accept();
    });
    await preview.click();
    await expect(page.getByText('备用 API · 试画成功（1.2 秒）')).toBeVisible();
    await expect(page.getByText(/其中备用 API 1 次/)).toBeVisible();
    assert.equal(trials, 2);
    await page.getByLabel('生图模型').fill('different');
    await expect(preview).toBeDisabled();
    await expect(page.getByAltText('生图来源试画结果')).toHaveCount(0);
    await page.getByText('人格回看与生图').click();
    await expect(page.locator('.daily-album-cell')).toHaveCount(2);
    await page.locator('.daily-album-cell').last().click();
    await expect(page.getByLabel('随图原文', {exact:true})).toHaveText('配文b');
    await expect(page.locator('.daily-album-lightbox > header')).toContainText('2 / 2');
    await page.getByRole('button', { name: '上一张', exact: true }).click();
    await expect(page.getByLabel('随图原文', {exact:true})).toHaveText('配文a');
    await expect(page.locator('.daily-album-lightbox > header')).toContainText('1 / 2');
    await page.getByRole('button', { name: '下一张', exact: true }).click();
    await expect(page.getByLabel('随图原文', {exact:true})).toHaveText('配文b');
    await page.getByText('回到来源消息').click();
    assert.deepEqual(await page.evaluate(() => window.jump), ['conv','b']);
    await page.route('**/api/daily/assets/same/content*', route => route.fulfill({ status: 500, body: 'fail' }));
    await page.locator('.daily-album-cell').first().click();
    await expect(page.locator('.daily-album-lightbox [role="alert"]')).toContainText('原图加载失败');
    assert.deepEqual(errors, []);
    console.log('附件浏览器检查 9 组通过：屏外不请求、进入视区加载、刷新复用、人格隔离、卸载回收、观察器清理、图片设置、手动试画、同图分次原文及跳转；无页面异常。');
  } finally {
    await browser?.close();
    server.closeAllConnections();
    await new Promise(resolve => server.close(resolve));
  }
})().catch(error => { console.error(error.stack); process.exitCode = 1; });
