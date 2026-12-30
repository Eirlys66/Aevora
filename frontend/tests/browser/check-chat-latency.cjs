// Real built UI; deliberately stalled synthetic HTTP responses, no real data/models.
const {chromium,expect}=require('playwright/test');
const http=require('node:http'),fs=require('node:fs'),path=require('node:path'),assert=require('node:assert/strict');
const DIST=process.env.AEVORA_QA_DIST||path.resolve(__dirname,'../../dist');
const OUT=process.env.AEVORA_QA_OUT||'/tmp/aevora-chat-latency';fs.mkdirSync(OUT,{recursive:true});
const iso='2026-12-12T00:00:00Z';
let reads=[],held=[],hold=false,stream=null,streamResponse=null,seq=0,sendCount=0,failStart=false,streamConnections=0;
const persona={id:'p',label:'测试人格',ai_persona:'',user_persona:'',prompt_enabled:true,status:'active',created_at:iso,updated_at:iso};
const conv={id:'c',persona_id:'p',title:'性能验收',retain_count:100,distill_mode:'retain',created_at:iso,updated_at:iso};
let messages=[{id:'old',conversation_id:'c',turn_id:'old-turn',role:'assistant',content:'已有聊天',created_at:iso,assets:[]}];
const status={mode:'retain',retain_count:100,effective_retain:100,auto_paused:false,pending_messages:2,triggered:false,latest_batch:null,context_capacity:{configured:false}};
function json(res,value){res.writeHead(200,{'Content-Type':'application/json'});res.end(JSON.stringify(value));}
function event(type,payload){streamResponse.write(`event: event\ndata: ${JSON.stringify({turn_id:stream.turn_id,attempt_id:stream.attempt_id,seq:++seq,type,payload})}\n\n`);}
function finish(failed=false){
 stream={...stream,state:failed?'failed':'completed',turn_status:failed?'failed':'completed',seq:seq+1,
  assistant_message_id:failed?null:'answer-'+sendCount,error:failed?{code:'model_provider_failed',message:'合成模型失败',detail:{}}:null};
 if(!failed)messages.push({id:stream.assistant_message_id,conversation_id:'c',turn_id:stream.turn_id,role:'assistant',content:'合成回复完成',created_at:iso,assets:[]});
 // Use a protocol snapshot to cover both terminal variants.
 streamResponse.write(`event: snapshot\ndata: ${JSON.stringify(stream)}\n\n`);streamResponse.end();streamResponse=null;
}
const server=http.createServer(async(req,res)=>{
 const u=new URL(req.url,'http://localhost'),ep=u.pathname;
 if(ep.startsWith('/api/')){
  reads.push(ep);let value={};
  if(ep.endsWith('/turns/start')){
   req.setEncoding('utf8');
   let raw='';for await(const chunk of req)raw+=chunk;const body=JSON.parse(raw);sendCount++;
   if(failStart){res.writeHead(503,{'Content-Type':'application/json'});res.end(JSON.stringify({error:{code:'unavailable',message:'合成发送失败'}}));return;}
   stream={turn_id:'t'+sendCount,attempt_id:'a'+sendCount,conversation_id:'c',state:'generating',turn_status:'pending',seq:0,min_seq:0,display_mode:'streaming',stop_reason:null,segments:[],tools:[],retained:true,cancel_requested:false,user_message_id:'u'+sendCount,assistant_message_id:null,error:null};seq=0;
   messages.push({id:stream.user_message_id,conversation_id:'c',turn_id:stream.turn_id,role:'user',content:body.content,created_at:iso,assets:[]});
   value=stream;
  }else if(ep.endsWith('/stream')){streamConnections++;streamResponse=res;res.writeHead(200,{'Content-Type':'text/event-stream'});res.write(': connected\n\n');return;}
  else if(ep==='/api/access')value={token_required:false};
  else if(ep==='/api/daily/home-cards')value={bindings:{soren:'p',astar:null}};
  else if(ep==='/api/daily/personas')value={personas:[persona]};
  else if(ep==='/api/daily/personas/p/conversations')value={conversations:[conv]};
  else if(ep==='/api/daily/personas/p/home-card')value={card:null};
  else if(ep.endsWith('/messages'))value={messages:[...messages],has_older:false,has_newer:false};
  else if(ep.endsWith('/context-notice'))value={notice:null};
  else if(ep.endsWith('/distillations/latest'))value=status;
  else if(ep.endsWith('/turns/current'))value={stream:stream&&stream.state==='generating'?stream:null};
  else if(ep.endsWith('/status')||ep.endsWith('/turns/lookup'))value=stream;
  else if(ep.endsWith('/tool-status'))value={approvals:[],pending_count:0,server_time:iso};
  else if(ep.endsWith('/emotion-cards/unattached'))value={cards:[],count:0};
  else if(ep==='/api/starcore/counts')value={reply:{unread:0},action:{total:0},recovered:{total:0}};
  else if(ep.endsWith('/events')){throw new Error('chat fetched unbounded events');}
  else if(ep.includes('/recall'))value={state:'empty',items:[]};
  if(hold&&(ep.endsWith('/messages')||ep.endsWith('/context-notice')||ep.endsWith('/distillations/latest'))){held.push(()=>json(res,value));return;}
  json(res,value);return;
 }
 const file=path.join(DIST,ep==='/'?'index.html':decodeURIComponent(ep));
 if(!file.startsWith(DIST)||!fs.existsSync(file)){res.writeHead(404);res.end();return;}
 res.setHeader('Content-Type',file.endsWith('.js')?'text/javascript':file.endsWith('.css')?'text/css':file.endsWith('.html')?'text/html':'application/octet-stream');res.end(fs.readFileSync(file));
});
(async()=>{
 let browser;const checks=[],errors=[];
 try{
  await new Promise(r=>server.listen(0,'127.0.0.1',r));browser=await chromium.launch({headless:true,args:['--no-sandbox']});
  const page=await browser.newPage({viewport:{width:390,height:844},isMobile:true,hasTouch:true});page.on('pageerror',e=>errors.push(e.message));
  await page.goto('http://127.0.0.1:'+server.address().port+'/#/daily/p');
  const input=page.getByRole('textbox',{name:'消息内容'}),send=page.getByRole('button',{name:'发送',exact:true});
  await expect(page.getByText('已有聊天',{exact:true})).toBeVisible();await expect(send).toBeVisible();
  assert(!reads.some(p=>p.endsWith('/events')));checks.push('首屏不请求完整诊断事件');
  await input.fill('第一条消息');await send.click();await expect.poll(()=>!!streamResponse).toBe(true);
  await expect(input).toHaveValue('');await expect(input).toBeEnabled();await input.fill('下一条草稿');
  await input.press('Control+Enter');assert.equal(sendCount,1);checks.push('回复中可编辑，不能重复发送');
  event('text_delta',{model_request_id:'r',text:'合成回复完成',phase:'generating'});
  hold=true;finish();
  await expect(send).toBeVisible({timeout:2500});await expect(send).toBeEnabled();await expect(input).toHaveValue('下一条草稿');
  assert(held.length>0);checks.push('历史与辅助接口未返回时已可继续发送，新草稿不丢失');
  await send.click();await expect.poll(()=>sendCount).toBe(2);await expect.poll(()=>!!streamResponse).toBe(true);
  await input.fill('第三条草稿');hold=false;held.splice(0).forEach(release=>release());
  await expect(page.getByRole('button',{name:'停止',exact:true})).toBeVisible();
  finish(true);await expect(send).toBeVisible();await expect(input).toHaveValue('第三条草稿');
  checks.push('旧刷新晚到不解锁新回合，失败不覆盖新草稿');
  // No new draft: restore failed content so the original idempotency retry remains available.
  await input.fill('需要恢复的消息');await send.click();await expect.poll(()=>!!streamResponse).toBe(true);finish(true);
  await expect(send).toBeVisible();await expect(input).toHaveValue('需要恢复的消息');checks.push('没有新编辑时失败仍恢复原草稿');
  // Model completion after reload cannot wipe the next draft already persisted in session storage.
  await input.fill('重载期间的消息');await send.click();await expect.poll(()=>!!streamResponse).toBe(true);
  await input.fill('刷新后继续写');await page.waitForTimeout(400);finish();await expect(send).toBeVisible();
  await page.reload();await expect(input).toHaveValue('刷新后继续写');checks.push('新草稿持久化且刷新页面后仍保留');
  await input.fill('重连中的原消息');await send.click();await expect.poll(()=>!!streamResponse).toBe(true);
  await input.fill('重连后保留的新草稿');await page.waitForTimeout(400);
  const connectionsBefore=streamConnections;await page.reload();
  await expect.poll(()=>streamConnections).toBeGreaterThan(connectionsBefore);
  await expect(input).toHaveValue('重连后保留的新草稿');finish();
  await expect(send).toBeVisible();await expect(input).toHaveValue('重连后保留的新草稿');
  checks.push('进行中刷新重连和恢复收尾不清空下一条草稿');
  await input.fill('相同文字');await send.click();await expect.poll(()=>!!streamResponse).toBe(true);
  await input.fill('相同文字');await page.waitForTimeout(400);
  const sameConnections=streamConnections;await page.reload();
  await expect.poll(()=>streamConnections).toBeGreaterThan(sameConnections);finish();
  await expect(send).toBeVisible();await expect(input).toHaveValue('相同文字');
  checks.push('下一条草稿即使与已发消息相同，重载收尾也不清空');
  failStart=true;await input.fill('请求未接受的消息');await send.click();
  await expect(send).toBeVisible();await expect(input).toHaveValue('请求未接受的消息');
  checks.push('请求未接受时解锁并恢复原草稿');
  assert.deepEqual(errors,[]);await page.screenshot({path:path.join(OUT,'chat-mobile.png')});
  fs.writeFileSync(path.join(OUT,'browser-latency.json'),JSON.stringify({checks,errors,requests:reads},null,2));console.log(JSON.stringify({passed:checks.length,errors}));
 }finally{hold=false;held.splice(0).forEach(release=>release());streamResponse?.end();await browser?.close();await new Promise(r=>server.close(r));}
})().catch(e=>{console.error(e);process.exitCode=1;});
