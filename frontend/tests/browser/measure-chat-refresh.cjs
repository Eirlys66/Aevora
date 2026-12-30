// Same production build, fixture and browser setup for before/after measurements.
const {chromium,expect}=require('playwright/test');
const fs=require('node:fs'),path=require('node:path'),assert=require('node:assert/strict');
const {createFixture}=require('./chat-refresh-fixture.cjs');
const out=process.env.AEVORA_QA_OUT,dist=path.resolve(process.env.AEVORA_QA_DIST||'');
if(!out||!process.env.AEVORA_QA_DIST)throw Error('Explicit isolated output and dist are required');
fs.mkdirSync(out,{recursive:true});
function instrument(){
 window.measurement={requests:[],commits:0,lists:0,rows:0,approvals:0,longTasks:[]};
 const m=window.measurement;
 new PerformanceObserver(entries=>m.longTasks.push(...entries.getEntries().map(e=>({start:e.startTime,duration:e.duration})))).observe({entryTypes:['longtask']});
 const native=window.fetch;window.fetch=async function(...args){const start=performance.now(),response=await native.apply(this,args);
  const record={url:String(args[0]),start,headers:performance.now()-start,status:response.status,fixtureWait:Number(response.headers.get('X-Fixture-Wait-Ms')||0)};
  m.requests.push(record);if(!record.url.endsWith('/stream'))response.clone().text().then(body=>{record.bytes=new TextEncoder().encode(body).length;record.total=performance.now()-start;}).catch(error=>{if(error.name!=="AbortError")throw error;record.aborted=true;});return response;};
 let previous=new WeakSet();
 window.__REACT_DEVTOOLS_GLOBAL_HOOK__={supportsFiber:true,inject:()=>1,onCommitFiberUnmount(){},onCommitFiberRoot(_id,root){
  const next=new WeakSet();m.commits++;function visit(f){if(!f)return;next.add(f);const p=f.memoizedProps||{};
   if(!previous.has(f)&&(f.flags&1)&&typeof f.type!=='string'){
    if(Array.isArray(p.messages)&&'hiddenMessageId' in p)m.lists++;
    if(p.message?.id&&'avatarName' in p)m.rows++;
    if('conversationId' in p&&'onResume' in p)m.approvals++;
   }visit(f.child);visit(f.sibling);}visit(root.current);previous=next;
 }};
}
const snap=page=>page.evaluate(()=>structuredClone(window.measurement));
function diff(a,b){return {commits:b.commits-a.commits,lists:b.lists-a.lists,rows:b.rows-a.rows,approvals:b.approvals-a.approvals,longTasks:b.longTasks.slice(a.longTasks.length),requests:b.requests.slice(a.requests.length)};}
async function switchTo(page,title){await page.getByRole('button',{name:'打开会话列表',exact:true}).click();await page.locator('.chat-conversation').filter({hasText:title}).click();}
async function visible(page,cid){await expect(page.locator('#msg-'+cid+'-m'+(cid==='long'?2001:19))).toBeVisible();}
(async()=>{
 let browser;const fixture=createFixture(dist),samples=[],idle=[],errors=[];
 try{
  const base=await fixture.start();browser=await chromium.launch({headless:true,args:['--no-sandbox']});
  for(const width of [1440,390])for(const cid of ['short','long'])for(let run=0;run<3;run++){
   const ctx=await browser.newContext({viewport:{width,height:844},isMobile:width===390,hasTouch:width===390,reducedMotion:'reduce'});
   await ctx.addInitScript(instrument);const page=await ctx.newPage();page.on('pageerror',e=>errors.push(e.message));
   const start=Date.now();await page.goto(base+'/#/daily/p?conversation='+cid);await visible(page,cid);const first=Date.now()-start;
   const input=page.getByRole('textbox',{name:'消息内容'});await expect(input).toBeEnabled();await input.fill('合成可输入探针');const editable=Date.now()-start;
   await expect(page.getByRole('button',{name:'发送',exact:true})).toBeEnabled();const sendable=Date.now()-start;
   await page.waitForTimeout(250);const cold=await snap(page);
   const target=cid==='long'?'short':'long',title=target==='long'?'长会话':'短会话';
   let at=Date.now();await switchTo(page,title);await visible(page,target);const switchOut=Date.now()-at;
   at=Date.now();await switchTo(page,cid==='long'?'长会话':'短会话');await visible(page,cid);const switchBack=Date.now()-at;
   await page.waitForTimeout(200);const beforeHidden=await snap(page);
   await page.evaluate(()=>{Object.defineProperty(document,'hidden',{configurable:true,value:true});Object.defineProperty(document,'visibilityState',{configurable:true,value:'hidden'});document.dispatchEvent(new Event('visibilitychange'));});
   await page.waitForTimeout(2200);const whileHidden=await snap(page);
   at=Date.now();await page.evaluate(()=>{Object.defineProperty(document,'hidden',{configurable:true,value:false});Object.defineProperty(document,'visibilityState',{configurable:true,value:'visible'});document.dispatchEvent(new Event('visibilitychange'));});
   await page.waitForTimeout(150);const returned=await snap(page);
   let stream=null;
   if(cid==='long'){
    fixture.beginStream();await page.reload();await expect(page.getByRole('button',{name:'停止',exact:true})).toBeVisible();
    const before=await snap(page);const timer=setInterval(()=>fixture.delta('一段合成回复。'),20);
    at=Date.now();await input.pressSequentially('流式过程中编辑新草稿'.repeat(4),{delay:8});const typing=Date.now()-at;
    await page.locator('.daily-messages').evaluate(e=>e.scrollTop=0);await page.getByRole('button',{name:'加载更早消息',exact:true}).click();
    await expect(page.locator('.daily-message:not(.daily-stream)')).toHaveCount(120);
    const scroll=await page.locator('.daily-messages').evaluate(e=>e.scrollTop);await page.waitForTimeout(180);clearInterval(timer);
    assert.equal(await page.locator('.daily-messages').evaluate(e=>e.scrollTop),scroll);
    stream={typingMs:typing,historyCount:120,...diff(before,await snap(page))};fixture.state.live=null;for(const r of fixture.state.streams)r.end();
   }
   samples.push({width,cid,run,cold:{firstMs:first,editableMs:editable,sendableMs:sendable,...cold},switchOutMs:switchOut,switchBackMs:switchBack,hidden:diff(beforeHidden,whileHidden),returned:diff(whileHidden,returned),stream});
   await ctx.close();
  }
  // Six independent foreground sessions: 3 per viewport. Counts are isolated;
  // idle CPU timings are shared-host diagnostics, not a phone frame-rate claim.
  await Promise.all([1440,390].flatMap(width=>[0,1,2].map(async run=>{
   const ctx=await browser.newContext({viewport:{width,height:844},reducedMotion:'reduce'});await ctx.addInitScript(instrument);
   const page=await ctx.newPage();page.on('pageerror',e=>errors.push(e.message));await page.goto(base+'/#/daily/p?conversation=short');await visible(page,'short');await page.waitForTimeout(300);
   const before=await snap(page);await page.waitForTimeout(60050);const after=await snap(page);idle.push({width,run,durationMs:60050,...diff(before,after)});await ctx.close();
  })));
  assert.deepEqual(errors,[]);const result={environment:{viewportHeights:844,widths:[1440,390],api:'synthetic, fixed 20ms server wait; local network',renderCounts:'React DevTools commit fibers with PerformedWork flag; message list/row props',visibility:'simulated hidden/visible event; not OS background throttling',idle:'six contexts concurrently, 3 per viewport; same setup before and after',models:'none'},samples,idle,errors};
  fs.writeFileSync(path.join(out,'measurements.json'),JSON.stringify(result,null,2));
  console.log(JSON.stringify({samples:samples.length,idleSamples:idle.length,errors}));
 }finally{await browser?.close();await fixture.close();}
})().catch(e=>{console.error(e);process.exitCode=1;});
