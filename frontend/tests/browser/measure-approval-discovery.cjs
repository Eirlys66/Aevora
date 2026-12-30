// Identical synthetic workload for baseline/final production builds; never approves.
const {chromium,expect}=require('playwright/test'),fs=require('node:fs'),path=require('node:path');
const {createFixture}=require('./chat-refresh-fixture.cjs');
const out=process.env.AEVORA_QA_OUT,dist=process.env.AEVORA_QA_DIST;
if(!out||!dist)throw Error('Explicit isolated paths required');fs.mkdirSync(out,{recursive:true});
(async()=>{let browser;const fixture=createFixture(path.resolve(dist)),samples=[];
 try{
  const base=await fixture.start();browser=await chromium.launch({headless:true,args:['--no-sandbox']});
  for(const width of [1440,390])for(let run=0;run<3;run++){
   fixture.state.approvals=[];const page=await browser.newPage({viewport:{width,height:844},reducedMotion:'reduce'});
   await page.goto(base+'/#/daily/p?conversation=short');await expect(page.locator('#msg-short-m19')).toBeVisible();await page.waitForTimeout(100);
   const card={id:'approval',tool_id:null,conversation_id:'short',turn_id:'synthetic-turn',status:'pending',requested_at:new Date().toISOString(),expires_at:new Date(Date.now()+60000).toISOString(),actionable:true,can_approve:true,can_reject:true,eligibility:"approvable",can_resume:false,resumed_attempt_id:null,display:{tool_name:'run_shell',package_id:'pkg_builtin_exec',arguments:{command:'never-executed'}}};
   fixture.state.approvals=[card];const at=Date.now();await expect(page.getByRole('button',{name:'同意并执行'})).toBeVisible({timeout:2600});const foregroundMs=Date.now()-at;
   await page.evaluate(()=>{Object.defineProperty(document,'hidden',{configurable:true,value:true});document.dispatchEvent(new Event('visibilitychange'));});
   const hiddenStart=fixture.state.reads.filter(r=>r.path.endsWith('/tool-status')).length;
   await page.waitForTimeout(2300);const hiddenReads=fixture.state.reads.filter(r=>r.path.endsWith('/tool-status')).length-hiddenStart;
   fixture.state.approvals=[{...card,id:'new-approval',display:{...card.display,arguments:{command:'new-never-executed'}}}];
   const wake=Date.now();await page.evaluate(()=>{Object.defineProperty(document,'hidden',{configurable:true,value:false});document.dispatchEvent(new Event('visibilitychange'));});
   await expect(page.locator('.tool-approval-card pre')).toHaveText('new-never-executed',{timeout:2600});const returnedMs=Date.now()-wake;
   samples.push({width,run,foregroundMs,hiddenReads,returnedMs});await page.close();
  }
  fs.writeFileSync(path.join(out,'approval-discovery.json'),JSON.stringify({samples,fixtureWaitMs:20,visibility:'simulated hidden event',commandsExecuted:0},null,2));console.log(JSON.stringify({samples:samples.length,commandsExecuted:0}));
 }finally{await browser?.close();await fixture.close();}
})().catch(e=>{console.error(e);process.exitCode=1;});
