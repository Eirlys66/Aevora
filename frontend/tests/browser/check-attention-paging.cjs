// Production React bundle, simulated starcore replies, no external calls.
const {chromium, expect} = require('playwright/test');
const {createFixture} = require('./chat-refresh-fixture.cjs');
const assert = require('node:assert/strict');
const dist = process.env.AEVORA_QA_DIST;
if (!dist) throw Error('Set AEVORA_QA_DIST to an isolated build');

(async () => {
  const fixture = createFixture(dist);
  const base = await fixture.start();
  let browser;
  try {
    browser = await chromium.launch({args:['--no-sandbox']});
    const page = await browser.newPage({viewport:{width:390,height:844}});
    const errors = [], offsets = [], receipts = [];
    page.on('pageerror', e => errors.push(e.message));
    let total = 51, unread = 51, release, hold = true, version = 1;
    await page.route('**/api/starcore/**', async route => {
      const url = new URL(route.request().url());
      let json = {items:[], total:0, unread:0};
      if (url.pathname.endsWith('/counts')) {
        json = {action:{total:0},reply:{unread:0},recovered:{total:0},attention:{total,unread}};
      } else if (url.pathname.endsWith('/attention/read')) {
        receipts.push(route.request().postDataJSON().ids);
        version++;
        json = {ok:true};
      } else if (url.pathname.endsWith('/attention')) {
        const offset = Number(url.searchParams.get('offset'));
        offsets.push(offset);
        const items = Array.from({length:Math.min(50,total-offset)}, (_,i) => ({
          id:'attention:reading:'+ (offset+i) +':v'+version, status:'waiting_confirmation',
          title:'通知 '+(offset+i)+' v'+version, diagnostics:{}, updated_at:'2026-12-01T00:00:00Z',
        }));
        json = {items,total,unread};
        if (offset && hold) {
          hold = false;
          await new Promise(resolve => { release = resolve; });
        }
      }
      await route.fulfill({json});
    });
    await page.goto(base+'/#/starcore');
    await page.getByRole('tab',{name:/需要处理/}).click();
    const panel = page.getByRole('region',{name:'需要处理'});
    await expect(panel.locator('article')).toHaveCount(50);
    await panel.getByRole('button',{name:'下一页'}).click();
    await expect.poll(()=>!!release).toBe(true);
    const refresh = () => page.evaluate(()=>dispatchEvent(new Event('aevora-notifications-refresh')));
    version++;
    await refresh();
    await expect(panel).toContainText('通知 50 v2');
    release();
    await panel.getByText('已展示项标为已读').click();
    await expect(panel).toContainText('通知 50 v3');
    assert.deepEqual(receipts,[['attention:reading:50:v2']]);
    const visibility = hidden => page.evaluate(value=>{
      Object.defineProperty(document,'hidden',{configurable:true,value});
      Object.defineProperty(document,'visibilityState',{configurable:true,value:value?'hidden':'visible'});
      document.dispatchEvent(new Event('visibilitychange'));
    },hidden);
    await visibility(true);
    const before = offsets.length;
    await refresh();
    await page.waitForTimeout(150);
    assert.equal(offsets.length,before);
    version++;
    await visibility(false);
    await expect(panel).toContainText('通知 50 v4');
    total = unread = 12;
    await page.evaluate(()=>dispatchEvent(new StorageEvent('storage',{key:'aevora_notifications_sync'})));
    await expect(panel.locator('article')).toHaveCount(12);
    await expect(panel).toContainText('通知 0 v4');
    assert.deepEqual(errors,[]);
    console.log(JSON.stringify({offsets,receipts,errors}));
  } finally {
    await browser?.close();
    await fixture.close();
  }
})().catch(error=>{console.error(error);process.exitCode=1;});
