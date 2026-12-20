// Real hook; delayed synthetic responses exercise imperative navigation races.
const {chromium, expect}=require('playwright/test');
const {build}=require('esbuild');
const http=require('node:http'),path=require('node:path'),assert=require('node:assert/strict');
(async()=>{
 const compiled=await build({stdin:{resolveDir:path.resolve(__dirname,'../..'),loader:'tsx',contents:`
  import React,{useState} from 'react';import {createRoot} from 'react-dom/client';
  import {useDailyHistory} from './src/ui/useDailyHistory';
  function App(){const [cid,setCid]=useState('c');const history=useDailyHistory(cid);
   window.historyActions={load:history.load,refresh:()=>history.refresh(cid),switch:setCid};
   return <div data-loading={history.loading}>{history.messages.map(m=><p key={m.id}>{m.content}</p>)}</div>;}
  createRoot(document.getElementById('root')).render(<App/>);
 `},bundle:true,write:false,jsx:'automatic',format:'iife'});
 const server=http.createServer((req,res)=>{res.setHeader('Content-Type',req.url==='/app.js'?'text/javascript':'text/html');res.end(req.url==='/app.js'?compiled.outputFiles[0].contents:'<div id="root"></div><script src="/app.js"></script>');});
 let browser;
 try{
  await new Promise(resolve=>server.listen(0,'127.0.0.1',resolve));
  browser=await chromium.launch({headless:true,args:['--no-sandbox']});const page=await browser.newPage();
  const delayed=[];
  const reply=(route,id)=>route.fulfill({json:{messages:[{id:id.startsWith('latest-')?'saved':id,content:id,role:'user'}],has_older:true,has_newer:id==='around'}});
  let latestCount=0,delayLatest=false;
  await page.route('**/api/daily/conversations/*/messages?**',async route=>{
   const url=new URL(route.request().url());
   if(url.searchParams.has('before')){delayed.push(()=>reply(route,'old'));return;}
   if(url.searchParams.has('around')){await reply(route,'around');return;}
   const id='latest-'+(++latestCount);
   if(delayLatest){delayLatest=false;delayed.push(()=>reply(route,id));return;}
   await reply(route,id);
  });
  await page.goto('http://127.0.0.1:'+server.address().port);
  await expect.poll(()=>page.evaluate(()=>!!window.historyActions)).toBe(true);
  await page.evaluate(()=>window.historyActions.load('around','target'));
  await expect(page.locator('p')).toHaveText(['around']);
  await page.evaluate(()=>{void window.historyActions.load('older');});
  await expect.poll(()=>delayed.length).toBe(1);
  // The send path calls latest imperatively while history navigation is busy.
  await page.evaluate(()=>window.historyActions.load('latest'));
  await expect(page.locator('p')).toHaveText(['latest-1']);
  await delayed.shift()();
  await expect(page.locator('[data-loading]')).toHaveAttribute('data-loading','false');
  await expect(page.locator('p')).toHaveText(['latest-1']);
  delayLatest=true;
  await page.evaluate(()=>{void window.historyActions.refresh();});
  await expect.poll(()=>delayed.length).toBe(1);
  await page.evaluate(()=>window.historyActions.refresh());
  await expect(page.locator('p')).toHaveText(['latest-3']);
  await delayed.shift()();
  await page.waitForTimeout(30);
  assert(!(await page.locator('p').allTextContents()).includes('latest-2'),'old refresh must not replace the terminal refresh');
  await page.evaluate(()=>{void window.historyActions.load('older');});
  await expect.poll(()=>delayed.length).toBe(1);
  await page.evaluate(()=>window.historyActions.switch('other'));
  await expect(page.locator('p')).toHaveCount(0);
  await delayed.shift()();
  await page.waitForTimeout(30);await expect(page.locator('p')).toHaveCount(0);
  console.log('历史异步竞态 3 组通过：发送切回最新、终态刷新优先、切会话隔离。');
 }finally{await browser?.close();server.closeAllConnections();await new Promise(resolve=>server.close(resolve));}
})().catch(error=>{console.error(error);process.exitCode=1;});
