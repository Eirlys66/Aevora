// Real approval component. Synthetic receipts only: no executor or actual commands.
const {chromium,expect}=require('playwright/test'),{build}=require('esbuild');
const fs=require('node:fs'),path=require('node:path'),http=require('node:http'),assert=require('node:assert/strict');
const out=process.env.AEVORA_QA_OUT;
if(!out)throw Error('Set isolated AEVORA_QA_OUT');fs.mkdirSync(out,{recursive:true});
const card=(id,patch={})=>({id,tool_id:null,conversation_id:'a',turn_id:'turn-a',status:'pending',requested_at:new Date().toISOString(),expires_at:new Date(Date.now()+60000).toISOString(),actionable:true,can_approve:patch.actionable??true,can_reject:patch.actionable??true,can_resume:false,resumed_attempt_id:null,display:{tool_name:'run_shell',package_id:'pkg_builtin_exec',arguments:{command:'synthetic-not-executed',cwd:'.'}},...patch});
const stream={conversation_id:'a',turn_id:'turn-a',attempt_id:'resumed'};
(async()=>{
 let browser;const checks=[],discovery=[],reads=[],posts=[];
 let items=[],readFail=false,afterDecisionFail=false,mode='stream',postWait=0,holdNext=false,held=[],readDelay=0,offset=0;
 const compiled=await build({stdin:{resolveDir:path.resolve(__dirname,'../..'),loader:'tsx',contents:`
 import React from 'react';import {createRoot} from 'react-dom/client';import Panel from './src/components/ToolApprovalPanel';
 const root=createRoot(document.getElementById('root'));window.resumed=[];window.show=(id,active=false)=>root.render(<Panel active={active} conversationId={id} onResume={s=>window.resumed.push(s)}/>);window.show('a');
 `},bundle:true,write:false,jsx:'automatic',format:'iife',loader:{'.css':'empty'}});
 const json=(res,value,code=200)=>{if(res.destroyed)return;res.writeHead(code,{'content-type':'application/json'});res.end(JSON.stringify(value));};
 const server=http.createServer(async(req,res)=>{
  if(req.url==='/app.js'){res.setHeader('content-type','text/javascript');res.end(compiled.outputFiles[0].contents);return;}
  if(req.url.startsWith('/api/')){
   if(req.method==='POST'){
    req.setEncoding('utf8');
    let body='';for await(const b of req)body+=b;posts.push({url:req.url,...JSON.parse(body)});
    const item=items.find(i=>req.url.endsWith('/'+i.id));await new Promise(r=>setTimeout(r,postWait));
    if(!item){json(res,{error:{message:'synthetic missing approval'}},404);return;}
    item.status=posts.at(-1).approved?'approved':'rejected';item.actionable=item.can_approve=item.can_reject=false;
    if(item.status==='approved'&&mode!=='no-stream'){item.resumed_attempt_id='resumed';item.resume_status='running';}
    if(afterDecisionFail)readFail=true;
    json(res,{...item,...(mode==='stream'&&item.status==='approved'?{stream}:{})});return;
   }
   if(req.url.endsWith('/status')){json(res,stream);return;}
   reads.push({url:req.url,at:Date.now()});
   const value={approvals:req.url.includes('/conversations/a/')?structuredClone(items):[],server_time:new Date(Date.now()+offset).toISOString(),pending_count:items.filter(i=>i.actionable).length};
   const finish=()=>json(res,readFail?{error:{message:'合成状态读取失败'}}:value,readFail?503:200);
   if(holdNext){holdNext=false;held.push(finish);return;}
   setTimeout(finish,readDelay);return;
  }
  res.setHeader('content-type','text/html');res.end('<div id="root"></div><script src="/app.js"></script>');
 });
 try{
  await new Promise(r=>server.listen(0,'127.0.0.1',r));browser=await chromium.launch({headless:true,args:['--no-sandbox']});const page=await browser.newPage({viewport:{width:390,height:844}}),errors=[];
  page.on('pageerror',e=>errors.push(e.message));const reload=()=>page.goto('http://127.0.0.1:'+server.address().port+'/?run='+Math.random());
  items=[card('approved',{status:'approved',actionable:false,can_resume:true})];await reload();
  await expect(page.getByRole('button',{name:'重试启动已批准的命令'})).toBeVisible();checks.push('已批准待启动无需展开隐藏记录即可重试');
  items=[card('accepted')];afterDecisionFail=true;await reload();
  await page.getByRole('button',{name:'同意并执行'}).click();await expect(page.getByText(/操作已确认.*状态更新失败/)).toBeVisible();
  assert.equal(posts.length,1);assert.equal(await page.evaluate(()=>window.resumed.length),1);checks.push('批准回执成功后GET失败只提示显示更新失败');
  readFail=false;afterDecisionFail=false;await expect(page.getByRole('alert')).toHaveCount(0,{timeout:3500});
  items=[card('lost')];mode='stream';await reload();
  await page.route('**/tool-approvals/lost',async route=>{await route.fetch();await route.abort();},{times:1});
  const before=posts.length;await page.getByRole('button',{name:'同意并执行'}).click();
  await expect.poll(()=>page.evaluate(()=>window.resumed.length)).toBe(1);assert.equal(posts.length,before+1);checks.push('批准回执丢失只观察恢复，不自动重发或重复续答');
  mode='stream';items=[card('double')];postWait=250;await reload();const doubleBefore=posts.length;
  await page.getByRole('button',{name:'同意并执行'}).evaluate(button=>{button.click();button.click();});
  await expect.poll(()=>posts.length).toBe(doubleBefore+1);await expect.poll(()=>page.evaluate(()=>window.resumed.length)).toBe(1);assert.equal(posts.length,doubleBefore+1);postWait=0;checks.push('同一事件循环快速双击只提交一次');
  items=[card('old-a')];holdNext=true;await reload();await expect.poll(()=>held.length).toBe(1);
  await page.evaluate(()=>window.show('b'));await expect(page.getByRole('button',{name:'同意并执行'})).toHaveCount(0);
  items=[card('new-a')];await page.evaluate(()=>window.show('a'));await expect(page.getByRole('button',{name:'同意并执行'})).toBeVisible();
  await held.shift()();await page.waitForTimeout(100);assert.equal(await page.locator('.tool-approval-card').count(),1);checks.push('旧A读取迟到不能覆盖A到B再到A的新scope');
  items=[card('old-decision')];postWait=650;await reload();await page.getByRole('button',{name:'同意并执行'}).click();
  await page.evaluate(()=>window.show('b'));await expect(page.getByRole('button',{name:'同意并执行'})).toHaveCount(0);
  items=[card('current-decision')];await page.evaluate(()=>window.show('a'));await expect(page.getByRole('button',{name:'同意并执行'})).toBeVisible();
  await page.waitForTimeout(750);assert.equal(await page.evaluate(()=>window.resumed.length),0);await expect(page.getByRole('button',{name:'同意并执行'})).toBeEnabled();postWait=0;checks.push('旧决定回执不触发新会话续答或清除新忙碌位');
  items=[card('stale-read')];await reload();holdNext=true;
  await page.evaluate(()=>document.dispatchEvent(new Event('visibilitychange')));await expect.poll(()=>held.length).toBe(1);
  await page.getByRole('button',{name:'同意并执行'}).click();await expect.poll(()=>page.evaluate(()=>window.resumed.length)).toBe(1);
  await held.shift()();await page.waitForTimeout(100);await expect(page.getByRole('button',{name:'同意并执行'})).toHaveCount(0);checks.push('决定成功使在途旧状态读取失效');
  items=[card('expires',{expires_at:new Date(Date.now()+1100).toISOString()})];await reload();await expect(page.getByText(/run_shell · 已过期/)).toBeVisible({timeout:3500});await expect(page.getByRole('button',{name:'同意并执行'})).toHaveCount(0);checks.push('有效倒计时到期后关闭操作入口');
  items=[];await reload();await page.waitForTimeout(150);const hiddenStart=reads.length;
  await page.evaluate(()=>{Object.defineProperty(document,'hidden',{value:true,configurable:true});document.dispatchEvent(new Event('visibilitychange'));});
  await page.waitForTimeout(2300);assert.equal(reads.length,hiddenStart);
  items=[card('wake')];const wake=Date.now();await page.evaluate(()=>{Object.defineProperty(document,'hidden',{value:false,configurable:true});document.dispatchEvent(new Event('visibilitychange'));});
  await expect(page.getByRole('button',{name:'同意并执行'})).toBeVisible();assert(Date.now()-wake<1000);checks.push('隐藏停止HTTP轮询，回前台立即读服务器状态');
  for(let run=0;run<3;run++){
   items=[];await reload();await page.waitForTimeout(100);items=[card('discovery-'+run)];const at=Date.now();
   await expect(page.getByRole('button',{name:'同意并执行'})).toBeVisible({timeout:2400});discovery.push(Date.now()-at);
  }checks.push('前台新审批保持两秒兜底发现（3次）');
  items=[];await reload();await page.waitForTimeout(300);
  const idleStart=reads.length;await page.waitForTimeout(9500);
  assert.equal(reads.length-idleStart,3);
  items=[card('stream')];await page.evaluate(()=>window.show('a',true));
  await expect(page.getByRole('button',{name:'同意并执行'})).toBeVisible({timeout:1000});
  items=[];await page.evaluate(()=>window.show('a',false));
  await expect(page.getByRole('button',{name:'同意并执行'})).toHaveCount(0,{timeout:1000});
  checks.push('连续空闲降频，开始及结束生成立即检查');
  items=[card('rejected',{status:'rejected',actionable:false}),card('interrupted',{status:'approved',actionable:false,resumed_attempt_id:'resumed',resume_status:'failed'})];await reload();
  await page.locator('summary').click();await expect(page.getByText(/续答已中断/)).toBeVisible();await expect(page.getByRole('button',{name:'同意并执行'})).toHaveCount(0);assert.equal(await page.evaluate(()=>window.resumed.length),0);checks.push('拒绝和续答中断不自动重启，不提供重复执行入口');
  offset=3600000;items=[card('server-expired')];await reload();await page.locator('summary').click();await expect(page.getByText(/run_shell · 已过期/)).toBeVisible();checks.push('回前台与初读均按服务器时间判定过期');
  assert.deepEqual(errors,[]);fs.writeFileSync(path.join(out,'approval-races.json'),JSON.stringify({checks,discovery,posts,errors},null,2));console.log(JSON.stringify({passed:checks.length,discovery,errors}));
 }finally{held.splice(0).forEach(r=>r());await browser?.close();server.closeAllConnections();await new Promise(r=>server.close(r));}
})().catch(e=>{console.error(e);process.exitCode=1;});
