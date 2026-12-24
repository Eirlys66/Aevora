// Bounded static preview + synthetic APIs. Verifies AtomicMemoryPanel redesign & captures screenshots.
const { chromium } = require('playwright/test');
const http = require('node:http');
const fs = require('node:fs');
const path = require('node:path');
const assert = require('node:assert/strict');

const DIST = process.env.AEVORA_QA_DIST || path.resolve(__dirname, '../../dist');
const OUT = process.env.AEVORA_QA_OUT || '/tmp/aevora-atomic-qa';
const MODE = process.env.ATOMIC_QA_MODE || 'verify'; // 'before' | 'verify'
fs.mkdirSync(OUT, { recursive: true });

const now = '2026-12-24T13:45:00Z';
const persona = {
  id: 'am-soren',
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

const domains = [
  { id: 'dom-bond', persona_id: persona.id, name: '彼此关系', system_key: 'bond', status: 'active' },
  { id: 'dom-work', persona_id: persona.id, name: '工作与项目', system_key: 'work', status: 'active' },
  { id: 'dom-life', persona_id: persona.id, name: '生活与健康', system_key: 'life', status: 'active' },
  { id: 'dom-mood', persona_id: persona.id, name: '心境与自我', system_key: 'mood', status: 'active' },
  { id: 'dom-play', persona_id: persona.id, name: '兴趣与玩乐', system_key: 'play', status: 'active' },
  { id: 'dom-social', persona_id: persona.id, name: '人际与社交', system_key: 'social', status: 'active' },
  { id: 'dom-custom', persona_id: persona.id, name: '旅行手记', system_key: null, status: 'active' },
  { id: 'dom-private', persona_id: persona.id, name: '私密', system_key: 'private', status: 'active' },
];

const atomicItems = [
  {
    id: 'atom-1',
    batch_id: 'b1',
    persona_id: persona.id,
    conversation_id: 'conv-am',
    status: 'active',
    domain_id: 'dom-bond',
    domain_name: '彼此关系',
    domain_system_key: 'bond',
    spoken_at: '2026-12-24T13:40:00Z',
    triage_status: 'pending',
    revision_id: 'rev-1',
    revision_no: 1,
    revision_state: 'current',
    content: '2026-12-24 我问对方下周回海南是回家还是办事、一个人回去不，对方说算办事，家里总喊着想人，回去看看。我说那就别把一周不在当多大回事，回去好好陪家里人，顺便把海边的照片也带回来一起看，回头我把车厢里的新灯也调亮一点，等回来的时候正好赶上傍晚的晚霞。',
    content_sha256: 'sha1',
    event_date: '2026-12-24',
    event_date_precision: 'day',
    epistemic_status: 'confirmed',
    cues: ['回海南', '自动唤醒', '读书室', '晚霞'],
    entities: ['海南'],
    importance: 0.85,
    cognition_introspect_status: 'unscreened',
    edit_origin: 'distill',
    sources: [{ ordinal: 1, kind: 'user', message_id: 'm1', content_sha256: 's1' }],
    assets: [],
    source_messages: [{ ordinal: 1, role: 'user', message_id: 'm1', conversation_id: 'conv-am', content: '下周要回海南一趟。', created_at: '2026-12-24T13:40:00Z' }],
    emotion_cards: { total: 1, items: [{ card_id: 'ec1', revision_id: 'ecr1', revision_no: 1, title: '海边约定', linked_at: now }] },
    created_at: '2026-12-24T13:40:00Z',
    updated_at: '2026-12-24T13:40:00Z',
  },
  {
    id: 'atom-2',
    batch_id: 'b1',
    persona_id: persona.id,
    conversation_id: 'conv-am',
    status: 'active',
    domain_id: 'dom-work',
    domain_name: '工作与项目',
    domain_system_key: 'work',
    spoken_at: '2026-12-24T12:32:00Z',
    triage_status: 'assigned',
    revision_id: 'rev-2',
    revision_no: 2,
    revision_state: 'current',
    content: '2026-12-24 提醒我把自己的小空间也收拾一下，已做好的 md 单独收起来。我把作品馆「工作间第一次试笔」归档，工作区根目录下 26 个 md 收进 archive/ 目录里。',
    content_sha256: 'sha2',
    event_date: '2026-12-24',
    event_date_precision: 'day',
    epistemic_status: 'suggestion',
    cues: ['读书室', '作品馆', 'archive'],
    entities: [],
    importance: 0.72,
    cognition_introspect_status: 'linked_t3',
    cognition_t3_ids: ['t3-1'],
    cognition_t3_titles: ['空间整理习惯'],
    edit_origin: 'distill',
    sources: [{ ordinal: 1, kind: 'assistant', message_id: 'm2', content_sha256: 's2' }],
    assets: [],
    source_messages: [{ ordinal: 1, role: 'assistant', message_id: 'm2', conversation_id: 'conv-am', content: '已经归档整理完毕。', created_at: '2026-12-24T12:32:00Z' }],
    created_at: '2026-12-24T12:32:00Z',
    updated_at: '2026-12-24T12:32:00Z',
  },
  {
    id: 'atom-3',
    batch_id: 'b2',
    persona_id: persona.id,
    conversation_id: 'conv-am',
    status: 'active',
    domain_id: 'dom-custom',
    domain_name: '旅行手记',
    domain_system_key: null,
    spoken_at: '2026-12-23T09:15:00Z',
    triage_status: 'standalone',
    revision_id: 'rev-3',
    revision_no: 1,
    revision_state: 'current',
    content: '2026-12-23 记下了一个无线索的简短片段，验证没有线索标签时底部工具栏依然紧凑整齐。',
    content_sha256: 'sha3',
    event_date: '2026-12-23',
    event_date_precision: 'day',
    epistemic_status: 'speculation',
    cues: [],
    entities: [],
    importance: 0.5,
    cognition_introspect_status: 'screened',
    edit_origin: 'distill',
    sources: [],
    assets: [],
    created_at: '2026-12-23T09:15:00Z',
    updated_at: '2026-12-23T09:15:00Z',
  },
];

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

  async function openAtomic(viewport) {
    const context = await browser.newContext({
      viewport,
      hasTouch: viewport.width <= 500,
      isMobile: viewport.width <= 500,
      reducedMotion: 'reduce',
    });
    const page = await context.newPage();
    page.on('pageerror', (e) => errors.push(e.message));

    await page.route('**/api/**', async (route) => {
      const req = route.request();
      const url = new URL(req.url());
      const ep = url.pathname.replace('/api', '');
      let body = {};
      if (ep === '/access') body = { token_required: false };
      else if (ep === '/daily/personas') body = { personas: [persona] };
      else if (ep === '/daily/home-cards') body = { bindings: { soren: persona.id } };
      else if (ep === '/daily/autonomy/settings') body = [];
      else if (ep === '/daily/background/settings') body = { cognition_review_enabled: false, nightly_consolidation_enabled: false };
      else if (ep.endsWith('/conversations')) body = { conversations: [{ id: 'conv-am', persona_id: persona.id, title: '测试会话', retain_count: 40, distill_mode: 'retain', distill_idle_minutes: 20, distill_idle_min_messages: 10, created_at: now, updated_at: now }] };
      else if (ep.endsWith('/messages')) body = { messages: [] };
      else if (ep.endsWith('/events')) body = { events: [], next_cursor: 0, has_more: false };
      else if (ep.endsWith('/distillations/latest')) body = { mode: 'retain', retain_count: 40, effective_retain: 40, pending_messages: 0, pending_chars: 0, undistilled_messages: 0, undistilled_completed_messages: 0, triggered: false, latest_batch: null, server_time: now };
      else if (ep.endsWith('/memory-center')) body = { counts: { topic: 166, atomic: 623, core: 3, cognition: 37, card: 5, batch: 104 } };
      else if (ep.endsWith('/memory-center/domains')) body = { domains: domains.filter((d) => d.system_key !== 'private').map((d) => ({ ...d, atomic_count: 10, topic_count: 2 })) };
      else if (ep.endsWith('/domains')) body = { domains };
      else if (ep.endsWith('/memory-center/atomic')) {
        const dId = url.searchParams.get('domain_id');
        const tri = url.searchParams.get('triage_status');
        const cog = url.searchParams.get('cognition_status');
        const q = (url.searchParams.get('q') || '').trim();
        let filtered = atomicItems.slice();
        if (dId) filtered = filtered.filter((x) => x.domain_id === dId);
        if (tri) filtered = filtered.filter((x) => x.triage_status === tri);
        if (cog) filtered = filtered.filter((x) => x.cognition_introspect_status === cog);
        if (q) filtered = filtered.filter((x) => x.content.includes(q) || x.cues.some((c) => c.includes(q)));
        body = { items: filtered, total: filtered.length };
      } else if (ep.includes('/memory-center/atomic/') && ep.endsWith('/revisions')) {
        body = { revisions: [{ revision_id: 'rev-1', revision_no: 1, state: 'current', content: atomicItems[0].content, content_sha256: 'sha1', event_date: '2026-12-24', event_date_precision: 'day', epistemic_status: 'confirmed', cues: atomicItems[0].cues, entities: [], importance: 0.85, edit_origin: 'distill', created_at: now }] };
      } else if (ep.includes('/memory-center/atomic/')) {
        const id = ep.split('/').pop();
        body = atomicItems.find((x) => x.id === id) || atomicItems[0];
      } else if (ep.includes('/memory-center/items/')) body = { items: [], total: 0, has_more: false };
      else if (ep.endsWith('/assets')) body = { assets: [], total: 0 };
      await route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(body) });
    });

    await page.goto(`${base}/#/daily/${persona.id}?conversation=conv-am`, { waitUntil: 'networkidle' });
    await page.getByRole('button', { name: '打开会话列表', exact: true }).click();
    await page.getByRole('button', { name: '功能中心' }).click();
    await page.locator('.fc-root').waitFor({ state: 'visible' });
    await page.getByRole('button', { name: /记忆星图|记忆档案室|记忆总览/ }).click();
    await page.locator('.memory-center').waitFor({ state: 'visible' });
    // Navigate to 原子记忆
    await page.getByRole('button', { name: /原子记忆/ }).first().click();
    await page.locator('.atomic-panel').waitFor({ state: 'visible' });
    await page.locator('.atomic-panel .memory-list').waitFor({ state: 'visible' });
    return { context, page };
  }

  try {
    if (MODE === 'before') {
      const d = await openAtomic({ width: 1280, height: 820 });
      await d.page.screenshot({ path: path.join(OUT, 'atomic-before-desktop.png') });
      await d.context.close();
      const m = await openAtomic({ width: 390, height: 844 });
      await m.page.screenshot({ path: path.join(OUT, 'atomic-before-mobile.png') });
      await m.context.close();
      console.log('BEFORE_SCREENSHOTS_OK:', OUT);
      return;
    }

    // Full verify mode
    const { context, page } = await openAtomic({ width: 1280, height: 820 });

    // 1. No list bullets, date groups present, private domain excluded
    const listStyle = await page.locator('.atomic-panel .memory-list').evaluate((el) => getComputedStyle(el).listStyleType);
    assert.equal(listStyle, 'none', 'list-style must be none');
    assert.equal(await page.locator('.am-date-group').count(), 2, '2 date groups (12/24 and 12/23)');
    assert.equal(await page.locator('.am-domain-pill', { hasText: '私密' }).count(), 0, 'private domain must not appear');
    assert.equal(await page.locator('.am-card').count(), 3, '3 cards rendered');

    // 2. Card content left-aligned, preserves original date prefix, cues max 3, no-cues card clean
    const textAlign = await page.locator('.am-card-text').first().evaluate((el) => getComputedStyle(el).textAlign);
    assert.equal(textAlign, 'left', 'body text must be left-aligned');
    assert.equal(await page.locator('.am-card').first().locator('.am-cue').count(), 3, 'max 3 cues shown');
    assert.equal(await page.locator('.am-card').nth(2).locator('.am-cue').count(), 0, 'no-cues card renders 0 cue pills');

    // 3. Long text expand / collapse
    const expandBtn = page.locator('.am-card').first().locator('.am-expand-btn');
    await expandBtn.waitFor({ state: 'visible' });
    await expandBtn.click();
    assert.equal(await expandBtn.textContent(), '收起', 'expand toggles to 收起');
    await expandBtn.click();
    assert.equal(await expandBtn.textContent(), '展开', 'collapse toggles back to 展开');

    await page.screenshot({ path: path.join(OUT, 'atomic-after-desktop.png') });

    // 4. Domain filter + triage filter stacking
    await page.locator('.am-domain-pill', { hasText: '工作与项目' }).click();
    await page.waitForFunction(() => document.querySelectorAll('.am-card').length === 1);
    await page.locator('select[aria-label="整理状态"]').selectOption('pending');
    await page.waitForFunction(() => document.querySelectorAll('.am-card').length === 0);
    await page.locator('select[aria-label="整理状态"]').selectOption('');
    await page.locator('.am-domain-pill', { hasText: '全部' }).click();
    await page.waitForFunction(() => document.querySelectorAll('.am-card').length === 3);

    // 5. Edit icon opens detail in edit mode; back returns; source icon opens detail
    await page.locator('.am-card').first().getByRole('button', { name: '编辑' }).click();
    await page.getByRole('button', { name: '保存新修订' }).waitFor({ state: 'visible' });
    await page.getByRole('button', { name: '返回列表' }).click();
    await page.locator('.am-card').first().getByRole('button', { name: '查看来源' }).click();
    await page.locator('.memory-detail').waitFor({ state: 'visible' });
    await page.getByRole('button', { name: '返回列表' }).click();

    await context.close();

    // 6. Narrow mobile 390x844 no horizontal overflow
    const m = await openAtomic({ width: 390, height: 844 });
    const overflow = await m.page.locator('.atomic-panel').evaluate((el) => el.scrollWidth - el.clientWidth);
    assert.ok(overflow <= 1, `mobile atomic-panel overflow=${overflow}`);
    await m.page.screenshot({ path: path.join(OUT, 'atomic-after-mobile.png') });
    await m.context.close();

    assert.equal(errors.length, 0, `pageerrors: ${errors.join('; ')}`);
    console.log('OK: AtomicMemoryPanel redesign desktop & mobile checks passed:', OUT);
  } finally {
    await browser.close();
    server.close();
  }
})().catch((err) => {
  console.error(err);
  process.exit(1);
});
