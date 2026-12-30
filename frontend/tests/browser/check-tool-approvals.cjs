// Real component, synthetic HTTP approvals. No production services or executors.
const {chromium,expect}=require('playwright/test');
const {build}=require('esbuild');
const fs=require('node:fs'),path=require('node:path'),http=require('node:http'),assert=require('node:assert/strict');
const frontend=path.resolve(__dirname,'../..');
const out=process.env.AEVORA_QA_OUT;
const command="printf '%s' '<script>window.compromised=true</script>' "+'x'.repeat(12000)+' END_OF_FULL_COMMAND';
let items=[],decisions=[],browser;
function card(id,status='pending',expires=Date.now()+3600000){return {id,tool_id:'tool_builtin_run_shell',conversation_id:'a',turn_id:'turn_a',status,
 requested_at:new Date().toISOString(),expires_at:new Date(expires).toISOString(),actionable:status==='pending',can_approve:status==='pending',can_reject:status==='pending',can_resume:false,resumed_attempt_id:null,
 display:{tool_name:'run_shell',package_id:'pkg_builtin_exec',arguments:{command,cwd:'.',timeout:123}}};}
async function main(){
 const compiled=await build({stdin:{resolveDir:frontend,loader:'tsx',contents:`
 import React from 'react';import {createRoot} from 'react-dom/client';import Panel from './src/components/ToolApprovalPanel';
 const root=createRoot(document.getElementById('root'));window.resumed=[];
 window.show=(id)=>root.render(<Panel key={id} conversationId={id} onResume={s=>window.resumed.push(s)}/>);window.show('a');
 `},bundle:true,write:false,jsx:'automatic',format:'iife',loader:{'.css':'empty'}});
 const js=compiled.outputFiles[0].contents;
 const server=http.createServer(async(req,res)=>{
  if(req.url==='/app.js'){res.setHeader('content-type','text/javascript');res.end(js);return;}
  if(req.url.startsWith('/api/daily/')){
   res.setHeader('content-type','application/json');
   if(req.method==='POST'){
    req.setEncoding('utf8');
    let raw='';for await(const part of req)raw+=part;const body=JSON.parse(raw);decisions.push({url:req.url,body});
    const item=items.find(i=>req.url.includes(i.id));if(!item){res.statusCode=404;res.end('{}');return;}
    item.status=body.approved?'approved':'rejected';item.actionable=item.can_approve=item.can_reject=false;
    res.end(JSON.stringify({...item,...(body.approved?{stream:{conversation_id:'a',turn_id:'turn_a',attempt_id:'resumed'}}:{})}));return;
   }
   res.end(JSON.stringify({approvals:req.url.includes('/conversations/a/')?items:[],pending_count:1,server_time:new Date().toISOString()}));return;
  }
  res.setHeader('content-type','text/html');res.end('<meta name="viewport" content="width=device-width"><div id="root"></div><script src="/app.js"></script>');
 });
 await new Promise(resolve=>server.listen(0,'127.0.0.1',resolve));
 try{
  items=[card('reject-me'),card('expired','expired',Date.now()-1000),{...card('legacy','expired',Date.now()-1000),display:null}];
  browser=await chromium.launch({headless:true,args:['--no-sandbox']});const page=await browser.newPage({viewport:{width:390,height:844}});
  const errors=[];page.on('pageerror',e=>errors.push(e.message));
  await page.goto('http://127.0.0.1:'+server.address().port);
  await expect(page.getByText('有 1 条操作等你确认',{exact:true})).toBeVisible();
  assert.equal(await page.locator('pre').first().textContent(),command);
  assert.equal(await page.evaluate(()=>window.compromised),undefined);
  await expect(page.getByRole('button',{name:'同意并执行'})).toHaveCount(1);
  await page.getByRole('button',{name:'拒绝',exact:true}).click();
  await expect(page.getByText(/已拒绝，本次不执行/)).toBeVisible();assert.equal(decisions[0].body.approved,false);
  items=[card('approve-me')];await page.reload();
  await page.getByRole('button',{name:'同意并执行'}).click();
  await expect.poll(()=>page.evaluate(()=>window.resumed.length)).toBe(1);
  assert.equal(decisions.filter(d=>d.body.approved).length,1);
  await page.evaluate(()=>window.show('b'));
  await expect(page.getByRole('button',{name:'同意并执行'})).toHaveCount(0);
  await expect(page.locator('pre')).toHaveCount(0);
  items=[card('expires-soon','pending',Date.now()+1000)];await page.evaluate(()=>window.show('a'));
  await expect(page.getByText(/run_shell · 已过期/)).toBeVisible({timeout:5000});
  await expect(page.getByRole('button',{name:'同意并执行'})).toHaveCount(0);
  assert.deepEqual(errors,[]);
  if(out){fs.mkdirSync(out,{recursive:true});fs.writeFileSync(path.join(out,'browser-results.json'),JSON.stringify({passed:true,checks:['full_command','plain_text_no_html','reject','approve_resume_callback','expired_no_buttons','legacy_no_approve','conversation_isolation','local_expiry'],decisions},null,2));await page.screenshot({path:path.join(out,'expired-card.png')});}
  console.log('确认卡浏览器验收：8 项通过，无页面异常。');
 }finally{if(browser)await browser.close();await new Promise(resolve=>server.close(resolve));}
}
main().catch(error=>{console.error(error);process.exitCode=1;});
