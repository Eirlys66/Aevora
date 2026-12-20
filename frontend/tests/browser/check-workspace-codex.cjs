const {chromium,expect}=require('playwright/test');
const {spawn}=require('node:child_process');
const fs=require('node:fs'),path=require('node:path'),os=require('node:os'),http=require('node:http'),assert=require('node:assert/strict');
const REPO=path.resolve(__dirname,'../../..');
const root=fs.mkdtempSync(path.join(os.tmpdir(),'aevora-codex-browser-'));
const python=path.join(REPO,'backend/.venv/bin/python');
const token='synthetic-codex-browser-token';
const sleep=ms=>new Promise(r=>setTimeout(r,ms));
let bridge,apiProc,browser,page,logs='',base;const results=[];
async function check(name,fn){await fn();results.push(name);}
async function api(url,body){const res=await fetch(base+'/api'+url,{method:body?'POST':'GET',headers:{Authorization:'Bearer '+token,'Content-Type':'application/json'},body:body?JSON.stringify(body):undefined});assert(res.ok,`${url}: ${res.status} ${await res.clone().text()}`);return res.json();}
(async()=>{
 const env={...process.env};for(const key of Object.keys(env))if(key.startsWith('AEVORA_'))delete env[key];
 Object.assign(env,{AEVORA_ROOT:path.join(root,'api'),AEVORA_DB_PATH:path.join(root,'api/data/aevora.db'),AEVORA_FRONTEND_DIST:process.env.AEVORA_DIST||'/tmp/aevora-codex-dist',AEVORA_API_TOKEN:token,AEVORA_CODEX_SOCKET:path.join(root,'bridge.sock'),PYTHONDONTWRITEBYTECODE:'1'});
 bridge=spawn(python,[path.join(__dirname,'codex_fixture.py'),root],{env,cwd:REPO,stdio:['ignore','pipe','pipe']});bridge.stdout.on('data',b=>logs+=b);bridge.stderr.on('data',b=>logs+=b);
 for(let i=0;i<100&&!logs.includes('ready');i++){await sleep(50);if(i===99)throw Error(logs);}
 const chooser=http.createServer();await new Promise(r=>chooser.listen(0,'127.0.0.1',r));const port=chooser.address().port;await new Promise(r=>chooser.close(r));base='http://127.0.0.1:'+port;
 apiProc=spawn(python,['-m','uvicorn','app.main:app','--host','127.0.0.1','--port',String(port),'--log-level','warning'],{env,cwd:path.join(REPO,'backend'),stdio:['ignore','pipe','pipe']});apiProc.stdout.on('data',b=>logs+=b);apiProc.stderr.on('data',b=>logs+=b);
 for(let i=0;i<100;i++){try{if((await fetch(base+'/api/access')).ok)break;}catch{}await sleep(80);if(i===99)throw Error(logs);}
 const project=await api('/projects',{name:'codex-qa',goal:'工作区隔离验收'});
 const task=await api(`/projects/${project.id}/tasks`,{title:'调整日常区',goal:'验证直接对话'});
 const other=await api(`/projects/${project.id}/tasks`,{title:'另一个任务'});
 for(let i=0;i<50;i++){if((await api('/workspace/codex/status')).logged_in)break;await sleep(100);}
 assert.equal((await api('/workspace/codex/status')).logged_in,true);
 assert.deepEqual((await api(`/workspace/codex/tasks/${task.id}`)).runs,[]);
 const historical=await api(`/projects/${project.id}/tasks`,{title:'较早的对话'});
 for(let i=0;i<24;i++){
  await api(`/workspace/codex/tasks/${historical.id}/turns`,{content:'history round '+i,idempotency_key:'history-round-'+i});
  for(let j=0;j<100;j++){
   const last=(await api(`/workspace/codex/tasks/${historical.id}`)).runs.at(-1);
   if(last?.status==='completed')break;
   await sleep(20);if(j===99)throw Error('historical run not complete');
  }
 }
 browser=await chromium.launch({headless:true});const ctx=await browser.newContext({viewport:{width:1440,height:1000},reducedMotion:'reduce'});
 await ctx.addInitScript(t=>sessionStorage.setItem('aevora_access_token',t),token);
 page=await ctx.newPage();const errors=[];page.on('pageerror',e=>errors.push(e.message));
 async function select(title='调整日常区'){
  await page.locator('.col-projects .item').filter({hasText:'codex-qa'}).click();
  await page.locator('.col-tasks .item').filter({hasText:title}).click();
  await expect(page.locator('#codex-input')).toBeVisible();
 }
 await page.goto(base+'/#/workspace');await select();
 await check('effort choices come from model catalog and survive reload',async()=>{
  await expect(page.locator('#codex-effort')).toBeEnabled();
  await expect(page.locator('#codex-effort option')).toHaveCount(5);
  await expect(page.locator('#codex-effort option').first()).toContainText('模型默认（中 · medium）');
  await page.locator('#codex-effort').selectOption('high');
  await expect.poll(async()=>(await api('/workspace/codex/status')).selected_effort).toBe('high');
  await page.reload();await select();
  await expect(page.locator('#codex-effort')).toHaveValue('high');
 });
 await check('Enter waits for the effort setting acknowledgement',async()=>{
  let release;const held=new Promise(resolve=>{release=resolve;});
  await page.route('**/workspace/codex/reasoning-effort',async route=>{await held;await route.continue();},{times:1});
  try{
   await page.locator('#codex-effort').selectOption('low');
   await expect(page.locator('#codex-effort')).toBeDisabled();
   await page.locator('#codex-input').fill('设置未完成时不发送');await page.locator('#codex-input').press('Enter');
   assert.equal((await api(`/workspace/codex/tasks/${task.id}`)).runs.length,0);
  }finally{release();}
  await expect(page.locator('#codex-effort')).toBeEnabled();
  await page.locator('#codex-effort').selectOption('high');
  await expect.poll(async()=>(await api('/workspace/codex/status')).selected_effort).toBe('high');
  await page.locator('#codex-input').fill('');
 });
 await check('default direct conversation without proposal form',async()=>{
  await expect(page.locator('.codex-heading')).toContainText('test 分支');
  await expect(page.getByRole('button',{name:'让模型起草',exact:true})).toHaveCount(0);
  await page.locator('#codex-input').fill('先看看代码');await page.getByRole('button',{name:'发送',exact:true}).click();
  await expect(page.locator('.codex-agent')).toContainText('正在查看测试代码',{timeout:8000});
  await expect(page.locator('.codex-agent')).toContainText('这是工作区回复',{timeout:8000});
  await expect(page.locator('.codex-agent .msg-head')).toContainText('高 · high');
  await expect(page.locator('.codex-feed')).not.toContainText('HIDDEN_REASONING');
 });
 await check('commands, file changes and HTML escaping',async()=>{
  await page.getByText('运行命令',{exact:true}).click();await expect(page.locator('.codex-feed')).toContainText('1 passed');
  await page.getByText('修改文件',{exact:true}).click();await expect(page.locator('.codex-feed')).toContainText('backend/example.py');
  assert.equal(await page.evaluate(()=>window.untrusted),undefined);
 });
 await check('refresh history and continue same thread',async()=>{
  await page.reload();await select();await expect(page.locator('.codex-agent')).toContainText('这是工作区回复');
  await page.locator('#codex-input').fill('继续调整');await page.getByRole('button',{name:'发送',exact:true}).click();
  await expect(page.locator('.codex-turn')).toHaveCount(2);await expect(page.locator('.codex-agent').last()).toContainText('这是工作区回复');
  const state=await api(`/workspace/codex/tasks/${task.id}`);assert.equal(state.thread_id,'qa-thread');
 });
 await check('stop keeps partial work and task switching does not stop',async()=>{
  await page.locator('#codex-input').fill('slow');await page.getByRole('button',{name:'发送',exact:true}).click();
  await expect(page.getByRole('button',{name:'补充指令',exact:true})).toBeVisible();
  await expect(page.locator('.codex-model-bar')).toContainText('本轮：qa-a');
  await page.locator('#codex-effort').selectOption('low');
  await expect.poll(async()=>(await api('/workspace/codex/status')).selected_effort).toBe('low');
  await expect(page.locator('.codex-model-bar')).toContainText('本轮：qa-a · 高 · high');
  await page.locator('#codex-model').selectOption('qa-b');
  await expect(page.locator('#codex-model')).toHaveValue('qa-b');
  await expect(page.locator('#codex-effort')).toHaveValue('');
  await expect(page.locator('#codex-effort option')).toHaveCount(3);
  await expect(page.locator('#codex-effort option').first()).toContainText('模型默认（低 · low）');
  await page.locator('#codex-effort').selectOption('high');
  await expect.poll(async()=>(await api('/workspace/codex/status')).selected_effort).toBe('high');
  await expect(page.locator('.codex-model-bar')).toContainText('本轮：qa-a');
  await page.locator('#codex-input').fill('请保留现有样式');await page.getByRole('button',{name:'补充指令',exact:true}).click();
  await expect(page.locator('.codex-supplement')).toContainText('CLI 已接收');
  await page.route('**/workspace/codex/tasks/*/turns/*/steer',async route=>{await route.fetch();await route.abort();},{times:1});
  await page.locator('#codex-input').fill('补充回执丢失');await page.getByRole('button',{name:'补充指令',exact:true}).click();
  await expect(page.locator('#codex-input')).toHaveValue('');
  let steered=(await api(`/workspace/codex/tasks/${task.id}`)).runs.at(-1);
  assert.equal(steered.controls.filter(c=>c.content==='补充回执丢失').length,1);
  assert.equal(steered.actual_model,'qa-a');
  assert.equal(steered.actual_effort,'high');
  await page.locator('.col-tasks .item').filter({hasText:'另一个任务'}).click();
  await expect(page.locator('.codex-notice')).toContainText('另一个任务正在修改');
  assert.equal((await api(`/workspace/codex/tasks/${task.id}`)).runs.at(-1).status,'running');
  await page.locator('.col-tasks .item').filter({hasText:'调整日常区'}).click();
  await page.getByRole('button',{name:'停止',exact:true}).click();
  await expect(page.locator('.codex-agent').last()).toContainText('已中断');
 });
 await check('lost start response recovers without duplicate run',async()=>{
  await page.route('**/workspace/codex/tasks/*/turns',async route=>{await route.fetch();await route.abort();},{times:1});
  await page.locator('#codex-input').fill('回执丢失');await page.getByRole('button',{name:'发送',exact:true}).click();
  await expect(page.locator('.codex-agent').last()).toContainText('这是工作区回复',{timeout:12000});
  const state=await api(`/workspace/codex/tasks/${task.id}`);assert.equal(state.runs.filter(r=>r.content==='回执丢失').length,1);
  assert.equal(state.runs.at(-1).actual_model,'qa-b');
  assert.equal(state.runs.at(-1).actual_effort,'high');
  await expect(page.locator('#codex-input')).toHaveValue('');
 });
 await check('default effort clears explicit value on resumed conversation',async()=>{
  await page.locator('#codex-effort').selectOption('');
  await expect.poll(async()=>(await api('/workspace/codex/status')).selected_effort).toBe('');
  await page.locator('#codex-input').fill('使用模型默认等级继续');await page.getByRole('button',{name:'发送',exact:true}).click();
  await expect(page.locator('.codex-user').last()).toContainText('使用模型默认等级继续');
  await expect(page.locator('.codex-agent').last()).toContainText('这是工作区回复');
  const row=(await api(`/workspace/codex/tasks/${task.id}`)).runs.at(-1);
  assert.equal(row.effort,'');assert.equal(row.actual_effort,'low');
  await expect(page.locator('.codex-agent .msg-head').last()).toContainText('低 · low');
 });
 await check('disconnect and reconnect history',async()=>{
  await ctx.setOffline(true);await sleep(4600);
  await ctx.setOffline(false);await page.getByRole('button',{name:'重新连接',exact:true}).click();
  await expect(page.locator('.codex-workbench>.banner')).toHaveCount(0,{timeout:10000});
 });
 await check('paged older conversations retain tool details',async()=>{
  await page.locator('.col-tasks .item').filter({hasText:'较早的对话'}).click();
  await expect(page.locator('.codex-turn')).toHaveCount(20);
  await page.getByRole('button',{name:'加载更早对话',exact:true}).click();
  await expect(page.locator('.codex-turn')).toHaveCount(24);
  await expect(page.getByRole('button',{name:'加载更早对话',exact:true})).toHaveCount(0);
  const oldest=page.locator('.codex-turn').first();await expect(oldest).toContainText('history round 0');
  await oldest.getByRole('button',{name:'查看本轮过程',exact:true}).click();
  await oldest.getByText('运行命令',{exact:true}).click();await expect(oldest).toContainText('1 passed');
  await page.reload();await select('较早的对话');await expect(page.locator('.codex-turn')).toHaveCount(20);
  await select();await expect(page.locator('#codex-model')).toHaveValue('qa-b');
 });
 for(const theme of ['light','dark'])for(const width of [390,1440]){
  await check(`${theme} ${width}px layout`,async()=>{
   await page.setViewportSize({width,height:900});await page.evaluate(t=>document.documentElement.dataset.aevoraTheme=t,theme);
   await expect(page.locator('#codex-input')).toBeVisible();
   assert(await page.evaluate(()=>document.documentElement.scrollWidth<=window.innerWidth));
   await page.screenshot({path:path.join(root,`workspace-${theme}-${width}.png`),fullPage:true});
  });
 }
 await check('legacy ticket controls absent and Codex remains accessible',async()=>{
  await page.setViewportSize({width:1440,height:1000});
  await expect(page.getByRole('button',{name:/历史任务记录|让模型起草/})).toHaveCount(0);
  await expect(page.locator('#codex-input')).toBeVisible();
 });
 assert.deepEqual(errors,[]);fs.writeFileSync(path.join(root,'results.json'),JSON.stringify({passed:results,errors},null,2));
 console.log(`${results.length} browser checks passed; evidence: ${root}`);
})().catch(async e=>{console.error(e.stack);if(page){console.error((await page.locator('body').innerText()).slice(-2500));await page.screenshot({path:path.join(root,'failure.png'),fullPage:true});}fs.writeFileSync(path.join(root,'failure.log'),logs);process.exitCode=1;}).finally(async()=>{
 if(browser)await browser.close();for(const proc of [apiProc,bridge])if(proc&&proc.exitCode===null){proc.kill('SIGTERM');await Promise.race([new Promise(r=>proc.once('exit',r)),sleep(12000)]);if(proc.exitCode===null)proc.kill('SIGKILL');}
});
