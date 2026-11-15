// Real isolated API + synthetic local model. Never uses a running Aevora instance.
const {chromium,expect}=require('playwright/test');
const fs=require('node:fs'),path=require('node:path'),os=require('node:os'),http=require('node:http');
const {spawn,spawnSync}=require('node:child_process');
const REPO=path.resolve(__dirname,'../../..'),PYTHON=process.env.AEVORA_PYTHON||path.join(REPO,'backend/.venv/bin/python');
const DIST=process.env.AEVORA_QA_DIST||'/tmp/aevora-starcore-dist';
const root=fs.mkdtempSync(path.join(os.tmpdir(),'aevora-starcore-browser-')),OUT=process.env.AEVORA_QA_OUT||path.join(root,'screenshots');fs.mkdirSync(OUT,{recursive:true});
const token='synthetic-starcore-browser-token',checks=[],errors=[],failed=[];let api,browser,base,requests=0,knownReminder404=0;
const wait=ms=>new Promise(r=>setTimeout(r,ms));
const model=http.createServer(async(req,res)=>{if(req.url==='/v1/models'){res.setHeader('Content-Type','application/json');return res.end(JSON.stringify({data:[{id:'starcore-test',context_window:256000}]}));}
 let raw='';for await(const part of req)raw+=part;const data=JSON.parse(raw);requests++;
 const content=data.messages?.some(m=>String(m.content).includes('长回复'))?Array(90).fill('这里是供滚动可见性检查的长回复。').join('\n\n'):'这是一条已经保存、等你看到的回复。';
 res.setHeader('Content-Type',data.stream?'text/event-stream':'application/json');
 if(data.stream){res.write('data: '+JSON.stringify({choices:[{index:0,delta:{content},finish_reason:null}]})+'\n\n');await wait(700);res.end('data: '+JSON.stringify({choices:[{index:0,delta:{},finish_reason:'stop'}]})+'\n\ndata: [DONE]\n\n');}
 else res.end(JSON.stringify({choices:[{message:{content,tool_calls:[]}}]}));});
async function call(endpoint,body){const r=await fetch(base+'/api'+endpoint,{method:body?'POST':'GET',headers:{Authorization:'Bearer '+token,'Content-Type':'application/json'},...(body?{body:JSON.stringify(body)}:{})});const json=await r.json();if(!r.ok)throw Error(endpoint+':'+r.status+' '+JSON.stringify(json));return json;}
(async()=>{
 await new Promise(r=>model.listen(0,'127.0.0.1',r));const port=await new Promise(r=>{const s=http.createServer();s.listen(0,'127.0.0.1',()=>{const p=s.address().port;s.close(()=>r(p));});});base=`http://127.0.0.1:${port}`;
 const env={...process.env};for(const k of Object.keys(env))if(k.startsWith('AEVORA_'))delete env[k];
 Object.assign(env,{AEVORA_ROOT:root,AEVORA_DB_PATH:path.join(root,'data/aevora.db'),AEVORA_PROJECTS_DIR:path.join(root,'projects'),AEVORA_ARTIFACTS_DIR:path.join(root,'artifacts'),AEVORA_DAILY_MEDIA_DIR:path.join(root,'media'),AEVORA_FRONTEND_DIST:DIST,AEVORA_API_TOKEN:token,AEVORA_EXEC_ENABLED:'0',AEVORA_SANDBOX_EXECUTOR_ENABLED:'0',PYTHONDONTWRITEBYTECODE:'1'});
 const log=fs.openSync(path.join(root,'api.log'),'w');api=spawn(PYTHON,['-m','uvicorn','app.main:app','--host','127.0.0.1','--port',String(port),'--log-level','warning'],{cwd:path.join(REPO,'backend'),env,stdio:['ignore',log,log]});fs.closeSync(log);
 await expect.poll(async()=>{try{return (await fetch(base+'/api/access')).status;}catch{return 0;}},{timeout:20000}).toBe(200);
 const persona=await call('/daily/personas',{label:'鸯青',home_card:'soren'}),conv=await call('/daily/conversations',{persona_id:persona.id});
 const put=await fetch(base+'/api/daily/model-profiles/assistant_primary',{method:'PUT',headers:{Authorization:'Bearer '+token,'Content-Type':'application/json'},body:JSON.stringify({base_url:`http://127.0.0.1:${model.address().port}/v1`,model:'starcore-test',api_key:'synthetic-only',max_input_tokens:120000,hard_input_tokens:200000})});if(!put.ok)throw Error('model setup: '+put.status+' '+await put.text());
 const send=async(text)=>{await call(`/daily/conversations/${conv.id}/turns`,{content:text,idempotency_key:'qa-'+Date.now()+'-'+Math.random()});return (await call(`/daily/conversations/${conv.id}/messages`)).messages.filter(m=>m.role==='assistant').at(-1);};
 const first=await send('离开后完成回复');
 if((await call('/starcore/counts')).reply.unread!==1)throw Error('saved reply missing');checks.push('saved reply creates unread notification');
 // Only synthetic test incident fixtures; the backend unit tests cover real failure events.
 const seed=`from app.config import get_settings\nfrom app.db import connect,tx\nfrom app.services.notifications import _insert\ns=get_settings();assert str(s.db_path).startswith('/tmp/aevora-starcore-browser-')\nc=connect(s.db_path)\nwith tx(c):\n c.execute('UPDATE daily_conversations SET distill_auto_paused=1 WHERE id=?',(${JSON.stringify(conv.id)},))\n c.execute("INSERT INTO daily_topics(id,persona_id,name,normalized_name,round_started_at,round_expires_at,created_at,updated_at) VALUES('synthetic-topic',?,'窗边的约定','窗边的约定','2026-01-01T00:00:00Z','2099-01-01T00:00:00Z','2026-01-01T00:00:00Z','2026-01-01T00:00:00Z')",(${JSON.stringify(persona.id)},))\n _insert(c,key='qa-paused',issue_key='t1:'+${JSON.stringify(conv.id)},category='action',kind='t1_paused',title='自动整理已暂停',body='本次整理失败，原对话仍保留。请查看整理设置。',source_kind='conversation',source_id=${JSON.stringify(conv.id)},persona_id=${JSON.stringify(persona.id)},conversation_id=${JSON.stringify(conv.id)})\n _insert(c,key='qa-config',issue_key='model:topic_digest',category='action',kind='model_missing',title='摘要模型尚未配置',body='已有主题等待生成摘要，请先配置摘要模型。',source_kind='models',source_id='topic_digest',persona_id=${JSON.stringify(persona.id)})\n _insert(c,key='qa-recovery',category='recovered',kind='topic_recovered',title='主题摘要已恢复',body='此前失败的同轮摘要，后台重试后已完成。',source_kind='topic',source_id='synthetic-topic',persona_id=${JSON.stringify(persona.id)})\nc.close()\n`;
 const seeded=spawnSync(PYTHON,['-c',seed],{cwd:path.join(REPO,'backend'),env,encoding:'utf8'});if(seeded.status)throw Error(seeded.stderr);
 browser=await chromium.launch({headless:true,args:['--no-sandbox']});
 for(const [theme,width,height] of [['light',320,700],['light',390,844],['dark',390,844],['light',1440,1000],['dark',1440,1000]]){
  const context=await browser.newContext({viewport:{width,height},reducedMotion:'reduce'});await context.addInitScript(({theme,token})=>{localStorage.setItem('aevora_theme',theme);sessionStorage.setItem('aevora_access_token',token);},{theme,token});
  const page=await context.newPage();page.on('pageerror',e=>errors.push(e.message));page.on('response',r=>{if(r.status()>=400){if(r.url().includes('emotion-cards/unattached'))knownReminder404++;else failed.push(r.status()+' '+r.url());}});
  await page.goto(base+'/',{waitUntil:'networkidle'});await expect(page.locator('.welcome-starcore-action')).toContainText('1 条未读回复 · 2 项待处理');await page.locator('.welcome-starcore').click();checks.push('welcome real counts and starcore entry');await expect(page.getByRole('heading',{name:'星核',exact:true})).toBeVisible();await expect(page.getByText('有一条未读回复',{exact:true})).toBeVisible();
  if(await page.evaluate(()=>document.documentElement.scrollWidth>innerWidth+1))throw Error('starcore overflow');
  if(await page.locator('.starcore-page').evaluate(e=>e.scrollWidth>e.clientWidth+1))throw Error('pane overflow');
  await page.getByRole('heading',{name:'已恢复',exact:true}).scrollIntoViewIfNeeded();await expect(page.getByText('主题摘要已恢复',{exact:true})).toBeVisible();await page.screenshot({path:path.join(OUT,`starcore-${theme}-${width}-lower.png`)});await page.locator('.starcore-page').evaluate(e=>e.scrollTop=0);await page.screenshot({path:path.join(OUT,`starcore-${theme}-${width}.png`)});checks.push(`starcore ${theme} ${width} layout`);
  if(width===390){const fullHeight=await page.locator('.starcore-page').evaluate(e=>e.scrollHeight);await page.setViewportSize({width,height:fullHeight+30});await page.locator('.starcore-page').evaluate(e=>e.scrollTop=0);await page.screenshot({path:path.join(OUT,`starcore-${theme}-390-full.png`)});await page.setViewportSize({width,height});}
  if((await call('/starcore/counts')).reply.unread!==1)throw Error('inbox preview marked reply read');
  if(await page.getByRole('button',{name:'已展示项标为已读'}).count())await page.getByRole('button',{name:'已展示项标为已读'}).first().click();
  if((await call('/starcore/counts')).action.total!==2)throw Error('read action resolved problem');
  await page.getByRole('link',{name:'前往配置'}).click();await expect(page.getByText('模型配置',{exact:true}).first()).toBeVisible();checks.push('model settings deep link');
  await page.goto(base+'/#/starcore',{waitUntil:'networkidle'});await page.getByRole('link',{name:'查看整理设置'}).click();await expect(page.getByRole('heading',{name:'记忆整理',exact:true})).toBeVisible();checks.push('distillation settings deep link');
  await page.goto(base+'/#/starcore',{waitUntil:'networkidle'});const detailResponse=page.waitForResponse(r=>r.url().includes('/memory-center/items/topic/synthetic-topic')&&r.status()===200);await page.getByRole('link',{name:'查看记录',exact:true}).click();await detailResponse;await expect(page.getByText('窗边的约定',{exact:true}).last()).toBeVisible();checks.push('exact memory record deep link');
  await context.close();
 }
 const context=await browser.newContext({viewport:{width:390,height:844},reducedMotion:'reduce'});
 await context.addInitScript(token=>{sessionStorage.setItem('aevora_access_token',token);window.__qaHidden=sessionStorage.getItem('__qaHidden')==='yes';Object.defineProperty(document,'visibilityState',{get:()=>window.__qaHidden?'hidden':'visible'});},token);
 const page=await context.newPage();await page.bringToFront();page.on('pageerror',e=>errors.push(e.message));
 await page.goto(base+`/#/daily/${persona.id}?conversation=${conv.id}&message=${first.id}`,{waitUntil:'networkidle'});
 await expect.poll(async()=>(await call('/starcore/counts')).reply.unread,{timeout:12000}).toBe(0);checks.push('visible reply becomes read without another user message');
 await page.getByRole('textbox',{name:'消息内容'}).fill('我就在窗口等这次流式回复');await page.getByRole('button',{name:'发送',exact:true}).click();
 await expect(page.getByRole('textbox',{name:'消息内容'})).toBeEnabled({timeout:20000});await expect.poll(async()=>(await call('/starcore/counts')).reply.unread,{timeout:12000}).toBe(0);checks.push('foreground streamed reply becomes read without another user response');
 await page.evaluate(()=>{sessionStorage.setItem('__qaHidden','yes');window.__qaHidden=true;document.dispatchEvent(new Event('visibilitychange'));});
 const second=await send('隐藏标签页中的新回复');await page.goto(base+`/#/daily/${persona.id}?conversation=${conv.id}&message=${second.id}`,{waitUntil:'networkidle'});await wait(1800);
 if((await call('/starcore/counts')).reply.unread!==1)throw Error('hidden page read reply');checks.push('hidden page preserves unread');
 await page.evaluate(()=>{sessionStorage.removeItem('__qaHidden');window.__qaHidden=false;document.dispatchEvent(new Event('visibilitychange'));window.dispatchEvent(new Event('focus'));});
 await expect.poll(async()=>(await call('/starcore/counts')).reply.unread,{timeout:12000}).toBe(0);checks.push('returning foreground reads visible reply');
 await send('设置遮挡时完成的回复');await page.goto(base+`/#/daily/${persona.id}?conversation=${conv.id}&settings=memory`,{waitUntil:'networkidle'});await wait(1600);
 if((await call('/starcore/counts')).reply.unread!==1)throw Error('overlay read reply');checks.push('settings overlay preserves unread');
 await page.getByRole('button',{name:'返回设置',exact:true}).click();await page.getByRole('button',{name:'返回聊天',exact:true}).click();
 await expect.poll(async()=>(await call('/starcore/counts')).reply.unread,{timeout:12000}).toBe(0);checks.push('closing overlay exposes reply');
 await send('长回复');await page.goto(base+`/#/daily/${persona.id}?conversation=${conv.id}`,{waitUntil:'domcontentloaded'});
 await page.locator('.chat-seen-marker').last().waitFor({state:'attached'});await page.locator('.daily-messages').evaluate(e=>e.scrollTop=0);await wait(1700);
 if((await call('/starcore/counts')).reply.unread!==1)throw Error('offscreen reply read');checks.push('offscreen long reply stays unread');
 await page.locator('.daily-messages').evaluate(e=>e.scrollTop=e.scrollHeight);
 await expect.poll(async()=>(await call('/starcore/counts')).reply.unread,{timeout:12000}).toBe(0);checks.push('scrolling to end reads long reply');
 await context.close();if(errors.length||failed.length)throw Error(JSON.stringify({errors,failed}));
 fs.writeFileSync(path.join(OUT,'result.json'),JSON.stringify({checks,errors,failed,knownReminder404,model:'local synthetic only',modelRequests:requests,productionTouched:false},null,2));console.log(JSON.stringify({checks:checks.length,errors,failed,knownReminder404,output:OUT}));
})().catch(error=>{console.error(error);process.exitCode=1;}).finally(async()=>{if(browser)await browser.close();if(api){api.kill('SIGINT');await Promise.race([new Promise(r=>api.once('exit',r)),wait(6000)]);if(api.exitCode===null)api.kill('SIGKILL');}model.closeAllConnections();model.close();});
