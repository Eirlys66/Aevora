// Built UI + synthetic distillation receipts/read failures. No real memories/models.
const {chromium,expect}=require('playwright/test');
const fs=require('node:fs'),path=require('node:path'),assert=require('node:assert/strict');
const {createFixture}=require('./chat-refresh-fixture.cjs');
const out=process.env.AEVORA_QA_OUT,dist=path.resolve(process.env.AEVORA_QA_DIST||'');
if(!out||!process.env.AEVORA_QA_DIST)throw Error('Explicit isolated paths required');
fs.mkdirSync(out,{recursive:true});
(async()=>{
 const fixture=createFixture(dist),checks=[];let browser;const errors=[];
 try{
  const base=await fixture.start();browser=await chromium.launch({headless:true,args:['--no-sandbox']});const page=await browser.newPage({viewport:{width:390,height:844}});
  page.on('pageerror',e=>errors.push(e.message));
  let navigation=0;
  const ready=async()=>{await page.goto(base+'/?fixtureRun='+(++navigation)+'#/daily/p?conversation=short');await expect(page.locator('.chat-memory-quick')).toBeEnabled();};
  const organize=()=>page.locator('.chat-memory-quick').click();
  const switchTo=async title=>{await page.getByRole('button',{name:'打开会话列表',exact:true}).click();await page.locator('.chat-conversation').filter({hasText:title}).click();};
  for(const failed of ['messages','latest','conversations']){
   const readStart=fixture.state.reads.length;
   await ready();
   if(failed==='messages'){
    assert.equal(fixture.state.reads.slice(readStart).filter(r=>r.path.endsWith('/short/distillations/latest')).length,1);
    checks.push('首屏整理状态仅由恢复轮询读取一次');
   }
   const before=fixture.state.distillCalls;await page.getByRole('textbox',{name:'消息内容'}).fill('整理时也要保留的草稿');
   fixture.state.fail.add(failed);await organize();
   await expect(page.getByText(/记忆已整理，显示更新失败/)).toBeVisible();
   await expect(page.locator('.daily-distill-failure')).toHaveCount(0);
   assert.equal(fixture.state.distillCalls,before+1);fixture.state.fail.clear();
   await page.getByRole('button',{name:'重试刷新显示',exact:true}).click();
   await expect(page.getByRole('button',{name:'重试刷新显示',exact:true})).toHaveCount(0);
   assert.equal(fixture.state.distillCalls,before+1);await expect(page.getByRole('textbox',{name:'消息内容'})).toHaveValue('整理时也要保留的草稿');
   checks.push('整理成功后'+failed+'失败仅重试读取');
  }
  for(const result of [
   {status:'blocked',remainder_messages:8,stop_reason:'完整回合过大'},
   {status:'not_needed'},
   {status:'succeeded',message_count:4,remainder_messages:6,partial:true,stop_reason:'后续批次过大'},
  ]){
   fixture.state.distillResult=result;await ready();await organize();
   await expect(page.locator('.daily-distill-notice')).toContainText(result.status==='blocked'?'完整回合过大':result.status==='not_needed'?'暂无未整理消息':'尚余 6 条');
   if(result.partial&&result.status==='succeeded')await expect(page.locator('.daily-distill-notice')).toContainText(result.stop_reason);
   checks.push('准确保留结果语义 '+result.status+(result.partial?' partial':''));
  }
  fixture.state.distillResult={status:'succeeded',message_count:20,remainder_messages:0};
  await ready();fixture.state.distillFailure=true;
  fixture.state.status={latest_batch:{status:'failed',error_code:'synthetic_failure'}};
  await page.getByRole('textbox',{name:'消息内容'}).fill('失败后保留');await organize();
  await expect(page.locator('.daily-distill-failure')).toBeVisible();
  await expect(page.getByRole('textbox',{name:'消息内容'})).toHaveValue('失败后保留');
  fixture.state.distillFailure=false;fixture.state.status={};const failureCalls=fixture.state.distillCalls;
  await page.getByRole('button',{name:'重试整理',exact:true}).click();
  await expect(page.locator('.daily-distill-failure')).toHaveCount(0);assert.equal(fixture.state.distillCalls,failureCalls+1);
  checks.push('真实失败对账后允许明确重试且保留草稿');
  // A pre-operation status read arrives after success, carrying a historical failure.
  await ready();let delayed;
  await page.route('**/distillations/latest',route=>{delayed=route;},{times:1});
  await page.evaluate(()=>document.dispatchEvent(new Event('visibilitychange')));
  await expect.poll(()=>!!delayed).toBe(true);await organize();
  await expect(page.locator('.daily-distill-notice')).toContainText('已全部整理');
  await delayed.fulfill({json:{...fixture.status(),latest_batch:{status:'failed',error_code:'old_failure'}}});
  await page.waitForTimeout(150);await expect(page.locator('.daily-distill-failure')).toHaveCount(0);
  await expect(page.locator('.daily-distill-notice')).toContainText('已全部整理');checks.push('旧轮询失败不覆盖新整理成功');
  for(const reject of [false,true]){
   await ready();fixture.state.distillWait=700;fixture.state.distillFailure=reject;await organize();await switchTo('长会话');
   await expect(page.locator('#msg-long-m2001')).toBeVisible();await expect(page.locator('.chat-memory-quick')).toBeEnabled();
   await page.waitForTimeout(850);
   fs.writeFileSync(path.join(out,'late-diagnostic.json'),JSON.stringify({reject,checks,status:fixture.state.status,errors:await page.locator('.daily-distill-failure').allTextContents(),reads:fixture.state.reads.slice(-25)},null,2));
   await expect(page.locator('.daily-distill-failure')).toHaveCount(0);await expect(page.locator('.daily-distill-notice')).toHaveCount(0);
   checks.push('A整理迟到'+(reject?'失败':'成功')+'不污染B或锁住B');fixture.state.distillFailure=false;fixture.state.distillWait=0;
  }
  await ready();fixture.state.distillWait=900;await organize();await switchTo('长会话');await switchTo('短会话');
  await page.waitForTimeout(1000);await expect(page.locator('.daily-distill-notice')).toHaveCount(0);checks.push('A到B再到A仍拒绝旧操作回执');
  fixture.state.distillWait=0;
  // 1A-1: delayed refreshManualDisplay superseded by fresh:true via normal UI send must unlock button without overwriting new state
  await ready();fixture.state.fail.add('messages');await organize();
  await expect(page.getByRole('button',{name:'重试刷新显示',exact:true})).toBeVisible();
  fixture.state.fail.clear();fixture.state.hold.set('latest',true);
  await page.getByRole('button',{name:'重试刷新显示',exact:true}).click();
  await expect.poll(()=>fixture.state.held.length).toBeGreaterThan(0);
  const heldStaleRetry=fixture.state.held.splice(0);fixture.state.hold.clear();
  await page.route('**/conversations/short/turns/start',async route=>{await route.fulfill({json:{turn_id:'t_1a1',attempt_id:'a_1a1',conversation_id:'short',state:'completed',turn_status:'completed',seq:1,min_seq:1,display_mode:'streaming',stop_reason:null,segments:[],tools:[],presentation:{items:[],has_more:false,next_after:0},retained:true,cancel_requested:false,user_message_id:'u_1a1',assistant_message_id:'m_1a1',error:null}});},{times:1});
  await page.getByRole('textbox',{name:'消息内容'}).fill('触发fresh刷新');
  await page.getByRole('button',{name:'发送',exact:true}).click();
  await page.waitForTimeout(200);
  heldStaleRetry.forEach(fn=>fn());
  await expect(page.getByRole('button',{name:'重试刷新显示',exact:true})).toBeEnabled();
  await page.getByRole('button',{name:'重试刷新显示',exact:true}).click();
  await expect(page.getByRole('button',{name:'重试刷新显示',exact:true})).toHaveCount(0);
  checks.push('1A-1 过期手动刷新不覆盖新状态且不永久锁死重试按钮');
  // 1A-1 A->B->A during delayed refreshManualDisplay
  await ready();fixture.state.fail.add('messages');await organize();
  await expect(page.getByRole('button',{name:'重试刷新显示',exact:true})).toBeVisible();
  fixture.state.fail.clear();fixture.state.hold.set('latest',true);
  await page.getByRole('button',{name:'重试刷新显示',exact:true}).click();
  await expect.poll(()=>fixture.state.held.length).toBeGreaterThan(0);
  const heldAba=fixture.state.held.splice(0);fixture.state.hold.clear();
  await switchTo('长会话');await expect(page.locator('#msg-long-m2001')).toBeVisible();
  await switchTo('短会话');await page.waitForTimeout(100);
  heldAba.forEach(fn=>fn());await page.waitForTimeout(150);
  await expect(page.getByRole('button',{name:'重试刷新显示',exact:true})).toHaveCount(0);
  checks.push('1A-1 延迟刷新期间A切B再切回A不污染状态');
  // 1A-2: lost receipt reconciliation across 5 sub-scenarios
  const prevBatch={id:'batch_prev',status:'succeeded',error_code:null,message_count:10,char_count:200,attempt_count:1,created_at:'2026-12-12T00:00:00Z',finished_at:'2026-12-12T00:00:05Z',trigger_source:'manual',pending_before:10,remainder_messages:0};
  // 2a: unique new succeeded batch -> clears failure, shows completion, no duplicate POST
  fixture.state.status={latest_batch:prevBatch,undistilled_messages:20,distillation_running:false};
  await ready();await page.getByRole('textbox',{name:'消息内容'}).fill('草稿2a');
  const p2a=fixture.state.distillCalls;fixture.state.distillFailure=true;
  fixture.state.status={latest_batch:{...prevBatch,id:'batch_2a_ok',message_count:20,remainder_messages:0},undistilled_messages:0,distillation_running:false};
  await organize();
  await expect(page.locator('.daily-distill-failure')).toHaveCount(0);
  await expect(page.locator('.daily-distill-notice')).toContainText('已全部整理');
  assert.equal(fixture.state.distillCalls,p2a+1);
  checks.push('1A-2a 回执丢失但可唯一对应新成功批次时直接确认完成且不重发');
  // 2b: only previous succeeded batch visible -> unverified, read-only button, no retry POST
  fixture.state.distillFailure=false;fixture.state.status={latest_batch:prevBatch,undistilled_messages:20,distillation_running:false};
  await ready();await page.getByRole('textbox',{name:'消息内容'}).fill('草稿2b');
  const p2b=fixture.state.distillCalls;fixture.state.distillFailure=true;
  await organize();
  await expect(page.locator('.daily-distill-failure')).toContainText('未确认本次整理结果');
  await expect(page.getByRole('button',{name:'刷新整理状态',exact:true})).toBeVisible();
  await expect(page.getByRole('button',{name:'重试整理',exact:true})).toHaveCount(0);
  await page.getByRole('button',{name:'刷新整理状态',exact:true}).click();
  await page.waitForTimeout(150);assert.equal(fixture.state.distillCalls,p2b+1);
  await expect(page.getByRole('textbox',{name:'消息内容'})).toHaveValue('草稿2b');
  checks.push('1A-2b 仅见上次成功时标结果未核实且仅提供只读刷新');
  // 2c: still running -> read-only button, no retry POST
  fixture.state.distillFailure=false;fixture.state.status={latest_batch:prevBatch,undistilled_messages:20,distillation_running:false};
  await ready();const p2c=fixture.state.distillCalls;fixture.state.distillFailure=true;
  fixture.state.status={latest_batch:{...prevBatch,id:'batch_2c_run',status:'running',finished_at:null},undistilled_messages:20,distillation_running:true};
  await organize();
  await expect(page.locator('.daily-distill-failure')).toContainText('仍在后台进行中');
  await expect(page.getByRole('button',{name:'刷新整理状态',exact:true})).toBeVisible();
  assert.equal(fixture.state.distillCalls,p2c+1);
  checks.push('1A-2c 本次仍运行时仅提供只读核对不诱导重发');
  // 2d: explicit new failed batch -> allows real retry and preserves draft
  fixture.state.distillFailure=false;fixture.state.status={latest_batch:prevBatch,undistilled_messages:20,distillation_running:false};
  await ready();await page.getByRole('textbox',{name:'消息内容'}).fill('草稿2d');
  const p2d=fixture.state.distillCalls;fixture.state.distillFailure=true;
  fixture.state.status={latest_batch:{...prevBatch,id:'batch_2d_fail',status:'failed',error_code:'model_failed'},undistilled_messages:20,distillation_running:false};
  await organize();
  await expect(page.getByRole('button',{name:'重试整理',exact:true})).toBeVisible();
  await expect(page.getByRole('textbox',{name:'消息内容'})).toHaveValue('草稿2d');
  assert.equal(fixture.state.distillCalls,p2d+1);
  checks.push('1A-2d 明确新失败批次保留真实重试与草稿');
  // 2e: status read failed -> read-only button, preserves draft, no duplicate POST
  fixture.state.distillFailure=false;fixture.state.status={latest_batch:prevBatch,undistilled_messages:20,distillation_running:false};
  await ready();await page.getByRole('textbox',{name:'消息内容'}).fill('草稿2e');
  const p2e=fixture.state.distillCalls;fixture.state.distillFailure=true;fixture.state.fail.add('latest');
  await organize();fixture.state.fail.clear();fixture.state.distillFailure=false;fixture.state.status={};
  await expect(page.getByRole('button',{name:'刷新整理状态',exact:true})).toBeVisible();
  await expect(page.getByRole('textbox',{name:'消息内容'})).toHaveValue('草稿2e');
  assert.equal(fixture.state.distillCalls,p2e+1);
  checks.push('1A-2e 状态读取失败保持只读刷新并保留草稿');
  assert.deepEqual(errors,[]);fs.writeFileSync(path.join(out,'distillation-results.json'),JSON.stringify({checks,errors,distillCalls:fixture.state.distillCalls},null,2));console.log(JSON.stringify({passed:checks.length,errors}));
 }finally{await browser?.close();await fixture.close();}
})().catch(e=>{console.error(e);process.exitCode=1;});
