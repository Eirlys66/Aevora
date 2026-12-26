// Real Chromium browser check for P2-3 (Starcore Hash deep-link + reload + fallback)
// and P2-4 (ToolExperiencesSection pagination >20 items + out-of-order request race guard).
const { chromium } = require('playwright/test');
const http = require('node:http');
const fs = require('node:fs');
const path = require('node:path');
const assert = require('node:assert/strict');

const DIST = process.env.AEVORA_QA_DIST || path.resolve(__dirname, '../../dist');
const now = new Date().toISOString();

const persona = {
  id: 'tp-soren',
  label: '阿青',
  ai_persona: '',
  user_persona: '',
  core_revision: 1,
  ai_persona_sections: {},
  user_persona_sections: {},
  ai_persona_resident: {},
  user_persona_resident: {},
  system_prompt: '',
  prompt_enabled: true,
  status: 'active',
  created_at: now,
  updated_at: now,
};

const pkg = {
  id: 'pkg-garden',
  label: '小花园论坛',
  summary: '读写论坛帖子与评论',
  instructions: '发帖前确认标题与正文',
  endpoint_host: 'mcp.garden.example',
  persona_enabled: true,
  fixed_injection: false,
  on_demand: true,
  credential_configured: true,
  status: 'ready',
  last_refreshed_at: now,
  last_error: null,
  restricted_tools: [],
  validation_warnings: [],
  tools: [
    { name: 'read_post', title: '读取帖子', description: '按数字ID读取帖子', allowed: true },
    { name: 'write_post', title: '发布帖子', description: '发布新帖', allowed: true },
  ],
};

function makeExp(id, body, scope, status, isStale = false) {
  return {
    id,
    package_id: pkg.id,
    tool_id: 'tool_1',
    tool_name: 'read_post',
    applies_sha256: 'a'.repeat(64),
    body,
    body_sha256: 'b'.repeat(64),
    evidence_execution_id: null,
    evidence_source: 'unverified',
    status,
    is_stale: isStale,
    effective_status: status === 'published' && isStale ? 'stale' : status,
    scope,
    persona_id: scope === 'personal' ? persona.id : null,
    author_kind: 'ai',
    author_persona_id: persona.id,
    source_experience_id: null,
    revision: 1,
    has_previous: false,
    previous_body: null,
    previous_revision: null,
    previous_updated_at: null,
    retired_reason: null,
    reviewed_at: null,
    reviewed_by: null,
    created_at: now,
    updated_at: now,
  };
}

const personalItems = Array.from({ length: 25 }, (_, i) =>
  makeExp(`ex_p_${i}`, `个人分页经验条目 #${String(i + 1).padStart(2, '0')}`, 'personal', 'published'),
);
const sharedItems = [makeExp('ex_s_1', '慢响应共享经验内容_SHOULD_NOT_OVERWRITE', 'shared', 'published')];
const proposedItems = [makeExp('ex_prop_1', '待审核共享经验：请用纯数字帖子ID', 'shared', 'proposed')];
const inactiveItems = [makeExp('ex_stale_1', '旧接口失效经验：工具已升级', 'personal', 'published', true)];
const counts = { personal: 25, shared: 1, proposed: 1, inactive: 1 };

const server = http.createServer((req, res) => {
  const requestPath = decodeURIComponent(new URL(req.url, 'http://local').pathname);
  const file = path.resolve(DIST, '.' + (requestPath === '/' ? '/index.html' : requestPath));
  if (!file.startsWith(DIST + path.sep) || !fs.existsSync(file) || fs.statSync(file).isDirectory()) {
    res.writeHead(404);
    res.end();
    return;
  }
  const mime = { '.html': 'text/html', '.js': 'text/javascript', '.css': 'text/css', '.webp': 'image/webp', '.jpg': 'image/jpeg', '.svg': 'image/svg+xml', '.ttf': 'font/ttf', '.woff2': 'font/woff2' };
  res.writeHead(200, { 'Content-Type': mime[path.extname(file)] || 'application/octet-stream' });
  fs.createReadStream(file).pipe(res);
});

const errors = [];

(async () => {
  await new Promise((resolve) => server.listen(0, '127.0.0.1', resolve));
  const base = `http://127.0.0.1:${server.address().port}`;
  const browser = await chromium.launch({ headless: true, args: ['--no-sandbox'] });

  try {
    const context = await browser.newContext({ viewport: { width: 1280, height: 800 }, reducedMotion: 'reduce' });
    const page = await context.newPage();
    page.on('pageerror', (e) => errors.push(e.message));

    let delaySharedMs = 0;

    await page.route('**/api/**', async (route) => {
      const url = new URL(route.request().url());
      const ep = url.pathname.replace('/api', '');

      if (ep === '/access') {
        await route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({ token_required: false }) });
        return;
      }
      if (ep === '/health' || ep === '/meta') {
        await route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({ status: 'ok', auth_required: false }) });
        return;
      }
      if (ep === '/daily/personas') {
        await route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({ personas: [persona] }) });
        return;
      }
      if (ep === '/daily/home-cards' || ep === '/daily/home-bindings') {
        await route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({ bindings: { soren: persona.id, astar: null }, soren: persona.id, astar: null }) });
        return;
      }
      if (ep === '/daily/autonomy/settings') {
        await route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify([]) });
        return;
      }
      if (ep === '/daily/background/settings') {
        await route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({ cognition_review_enabled: false, nightly_consolidation_enabled: false }) });
        return;
      }
      if (ep.endsWith('/conversations')) {
        await route.fulfill({
          status: 200,
          contentType: 'application/json',
          body: JSON.stringify({
            conversations: [{
              id: 'conv-1',
              persona_id: persona.id,
              title: '日常',
              retain_count: 40,
              distill_mode: 'retain',
              distill_idle_minutes: 20,
              distill_idle_min_messages: 10,
              updated_at: now,
              created_at: now,
            }],
          }),
        });
        return;
      }
      if (ep.includes('/tool-packages') && ep.endsWith('/experiences')) {
        const scope = url.searchParams.get('scope');
        const status = url.searchParams.get('status');
        const limit = Number(url.searchParams.get('limit') || '20');
        const cursor = Number(url.searchParams.get('cursor') || '0');
        let pool = personalItems;
        if (status === 'proposed') pool = proposedItems;
        else if (status === 'inactive') pool = inactiveItems;
        else if (scope === 'shared') {
          pool = sharedItems;
          if (delaySharedMs > 0) {
            await new Promise((r) => setTimeout(r, delaySharedMs));
          }
        }
        const slice = pool.slice(cursor, cursor + limit);
        const nextCursor = cursor + slice.length < pool.length ? cursor + slice.length : null;
        await route.fulfill({
          status: 200,
          contentType: 'application/json',
          body: JSON.stringify({
            experiences: slice,
            total: pool.length,
            cursor,
            next_cursor: nextCursor,
            has_more: nextCursor !== null,
            counts,
          }),
        });
        return;
      }
      if (ep.endsWith('/tool-packages')) {
        await route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({ packages: [pkg] }) });
        return;
      }
      if (ep === '/starcore/attention' || ep === '/notifications/attention') {
        await route.fulfill({
          status: 200,
          contentType: 'application/json',
          body: JSON.stringify({
            items: [
              {
                id: 'attention:tool_exp_proposal:pkg-garden:ex_prop_1',
                source_type: 'tool_experience',
                status: 'waiting_confirmation',
                severity: 'low',
                persona_id: persona.id,
                persona_name: persona.label,
                conversation_id: null,
                conversation_name: null,
                title: '小花园论坛 有 1 条待审核的共享工具经验',
                where: '工具包 · 小花园论坛',
                what_failed: '人格提议了 1 条可跨人格共享的工具经验，尚未审核发布。',
                preserved: '未审核前不会对其他人格生效。',
                next_step: '前往工具包管理页审核。',
                user_action_needed: true,
                user_action_label: '去审核',
                updated_at: now,
                read_at: null,
                target: `/daily/${persona.id}?panel=tools&package_id=${pkg.id}&section=experiences&exp_tab=proposed`,
                target_label: '前往工具经验',
                diagnostics: { error_code: 'tool_experience_proposal_pending', package_id: pkg.id },
              },
              {
                id: 'attention:tool_exp_stale:pkg-garden:rev2',
                source_type: 'tool_experience',
                status: 'degraded',
                severity: 'low',
                persona_id: persona.id,
                persona_name: persona.label,
                conversation_id: null,
                conversation_name: null,
                title: '小花园论坛 工具升级导致 1 条经验失效',
                where: '工具包 · 小花园论坛',
                what_failed: '工具定义已更新，1 条旧经验已自动暂停提供。',
                preserved: '历史经验已完整保留。',
                next_step: '前往工具包管理页核对。',
                user_action_needed: true,
                user_action_label: '去核对',
                updated_at: now,
                read_at: null,
                target: `/daily/${persona.id}?panel=tools&package_id=${pkg.id}&section=experiences&exp_tab=inactive`,
                target_label: '查看失效经验',
                diagnostics: { error_code: 'tool_experience_stale', package_id: pkg.id },
              },
            ],
            total: 2,
            unread: 2,
          }),
        });
        return;
      }
      if (ep === '/starcore/counts' || ep === '/notifications/counts') {
        await route.fulfill({
          status: 200,
          contentType: 'application/json',
          body: JSON.stringify({
            unread: 2,
            action: { total: 2, unread: 2 },
            reply: { total: 0, unread: 0 },
            info: { total: 0, unread: 0 },
            attention: { total: 2, unread: 2 },
          }),
        });
        return;
      }
      if (ep.startsWith('/starcore/') || ep.startsWith('/notifications/')) {
        await route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({ items: [], has_more: false, cursor: null, personas: [persona] }) });
        return;
      }
      await route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify({ messages: [], has_more: false, items: [], ok: true }) });
    });

    // 1. Start at Starcore -> switch to 需要处理 -> click pending-proposal notification -> jumps to proposed tab
    await page.goto(`${base}/#/starcore`, { waitUntil: 'networkidle' });
    await page.getByRole('tab', { name: /需要处理/ }).click();
    await page.getByText('小花园论坛 有 1 条待审核的共享工具经验').waitFor({ timeout: 5000 });
    await page.getByRole('link', { name: '前往工具经验' }).click();
    try {
      await page.getByText('待审核共享经验：请用纯数字帖子ID').waitFor({ timeout: 5000 });
    } catch (e) {
      console.error('AFTER CLICK URL:', page.url());
      console.error('AFTER CLICK BODY:', (await page.locator('body').innerText()).slice(0, 600));
      console.error('PAGE ERRORS:', errors);
      throw e;
    }
    const proposedTab = page.getByRole('tab', { name: /待审核/ });
    assert.equal(await proposedTab.getAttribute('aria-selected'), 'true');
    assert.ok(page.url().includes('#/daily/tp-soren?panel=tools&package_id=pkg-garden&section=experiences&exp_tab=proposed'));

    // 2. Page reload preserves exact package & proposed tab
    await page.reload({ waitUntil: 'networkidle' });
    await page.getByText('待审核共享经验：请用纯数字帖子ID').waitFor({ timeout: 8000 });
    assert.equal(await page.getByRole('tab', { name: /待审核/ }).getAttribute('aria-selected'), 'true');

    // 3. Stale notification click from Starcore -> jumps to inactive tab
    await page.goto(`${base}/#/starcore`, { waitUntil: 'networkidle' });
    await page.getByRole('tab', { name: /需要处理/ }).click();
    await page.getByRole('link', { name: '查看失效经验' }).click();
    await page.getByText('旧接口失效经验：工具已升级').waitFor({ timeout: 8000 });
    assert.equal(await page.getByRole('tab', { name: /已失效/ }).getAttribute('aria-selected'), 'true');

    // 4. Pagination > 20 items: Personal tab loads 20, then "加载更多" loads remaining 5
    await page.getByRole('tab', { name: /个人经验/ }).click();
    await page.getByText('个人分页经验条目 #01').waitFor({ timeout: 8000 });
    assert.equal(await page.locator('.tp-exp-item').count(), 20);
    await page.getByRole('button', { name: /加载更多（已显示 20 \/ 25）/ }).click();
    await page.getByText('个人分页经验条目 #25').waitFor({ timeout: 8000 });
    assert.equal(await page.locator('.tp-exp-item').count(), 25);

    // 5. Out-of-order race guard: click slow "共享经验" then immediately click fast "待审核"
    delaySharedMs = 300;
    await page.getByRole('tab', { name: /共享经验/ }).click();
    await page.getByRole('tab', { name: /待审核/ }).click();
    await page.getByText('待审核共享经验：请用纯数字帖子ID').waitFor({ timeout: 8000 });
    await page.waitForTimeout(450);
    // Slow shared response MUST NOT overwrite active proposed tab
    assert.equal(await page.getByText('慢响应共享经验内容_SHOULD_NOT_OVERWRITE').count(), 0);
    assert.equal(await page.getByText('待审核共享经验：请用纯数字帖子ID').count(), 1);

    // 6. Missing package_id in Hash URL -> graceful fallback notice
    await page.goto(`${base}/#/daily/tp-soren?panel=tools&package_id=pkg-deleted&section=experiences&exp_tab=proposed`, { waitUntil: 'networkidle' });
    await page.getByText(/通知指向的工具包已不存在或当前不可用/).waitFor({ timeout: 8000 });

    assert.deepEqual(errors, [], `Page errors detected: ${errors.join('; ')}`);
    console.log('ALL 6 REAL BROWSER CHECKS PASSED');
  } finally {
    await browser.close();
    server.close();
  }
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
