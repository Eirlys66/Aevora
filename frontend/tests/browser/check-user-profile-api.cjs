// Isolated actual API + final built frontend + local synthetic model. No services changed.
const {chromium,expect}=require('playwright/test');
const fs=require('node:fs'),path=require('node:path'),http=require('node:http'),net=require('node:net'),assert=require('node:assert/strict'),{spawn}=require('node:child_process');
const REPO=path.resolve(__dirname,'../../..'),OUT=process.env.AEVORA_QA_OUT||path.join(REPO,'audit/20261210-user-profile'),ROOT=fs.mkdtempSync(path.join(OUT,'api-runtime-'));
const PY=path.join(REPO,'backend/.venv/bin/python'),token='synthetic-shared-profile-browser';
const env=Object.fromEntries(Object.entries(process.env).filter(([k])=>!k.startsWith('AEVORA_')));
Object.assign(env,{PYTHONPATH:path.join(REPO,'backend'),AEVORA_ROOT:ROOT,AEVORA_DB_PATH:path.join(ROOT,'data/aevora.db'),AEVORA_PROJECTS_DIR:path.join(ROOT,'projects'),AEVORA_ARTIFACTS_DIR:path.join(ROOT,'artifacts'),AEVORA_FRONTEND_DIST:process.env.AEVORA_QA_DIST||path.join(OUT,'dist'),AEVORA_API_TOKEN:token,AEVORA_OWNER_TIMEZONE:'Asia/Shanghai',AEVORA_OWNER_DISPLAY_NAME:'你'});
const requests=[],checks=[],errors=[],processes=[];let api,browser,apiLog='';
const model=http.createServer(async(req,res)=>{
 if(req.url.endsWith('/models'))return res.end(JSON.stringify({data:[{id:'profile-small',context_window:10000000},{id:'profile-chat',context_window:10000000}]}));
 req.setEncoding('utf8');
 let raw='';for await(const chunk of req)raw+=chunk;const body=JSON.parse(raw);requests.push(body);let content='合成聊天回复';
 if(body.model==='profile-small'){
  const system=body.messages[0].content;
  if(system.includes('固定最近7天窗口'))content=JSON.stringify({profile_updates:[]});
  else{const trigger=system.match(/本次触发：(U\d+)/)?.[1];content=JSON.stringify({updates:[{category:'recent',subcategory:'projects',topic:'共享项目',kind:'project',content:'今天开始项目，后续继续',reason:'项目仍有后续',sources:[trigger]}],state:null});}
 }
 res.setHeader('Content-Type','application/json');res.end(JSON.stringify({choices:[{message:{role:'assistant',content},finish_reason:'stop'}],usage:{prompt_tokens:120,completion_tokens:20}}));
});
const delay=ms=>new Promise(r=>setTimeout(r,ms));
async function port(){const s=net.createServer();await new Promise(r=>s.listen(0,'127.0.0.1',r));const p=s.address().port;await new Promise(r=>s.close(r));return p;}
async function runProfile(){
 return await new Promise((resolve,reject)=>{
  const child=spawn(PY,['-c',`from app.config import get_settings\nfrom app.services.daily_user_profile_worker import run_once\ns=get_settings()\nassert str(s.db_path).startswith(${JSON.stringify(ROOT)})\nassert run_once(s)\nprint('profile-worker-ok')`],{cwd:REPO,env});processes.push({kind:'worker-once',pid:child.pid});
  let output='';child.stdout.on('data',d=>output+=d);child.stderr.on('data',d=>output+=d);const timer=setTimeout(()=>{child.kill('SIGTERM');reject(Error('isolated worker timeout'));},30000);
  child.on('exit',code=>{clearTimeout(timer);fs.appendFileSync(path.join(OUT,'api-worker.log'),output);code===0?resolve():reject(Error(output));});
 });
}
(async()=>{
 await new Promise(r=>model.listen(0,'127.0.0.1',r));
 try{
  const apiPort=await port(),origin=`http://127.0.0.1:${apiPort}`;
  api=spawn(PY,['-m','uvicorn','app.main:app','--host','127.0.0.1','--port',String(apiPort)],{cwd:REPO,env});processes.push({kind:'api',pid:api.pid});api.stdout.on('data',d=>apiLog+=d);api.stderr.on('data',d=>apiLog+=d);
  for(let n=0;n<100;n++){try{if((await fetch(origin+'/api/access')).ok)break;}catch{}if(n===99)throw Error('isolated API not ready');await delay(100);}
  const headers={Authorization:'Bearer '+token,'Content-Type':'application/json'};
  async function call(url,method='GET',body){const response=await fetch(origin+'/api'+url,{method,headers,body:body===undefined?undefined:JSON.stringify(body)});const text=await response.text();assert(response.ok,text);return JSON.parse(text);}
  const a=await call('/daily/personas','POST',{label:'共享近况甲',ai_persona:'温和',user_persona:'人格甲固定资料'}),b=await call('/daily/personas','POST',{label:'共享近况乙',ai_persona:'准确',user_persona:'人格乙固定资料'});
  const ca=await call('/daily/conversations','POST',{persona_id:a.id,title:'甲会话'}),cb=await call('/daily/conversations','POST',{persona_id:b.id,title:'乙会话'});
  for(const [role,name]of [['user_profile','profile-small'],['assistant_primary','profile-chat']])await call('/daily/model-profiles/'+role,'PUT',{provider:'openai_compatible',base_url:`http://127.0.0.1:${model.address().port}/v1`,model:name});
  browser=await chromium.launch({headless:true,args:['--no-sandbox']});const page=await browser.newPage({viewport:{width:390,height:844}});page.on('pageerror',e=>errors.push(String(e)));page.on('dialog',d=>d.accept());
  await page.addInitScript(({token})=>{sessionStorage.setItem('aevora_access_token',token);localStorage.setItem('aevora_theme','light');},{token});
  async function openProfile(pid){await page.goto(`${origin}/#/daily/${pid}`);await page.reload();await page.getByRole('button',{name:'打开会话列表',exact:true}).click();await page.getByRole('button',{name:'功能中心',exact:true}).click();await page.getByRole('button',{name:/^用户近况/}).click();await expect(page.locator('.user-profile-panel')).toBeVisible();}
  await openProfile(a.id);const toggle=page.getByRole('switch',{name:'是否开启用户近况维护'});await expect(toggle).toHaveAttribute('aria-checked','false');assert.equal(requests.length,0);checks.push('真实页面默认关闭且无模型调用');
  await toggle.click();await expect(toggle).toHaveAttribute('aria-checked','true');assert.equal(requests.length,0);checks.push('开关真实持久化，开启不初始化');
  const turn=await call(`/daily/conversations/${ca.id}/turns`,'POST',{content:'今天开始项目，之后还会继续',idempotency_key:'real-shared-source'});assert.equal(turn.turn.status,'completed');
  await runProfile();await page.getByRole('button',{name:'刷新近况'}).click();await expect(page.getByText('今天开始项目，后续继续',{exact:true})).toBeVisible();checks.push('实际发送登记到独立维护模型并发布近况');
  const view=await call('/daily/user-profile');const sourceId=view.items[0].sources[0];await page.getByRole('button',{name:'来源 '+sourceId.slice(-6),exact:true}).click();await expect(page.getByRole('region',{name:'近况来源'})).toContainText(a.id);checks.push('来源原文、人格及校验值可追溯');
  await openProfile(b.id);await expect(page.getByText('今天开始项目，后续继续',{exact:true})).toBeVisible();checks.push('人格乙读取同一份近况');
  await call(`/daily/conversations/${cb.id}/turns`,'POST',{content:'另一人格也来聊聊',idempotency_key:'shared-on-b'});
  const chatRequest=requests.filter(r=>r.model==='profile-chat').at(-1);
  const context=JSON.stringify(chatRequest.messages);
  assert.equal(context.split('今天开始项目，后续继续').length-1,1);
  assert(context.includes('人格乙固定资料'));
  assert(!context.includes('人格甲固定资料'));
  checks.push('聊天注入共享资料，固定用户设定保留人格边界');
  await runProfile(); // Empty valid change or the same project; source must include this trigger.
  await page.getByRole('button',{name:'刷新近况'}).click();await page.getByRole('button',{name:'从最近7天聊天初始化'}).click();await runProfile();await page.getByRole('button',{name:'刷新近况'}).click();await expect(page.getByText(/2 条来源，1\/1 批完成/)).toBeVisible();checks.push('真实七日冻结窗口、独立调用与断点进度');
  await page.getByRole('button',{name:'编辑近况提示词'}).click();await expect(page.locator('#memory-prompt-body')).toHaveValue(/你以恋人的身份照看/);checks.push('复用全局提示词原文编辑器');
  const prompts=await call('/daily/memory-prompts');assert.equal(prompts.items.filter(p=>p.group==='用户近况').length,3);checks.push('三个全局提示词可配置');
  await openProfile(b.id);await toggle.click();await expect(toggle).toHaveAttribute('aria-checked','false');const callsBefore=requests.length;await call(`/daily/conversations/${cb.id}/turns`,'POST',{content:'关闭后的普通聊天',idempotency_key:'off-shared'});assert.equal(requests.length,callsBefore+1);assert(!JSON.stringify(requests.at(-1).messages).includes('【共享用户近况】'));checks.push('停用后聊天不注入、不新增维护调用');
  await page.evaluate(()=>document.fonts.ready);await page.screenshot({path:path.join(OUT,'profile-actual-api.png'),fullPage:true});assert.deepEqual(errors,[]);
  fs.writeFileSync(path.join(OUT,'browser-api.json'),JSON.stringify({checks,errors,processes,request_count:requests.length,runtime_root:ROOT},null,2));console.log(`真实API用户近况浏览器 ${checks.length} 组通过，页面异常0。`);
 }finally{await browser?.close();if(api){api.kill('SIGTERM');await Promise.race([new Promise(r=>api.once('exit',r)),delay(5000).then(()=>api.kill('SIGKILL'))]);}fs.writeFileSync(path.join(OUT,'api-browser.log'),apiLog);model.closeAllConnections();await new Promise(r=>model.close(r));}
})().catch(e=>{console.error(e);process.exitCode=1;});
