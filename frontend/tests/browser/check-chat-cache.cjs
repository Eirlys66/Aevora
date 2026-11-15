// Isolated component preview with synthetic usage; never contacts an Aevora service.
const { chromium, expect } = require('playwright/test');
const { build } = require('esbuild');
const http = require('node:http');
const path = require('node:path');

(async () => {
  const frontend = path.resolve(__dirname, '../..');
  const compiled = await build({
    stdin: { resolveDir: frontend, loader: 'tsx', contents: `
      import React from 'react';
      import {createRoot} from 'react-dom/client';
      import Status from './src/components/ChatMemoryStatus';
      const status = { mode:'manual', retain_count:40, undistilled_messages:2, pending_messages:2,
        context_capacity:{estimated_tokens:1000,display_limit:300000}, latest_batch:null };
      const requests = [
        {prompt_tokens:1000,cached_tokens:700,hit_ratio:.7,measured_at:'2026-11-15T00:00:00Z'},
        {prompt_tokens:1000,cached_tokens:0,hit_ratio:0,measured_at:'2026-11-15T00:00:01Z'}];
      window.showUsage = (kind) => {
        const usage = kind === 'unknown' ? null : {prompt_tokens:2000,cached_tokens:kind === 'partial' ? null : kind === 'zero' ? 0 : 700,
          hit_ratio:kind === 'partial' ? null : kind === 'zero' ? 0 : .35,complete:kind !== 'partial',requests};
        root.render(<Status status={{...status,cache_usage:usage}} mode='manual' busy={false} manualBusy={false} onOrganize={()=>{}} onSettings={()=>{}}/>);
      };
      const root = createRoot(document.getElementById('root'));
      window.showUsage('known');
    ` }, bundle: true, write: false, jsx: 'automatic', format: 'iife',
  });
  const script = compiled.outputFiles[0].contents;
  const server = http.createServer((req, res) => {
    res.setHeader('Content-Type', req.url === '/app.js' ? 'application/javascript' : 'text/html');
    res.end(req.url === '/app.js' ? script : '<div id="root"></div><script src="/app.js"></script>');
  });
  let browser;
  try {
    await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
    browser = await chromium.launch({ headless: true, args: ['--no-sandbox'] });
    const page = await browser.newPage({viewport:{width:390,height:844}});
    const errors = [];
    page.on('pageerror', error => errors.push(error.message));
    await page.goto(`http://127.0.0.1:${server.address().port}`);
    await page.getByRole('button', {name:/手动整理/}).click();
    await expect(page.getByText('本轮缓存命中：700 tokens · 35.0%', {exact:true})).toBeVisible();
    await page.getByText('逐次请求用量（2 次）', {exact:true}).click();
    await expect(page.getByText('输入 1,000 · 缓存 700 tokens · 70.0%', {exact:true})).toBeVisible();
    await page.evaluate(() => window.showUsage('zero'));
    await expect(page.getByText('本轮缓存命中：0 tokens · 0.0%', {exact:true})).toBeVisible();
    await page.evaluate(() => window.showUsage('unknown'));
    await expect(page.getByText('本轮缓存命中：未提供', {exact:true})).toBeVisible();
    await page.evaluate(() => window.showUsage('partial'));
    await expect(page.getByText('本轮缓存命中：未提供（部分请求数据缺失）', {exact:true})).toBeVisible();
    if (errors.length) throw Error(errors.join('\n'));
    console.log('缓存显示浏览器检查通过：汇总、逐次、零命中、未提供、部分缺失；无页面异常。');
  } finally {
    if (browser) await browser.close();
    await new Promise(resolve => server.close(resolve));
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
