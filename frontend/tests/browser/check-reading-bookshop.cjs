// Isolated server, synthetic wishes. Opt in to the three public-domain works with AEVORA_QA_LIVE_BOOKS=1.
const { chromium } = require('playwright/test');
const { spawn, execFileSync } = require('node:child_process');
const fs = require('node:fs');
const path = require('node:path');
const os = require('node:os');
const http = require('node:http');
const assert = require('node:assert/strict');
const root = fs.mkdtempSync(path.join(os.tmpdir(), 'aevora-bookshop-'));
const repo = path.resolve(__dirname, '../../..');
const out = process.env.AEVORA_QA_OUT || fs.mkdtempSync(path.join(os.tmpdir(), 'shop-shots-'));
fs.mkdirSync(out, { recursive: true });
const cwd = path.join(repo, 'backend');
const python = path.join(cwd, '.venv/bin/python');
const token = 'synthetic-shop-check-only';
const env = { ...process.env, AEVORA_ROOT: root, AEVORA_DB_PATH: path.join(root, 'data/test.db'),
  AEVORA_READING_DATA_DIR: path.join(root, 'reading'), AEVORA_API_TOKEN: token,
  AEVORA_FRONTEND_DIST: process.env.AEVORA_DIST || path.join(repo, 'frontend/dist') };
const seed = `
import os
from contextlib import closing
from app.db import connect,init_db
from app.config import get_settings
from app.services.reading_tools import execute_tool
s=get_settings()
s.ensure_dirs()
init_db(s.db_path)
with closing(connect(s.db_path)) as c:
    c.execute("INSERT INTO daily_personas(id,label,ai_persona,created_at,updated_at) VALUES('qa-shop','旅伴','测试','2026-01-01','2026-01-01')")
    c.execute("INSERT INTO daily_personas(id,label,ai_persona,created_at,updated_at) VALUES('qa-other','另一位','测试','2026-01-02','2026-01-02')")
    c.commit()
def run(name,**kw):
    return execute_tool(s,'qa-shop','reading_'+name,kw)
run('recommend_book',title='春日来信',reason='一起读吧。')
run('leave_wish',reason='想找一本写旧火车站的随笔。')
run('leave_wish',title='窗边的风景',author='旅人',edition='初版',found_via='旧书评网站',reason='这本想留到下雨的时候读。',url_hint='https://books.invalid/sample.epub')
if os.getenv('AEVORA_QA_LIVE_BOOKS')=='1':
    for work in run('bookshop')['catalog']:
        args=dict(source=work['source'],work_id=work['work_id'])
        result=run('bring_book',**args)
        assert result['status']=='created'
        assert run('bring_book',**args)['space_id']==result['space_id']
        assert run('read_range',space_id=result['space_id'],chapter_index=0)['paragraphs']
`;

async function testPage(browser, origin) {
  const ctx = await browser.newContext({ viewport: { width: 390, height: 844 },
    permissions: ['clipboard-read', 'clipboard-write'] });
  await ctx.addInitScript((value) => sessionStorage.setItem('aevora_access_token',value), token);
  const page = await ctx.newPage();
  page.setDefaultTimeout(12000);
  const errors = [];
  page.on('pageerror', (e) => errors.push(e.message));
  await page.route('https://books.invalid/**', (r) => { errors.push('fetched unverified url'); return r.abort(); });
  await page.goto(origin + '/#/reading?view=bookshop&persona=qa-shop');
  await page.getByText('想找一本写旧火车站的随笔。').waitFor();
  assert.equal(await page.locator('.shop-slip a').count(), 0);
  assert.equal(await page.locator('.shop-slip').count(), 2);
  const button = (name) => page.getByRole('button', {name, exact:true});
  const owner = page.getByRole('combobox', {name:'选择书单主人'});
  await page.locator('.shop-rec').filter({hasText:'春日来信'}).waitFor();
  await owner.selectOption('qa-other');
  await page.getByText('还没有留单。', {exact:false}).waitFor();
  assert.equal(await page.locator('.shop-rec').count(), 0);
  assert.equal(new URLSearchParams(new URL(page.url()).hash.split('?')[1]).get('persona'), 'qa-other');
  await page.reload();
  assert.equal(await owner.inputValue(), 'qa-other');
  await button('书架').click();
  await button('沿途书店').click();
  assert.equal(await owner.inputValue(), 'qa-other');
  await owner.selectOption('qa-shop');
  await button('复制网址').click();
  assert.equal(await page.evaluate(() => navigator.clipboard.readText()), 'https://books.invalid/sample.epub');
  for (const width of [390,1280]) {
    await page.setViewportSize({width, height: 844});
    assert(await page.evaluate(() => [...document.querySelectorAll('.rr-scroll,.shop-page,.shop-slip')].every(e => e.scrollWidth<=e.clientWidth+1)));
    await page.screenshot({path:path.join(out, 'bookshop-'+width+'.png')});
  }
  await page.setViewportSize({width:390,height:844});
  await page.locator('.shop-slip').filter({hasText:'窗边的风景'}).getByText('替他带回来').click();
  await page.locator('.shop-wish-echo').filter({hasText:'回应心愿：《窗边的风景》'}).waitFor();
  const pick = (name, text) => page.locator('input[type=file]').setInputFiles({name, mimeType:'application/octet-stream',buffer:Buffer.from(text)});
  await pick('broken.epub','damaged');
  await button('放到他的书架').click();
  await page.locator('.rr-modal .rr-banner.is-error').waitFor();
  await button('取消').click();
  await page.reload();
  await page.locator('.shop-slip').filter({hasText:'窗边的风景'}).getByText('替他带回来').click();
  await pick('sample.txt','车窗外是一座小站。');
  await button('放到他的书架').click();
  await page.getByText('《窗边的风景》已替旅伴带回书架').waitFor();
  const brought = page.locator('.shop-book').filter({hasText:'窗边的风景'});
  await brought.waitFor();
  assert.equal(await page.locator('.shop-slip').count(),1);
  const fulfilled = page.locator('.shop-wish-fulfilled').filter({hasText:'窗边的风景'});
  await fulfilled.waitFor();
  await fulfilled.getByText('已带回', {exact:true}).waitFor();
  await fulfilled.getByText('这本想留到下雨的时候读。').waitFor();
  await fulfilled.getByText('旧书评网站', {exact:false}).waitFor();
  assert.equal(await fulfilled.locator('a').count(), 0);
  const journey = page.locator('.shop-arrival').filter({hasText:'窗边的风景'}).locator('.shop-journey');
  await journey.locator('summary').click();
  await journey.getByText('他留下书单', {exact:false}).waitFor();
  await journey.getByText('带回书架', {exact:false}).waitFor();
  assert.equal(await journey.locator('li').count(), 2);
  await page.screenshot({path:path.join(out,'journey.png')});
  await brought.click();
  await page.locator('.rr-para').filter({hasText:'车窗外'}).first().waitFor();
  await page.goto(origin+'/#/reading?persona=qa-shop');
  await page.reload();
  await page.getByRole('tab',{name:/他的书/}).click();
  await page.getByText('来源 · 你从本地带回').waitFor();
  await page.getByRole('tab',{name:'我的书'}).click();
  await page.getByText('当前筛选下没有书籍。').waitFor();
  await page.locator('.rr-list-item').filter({hasText:'春日来信'}).getByRole('button', {name:'忽略', exact:true}).click();
  await page.locator('.rr-list-item').filter({hasText:'春日来信'}).getByText('已忽略', {exact:true}).waitFor();
  await page.getByPlaceholder('推荐书名', {exact:true}).fill('另一封信');
  await button('推荐').click();
  await page.locator('.rr-list-item').filter({hasText:'另一封信'}).getByText('你推荐给旅伴', {exact:true}).waitFor();
  execFileSync(python,['-c',`
from app.config import get_settings
from app.services.reading_tools import execute_tool
s = get_settings()
def inbox(pid):
    return [r['title'] for r in execute_tool(s,pid,'reading_bookshop',{})['recommendations']]
assert inbox('qa-shop') == ['另一封信'] and not inbox('qa-other')
`], {cwd,env});
  await button('沿途书店').click();
  await brought.waitFor();
  assert.equal(await page.locator('.shop-rec').count(), 0);
  await journey.locator('summary').click();
  assert.equal(await journey.locator('li').count(), 2);
  execFileSync(python,['-c',`
from app.config import get_settings
from app.services import reading_bookshop, reading_invitations
s = get_settings()
book, = (b for b in reading_bookshop.overview(s,'qa-shop')['recent'] if b['title']=='窗边的风景')
inv = reading_invitations.send_invitation(s,book_id=book['book_id'],persona_id='qa-shop',
    sender_kind='persona',sender_id='qa-shop',invitation_text='一起读吗？',post_to_chat=False)
reading_invitations.respond_invitation(s,inv['id'],actor_kind='user',actor_id=s.owner_id,action='accepted')
`], {cwd,env});
  await page.reload();
  await journey.locator('summary').click();
  await journey.getByText('接受共读邀请', {exact:false}).waitFor();
  assert.equal(await journey.locator('li').count(), 3);
  const opened = page.waitForResponse(r=>r.url().endsWith('/chapters/0/open') && r.request().method()==='POST' && r.ok());
  await brought.click();
  await opened;
  await page.goto(origin+'/#/reading?view=bookshop&persona=qa-shop');
  await page.reload();
  await journey.locator('summary').click();
  await journey.getByText('首次开放共读章节', {exact:false}).waitFor();
  assert.equal(await journey.locator('li').count(), 4);
  await page.screenshot({path:path.join(out,'journey-coread.png')});
  await page.locator('.shop-slip').filter({hasText:'旧火车站'}).getByText('替他带回来').click();
  await pick('sample.txt','车窗外是一座小站。');
  const refreshed = page.waitForResponse((r) => r.url().includes('/reading/bookshop?') && r.request().method() === 'GET' && r.ok());
  await button('放到他的书架').click();
  await page.getByText('已在旅伴的书架上，已关联这张心愿', {exact:false}).waitFor();
  await refreshed;
  await page.waitForFunction(() => document.querySelectorAll('.shop-slip').length === 0 && document.querySelectorAll('.shop-wish-fulfilled').length === 2);
  await page.locator('.shop-wish-fulfilled').filter({hasText:'旧火车站'}).getByRole('button', {name:/^打开《/}).click();
  await page.locator('.rr-para').filter({hasText:'车窗外'}).first().waitFor();
  await page.goto(origin+'/#/reading?view=bookshop&persona=not-a-partner');
  await page.reload();
  await page.getByText('找不到这位伙伴，请重新选择。').waitFor();
  assert.equal(await page.locator('.shop-slip').count(), 0);
  assert.deepEqual(errors,[]);
}

(async()=>{
  execFileSync(python,['-c',seed],{cwd,env});
  const server=http.createServer();
  await new Promise(resolve=>server.listen(0,'127.0.0.1',resolve));
  const port=server.address().port;
  await new Promise(resolve=>server.close(resolve));
  const origin='http://127.0.0.1:'+port;
  const api=spawn(python,['-m','uvicorn','app.main:app','--host','127.0.0.1','--port',String(port)],{cwd,env,stdio:'ignore'});
  let browser;
  try {
    for(let i=0;i<100;i++){
      if(await fetch(origin).then(r=>r.ok).catch(()=>false)) break;
      await new Promise(resolve=>setTimeout(resolve,200));
    }
    browser=await chromium.launch();
    await testPage(browser,origin);
    console.log('Bookshop mobile + desktop, URL, retry, isolation, recommendations, journey and shared opening OK');
  } finally {
    await browser?.close();
    api.kill('SIGTERM');
    if(api.exitCode===null && api.signalCode===null) await new Promise(r=>api.once('exit',r));
    fs.rmSync(root,{recursive:true,force:true});
  }
})().catch(e=>{console.error(e);process.exitCode=1;});
