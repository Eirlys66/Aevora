// Frontend-only audit. Synthetic HTTP API; never loads production data or credentials.
const { chromium, expect } = require('playwright/test');
const assert = require('node:assert/strict');
const http = require('node:http'), fs = require('node:fs'), path = require('node:path');
const OUT = process.env.AEVORA_QA_OUT || '/tmp/aevora-history-qa', DIST = process.env.AEVORA_QA_DIST || path.resolve(__dirname, '../../dist');
fs.mkdirSync(OUT,{recursive:true});
let mode = 'short', requests = [], live = null, emitted = 0;
let historyCount=2002, failBefore=false, beforeDelay=0;
const iso = '2026-12-09T10:00:00Z';
const persona = { id:'audit-persona',label:'鸯青',ai_persona:'',user_persona:'',ai_persona_sections:{},user_persona_sections:{},ai_persona_resident:{},user_persona_resident:{},system_prompt:'',prompt_enabled:true,status:'active',created_at:iso,updated_at:iso };
const conv = id => ({id,persona_id:persona.id,title:id==='c2'?'短会话':'长会话',retain_count:40,distill_mode:'retain',distill_idle_minutes:20,distill_idle_min_messages:10,created_at:iso,updated_at:iso});
const bodyText = '傍晚的列车沿着河岸前行，窗外是安静的山和树。我们慢慢聊起今天遇到的事情，也回看先前留下的记忆。';
function messages(cid) {
 const count=cid==='c2'?20:mode==='short'?40:historyCount;
 return Array.from({length:count},(_,i)=>({id:cid+'-m'+i,conversation_id:cid,turn_id:cid+'-t'+Math.floor(i/2),role:i%2?'assistant':'user',content:i%2?`### 一起走过的地方 ${i}\n\n${bodyText.repeat(3)}\n\n- **记忆**：${bodyText}\n- 旅途：${bodyText}\n\n> ${bodyText}`:bodyText.repeat(2),created_at:iso,assets:i%40===0?[{asset_id:'img-'+i,kind:'image',original_filename:'合成图片.svg',size_bytes:500}]:[]}));
}
function status(){return {mode:'retain',retain_count:40,effective_retain:40,idle_minutes:20,idle_min_messages:10,idle_anchor_at:null,idle_seconds:0,idle_eligible:false,idle_reason:'below_min_messages',auto_paused:false,auto_error:null,pending_messages:40,pending_chars:2000,undistilled_messages:40,undistilled_completed_messages:40,triggered:false,latest_batch:null,idle_scheduler_enabled:true,context_capacity:{configured:true,estimated_tokens:42000,work_tokens:100000,hard_input_tokens:300000,display_limit:100000,input_limit:84000,stale_after_distillation:false,count_triggered:false,count_threshold:150,notice_ratio:.5,block_ratio:.85}};}
function initialStream(){return {turn_id:'live-turn',conversation_id:'c1',attempt_id:'live-attempt',turn_status:'running',state:'generating',seq:0,min_seq:0,display_mode:'streaming',stop_reason:null,segments:[{model_request_id:'r1',text:'',phase:'generating'}],tools:[],retained:true,cancel_requested:false,user_message_id:'live-user',assistant_message_id:null,error:null};}
const server=http.createServer((req,res)=>{
 const url=new URL(req.url,'http://localhost'), ep=url.pathname;
 if(ep.startsWith('/api/')){
  requests.push({path:ep,query:url.search,time:Date.now()});
  if(ep.endsWith('/stream')){
   res.writeHead(200,{'Content-Type':'text/event-stream','Cache-Control':'no-cache'});
   let seq=live.seq;
   const timer=setInterval(()=>{
    if(res.destroyed){clearInterval(timer);return;}
    const text=seq%12===0?'\n\n**窗边的旅途**\n\n':bodyText.slice(0,12);
    live={...live,seq:++seq,segments:[{...live.segments[0],text:live.segments[0].text+text}]};emitted++;
    res.write(`event: event\ndata: ${JSON.stringify({turn_id:live.turn_id,attempt_id:live.attempt_id,seq,type:'text_delta',model_request_id:'r1',payload:{text}})}\n\n`);
    if(seq>=160){clearInterval(timer);res.end();}
   },30);
   req.on('close',()=>clearInterval(timer));return;
  }
  if(ep.includes('/assets/')){res.writeHead(200,{'Content-Type':'image/svg+xml'});res.end('<svg xmlns="http://www.w3.org/2000/svg" width="400" height="240"><rect width="400" height="240" fill="#c8c0d8"/></svg>');return;}
  let value;
  if(ep==='/api/access')value={token_required:false};
  else if(ep==='/api/daily/personas')value={personas:[persona]};
  else if(ep==='/api/daily/home-cards')value={bindings:{soren:persona.id,astar:null}};
  else if(ep.endsWith('/conversations')&&!ep.includes('/starcore/'))value={conversations:[conv('c1'),conv('c2')]};
  else if(ep.endsWith('/emotion-cards/unattached'))value={cards:[],count:0};
  else if(ep.endsWith('/messages')) {
   if(url.searchParams.has('before') && failBefore) {
    failBefore=false;res.writeHead(503,{'Content-Type':'application/json'});res.end(JSON.stringify({error:{code:'synthetic_failure',message:'历史暂时不可用，请重试'}}));return;
   }
   const all=messages(ep.split('/')[4]), limit=Number(url.searchParams.get('limit')||500);
   let start=Math.max(0,all.length-limit), end=all.length;
   const locate=key=>all.findIndex(m=>m.id===url.searchParams.get(key));
   if(url.searchParams.has('before')) {end=locate('before');start=Math.max(0,end-limit);}
   if(url.searchParams.has('after')) {start=locate('after')+1;end=Math.min(all.length,start+limit);}
   if(url.searchParams.has('around')) {start=Math.max(0,locate('around')-Math.floor(limit/2));end=Math.min(all.length,start+limit);}
   value={messages:all.slice(start,end),has_older:start>0,has_newer:end<all.length};
   if(url.searchParams.has('before') && beforeDelay){const body=JSON.stringify(value);setTimeout(()=>{res.writeHead(200,{'Content-Type':'application/json'});res.end(body);},beforeDelay);return;}
  }
  else if(ep.endsWith('/context-notice'))value={notice:null};
  else if(ep.endsWith('/events')){
   const after=Number(url.searchParams.get('after')||0), all=mode==='short'?[]:Array.from({length:1201},(_,i)=>({seq:i+1,type:'daily.audit.synthetic',created_at:iso,payload:{}}));
   const items=all.filter(e=>e.seq>after).slice(0,500);value={events:items,next_cursor:items.at(-1)?.seq||after,has_more:after+items.length<all.length};
  }
  else if(ep.endsWith('/distillations/latest'))value=status();
  else if(ep.endsWith('/tool-status'))value={approvals:[],pending_count:0,server_time:iso};
  else if(ep.endsWith('/turns/current'))value={stream:mode==='stream'?live:null};
  else if(ep.endsWith('/status'))value=live;
  else if(ep.includes('/starcore/')&&ep.endsWith('/seen'))value={ok:true};
  else if(ep.endsWith('/recall'))value={state:'empty',items:[]};
  else if(ep==='/api/starcore/counts')value={reply:{unread:0},action:{total:0},recovered:{total:0}};
  else {res.writeHead(404,{'Content-Type':'application/json'});res.end(JSON.stringify({error:{code:'audit_unexpected',message:ep}}));return;}
  res.writeHead(200,{'Content-Type':'application/json'});res.end(JSON.stringify(value));return;
 }
 const file=path.resolve(DIST,'.'+(ep==='/'?'/index.html':ep));
 if(!file.startsWith(DIST+'/')||!fs.existsSync(file)||fs.statSync(file).isDirectory()){res.writeHead(404);res.end();return;}
 const mime={'.html':'text/html','.js':'text/javascript','.css':'text/css','.webp':'image/webp','.svg':'image/svg+xml','.ttf':'font/ttf','.woff2':'font/woff2'};
 res.writeHead(200,{'Content-Type':mime[path.extname(file)]||'application/octet-stream'});fs.createReadStream(file).pipe(res);
});
async function measure(page){return page.evaluate(()=>{
 const b=s=>{const e=document.querySelector(s),r=e?.getBoundingClientRect();return r?{x:r.x,y:r.y,width:r.width,height:r.height}:null;};
 const el=document.querySelector('.daily-messages');
 return {viewport:{width:innerWidth,height:innerHeight,visualHeight:visualViewport?.height},dom:document.querySelectorAll('*').length,messageCount:document.querySelectorAll('.daily-message:not(.daily-stream)').length,memoryBars:document.querySelectorAll('.chat-memory').length,header:b('.daily-chat-head'),memory:b('.chat-memory'),composer:b('.daily-composer'),messages:b('.daily-messages'),scrollTop:el?.scrollTop,scrollHeight:el?.scrollHeight,scrollCalls:window.__scrollCalls,longTasks:window.__longTasks,overflow:document.documentElement.scrollWidth-innerWidth};
 });}
(async()=>{
 await new Promise(resolve=>server.listen(0,'127.0.0.1',resolve));
 const base='http://127.0.0.1:'+server.address().port;
 let browser;
 const errors=[], report={environment:'Chromium 390x844, synthetic HTTP API, no CPU throttle',checks:[]};
 try {
  browser=await chromium.launch({headless:true,args:['--no-sandbox']});
  const context=await browser.newContext({viewport:{width:390,height:844},isMobile:true,hasTouch:true,reducedMotion:'reduce'});
  const page=await context.newPage();page.on('pageerror',e=>errors.push(e.message));
  await page.addInitScript(()=>{window.__scrollCalls=0;const original=Element.prototype.scrollIntoView;Element.prototype.scrollIntoView=function(...args){window.__scrollCalls++;return original.apply(this,args);};});
  mode='long';
  await page.goto(base+'/#/daily/'+persona.id);
  await expect(page.locator('.daily-message:not(.daily-stream)')).toHaveCount(60);
  await expect(page.locator('#msg-c1-m2001')).toBeAttached();
  report.initial=await measure(page);
  assert(report.initial.dom<2000,'initial history DOM must be bounded');
  assert(report.initial.header.height<=60);
  assert(report.initial.memory.height<=42);
  report.checks.push('2002 条历史首次仅挂载最近 60 条，手机顶部不超过 102px');
  await page.locator('.daily-messages').evaluate(e=>e.scrollTop=0);
  await page.waitForTimeout(100);
  const topBefore=await page.locator('#msg-c1-m1942').evaluate(e=>e.getBoundingClientRect().top);
  await page.getByRole('button',{name:'加载更早消息',exact:true}).click();
  await expect(page.locator('.daily-message:not(.daily-stream)')).toHaveCount(120);
  const topAfter=await page.locator('#msg-c1-m1942').evaluate(e=>e.getBoundingClientRect().top);
  assert(Math.abs(topAfter-topBefore)<3,`history anchor moved ${topAfter-topBefore}px`);
  assert.equal(await page.locator('[id^="msg-"]').evaluateAll(nodes=>new Set(nodes.map(n=>n.id)).size),120);
  report.checks.push('向前翻页无重复，原来阅读位置保持不变');
  historyCount=2202;
  await page.waitForTimeout(31000);
  const eventReads=requests.filter(r=>r.path.endsWith('/events'));
  assert.equal(eventReads.length,0,'chat must not download diagnostic event history');
  assert(requests.some(r=>r.path.endsWith('/context-notice')));
  await expect(page.locator('.daily-message:not(.daily-stream)')).toHaveCount(320);
  const merged=await page.locator('[id^="msg-c1-"]').evaluateAll(nodes=>nodes.map(node=>Number(node.id.split('-m')[1])));
  assert.deepEqual(merged,Array.from({length:320},(_,i)=>i+1882));
  report.checks.push('定时刷新仅读容量提醒，跨过多页的新消息连续接齐，保留已加载历史');
  const priorReads=requests.filter(r=>r.path.endsWith('/messages')).length;
  await page.evaluate(()=>{Object.defineProperty(document,'hidden',{value:true,configurable:true});document.dispatchEvent(new Event('visibilitychange'));});
  await page.waitForTimeout(100);
  assert.equal(requests.filter(r=>r.path.endsWith('/messages')).length,priorReads);
  await page.evaluate(()=>{Object.defineProperty(document,'hidden',{value:false,configurable:true});document.dispatchEvent(new Event('visibilitychange'));});
  await expect.poll(()=>requests.filter(r=>r.path.endsWith('/messages')).length).toBeGreaterThan(priorReads);
  report.checks.push('后台可见性事件不刷新，回到前台立即补读');

  await page.getByRole('button',{name:'打开会话列表',exact:true}).click();
  await page.locator('.chat-conversation').filter({hasText:'短会话'}).click();
  await expect(page.locator('.daily-message:not(.daily-stream)')).toHaveCount(20);
  await expect(page.locator('#msg-c2-m19')).toBeAttached();
  assert.equal(await page.locator('[id^="msg-c1-"]').count(),0);
  report.checks.push('切换会话重置窗口，旧消息与分页标记不串入');
  await page.goto(base+'/#/daily/'+persona.id+'?conversation=c1&message=c1-m40');
  await expect(page.locator('#msg-c1-m40')).toBeAttached();
  await expect(page.getByRole('button',{name:'回到最新',exact:true})).toBeAttached();
  await page.getByRole('button',{name:'加载后续消息',exact:true}).click();
  await expect(page.locator('.daily-message:not(.daily-stream)')).toHaveCount(120);
  await page.getByRole('button',{name:'回到最新',exact:true}).click();
  await expect(page.locator('#msg-c1-m2201')).toBeAttached();
  await expect(page.locator('.daily-message:not(.daily-stream)')).toHaveCount(60);
  report.checks.push('可直接跳到 500 条以外的旧消息，向后翻页并回到最新');
  await page.screenshot({path:path.join(OUT,'mobile-history.png')});
  failBefore=true;
  await page.getByRole('button',{name:'加载更早消息',exact:true}).click();
  await expect(page.getByRole('button',{name:'加载更早消息',exact:true})).toBeEnabled();
  assert.equal(await page.locator('.daily-message:not(.daily-stream)').count(),60);
  await page.getByRole('button',{name:'加载更早消息',exact:true}).click();
  await expect(page.locator('.daily-message:not(.daily-stream)')).toHaveCount(120);
  beforeDelay=350;
  await page.getByRole('button',{name:'加载更早消息',exact:true}).click();
  await page.getByRole('button',{name:'打开会话列表',exact:true}).click();
  await page.locator('.chat-conversation').filter({hasText:'短会话'}).click();
  await expect(page.locator('#msg-c2-m19')).toBeAttached();
  await page.waitForTimeout(450);
  assert.equal(await page.locator('.daily-message:not(.daily-stream)').count(),20);
  assert.equal(await page.locator('[id^="msg-c1-"]').count(),0);
  beforeDelay=0;
  report.checks.push('翻页失败保留列表且可重试；切换后迟到的旧页不能覆盖新会话');

  mode='stream';live=initialStream();emitted=0;
  await page.goto(base+'/#/daily/'+persona.id);
  await expect(page.getByRole('button',{name:'停止',exact:true})).toBeVisible();
  // Hash navigation preserves earlier scroll instrumentation. Compare matching windows.
  const streamStart={...await measure(page),eventsEmitted:emitted};
  await page.waitForTimeout(1800);
  const streamEnd=await measure(page);
  report.streaming={...streamEnd,totalScrollCalls:streamEnd.scrollCalls,
    eventsEmitted:emitted-streamStart.eventsEmitted,
    scrollCalls:streamEnd.scrollCalls-streamStart.scrollCalls};
  assert(report.streaming.scrollCalls<report.streaming.eventsEmitted*.85,'text deltas should share display updates');
  assert(report.streaming.composer.height<=54,'streaming must not add an extra button row');
  // UI-R01：滚动位置已经变化，但浏览器尚未把 scroll 通知交给 React。
  const deferred=await page.locator('.daily-messages').evaluate(e=>{
    const delay=event=>{if(event.target===e)event.stopPropagation();};
    window.addEventListener('scroll',delay,true);
    window.releaseScroll=()=>{
      window.removeEventListener('scroll',delay,true);
      e.dispatchEvent(new Event('scroll'));
    };
    e.scrollTop=e.scrollHeight/2;
    return {top:e.scrollTop,calls:window.__scrollCalls,text:e.querySelector('.daily-stream').textContent};
  });
  await expect.poll(()=>page.locator('.daily-stream').textContent()).not.toBe(deferred.text);
  await page.evaluate(()=>window.releaseScroll());
  const held=await measure(page);
  assert.equal(held.scrollTop,deferred.top,'stream must respect an upward scroll before its notification');
  assert.equal(held.scrollCalls,deferred.calls);
  await page.locator('.daily-messages').evaluate(e=>e.scrollTop=e.scrollHeight);
  await expect.poll(()=>page.evaluate(()=>window.__scrollCalls)).toBeGreaterThan(held.scrollCalls);
  await page.locator('.daily-messages').evaluate(e=>e.scrollTop=e.scrollHeight/2);
  await page.waitForTimeout(100);const before=await measure(page);
  await page.waitForTimeout(800);const after=await measure(page);
  assert.equal(after.scrollTop,before.scrollTop,'stream must not pull history reading to bottom');
  assert.equal(after.scrollCalls,before.scrollCalls);
  report.checks.push('文字合帧减少滚动更新；流式时手动翻历史不被拉回底部；输入区高度固定');
  await page.screenshot({path:path.join(OUT,'mobile-streaming.png')});
  report.errors=errors;assert.deepEqual(errors,[]);
  fs.writeFileSync(path.join(OUT,'result.json'),JSON.stringify(report,null,2));
  console.log(`聊天历史浏览器检查 ${report.checks.length} 组通过；无页面异常。证据：${OUT}`);
 } finally {
  await browser?.close();server.closeAllConnections();await new Promise(resolve=>server.close(resolve));
 }
})().catch(error=>{console.error(error);process.exitCode=1;});
