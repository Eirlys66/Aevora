// Bounded static preview + synthetic APIs. Never connects to a running Aevora instance.
const { chromium, expect } = require('playwright/test');
const http = require('node:http'), fs = require('node:fs'), path = require('node:path'), os = require('node:os'), assert = require('node:assert/strict');
const DIST = process.env.AEVORA_QA_DIST || path.resolve(__dirname, '../../dist');
const OUT = process.env.AEVORA_QA_OUT || fs.mkdtempSync(path.join(os.tmpdir(), 'aevora-chat-layout-'));
fs.mkdirSync(OUT, { recursive: true });
const now = new Date().toISOString();
const persona = { id: 'layout-soren', label: '鸯青', ai_persona: '', user_persona: '', ai_persona_sections: {}, user_persona_sections: {}, ai_persona_resident: {}, user_persona_resident: {}, system_prompt: '', prompt_enabled: true, status: 'active', created_at: now, updated_at: now };
const conversations = Array.from({ length: 25 }, (_, index) => ({ id: `conv-${index}`, persona_id: persona.id, title: ['窗边的日常', '夜晚的慢慢聊', '留给自己的片刻'][index] || `往日片段 ${index}`, retain_count: 40, distill_mode: ['retain', 'idle', 'manual'][index % 3], distill_idle_minutes: 20, distill_idle_min_messages: 10, created_at: now, updated_at: now }));
let scenario = {}, stream = null, patchCalls = [], starts = 0, recallReads = 0;
const errors = [], checks = [], assetErrors = [];
const originalAPI = { base_url: 'https://provider.invalid/v1', model: 'original-api-model', credential_configured: true, max_input_tokens: 200000, hard_input_tokens: 900000 };
const modelProfiles = ['assistant_primary','memory_processing'].map((role,index)=>({ ...originalAPI, role, title: index ? '记忆处理模型' : '主聊天模型', provider:'openai_compatible', enabled:true, used_in_daily_chat:true, connections: index ? null : {openai_compatible:{...originalAPI},chatgpt_subscription:{}} }));
let modelSaves=[], modelChecks=0;
let nativeLogin=null, nativeState="waiting", nativeStarts=0, nativeCancels=0, nativeDownloads=0;
const chatGPTAccount={id:'synthetic-account',label:'owner@example.invalid',email:'owner@example.invalid',connected:true,plan_enabled:true,needs_reconnect:false};

const text = ['回来了？今天过得怎么样？', '今天把拖了很久的事情做完了。', '那值得好好庆祝一下。\n\n先歇一会儿，慢慢跟我讲。', '想先听你说句话。', '嗯，我在。'];
function status(id) {
  const conversation = conversations.find(item => item.id === id) || conversations[0];
  const mode = conversation.distill_mode;
  return { mode, retain_count: 40, effective_retain: mode === 'retain' ? 40 : 0, idle_minutes: 20, idle_min_messages: 10,
    idle_anchor_at: new Date(Date.now() - 8 * 60000).toISOString(), idle_seconds: 480, idle_eligible: false, idle_reason: 'idle_too_short',
    auto_paused: false, auto_error: null, pending_messages: 36, pending_chars: 10000, undistilled_messages: 86, undistilled_completed_messages: 12, triggered: false, latest_batch: null,
    server_time: now, idle_scheduler_enabled: true,
    context_capacity: { configured: true, estimated_tokens: mode === 'retain' ? 42000 : 114000, measured_at: now, work_tokens: 100000, hard_input_tokens: 300000, display_limit: mode === 'retain' ? 100000 : 300000, input_limit: mode === 'retain' ? 84000 : 300000, stale_after_distillation: false, count_triggered: false, count_threshold: 150, notice_ratio: mode === 'retain' ? .5 : null, block_ratio: mode === 'retain' ? .85 : null }, ...scenario };
}
const server = http.createServer((req, res) => {
  const requestPath = decodeURIComponent(new URL(req.url, 'http://local').pathname);
  const file = path.resolve(DIST, '.' + (requestPath === '/' ? '/index.html' : requestPath));
  if (!file.startsWith(DIST + path.sep) || !fs.existsSync(file) || fs.statSync(file).isDirectory()) { res.writeHead(404); res.end(); return; }
  const mime = { '.html': 'text/html', '.js': 'text/javascript', '.css': 'text/css', '.webp': 'image/webp', '.svg': 'image/svg+xml', '.ttf': 'font/ttf' };
  res.writeHead(200, { 'Content-Type': mime[path.extname(file)] || 'application/octet-stream' }); fs.createReadStream(file).pipe(res);
});
let browser;
(async () => {
  await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
  const base = `http://127.0.0.1:${server.address().port}`;
  browser = await chromium.launch({ headless: true, args: ['--no-sandbox'] });
  async function setup(viewport, theme = 'light', touch = false, reduced = true, windows = false) {
    const context = await browser.newContext({ viewport, hasTouch: touch, isMobile: touch, reducedMotion: reduced ? 'reduce' : 'no-preference', ...(windows ? { userAgent: 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/132.0.0.0 Safari/537.36' } : {}) });
    await context.addInitScript(theme => { if (!localStorage.getItem('aevora_theme')) localStorage.setItem('aevora_theme', theme); }, theme);
    const page = await context.newPage(); page.on('pageerror', error => errors.push(error.message));
    page.on('response', response => { if (response.status() >= 400) assetErrors.push(`${response.status()} ${response.url()}`); });
    await page.route('**/api/**', async route => {
      const request = route.request(), url = new URL(request.url()), endpoint = url.pathname.replace('/api', '');
      let body;
      if (endpoint === '/access') body = { token_required: false };
      else if (endpoint === '/daily/autonomy/settings') body = [{ persona_id: persona.id, label: persona.label,
        timezone: 'Asia/Shanghai', natural_wake_enabled: true, natural_wake_probability: .2, natural_check_interval_minutes: 15,
        cooldown_minutes: 120, natural_wake_limit: 5, scheduled_wake_limit: 20, quiet_hours_enabled: true, quiet_start: '23:00', quiet_end: '08:00' }];
      else if (endpoint === '/daily/background/settings' && request.method() === 'GET') body = { cognition_review_enabled: false, nightly_consolidation_enabled: false };
      else if (endpoint === '/daily/personas') body = { personas: [persona, { ...persona, id: 'other-persona', label: '溯光' }] };
      else if (endpoint === '/daily/home-cards') body = { bindings: { soren: persona.id, astar: 'other-persona' } };
      else if (endpoint === `/daily/personas/${persona.id}/core` && request.method() === 'GET') body = { id: persona.id, label: persona.label, ai_persona: '', user_persona: '', core_revision: 1, status: 'active', created_at: now, updated_at: now };
      else if (endpoint === `/daily/personas/${persona.id}/worldbook-blocks` && request.method() === 'GET') body = { blocks: [], total: 0, total_all: 0, active_count: 0, on_demand_count: 0, disabled_count: 0, offset: 0, limit: 20, has_more: false, next_offset: 0 };
      else if (endpoint.endsWith('/emotion-cards/unattached')) body = { cards: [], count: 0 };
      else if (endpoint === `/daily/personas/${persona.id}/conversations`) body = { conversations };
      else if (endpoint === '/daily/conversations' && request.method() === 'POST') {
        const data = request.postDataJSON(); body = { ...conversations[0], ...data, id: 'new-conv', title: '新会话' }; conversations.unshift(body);
      }
      else if (/\/conversations\/[^/]+$/.test(endpoint) && request.method() === 'PATCH') {
        const id = endpoint.split('/').at(-1), data = request.postDataJSON(); patchCalls.push(data); const found = conversations.find(item => item.id === id); Object.assign(found, data); body = found;
      }
      else if (endpoint.endsWith('/messages')) body = { messages: text.map((content, index) => ({ id: `message-${index}`, conversation_id: endpoint.split('/')[3], turn_id: `turn-${index}`, role: index % 2 ? 'user' : 'assistant', content, assets: [], created_at: now })) };
      else if (endpoint.endsWith('/recall')) {
        recallReads++;
        const id = endpoint.split('/').at(-2);
        body = { message_id: id, turn_id: 'synthetic-turn', state: id === 'message-2' ? 'empty' : id === 'message-4' ? 'unavailable' : 'available', items: id === 'message-0' ? [{
          id: 'recall-1', title: '窗边与安静的片刻', source_kind: 'batch', paragraph_no: 3, entity_id: 'synthetic-memory', revision_id: 'saved-version',
          preceding_content: '你曾说，忙完一天之后，想找一个可以慢慢说话的地方。',
          content: '傍晚的窗边让你觉得很放松。比起急着寻找答案，你更希望有人愿意听你把今天的事情讲完。\n\n这些是当次实际召回的片段，并非重新生成的摘要。',
        }] : [] };
      }
      else if (endpoint.endsWith('/events')) body = { events: [], next_cursor: 0, has_more: false };
      else if (endpoint.endsWith('/distillations/latest')) body = status(endpoint.split('/')[3]);
      else if (endpoint.endsWith('/turns/current')) body = { stream };
      else if (endpoint.endsWith('/turns/start')) { starts++; body = {}; }
      else if (endpoint.endsWith('/stream')) {
        await route.fulfill({ status: 200, contentType: 'text/event-stream', body: `event: snapshot\ndata: ${JSON.stringify(stream)}\n\n` }); return;
      }
      else if (endpoint.endsWith('/status')) body = stream;
      else if (endpoint === '/daily/chatgpt/login' && request.method() === 'POST') {
        nativeStarts++; nativeState='waiting'; const id=nativeStarts.toString(16).padStart(32,'0');
        nativeLogin={id,state:nativeState,expires_at:Date.now()/1000+600,message:'等待打开登录程序',launch_uri:'aevora-chatgpt://connect?ticket=synthetic-ticket'};body=nativeLogin;
      }
      else if (/^\/daily\/chatgpt\/login\/[a-f0-9]{32}\/windows$/.test(endpoint)) {
        nativeDownloads++;await route.fulfill({status:200,contentType:'application/octet-stream',headers:{'Content-Disposition':'attachment; filename="Aevora-ChatGPT-Login.exe"'},body:Buffer.from('MZ-synthetic-only')});return;
      }
      else if (/^\/daily\/chatgpt\/login\/[a-f0-9]{32}$/.test(endpoint)) {
        if(request.method()==='DELETE'){nativeCancels++;nativeState='cancelled';}
        const labels={waiting:'等待打开登录程序',authorizing:'请在官网完成授权',receiving:'正在接回账号',cancelled:'已取消本次登录',expired:'本次登录已过期，请重新登录',failed:'你取消了官网授权，可以重新登录。',connected:'ChatGPT 已连接'};
        body={...nativeLogin,state:nativeState,message:labels[nativeState],...(nativeState==='connected'?{account_id:chatGPTAccount.id}:{})};
      }
      else if (endpoint === '/daily/model-profiles') body = { profiles: modelProfiles, roles: {} };
      else if (endpoint === '/daily/model-reasoning-options' && request.method() === 'GET') body = { options: ['default'] };
      else if (endpoint === '/daily/search-api' && request.method() === 'GET') body = { configured: false, base_url: 'https://search.invalid', credential_configured: false, count: 5, default_base_url: 'https://search.invalid', default_count: 5 };
      else if (endpoint === '/daily/chatgpt/accounts') body = { accounts: [chatGPTAccount] };
      else if (endpoint.endsWith('/chatgpt/accounts/synthetic-account/models')) body = { models: [{id:'subscription-model',name:'Synthetic subscription model'}] };
      else if (endpoint === '/daily/chatgpt/check') { modelChecks++; const data=request.postDataJSON(); assert.equal(data.account_id,'synthetic-account'); body={completed:true,message:'订阅请求已完成，连接可用。'}; }
      else if (endpoint === '/daily/model-profiles/assistant_primary' && request.method()==='PUT') {
        const data=request.postDataJSON();modelSaves.push(data);const profile=modelProfiles[0];const provider=data.provider;
        profile.connections[provider]={...data,credential_configured:provider==='openai_compatible'};
        Object.assign(profile,data,{credential_configured:true});body=profile;
      }
      else if (endpoint.endsWith('/model-profiles/assistant_primary/available-models')) body={models:['original-api-model']};
      else if (/^\/starcore\/conversations\/[^/]+\/seen$/.test(endpoint) && request.method() === 'POST') {
        assert(conversations.some(item => item.id === endpoint.split('/')[3]));
        assert(request.postDataJSON().message_ids.every(id => ['message-0', 'message-2', 'message-4'].includes(id)));
        body = { ok: true };
      }
      else if (endpoint.endsWith('/tool-packages')) body = { packages: [] };
      else if (/^\/daily\/conversations\/[^/]+\/tool-status$/.test(endpoint)) body = { approvals: [], pending_count: 0, server_time: new Date().toISOString() };
      else if (/^\/daily\/conversations\/[^/]+\/context-notice$/.test(endpoint) && request.method() === 'GET') body = { notice: null };
      else throw new Error(`Unexpected API in layout test: ${request.method()} ${endpoint}`);
      await route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(body) });
    });
    return { page, context, base };
  }
  const { page, context } = await setup({ width: 390, height: 844 }, 'light', false, true, true);
  const open = async (id = 'conv-0') => { await page.goto(`${base}/#/daily/${persona.id}?conversation=${id}`); await expect(page.locator('.chat-memory-summary')).toBeVisible(); await expect(page.locator('.daily-composer textarea')).toBeEnabled(); await page.evaluate(() => document.fonts.ready); };
  const noOverflow = async (target) => { assert(await target.evaluate(() => document.documentElement.scrollWidth <= innerWidth), 'page overflows horizontally'); };
  await open();
  for (const index of [1, 0, 1, 0]) {
    await page.getByRole('button', { name: '打开会话列表', exact: true }).click();
    await page.locator('.chat-conversation').nth(index).click();
    await expect(page.locator('.chat-memory-summary')).toHaveCount(1);
    await expect(page.locator('.chat-memory-summary')).toContainText(index ? '空闲整理' : '保留整理');
    await expect(page.locator('.daily-composer textarea')).toBeEnabled();
  }
  checks.push('反复切换会话始终只有一个记忆状态栏，不残留旧会话面板');
  await expect(page.locator('.topbar')).toHaveCount(0);
  await expect(page.locator('.chat-memory-summary')).toContainText('保留整理');
  await expect(page.locator('.chat-memory-summary')).toContainText('42%');
  const assistant = await page.locator('.daily-message.assistant .daily-message-body').first().boundingBox(), user = await page.locator('.daily-message.user .daily-message-body').first().boundingBox();
  assert(user.x > assistant.x); await noOverflow(page); checks.push('手机左侧助手、右侧用户，顶栏单层，保留模式状态正确');
  await page.screenshot({ path: path.join(OUT, 'mobile-light-chat.png') });
  const recall = page.locator('.chat-recall-toggle'); assert.equal(await recall.count(), 3); assert.equal(recallReads, 0);
  assert(await recall.first().evaluate(node => node.closest('.daily-message-body') === null));
  const bubble = await page.locator('.daily-message.assistant .daily-message-body').first().boundingBox(), recallBox = await recall.first().boundingBox();
  assert(recallBox.y >= bubble.y + bubble.height); await expect(recall.first().locator('svg').first()).toBeVisible();
  await recall.first().click(); await expect(page.getByRole('region', { name: '本条召回的记忆' }).first()).toContainText('窗边与安静的片刻');
  await expect(page.locator('.chat-recall-preceding')).toContainText('慢慢说话'); assert.equal(recallReads, 1);
  await page.screenshot({ path: path.join(OUT, 'recall-expanded-light.png') });
  await recall.first().click(); await recall.first().click(); assert.equal(recallReads, 1); await recall.first().click();
  await recall.nth(1).click(); await expect(recall.nth(1)).toContainText('本条未召回记忆'); await recall.nth(1).click();
  await recall.nth(2).click(); await expect(recall.nth(2)).toContainText('本条暂无召回记录'); await recall.nth(2).click();
  checks.push('召回入口位于正式助手气泡外侧下方，带线条图标；按需读取、复用缓存、原文与前文完整，空召回和无记录分开');
  await page.getByRole('button', { name: '打开会话列表', exact: true }).click();
  const drawer = page.getByRole('dialog', { name: '会话列表', exact: true }); await expect(drawer).toBeVisible();
  const bounds = await drawer.boundingBox(); assert(Math.abs(bounds.width / 390 - .76) < .02);
  assert(await page.locator('.chat-main').evaluate(node => node.inert));
  await expect(drawer.getByText('溯光', { exact: true })).toHaveCount(0);
  assert(await page.locator('.chat-conversation-list').evaluate(node => node.scrollHeight > node.clientHeight));
  await page.screenshot({ path: path.join(OUT, 'mobile-conversations.png') });
  await page.keyboard.press('Escape'); await expect(drawer).toHaveCount(0);
  await expect(page.getByRole('button', { name: '打开会话列表', exact: true })).toBeFocused(); checks.push('侧栏约76%宽、列表独立滚动、人格隔离、Esc和焦点返回');
  await page.getByRole('button', { name: '打开会话列表', exact: true }).click();
  await page.mouse.click(375, 300); await expect(drawer).toHaveCount(0); checks.push('点击保留的聊天区域收起侧栏');
  const settings = async () => { await page.getByRole('button', { name: '打开会话列表', exact: true }).click(); await page.getByRole('button', { name: '设置', exact: true }).click(); await expect(page.getByRole('dialog', { name: '设置', exact: true })).toBeVisible(); };
  await settings();
  await expect(page.getByText('人格和我的资料', { exact: true })).toHaveCount(0);
  await page.screenshot({ path: path.join(OUT, 'mobile-settings.png') });
  await page.getByRole('switch', { name: '深色模式', exact: true }).click();
  await expect(page.locator('.chat-surface')).toHaveAttribute('data-theme', 'dark');
  await expect(page.locator('.chat-scenery')).toHaveCSS('background-image', /train-dark.jpg/);
  await page.getByRole('button', { name: /自主唤醒与安静时段/ }).click();
  const wake = page.getByRole('region', { name: persona.label });
  await expect(wake.getByRole('switch', { name: '自然唤醒' })).toHaveAttribute('aria-checked', 'true');
  assert.ok(await wake.evaluate(el => el.scrollWidth <= el.clientWidth + 1));
  assert.ok(await wake.getByText('开始时间', { exact: true }).evaluate(el => el.offsetHeight < 36));
  await page.screenshot({ path: path.join(OUT, 'mobile-wake-dark.png') });
  await page.getByRole('button', { name: '返回设置', exact: true }).click();
  checks.push('人格唤醒暗色窄屏');
  await page.screenshot({ path: path.join(OUT, 'mobile-settings-dark.png') });
  await page.getByRole('button', { name: /文字与排版/ }).click();
  await page.getByRole('button', { name: '大', exact: true }).click();
  await expect(page.locator('.chat-preview-assistant')).toHaveCSS('font-size', '19px');
  await page.getByRole('button', { name: '紧凑', exact: true }).click();
  await page.getByRole('button', { name: '返回设置', exact: true }).click();
  await page.getByRole('button', { name: /聊天背景/ }).click();
  await page.getByRole('slider', { name: '背景浓淡' }).fill('30');
  await expect(page.locator('.chat-scenery')).toHaveCSS('opacity', '0.3');
  await expect(page.locator('.daily-message-content').first()).toHaveCSS('opacity', '1');
  await page.getByRole('button', { name: '返回设置', exact: true }).click();
  await page.getByRole('switch', { name: '减少动效', exact: true }).click();
  await expect(page.locator('.chat-surface')).toHaveAttribute('data-motion', 'reduce');
  await page.getByRole('button', { name: /发送方式/ }).click();
  await page.getByRole('button', { name: 'Ctrl / ⌘ + Enter', exact: true }).click();
  await page.getByRole('button', { name: '返回设置', exact: true }).click();
  await page.getByRole('button', { name: /记忆整理/ }).click();
  await page.getByLabel('整理方式', { exact: true }).selectOption('idle');
  await expect(page.locator('.chat-memory-summary')).toContainText('保留整理');
  await page.getByRole('button', { name: '保存整理设置', exact: true }).click();
  await expect(page.locator('.chat-memory-summary')).toContainText('空闲整理'); assert.equal(patchCalls.length, 1); checks.push('主题/底图独立切换、字号间距背景浓淡立即生效，整理模式保存后才生效');
  await page.getByLabel('空闲时长（分钟）', { exact: true }).fill('1');
  await page.getByLabel('整理方式', { exact: true }).selectOption('manual');
  await page.getByRole('button', { name: '保存整理设置', exact: true }).click();
  await expect(page.locator('.chat-memory-summary')).toContainText('手动整理');
  assert.deepEqual(patchCalls.at(-1), { distill_mode: 'manual' });
  await page.keyboard.press('Escape');
  const input = page.locator('.daily-composer textarea'); await input.fill('按会话保留的草稿'); await input.press('Enter');
  assert.equal(starts, 0); assert((await input.inputValue()).includes('\n'));
  await page.reload(); await expect(input).toBeEnabled(); await expect(input).toHaveValue('按会话保留的草稿\n');
  await expect(page.locator('.chat-surface')).toHaveAttribute('data-theme', 'dark');
  await expect(page.locator('.chat-surface')).toHaveAttribute('data-font', 'large');
  await expect(page.locator('.chat-surface')).toHaveAttribute('data-spacing', 'compact'); checks.push('文字草稿刷新恢复、阅读偏好持久化、修改发送键后Enter换行');
  await settings(); await page.getByRole('switch', { name: '保留未发送草稿', exact: true }).click(); await page.keyboard.press('Escape');
  await page.reload(); await expect(input).toBeEnabled(); await expect(input).toHaveValue(''); checks.push('关闭草稿保存后不再恢复普通草稿');
  await page.getByRole('button', { name: '打开会话列表', exact: true }).click(); await page.getByRole('button', { name: '功能中心', exact: true }).click();
  const center = page.getByRole('dialog', { name: '功能中心', exact: true }); await expect(center).toBeVisible();
  assert.deepEqual(
    (await center.locator('.fc-hotspot, .fc-dock-pill').allTextContents()).map((t) => t.trim()).sort(),
    ['用户近况', '世界书', '相册', '工具包', '模型配置', '域', '读书室', '沿途书店', '记忆提示词', '记忆总览', '主题摘要', '温室花房'].sort(),
  );
  await expect(center.getByRole('button', {name:/^记忆总览/})).toBeVisible();
  await expect(center.getByRole('button', {name:/^记忆提示词/})).toBeVisible();
  await page.screenshot({ path: path.join(OUT, 'mobile-functions.png') });
  await center.getByRole('button', { name: /世界书/ }).click(); await expect(page.getByRole('dialog', { name: '世界书', exact: true })).toBeVisible(); await page.keyboard.press('Escape'); await expect(center).toBeVisible();
  await center.getByRole('button', { name: /模型配置/ }).click();
  const modelDialog=page.getByRole('dialog',{name:'模型配置',exact:true});await expect(modelDialog).toBeVisible();
  await expect(modelDialog.getByText('owner@example.invalid',{exact:true})).toBeVisible();
  const connection=page.getByRole('region',{name:'ChatGPT 订阅连接'});
  const firstDownload=page.waitForEvent('download');await connection.getByRole('button',{name:'添加 ChatGPT 账号',exact:true}).click();
  assert.equal((await firstDownload).suggestedFilename(),'Aevora-ChatGPT-Login.exe');await expect(connection).toContainText('打开刚下载的 Aevora 登录程序');
  assert.equal(nativeStarts,1);assert.equal(nativeDownloads,1);assert.equal(modelSaves.length,0);assert.equal(modelChecks,0);
  await modelDialog.locator('.aevora-dialog-content').evaluate(el=>el.scrollTop=0);await noOverflow(page);
  await page.screenshot({path:path.join(OUT,'native-login-first-download-dark-390.png')});
  for(const [theme,width,height] of [['light',390,844],['dark',320,568],['light',1440,1000],['dark',1440,1000]]){
    await page.setViewportSize({width,height});await page.evaluate(theme=>{localStorage.setItem('aevora_theme',theme);window.dispatchEvent(new StorageEvent('storage',{key:'aevora_theme',newValue:theme,storageArea:localStorage}));},theme);
    await modelDialog.locator('.aevora-dialog-content').evaluate(el=>el.scrollTop=0);await noOverflow(page);await page.screenshot({path:path.join(OUT,`native-login-waiting-${theme}-${width}.png`)});
  }
  await page.setViewportSize({width:390,height:844});await connection.getByRole('button',{name:'取消登录',exact:true}).click();await expect(connection).toContainText('已取消本次登录');assert.equal(nativeCancels,1);
  checks.push('首次登录下载独立Windows程序，无Python与命令提示；320/390/1440深浅等待状态不溢出；取消不切换模型');
  await connection.getByRole('button',{name:'添加 ChatGPT 账号',exact:true}).click();nativeState='authorizing';await expect(connection).toContainText('请在官网完成授权',{timeout:6000});
  nativeState='failed';await expect(connection).toContainText('你取消了官网授权',{timeout:6000});await expect(connection.getByRole('button',{name:'添加 ChatGPT 账号',exact:true})).toBeEnabled();
  await connection.getByRole('button',{name:'添加 ChatGPT 账号',exact:true}).click();nativeState='expired';await expect(connection).toContainText('本次登录已过期',{timeout:6000});
  checks.push('官网授权等待、拒绝和超时状态可见，可重新开始，不产生测试请求或配置保存');
  await connection.getByRole('button',{name:'添加 ChatGPT 账号',exact:true}).click();nativeState='authorizing';await expect(connection).toContainText('请在官网完成授权',{timeout:6000});
  const pendingBefore=await page.evaluate(()=>sessionStorage.getItem('aevora_chatgpt_login_pending'));
  await page.keyboard.press('Escape');await center.getByRole('button',{name:/模型配置/}).click();await expect(connection).toContainText('请在官网完成授权',{timeout:6000});
  assert.equal(await page.evaluate(()=>sessionStorage.getItem('aevora_chatgpt_login_pending')),pendingBefore);
  nativeState='receiving';await expect(connection).toContainText('正在接回账号',{timeout:6000});nativeState='connected';await expect(connection.locator('.aevora-login-welcome')).toContainText('ChatGPT 已连接',{timeout:6000});
  await expect(connection.locator('.aevora-login-welcome')).toContainText('已同步 1 个可用模型',{timeout:6000});
  assert.equal(await page.evaluate(()=>sessionStorage.getItem('aevora_chatgpt_login_pending')),null);assert.equal(await page.evaluate(()=>localStorage.getItem('aevora_chatgpt_login_windows')),'1');
  assert.equal(modelSaves.length,0);assert.equal(modelChecks,0);await page.screenshot({path:path.join(OUT,'native-login-connected-390.png')});
  checks.push('关闭后重开模型页可恢复登录等待；接收成功后自动更新账号与模型，不存OAuth凭据、不自动启用模型或消耗推理额度');
  await connection.getByRole('button',{name:'知道了',exact:true}).click();const downloadsBefore=nativeDownloads;
  await connection.getByRole('button',{name:'添加 ChatGPT 账号',exact:true}).click();await expect(connection).toContainText('允许浏览器打开 Aevora 登录程序');assert.equal(nativeDownloads,downloadsBefore);
  await connection.getByRole('button',{name:'取消登录',exact:true}).click();checks.push('准备过的Windows电脑后续走程序唤起入口，不重复下载；浏览器级唤起不冒充Windows实机验证');
  const primary=page.locator('.aevora-model-card',{has:page.getByRole('heading',{name:'主聊天模型',exact:true})}).first(), memory=page.locator('.aevora-model-card',{has:page.getByRole('heading',{name:'记忆处理模型',exact:true})}).first();
  assert.equal(await memory.getByLabel('接入方式',{exact:true}).count(),0);
  await expect(primary.getByLabel('接口地址',{exact:true})).toHaveValue(originalAPI.base_url);
  await primary.getByLabel('接入方式',{exact:true}).selectOption('chatgpt_subscription');
  assert.equal(await primary.getByLabel('API 密钥',{exact:true}).count(),0);
  assert.equal(await primary.getByLabel('接口地址',{exact:true}).count(),0);
  await primary.getByLabel('ChatGPT 账号',{exact:true}).selectOption(chatGPTAccount.id);
  await primary.getByRole('button',{name:'读取订阅模型',exact:true}).click();
  assert.equal(modelSaves.length,0,'reading subscription catalog must not activate a provider');
  await primary.getByRole('combobox',{name:'模型名称',exact:true}).selectOption('subscription-model');
  await primary.getByRole('button',{name:'测试订阅连接',exact:true}).click();await expect(primary).toContainText('连接可用');assert.equal(modelChecks,1);
  await primary.getByRole('button',{name:'保存模型配置',exact:true}).click();await expect(primary).toContainText('模型配置已保存');
  assert.equal(modelSaves[0].provider,'chatgpt_subscription');assert.equal(modelSaves[0].account_id,chatGPTAccount.id);
  await primary.scrollIntoViewIfNeeded();await noOverflow(page);await page.screenshot({path:path.join(OUT,'subscription-mobile-dark.png')});
  for(const [theme,width,height] of [['light',390,844],['dark',320,568],['light',1440,1000],['dark',1440,1000]]){
    await page.setViewportSize({width,height});
    await page.evaluate(theme=>{localStorage.setItem('aevora_theme',theme);window.dispatchEvent(new StorageEvent('storage',{key:'aevora_theme',newValue:theme,storageArea:localStorage}));},theme);
    await noOverflow(page);await modelDialog.locator('.aevora-dialog-content').evaluate(el=>{el.scrollTop=0;});
    await page.screenshot({path:path.join(OUT,`subscription-connection-${theme}-${width}.png`)});
    await primary.locator('.aevora-model-card-heading').scrollIntoViewIfNeeded();
    await page.screenshot({path:path.join(OUT,`subscription-${theme}-${width}.png`)});
  }
  await page.setViewportSize({width:390,height:844});
  await primary.getByLabel('接入方式',{exact:true}).selectOption('openai_compatible');
  await expect(primary.getByLabel('接口地址',{exact:true})).toHaveValue(originalAPI.base_url);
  await expect(primary.getByRole('combobox',{name:'模型名称',exact:true})).toHaveValue(originalAPI.model);
  await expect(primary.getByLabel('API 密钥',{exact:true})).toHaveAttribute('placeholder','已配置；留空则保持不变');
  await primary.getByRole('button',{name:'保存模型配置',exact:true}).click();await expect(primary).toContainText('模型配置已保存');
  assert.equal(modelSaves[1].provider,'openai_compatible');assert.equal(modelSaves[1].api_key,'');
  checks.push('新增订阅连接可选账号与模型、显式测试后保存；读取列表不激活、API配置切回保留、后台模型不变，320/390/1440深浅无横溢');
  await page.keyboard.press('Escape');
  await page.keyboard.press('Escape'); checks.push('原功能入口与记忆提示词入口保留，世界书与模型配置打开/关闭返回正确');
  scenario = { idle_seconds: 1200, idle_eligible: true, idle_reason: 'eligible' };
  await open('conv-1'); await expect(page.locator('.chat-memory-summary')).toContainText('等待后台整理');
  scenario = { auto_paused: true, auto_error: '合成失败原因' };
  await page.reload(); await expect(page.locator('.chat-memory-summary')).toContainText('自动整理已暂停');
  scenario = { idle_scheduler_enabled: false };
  await page.reload(); await expect(page.locator('.chat-memory-summary')).toContainText('自动整理未启用');
  scenario = { latest_batch: { status: 'running', message_count: 0 }, distillation_running: false };
  await page.reload(); await expect(page.locator('.chat-memory-summary')).toContainText('上次整理已中断');
  scenario = {};
  await open('conv-2'); await expect(page.locator('.chat-memory-summary')).toContainText('手动整理'); await expect(page.getByRole('button', { name: '整理记忆', exact: true })).toBeVisible();
  await page.locator('.chat-memory-summary').click(); await expect(page.locator('.chat-memory-details')).toContainText('300,000'); checks.push('空闲模式到期、暂停与未启用状态准确，手动模式显示独立输入上限');
  scenario = { context_capacity: { ...status('conv-2').context_capacity, estimated_tokens: 300000 } };
  await page.reload(); await expect(page.locator('.chat-memory-summary')).toContainText('已达到容量上限');
  scenario = {}; checks.push('过期整理锁显示可恢复，手动模式容量用尽显示处理入口');
  stream = { turn_id: 'synthetic-interrupted', conversation_id: 'conv-2', state: 'interrupted', turn_status: 'failed', display_mode: 'streaming', seq: 5, retained: true,
    error: { message: '合成测试：连接已中断' }, tools: [{ call_id: 'tool-1', name: '查询记忆', status: 'failed' }],
    segments: [{ model_request_id: 'process-1', phase: 'process', text: '这里是公开的工具前说明。' }, { model_request_id: 'answer-1', phase: 'answer', text: '尚未正式保存的临时草稿。' }] };
  await page.reload(); await expect(page.locator('.daily-stream')).toBeVisible();
  await expect(page.locator('.chat-stream-process')).not.toHaveAttribute('open', '');
  await expect(page.locator('.chat-tool-attention')).toBeVisible(); await expect(page.locator('.chat-tool-attention')).toContainText('失败');
  await settings(); await page.getByRole('button', { name: /过程信息展示/ }).click();
  await page.getByRole('button', { name: '详细', exact: true }).click(); await page.getByRole('switch', { name: '完成后自动收起', exact: true }).click();
  await page.keyboard.press('Escape'); await expect(page.locator('.chat-stream-process')).toHaveAttribute('open', '');
  await expect(page.locator('.chat-stream-process')).toContainText('公开的工具前说明');
  stream = null; checks.push('过程简洁/详细偏好有效，折叠时异常与临时草稿说明仍可见');
  await page.getByRole('button', { name: '关闭会话，返回日常区', exact: true }).click(); assert.equal(new URL(page.url()).hash, '#/daily'); checks.push('右上角关闭返回日常区');
  await open('conv-0'); await page.getByRole('button', { name: '打开会话列表', exact: true }).click(); await page.getByRole('button', { name: '新建会话', exact: true }).click();
  const newDialog = page.getByRole('dialog', { name: '新建会话', exact: true });
  await expect(newDialog.locator('input[type=radio]:checked')).toHaveCount(1);
  await expect(newDialog.getByRole('radio', { name: '保留整理', exact: true })).toBeChecked();
  await newDialog.getByRole('radio', { name: '空闲整理', exact: true }).check();
  await expect(newDialog.locator('input[type=radio]:checked')).toHaveCount(1);
  await expect(newDialog.locator('input[type=number]')).toHaveCount(2);
  await newDialog.getByRole('radio', { name: '手动整理', exact: true }).check();
  await expect(newDialog.getByRole('radio', { name: '手动整理', exact: true })).toBeChecked();
  await expect(newDialog.locator('input[type=radio]:checked')).toHaveCount(1);
  await expect(newDialog.locator('input[type=number]')).toHaveCount(0);
  await page.getByRole('button', { name: '创建', exact: true }).click();
  await expect(page.getByRole('dialog', { name: '新建会话', exact: true })).toHaveCount(0);
  await expect(page.locator('.chat-memory-summary').last()).toContainText('手动整理');
  assert.equal(conversations[0].distill_mode, 'manual'); checks.push('侧栏新建会话按所选整理方式创建并打开');
  await context.close();
  for (const viewport of [{ width: 320, height: 568 }, { width: 390, height: 844 }, { width: 768, height: 1024 }, { width: 1440, height: 1000 }]) {
    for (const theme of ['light', 'dark']) {
      const test = await setup(viewport, theme, viewport.width < 500, false), p = test.page;
      await p.goto(`${base}/#/daily/${persona.id}?conversation=conv-1`); await expect(p.locator('.daily-composer textarea')).toBeEnabled();
      await noOverflow(p); await expect(p.locator('.daily-composer')).toBeInViewport();
      await p.evaluate(() => document.fonts.ready);
      await p.screenshot({ path: path.join(OUT, `${viewport.width}-${theme}-chat.png`) });
      await p.getByRole('button', { name: '打开会话列表', exact: true }).click(); await expect(p.getByRole('button', { name: '设置', exact: true })).toBeInViewport(); await noOverflow(p);
      if (viewport.width === 390 && theme === 'dark') {
        await p.evaluate(() => { const el = document.querySelector('.chat-drawer'); el.dispatchEvent(new TouchEvent('touchstart', { touches: [new Touch({ identifier: 1, target: el, clientX: 200, clientY: 300 })], bubbles: true })); el.dispatchEvent(new TouchEvent('touchend', { changedTouches: [new Touch({ identifier: 1, target: el, clientX: 90, clientY: 300 })], bubbles: true })); });
        await expect(p.getByRole('dialog', { name: '会话列表', exact: true })).toHaveCount(0); checks.push('触屏向左滑收起会话列表');
        const composer = p.locator('.daily-composer textarea'); await composer.fill('触屏换行'); await composer.press('Enter');
        assert((await composer.inputValue()).includes('\n')); assert.equal(starts, 0); checks.push('触屏回车换行，发送由按钮触发');
      }
      await test.context.close();
    }
    checks.push(`${viewport.width}×${viewport.height} 深浅主题无横向溢出，输入栏及侧栏入口可见`);
  }
  const phone=await setup({width:390,height:844},'light',true), p=phone.page;
  await p.goto(`${base}/#/daily/${persona.id}?conversation=conv-0`);await p.getByRole('button',{name:'打开会话列表',exact:true}).click();await p.getByRole('button',{name:'设置',exact:true}).click();await p.getByRole('button',{name:/模型与连接/}).click();
  const startsBefore=nativeStarts,downloadsOnPhone=nativeDownloads;
  await p.getByRole('button',{name:'添加 ChatGPT 账号',exact:true}).click();await expect(p.getByRole('region',{name:'ChatGPT 订阅连接'})).toContainText('首次授权请在 Windows 电脑');
  assert.equal(nativeStarts,startsBefore);assert.equal(nativeDownloads,downloadsOnPhone);await phone.context.close();checks.push('手机说明首次授权的Windows范围，不创建无用登录或下载不可运行的程序');
  const camera = await setup({ width:390,height:844 }, 'light', true);
  const cam = camera.page;
  await cam.route('**/api/daily/conversations/*/messages*', route => route.fulfill({ json: { messages:
    [0,1].map(i => ({id:'message-'+2*i, conversation_id:'conv-0',turn_id:'cam-'+i,role:'assistant',
      content:i ? '' : '给你看看这片海。',created_at:now,assets:[{asset_id:'camera-'+i,kind:'image',
        original_filename:'mcp-image.jpg',size_bytes:200,purpose:'generated_output'}]})) }}));
  await cam.route('**/api/daily/assets/**', route=>route.fulfill({contentType:'image/svg+xml',
    body:'<svg xmlns="http://www.w3.org/2000/svg" width="400" height="260"><rect width="400" height="260" fill="#72aaaa"/></svg>'}));
  await cam.goto(base+'/#/daily/'+persona.id+'?conversation=conv-0');
  const pictures = cam.locator('.daily-message.assistant .daily-message-assets img');
  await expect(pictures).toHaveCount(2);
  await expect(cam.getByText('给你看看这片海。',{exact:true})).toBeVisible();
  await noOverflow(cam);
  await cam.screenshot({path:path.join(OUT,'camera-390.png')});
  await pictures.last().click();
  const viewer=cam.getByRole('dialog',{name:'查看图片'});
  await expect(viewer.getByRole('link',{name:'下载原图'})).toHaveAttribute('download','mcp-image.jpg');
  await viewer.getByRole('button').click();
  await expect(viewer).toHaveCount(0);
  checks.push('人格纯图片与图文气泡、放大与下载入口');
  await camera.context.close();
  assert.deepEqual(errors, []); assert.deepEqual(assetErrors, []);
  fs.writeFileSync(path.join(OUT, 'result.json'), JSON.stringify({ checks, errors, assetErrors }, null, 2));
  console.log(JSON.stringify({ out: OUT, checks, errors, assetErrors }, null, 2));
})().catch(error => { console.error(error.stack); process.exitCode = 1; }).finally(async () => { if (browser) await browser.close(); server.closeAllConnections(); await new Promise(resolve => server.close(resolve)); });
