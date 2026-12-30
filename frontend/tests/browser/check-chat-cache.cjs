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
      import MessageUsage from './src/components/MessageUsage';
      const request = {index:1, phase:'initial', prompt_tokens:2000, cached_tokens:700, uncached_tokens:1300,
        hit_ratio:.35, model:'preview-model', reasoning_effort:'default', measured_at:'2026-12-21T00:00:00Z'};
      const known = {request_count:1, last_prompt_tokens:2000, prompt_tokens:2000, cached_tokens:700,
        uncached_tokens:1300, hit_ratio:.35, complete:true, cache_status:'known', model:'preview-model',
        reasoning_effort:'default', requests:[request]};
      const root = createRoot(document.getElementById('root'));
      window.showUsage = (kind) => {
        if (kind === 'none') { root.render(null); return; }
        let usage;
        if (kind === 'known') usage = known;
        else if (kind === 'zero') usage = {...known, cached_tokens:0, uncached_tokens:2000, hit_ratio:0,
          requests:[{...request, cached_tokens:0, uncached_tokens:2000, hit_ratio:0}]};
        else if (kind === 'missing') usage = {...known, cached_tokens:null, uncached_tokens:null, hit_ratio:null,
          complete:false, cache_status:'missing',
          requests:[{...request, cached_tokens:null, uncached_tokens:null, hit_ratio:null}]};
        else if (kind === 'partial') usage = {request_count:2, last_prompt_tokens:1000, prompt_tokens:2000,
          cached_tokens:null, uncached_tokens:null, hit_ratio:null, known_cached_tokens:700, known_cache_count:1,
          known_hit_ratio:.35, complete:false, cache_status:'partial', model:'preview-model', reasoning_effort:'default',
          requests:[request, {index:2, phase:'after_tools', previous_tools:['list_memories'], prompt_tokens:1000,
            cached_tokens:null, uncached_tokens:null, hit_ratio:null, model:'preview-model', reasoning_effort:'default',
            measured_at:'2026-12-21T00:00:01Z'}]};
        root.render(<MessageUsage key={kind} usage={usage} />);
      };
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
    const page = await browser.newPage({ viewport: { width: 390, height: 844 } });
    const errors = [];
    page.on('pageerror', error => errors.push(error.message));
    await page.goto(`http://127.0.0.1:${server.address().port}`);
    const usage = page.locator('[data-testid="message-usage"]');
    const summary = usage.locator('.msg-usage-summary');
    const toggle = usage.locator('.msg-usage-toggle');
    const details = page.locator('[data-testid="message-usage-details"]');

    // 正常命中：单次请求汇总 + 展开逐次明细
    await expect(usage).toHaveCount(1);
    await expect(summary).toContainText('输入 2,000 TK');
    await expect(summary).toContainText('缓存 35.0%');
    await toggle.click();
    await expect(details).toBeVisible();
    await expect(details).toContainText('首次请求');
    await expect(details).toContainText('2,000');
    await expect(details).toContainText('1,300 TK');
    await expect(details).toContainText('35.0%');

    // 零命中
    await page.evaluate(() => window.showUsage('zero'));
    await expect(summary).toContainText('缓存 0%');
    await toggle.click();
    await expect(details).toBeVisible();
    await expect(details).toContainText('0%');

    // 供应商未返回缓存字段
    await page.evaluate(() => window.showUsage('missing'));
    await expect(summary).toContainText('缓存未提供');
    await toggle.click();
    await expect(details).toBeVisible();
    await expect(details).toContainText('未提供');

    // 部分请求缺少缓存字段：按下界展示，不伪装成完整命中率
    await page.evaluate(() => window.showUsage('partial'));
    await expect(summary).toContainText('缓存 ≥35.0%');
    await expect(summary).toContainText('2 次请求');
    await toggle.click();
    await expect(details).toBeVisible();
    await expect(details).toContainText('已报 700');
    await expect(details).toContainText('≥35.0%');
    await expect(details).toContainText('1/2 次返回');

    // 没有用量数据的旧消息：整块不渲染
    await page.evaluate(() => window.showUsage('none'));
    await expect(usage).toHaveCount(0);

    if (errors.length) throw Error(errors.join('\n'));
    console.log('缓存显示浏览器检查通过：正常命中、逐次明细、零命中、未提供、部分统计、无用量隐藏；无页面异常。');
  } finally {
    if (browser) await browser.close();
    await new Promise(resolve => server.close(resolve));
  }
})().catch(error => { console.error(error); process.exitCode = 1; });
