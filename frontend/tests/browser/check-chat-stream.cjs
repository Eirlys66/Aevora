let pw;
try { pw = require('playwright/test'); }
catch { console.error('需要 playwright：在 frontend/ 下执行 npm i -D playwright 且 npx playwright install chromium'); process.exit(2); }
const {chromium,expect}=pw;
const http=require('node:http'),fs=require('node:fs'),path=require('node:path'),assert=require('node:assert/strict');
const os=require('node:os');
// 仓库根按本文件位置推断：frontend/tests/browser/ -> 上三级。
const REPO=process.env.AEVORA_REPO||path.resolve(__dirname,'../../..');
const PYTHON=process.env.AEVORA_PYTHON||path.join(REPO,'backend/.venv/bin/python');
const BACKEND=path.join(REPO,'backend');
const DIST=process.env.AEVORA_DIST||path.join(REPO,'frontend/dist');
// 结果与截图默认落在临时目录，跑完会打印路径。
const OUT=process.env.AEVORA_QA_OUT||fs.mkdtempSync(path.join(os.tmpdir(),'aevora-qa-'));

async function launchBrowser(){
  try{return await chromium.launch({headless:true,args:['--no-sandbox']});}
  catch(e){
    if(String(e&&e.message).includes('error while loading shared libraries'))
      console.error('浏览器缺系统库（例如 libatk-1.0.so.0）：在本机执行 sudo npx playwright install-deps chromium，'
        +'或用 LD_LIBRARY_PATH 指向已解压的库目录后重跑。');
    throw e;
  }
}
const {spawn}=require('node:child_process');
const root=fs.mkdtempSync(path.join(os.tmpdir(),'aevora-chat-stream-browser-'));
const results=[],requests=[],disconnected=[],processEvidence=[];let apiProc,browser,apiLogs='';
function observeAPI(process){
 processEvidence.push({pid:process.pid,started:true});
 process.on('exit',(code,signal)=>processEvidence.push({pid:process.pid,code,signal}));
 process.stdout.on('data',b=>apiLogs+=b);process.stderr.on('data',b=>apiLogs+=b);
}
const token='synthetic-stream-browser-token';
function frame(delta={},finish=null){return `data: ${JSON.stringify({choices:[{index:0,delta,finish_reason:finish}]})}\r\n\r\n`;}
const sleep=ms=>new Promise(r=>setTimeout(r,ms));
const model=http.createServer(async(req,res)=>{
 if(req.url==='/v1/models'){res.writeHead(200,{'Content-Type':'application/json'});res.end(JSON.stringify({data:[{id:'browser-stream',context_window:256000}]}));return;}
 req.setEncoding('utf8');
 let raw='';for await(const c of req)raw+=c;const body=JSON.parse(raw);requests.push(body);
 const users=body.messages.filter(m=>m.role==='user');const input=String(users.at(-1)?.content??'');
 const afterTool=body.messages.at(-1)?.role==='tool';
 if(!body.stream){res.writeHead(200,{'Content-Type':'application/json'});res.end(JSON.stringify({choices:[{message:{content:'结构化兼容回复'},finish_reason:'stop'}]}));return;}
 res.writeHead(200,{'Content-Type':'text/event-stream','Cache-Control':'no-cache','Connection':'keep-alive'});
 res.on('close',()=>disconnected.push(input));
 try {
  if(input.includes('只思考用例') && requests.filter(r=>String(r.messages.filter(m=>m.role==='user').at(-1)?.content).includes('只思考用例')).length===1){
   res.write(frame({reasoning_content:'公开过程示例'},'stop'));res.end('data: [DONE]\n\n');return;
  }
  if(input.includes('操作用例')||input.includes('只思考用例')){
   res.write(frame({content:'操作回答'+requests.length},'stop'));res.end('data: [DONE]\n\n');return;
  }
  if(input.includes('审批暂停测试')){
   if(afterTool){res.write(frame({content:'审批测试未进入等待确认。'}));res.write(frame({},'stop'));res.end('data: [DONE]\n\n');return;}
   res.write(frame({content:'这项操作需要确认。'}));
   res.write(frame({tool_calls:[{index:0,id:'qa-approval',type:'function',function:{name:'call_package_tool',arguments:JSON.stringify({package_id:'tp_a1b2c3d4e5f6',tool_name:'delete_qa',arguments:{}})}}]}));
   res.write(frame({},'tool_calls'));res.end('data: [DONE]\n\n');return;
  }
  if(input.includes('工具失败提醒测试')){
   if(!afterTool){
    res.write(frame({reasoning_content:'合成失败工具测试'}));
    res.write(frame({tool_calls:[{index:0,id:'qa-failure',type:'function',function:{name:'qa_unregistered_tool',arguments:'{}'}}]}));
    res.write(frame({},'tool_calls'));res.end('data: [DONE]\n\n');return;
   }
   res.write(frame({content:'工具没有执行成功。'}));res.write(frame({},'stop'));res.end('data: [DONE]\n\n');return;
  }
  if(input.includes('空白工具过程测试')){
   res.write(frame({content:' \n <｜｜DSML｜｜ calls><｜｜DSML｜｜ invoke name="list_memories"></｜｜DSML｜｜ invoke></｜｜DSML｜｜ calls>'}));
   res.write(frame({},'stop'));res.end('data: [DONE]\n\n');return;
  }
  if(input.includes('外部工具说明测试')){
   const toolRows=body.messages.filter(m=>m.role==='tool');
   const schemaRead=toolRows.some(m=>String(m.content).includes('FULL_SCHEMA_DESCRIPTION_END'));
   const warningRead=toolRows.some(m=>String(m.content).includes('schema_validation_skipped'));
   if(!warningRead){
    const name=schemaRead?'load_tool_package':'get_package_tool_schema';
    const args=schemaRead?{package_id:'tp_a1b2c3d4e5f6',tool_names:['qa_read_catalog','qa_unsupported']}
      :{tool_name:'qa_read_catalog'};
    res.write(frame({tool_calls:[{index:0,id:'external-qa-'+requests.length,type:'function',function:{name,arguments:JSON.stringify(args)}}]}));
    res.write(frame({},'tool_calls'));res.end('data: [DONE]\n\n');return;
   }
   res.write(frame({content:'完整说明已读取，加载 warning 已确认，聊天仍可正常继续。'}));
   res.write(frame({},'stop'));res.end('data: [DONE]\n\n');return;
  }
  if(input.includes('内置展开测试')){
   const results=body.messages.filter(m=>m.role==='tool');
   const loaded=results.some(m=>m.tool_call_id==='browser-internal-load');
   const called=results.some(m=>m.tool_call_id==='browser-internal-call');
   if(!called){
    const name=loaded?'call_internal_tool':'load_internal_tools';
    const args=loaded?{tool_name:'list_worldbook_sections',arguments:{}}:{group:'worldbook'};
    res.write(frame({content:loaded?'继续读取目录。':'先展开需要的内置能力。'}));
    res.write(frame({tool_calls:[{index:0,id:loaded?'browser-internal-call':'browser-internal-load',type:'function',function:{name,arguments:JSON.stringify(args)}}]}));
    res.write(frame({},'tool_calls'));res.end('data: [DONE]\n\n');return;
   }
  }
  if(input.includes('工具测试')&&!afterTool){
   res.write(frame({content:'我先查询一下相关记忆，然后给你回答。'}));await sleep(500);
   res.write(frame({tool_calls:[{index:0,id:'browser-tool-'+requests.length,type:'function',function:{name:'list_memories',arguments:'{"limit":'}}]}));await sleep(200);
   res.write(frame({tool_calls:[{index:0,function:{arguments:'1}'}}]}));res.write(frame({},'tool_calls'));res.end('data: [DONE]\n\n');return;
  }
  if(input.includes('弹窗')&&afterTool){
   res.write(frame({reasoning_content:'弹窗期间仍在生成',content:'工具调用完成后继续输出。'}));
   for(let i=0;i<8;i++){await sleep(350);if(res.destroyed)return;res.write(frame({content:'\n\n生成中的公开正文，用于验证弹窗关闭后不会跳到最新内容。'}));}
   res.write(frame({},'stop'));res.end('data: [DONE]\n\n');return;
  }
  res.write(frame({reasoning_content:'PUBLIC_THINKING_TEST',content:'第一段文字已经到达，这是真实分块响应。'}));
  await sleep(input.includes('停止测试')?10000:2500);
  if(res.destroyed)return;
  res.write(frame({content:'第二段接续完成。'}));await sleep(300);
  res.write(frame({},'stop'));res.end('data: [DONE]\n\n');
 }catch{res.destroy();}
});
(async()=>{
 await new Promise(r=>model.listen(0,'127.0.0.1',r));const modelPort=model.address().port;
 const env=Object.fromEntries(['PATH','LANG','LC_ALL'].filter(k=>process.env[k]).map(k=>[k,process.env[k]]));
 Object.assign(env,{AEVORA_ROOT:root,AEVORA_DB_PATH:path.join(root,'data/aevora.db'),AEVORA_PROJECTS_DIR:path.join(root,'projects'),AEVORA_ARTIFACTS_DIR:path.join(root,'artifacts'),AEVORA_DAILY_MEDIA_DIR:path.join(root,'media'),AEVORA_FRONTEND_DIST:DIST,AEVORA_API_TOKEN:token,AEVORA_EXEC_ENABLED:'0',AEVORA_SANDBOX_EXECUTOR_ENABLED:'0',PYTHONDONTWRITEBYTECODE:'1'});
 // Choose a free loopback port before starting the bounded test API.
 const chooser=http.createServer();await new Promise(r=>chooser.listen(0,'127.0.0.1',r));const port=chooser.address().port;await new Promise(r=>chooser.close(r));
 const base='http://127.0.0.1:'+port;
 apiProc=spawn(PYTHON,['-m','uvicorn','app.main:app','--host','127.0.0.1','--port',String(port),'--log-level','warning'],{cwd:BACKEND,env,stdio:['ignore','pipe','pipe']});
 observeAPI(apiProc);
 let logs='';apiProc.stdout.on('data',b=>logs+=b);apiProc.stderr.on('data',b=>logs+=b);
 const api=async(url,body,method=body?'POST':'GET')=>{let r=await fetch(base+'/api'+url,{method,headers:{Authorization:'Bearer '+token,'Content-Type':'application/json'},body:body?JSON.stringify(body):undefined});assert(r.ok,`${url}: ${r.status} ${await r.clone().text()}`);return r.json();};
 for(let i=0;i<80;i++){try{if((await fetch(base+'/api/access')).ok)break;}catch{}await sleep(100);if(i===79)throw Error(logs);}
 await api('/daily/model-profiles/assistant_primary',{base_url:`http://127.0.0.1:${modelPort}/v1`,model:'browser-stream',max_input_tokens:120000,hard_input_tokens:180000},'PUT');
 const persona=await api('/daily/personas',{label:'流式浏览器验收',ai_persona:'准确，不调用未授权操作。'});
 const conv=await api('/daily/conversations',{persona_id:persona.id});
 const other=await api('/daily/conversations',{persona_id:persona.id});
 browser=await launchBrowser();const ctx=await browser.newContext({viewport:{width:390,height:844},reducedMotion:'reduce'});
 await ctx.addInitScript(t=>sessionStorage.setItem('aevora_access_token',t),token);
 if(process.env.AEVORA_CHAT_ACTIONS_ONLY){
  await require('./message-action-cases.cjs')({browser,ctx,base,persona,conv,token,requests,OUT,results});
  console.log(JSON.stringify(results));return;
 }
 const page=await ctx.newPage();const errors=[];page.on('pageerror',e=>errors.push(e.message));
 const openTool=async(name)=>{
   if(await page.locator('.aevora-dialog[open]').count())await page.keyboard.press('Escape');
   const message=page.locator('.daily-message.assistant').last();
   await expect(message.locator('.chat-process-group').first()).toBeVisible();
   const toggles=message.locator('.chat-process-group > .chat-process-toggle');
   for(let i=0;i<await toggles.count();i++)if(await toggles.nth(i).getAttribute('aria-expanded')!=='true')await toggles.nth(i).click();
   const lines=message.locator('.chat-tool-line');
   const line=name?lines.filter({has:page.locator('.chat-tool-call').filter({hasText:name})}).first():lines.last();
   await line.locator('.chat-tool-result').click();
   await expect(page.locator('.chat-tool-modal')).toBeVisible();
 };

 await page.goto(base+'/#/daily/'+persona.id+'?conversation='+conv.id);await page.locator('textarea').first().waitFor();
 // Empty conversation ordering may select either; use the sidebar by locating IDs in response.
 const ensureConv=async()=>{const messages=await api('/daily/conversations/'+conv.id+'/messages');return messages;};
 const input=page.locator('.daily-composer textarea');
 await input.fill('普通流式测试');await page.getByRole('button',{name:'发送',exact:true}).click();
 await expect(page.locator('.daily-stream')).toContainText('第一段文字已经到达',{timeout:10000});
 assert.equal(await page.locator('.daily-stream').getByText('第二段接续完成。',{exact:false}).count(),0);
 results.push('模型结束前真实正文已经显示');
 const liveProcess=page.locator('.daily-stream .chat-process-group').first();
 await liveProcess.locator('> .chat-process-toggle').click();
 await liveProcess.locator('.chat-thought > .chat-process-toggle').click();
 await expect(liveProcess.locator('.chat-thought-body')).toContainText('PUBLIC_THINKING_TEST');

 await expect(page.locator('.daily-stream')).toHaveCount(0,{timeout:10000});
 await expect(page.locator('.daily-message.assistant .daily-message-content')).toContainText(['第一段文字已经到达，这是真实分块响应。第二段接续完成。']);
 assert.equal(requests.length,1);results.push('正式保存后仅一条助手消息');
 const savedProcess=page.locator('.daily-message.assistant .chat-process-group').first();
 await expect(savedProcess.locator('> .chat-process-toggle')).toHaveAttribute('aria-expanded','true');
 await expect(savedProcess.locator('.chat-thought > .chat-process-toggle')).toHaveAttribute('aria-expanded','true');
 await savedProcess.locator('.chat-thought > .chat-process-toggle').click();
 await savedProcess.locator('> .chat-process-toggle').click();
 results.push('实时手动展开选择在保存切换历史后保持，不被自动收起覆盖');

 const firstProcess=page.locator('.daily-message.assistant .chat-process-group').first();
 await firstProcess.locator('> .chat-process-toggle').click();
 await firstProcess.locator('.chat-thought > .chat-process-toggle').click();
 await expect(firstProcess.locator('.chat-thought-body')).toContainText('PUBLIC_THINKING_TEST');
 assert.equal(requests.length,1);
 await page.reload();await expect(page.locator('.daily-composer textarea')).toBeEnabled();
 await expect(page.locator('.daily-message.assistant .chat-process-group')).toHaveCount(1);
 assert(!await page.locator('body').innerText().then(t=>t.includes('PUBLIC_THINKING_TEST')));
 results.push('思考按需展开且刷新后保留，默认折叠、不重复请求模型');

 const recallEntry=page.locator('.chat-recall-toggle').last();await recallEntry.click();
 await expect(recallEntry).toContainText('本条未召回记忆');assert.equal(requests.length,1);await recallEntry.click();
 results.push('正式回复可读取后端确认的空召回状态，查看不会重调模型');
 // Refresh while generating: the same API/model task must survive.
 await input.fill('刷新恢复测试');await page.getByRole('button',{name:'发送',exact:true}).click();
 await expect(page.locator('.daily-stream')).toContainText('第一段文字已经到达',{timeout:10000});
 const before=requests.length;await page.reload();
 await expect(page.locator('.daily-stream')).toContainText('第一段文字已经到达',{timeout:10000});
 await expect(page.locator('.daily-stream')).toHaveCount(0,{timeout:10000});assert.equal(requests.length,before);results.push('刷新恢复不重复模型调用');
 await page.locator('.daily-composer textarea').fill('工具测试');await page.getByRole('button',{name:'发送',exact:true}).click();
 await expect(page.locator('.daily-stream')).toContainText('思考与工具调用',{timeout:10000});
 await expect(page.locator('.daily-stream')).toHaveCount(0,{timeout:10000});assert.equal(requests.length,before+2);results.push('原生工具分片调用后继续流式回答');
 // Formal replies retain durable tool evidence after the transient stream disappears.
 const toolRequestCount=requests.length;
 await openTool();
 await expect(page.locator('.aevora-dialog[open]')).toContainText('list_memories');
 await expect(page.locator('.aevora-dialog[open]')).toContainText('完成');
 await expect(page.locator('.chat-tool-modal pre')).toContainText('[]');
 await page.evaluate(()=>Object.defineProperty(navigator,'clipboard',{configurable:true,value:undefined}));
 await page.getByRole('button',{name:'复制结果',exact:true}).click();
 await expect(page.locator('.chat-tool-modal')).toContainText('已复制');
 await page.getByRole('tab',{name:'调用参数',exact:true}).click();
 await expect(page.locator('.chat-tool-modal pre')).toContainText('limit');
 await page.getByRole('tab',{name:'执行结果',exact:true}).click();

 assert.equal(requests.length,toolRequestCount);
 await page.reload();await expect(page.locator('.daily-composer textarea')).toBeEnabled();
 await openTool();
 await expect(page.locator('.aevora-dialog[open]')).toContainText('list_memories');
 await page.keyboard.press('Escape');
 assert.equal(requests.length,toolRequestCount);
 results.push('工具结果随正式回复保留，刷新后仍可查看，展开不重调模型或工具');
 const ordered=page.locator('.daily-message.assistant').last();
 const orderedText=await ordered.innerText();
 assert(orderedText.indexOf('我先查询一下')<orderedText.indexOf('list_memories'));
 assert(orderedText.indexOf('list_memories')<orderedText.indexOf('第一段文字已经到达'));
 await expect(ordered.locator('.chat-tool-line')).toHaveCount(1);
 await expect(ordered.locator('.chat-public-text').filter({hasText:'我先查询一下'})).toHaveCount(1);
 results.push('刷新后公开说明、工具与最终正文顺序一致，各只出现一次');
 await page.route(/\/messages(?:\?|$)/,async route=>{
   const response=await route.fetch();const data=await response.json();
   for(const message of data.messages||[])delete message.presentation_attempts;
   await route.fulfill({response,json:data});
 },{times:1});
 await page.reload();await expect(page.locator('.daily-composer textarea')).toBeEnabled();
 await page.locator('.chat-tools-toggle').last().click();
 await page.locator('.chat-tools-panel').last().getByRole('button',{name:/查看执行结果/}).last().click();
 await expect(page.locator('.chat-tool-modal pre')).toContainText('[]');
 await page.keyboard.press('Escape');assert.equal(requests.length,toolRequestCount);
 results.push('无时间线旧消息沿原执行证据读取，同样使用工具弹窗，不补造思考');

 // Returned text is escaped. Use presentation-only interception, never a real secret/tool.
 await page.reload();await expect(page.locator('.daily-composer textarea')).toBeEnabled();
 await page.route('**/presentation/*?*',async route=>{
   const response=await route.fetch();const data=await response.json();
   data.result='<img src=x onerror="window.__toolXss=1"> 合成工具返回';
   await route.fulfill({response,json:data});
 },{times:1});
 await openTool();
 await expect(page.locator('.aevora-dialog[open]')).toContainText('合成工具返回');
 assert.equal(await page.locator('img[src="x"]').count(),0);
 assert.equal(await page.evaluate(()=>window.__toolXss),undefined);
 for(const theme of ['light','dark']){
   await page.evaluate(t=>{
     localStorage.setItem('aevora_theme',t);
     window.dispatchEvent(new StorageEvent('storage',{key:'aevora_theme',newValue:t,storageArea:localStorage}));
   },theme);
   await expect(page.locator('.chat-surface')).toHaveAttribute('data-theme',theme);
   for(const width of [390,1440]){
     await page.setViewportSize({width,height:width===390?844:1000});
     await page.locator('.aevora-dialog[open]').scrollIntoViewIfNeeded();
     assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1));
     await page.screenshot({path:path.join(OUT,`tools-${theme}-${width}.png`)});
   }
 }
 assert.equal(requests.length,toolRequestCount);
 await page.keyboard.press('Escape');
 await page.setViewportSize({width:390,height:844});
 results.push('工具记录深浅主题与窄宽屏可读，返回HTML按文字展示');
 // Deferred internal descriptions travel through the real streaming adapter;
 // neither the native tool array nor the early system prefix changes.
 const builtinStart=requests.length;
 await page.locator('.daily-composer textarea').fill('内置展开测试');
 await page.getByRole('button',{name:'发送',exact:true}).click();
 await expect(page.locator('.daily-stream')).toHaveCount(1);
 await expect(page.locator('.daily-stream')).toHaveCount(0,{timeout:10000});
 assert.equal(requests.length,builtinStart+3);
 const builtinRequests=requests.slice(builtinStart);
 assert.deepEqual(builtinRequests[0].tools,builtinRequests[1].tools);
 assert.deepEqual(builtinRequests[1].tools,builtinRequests[2].tools);
 assert.deepEqual(builtinRequests[0].messages[0],builtinRequests[2].messages[0]);
 assert(builtinRequests[2].messages.some(m=>m.tool_call_id==='browser-internal-load'));
 const builtinResult=JSON.parse(builtinRequests[2].messages.find(m=>m.tool_call_id==='browser-internal-call').content);
 assert.equal(builtinResult.ok,true);
 await openTool();
 await expect(page.locator('.aevora-dialog[open]')).toContainText('call_internal_tool');
 await page.screenshot({path:path.join(OUT,'internal-tools-mobile.png')});
 await page.reload();await expect(page.locator('.daily-composer textarea')).toBeEnabled();
 await openTool('load_internal_tools');
 await expect(page.locator('.aevora-dialog[open]')).toContainText('load_internal_tools');
 await page.keyboard.press('Escape');
 assert.equal(requests.length,builtinStart+3);
 results.push('内置按需展开和真实读取可流式续答，清单与前缀稳定，刷新后保留工具证据');
 // Slow start and slow final metadata expose the two former placeholder windows.
 await page.evaluate(()=>{
   window.__pendingFlashes=[];
   new MutationObserver(()=>document.querySelectorAll('.daily-pending-message .daily-message-content').forEach(el=>{
     if(['附件消息','0 个附件',''].includes(el.textContent))window.__pendingFlashes.push(el.textContent);
   })).observe(document.body,{subtree:true,childList:true,characterData:true});
 });
 await page.route('**/turns/start',async route=>{
   const response=await route.fetch();await sleep(900);await route.fulfill({response});
 },{times:1});
 await page.route('**/api/daily/conversations?*',async route=>{
   const response=await route.fetch();await sleep(1500);await route.fulfill({response});
 },{times:1});
 await page.locator('.daily-composer textarea').fill('发送占位修复测试');
 await page.getByRole('button',{name:'发送',exact:true}).click();
 await expect(page.locator('.daily-pending-message')).toContainText('发送占位修复测试');
 await expect(page.locator('.daily-stream')).toHaveCount(1);
 await expect(page.locator('.daily-stream')).toHaveCount(0,{timeout:10000});
 await expect(page.locator('.daily-composer textarea')).toBeEnabled();
 assert.equal(await page.locator('.daily-pending-message').count(),0);
 await sleep(1700);assert.deepEqual(await page.evaluate(()=>window.__pendingFlashes),[]);
 results.push('慢启动显示实际待发正文，完成后慢元数据刷新不闪出虚假气泡');
 // The first message refresh intentionally returns after the terminal refresh.
 const formalCount=await page.locator('.daily-message.assistant:not(.daily-stream)').count();
 await page.route(url=>/\/conversations\/[^/]+\/messages$/.test(url.pathname),async route=>{
   const response=await route.fetch();await sleep(4500);await route.fulfill({response});
 },{times:1});
 await page.locator('.daily-composer textarea').fill('旧刷新回包测试');
 await page.getByRole('button',{name:'发送',exact:true}).click();
 await expect(page.locator('.daily-stream')).toHaveCount(1);
 await expect(page.locator('.daily-stream')).toHaveCount(0,{timeout:10000});
 await expect(page.locator('.daily-message.assistant:not(.daily-stream)')).toHaveCount(formalCount+1);
 await sleep(2200);
 await expect(page.locator('.daily-message.assistant:not(.daily-stream)')).toHaveCount(formalCount+1);
 assert.deepEqual(await page.evaluate(()=>window.__pendingFlashes),[]);
 results.push('旧消息刷新晚到不会覆盖新正式回复');
 assert(requests.every(r=>r.messages.filter(m=>m.role==='user').every(m=>!String(m.content).includes('［时间信息｜系统附加］'))));
 assert(requests.some(r=>r.messages.some(m=>m.role==='system'&&String(m.content).startsWith('<message_time'))));
 results.push('真实出站请求中时间独立于用户正文');
 await page.locator('.daily-composer textarea').fill('停止测试');await page.getByRole('button',{name:'发送',exact:true}).click();
 await expect(page.locator('.daily-stream')).toContainText('第一段文字已经到达',{timeout:10000});
 await page.route('**/stop',async route=>{const response=await route.fetch();await sleep(1200);await route.fulfill({response});},{times:1});
 await page.getByRole('button',{name:'停止',exact:true}).click();await expect(page.locator('.daily-composer textarea')).toBeEnabled({timeout:7000});await expect(page.getByRole('button',{name:'停止',exact:true})).toHaveCount(0,{timeout:7000});
 await sleep(1500);await expect(page.locator('.daily-stream')).toHaveCount(0);
 const stoppedMessage=page.locator('.daily-message.assistant').last();
 await expect(stoppedMessage.locator('.chat-message-presentation')).toHaveCount(1);
 await expect(stoppedMessage).toContainText('这一轮被中断了');
 await page.reload();await expect(page.locator('.daily-stream')).toHaveCount(0);
 await expect(page.locator('.daily-message.assistant').last().locator('.chat-message-presentation')).toHaveCount(1);
 assert(disconnected.some(t=>t.includes('停止测试')));results.push('停止关闭上游HTTP连接并保留草稿，晚到响应不覆盖终态');
 const sendCase=async(text)=>{await page.locator('.daily-composer textarea').fill(text);await page.getByRole('button',{name:'发送',exact:true}).click();};
 const waitAnswer=async()=>{await expect(page.locator('.daily-stream')).toHaveCount(0,{timeout:10000});};
 // Lose the successful 202 response, while the model continues on the server.
 let count=requests.length;
 await page.route('**/turns/start',async route=>{await route.fetch();await route.abort();},{times:1});
 await sendCase('启动响应丢失测试');await expect(page.locator('.daily-stream')).toContainText('第一段文字已经到达',{timeout:10000});await waitAnswer();
 assert.equal(requests.length,count+1);results.push('启动202响应丢失后按幂等键找回，不重新提交');
 count=requests.length;
 await page.route('**/turns/*/stream?*',route=>route.abort(),{times:1});
 await sendCase('订阅断开测试');await expect(page.locator('.daily-stream')).toContainText('第一段文字已经到达',{timeout:10000});await waitAnswer();
 assert.equal(requests.length,count+1);results.push('订阅断开自动重连，按快照接回且不重复生成');
 count=requests.length;
 await sendCase('切换会话测试');await expect(page.locator('.daily-stream')).toContainText('第一段文字已经到达',{timeout:10000});
 await page.goto(base+'/#/daily/'+persona.id+'?conversation='+other.id);await expect(page.locator('.daily-composer textarea')).toBeVisible();
 assert.equal(await page.locator('.daily-stream').count(),0);
 await page.goto(base+'/#/daily/'+persona.id+'?conversation='+conv.id);await expect(page.locator('.daily-composer textarea')).toBeVisible();await waitAnswer();
 assert.equal(requests.length,count+1);results.push('切换会话不串回复，切回恢复原回合');
 // Kill only this isolated API while a partial response exists, then restart the same test database.
 count=requests.length;
 await sendCase('进程崩溃恢复测试');await expect(page.locator('.daily-stream')).toContainText('第一段文字已经到达',{timeout:10000});
 const interrupted=(await api('/daily/conversations/'+conv.id+'/turns/current')).stream;
 assert(interrupted&&interrupted.segments.some(s=>s.text.includes('第一段文字')));
 const exited=new Promise(r=>apiProc.once('exit',r));apiProc.kill('SIGKILL');await exited;
 apiProc=spawn(PYTHON,['-m','uvicorn','app.main:app','--host','127.0.0.1','--port',String(port),'--log-level','warning'],{cwd:BACKEND,env,stdio:['ignore','pipe','pipe']});
 observeAPI(apiProc);
 apiProc.stdout.on('data',b=>logs+=b);apiProc.stderr.on('data',b=>logs+=b);
 for(let i=0;i<100;i++){try{if((await fetch(base+'/api/access')).ok)break;}catch{}await sleep(100);if(i===99)throw Error(logs);}
 await page.reload();await expect(page.locator('.daily-composer textarea')).toBeEnabled({timeout:10000});
 await expect(page.locator('.chat-unfinished')).toContainText('第一段文字',{timeout:10000});
 await expect(page.locator('.chat-unfinished')).toContainText('中断',{timeout:10000});
 const restored=await api('/daily/conversations/'+conv.id+'/turns/'+interrupted.turn_id+'/status');
 assert.equal(restored.state,'interrupted');assert.equal(restored.turn_status,'failed');assert.equal(restored.assistant_message_id,null);
 assert.equal(requests.length,count+1);results.push('API进程意外退出后草稿保留，标记中断且不自动重跑');
 await expect(page.locator('.chat-unfinished [role=alert]')).toContainText('服务重启中断了本次回复');
 results.push('已有时间线时，具体中断原因仍在折叠区外显示');
 // Seed only this temporary database. Metadata queries never contact a real MCP.
 const seedCode=`import sqlite3,json,hashlib,sys
from pathlib import Path
p=Path(sys.argv[1]);assert '/tmp/aevora-chat-stream-browser-' in str(p)
c=sqlite3.connect(p);c.execute('PRAGMA foreign_keys=ON');now='2026-11-17T00:00:00Z';persona=sys.argv[2]
from app.services.tool_packages import _action_class
assert _action_class('delete_qa','Delete synthetic resource.',{'type':'object','properties':{}})=='destructive'
c.execute("INSERT INTO daily_tool_packages (id,name,transport,endpoint,status,catalog_revision,created_at,updated_at) VALUES ('tp_a1b2c3d4e5f6','qa-package','remote_mcp','https://example.invalid/mcp','ready',1,?,?)",(now,now))
c.execute("INSERT INTO daily_persona_tool_preferences (id,persona_id,package_id,enabled,created_at,updated_at) VALUES ('qa-pref',?,'tp_a1b2c3d4e5f6',1,?,?)",(persona,now,now))
for name,schema,desc in [('qa_read_catalog',{'type':'object','properties':{'code':{'type':'string','maxLength':4}},'required':['code']},'Read the synthetic catalog. '+('Detailed instructions. '*100)+'FULL_SCHEMA_DESCRIPTION_END'),('qa_unsupported',{'type':'object','properties':{'x':{'$ref':'https://example.invalid/not-fetched'}}},'A deliberately unsupported synthetic schema.'),('delete_qa',{'type':'object','properties':{}},'Delete synthetic resource. Approval-only; never execute.')]:
 raw=json.dumps(schema,sort_keys=True);sha=hashlib.sha256(raw.encode()).hexdigest()
 c.execute("INSERT INTO daily_package_tools (id,package_id,tool_key,remote_name,model_alias,catalog_revision,description,input_schema,schema_sha256,created_at) VALUES (?,'tp_a1b2c3d4e5f6',?,?,?,1,?,?,?,?)",(name,name,name,name,desc,raw,sha,now))
 c.execute("INSERT INTO daily_tool_grants (id,persona_id,tool_id,approved_sha256,action_class,granted_at) VALUES (?,?,?,?,?,?)",('grant-'+name,persona,name,sha,'destructive' if name=='delete_qa' else 'read',now))
c.commit();c.close()`;
 const seeded=spawn(PYTHON,['-c',seedCode,path.join(root,'data/aevora.db'),persona.id],{cwd:BACKEND,env,stdio:['ignore','pipe','pipe']});
 let seedErrors='';seeded.stderr.on('data',chunk=>seedErrors+=chunk);
 assert.equal(await new Promise(resolve=>seeded.once('exit',resolve)),0,seedErrors);
 const externalStart=requests.length;
 await page.locator('.daily-composer textarea').fill('外部工具说明测试');await page.getByRole('button',{name:'发送',exact:true}).click();
 await expect(page.locator('.daily-message.assistant .daily-message-content').last()).toContainText('聊天仍可正常继续',{timeout:10000});
 await expect(page.locator('.daily-tool-warning')).toBeVisible();
 await page.locator('.daily-tool-warning summary').click();await expect(page.locator('.daily-tool-warning')).toContainText('qa_unsupported');
 const outgoing=requests.slice(externalStart);assert.equal(outgoing.length,3);
 const compact=outgoing[0].tools.find(t=>t.function.name==='qa_read_catalog').function;
 assert(outgoing[0].tools.some(t=>t.function.name==='qa_unsupported'));
 assert.equal(compact.parameters.properties.code.maxLength,undefined);
 assert(!compact.description.includes('FULL_SCHEMA_DESCRIPTION_END'));
 assert(outgoing[1].messages.some(m=>m.role==='tool'&&String(m.content).includes('FULL_SCHEMA_DESCRIPTION_END')&&String(m.content).includes('maxLength')));
 const fixedTools=JSON.stringify(outgoing[0].tools);assert(outgoing.every(r=>JSON.stringify(r.tools)===fixedTools));
 await page.reload();await expect(page.locator('.daily-tool-warning')).toBeVisible();
 await openTool('get_package_tool_schema');await expect(page.locator('.aevora-dialog[open]')).toContainText('get_package_tool_schema');
 await expect(page.locator('.aevora-dialog[open]')).toContainText('FULL_SCHEMA_DESCRIPTION_END');
 for(const theme of ['light','dark'])for(const width of [390,1440]){
  await page.evaluate(t=>{localStorage.setItem('aevora_theme',t);window.dispatchEvent(new StorageEvent('storage',{key:'aevora_theme',newValue:t,storageArea:localStorage}));},theme);
  await page.setViewportSize({width,height:width===390?844:1000});
  assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1));
  await page.screenshot({path:path.join(OUT,'external-warning-'+theme+'-'+width+'.png')});
 }
 assert.equal(requests.length,externalStart+3);
 results.push('外部精简Schema可见、按需完整查询、部分加载warning不阻断续答，刷新后警告和工具证据保留');
 if(await page.locator('.aevora-dialog[open]').count())await page.keyboard.press('Escape');
 await page.locator('.daily-composer textarea').fill('工具测试 弹窗滚动保持');
 await page.getByRole('button',{name:'发送',exact:true}).click();
 await expect(page.locator('.daily-stream .chat-process-group > .chat-process-toggle')).toBeVisible();
 await openTool();
 const lockedPosition=await page.locator('.daily-messages').evaluate(el=>el.scrollTop);
 await sleep(1000);await page.keyboard.press('Escape');await sleep(80);
 const restoredPosition=await page.locator('.daily-messages').evaluate(el=>el.scrollTop);
 assert(Math.abs(restoredPosition-lockedPosition)<=2,`${lockedPosition} -> ${restoredPosition}`);
 await expect(page.locator('.daily-stream')).toHaveCount(0,{timeout:10000});
 results.push('工具弹窗打开期间继续流式输出，关闭后保持原阅读位置');
 const sendAndSave=async text=>{
  const previous=await page.locator('.daily-message.assistant:not(.daily-stream)').count();
  await sendCase(text);
  await expect(page.locator('.daily-message.assistant:not(.daily-stream)')).toHaveCount(previous+1,{timeout:10000});
  await waitAnswer();
 };
 await sendAndSave('审批暂停测试');
 const approval=page.locator('.daily-message.assistant').last();
 await expect(approval.locator('.chat-message-presentation')).toHaveCount(1);
 await expect(approval.locator('.chat-tool-attention')).toContainText('等待确认');
 const approvalToggle=approval.locator('.chat-process-group > .chat-process-toggle');
 if(await approvalToggle.getAttribute('aria-expanded')!=='true')await approvalToggle.click();
 await expect(approval.locator('.chat-tool-result')).toContainText('需要用户确认');
 await approval.locator('.chat-tool-result').click();
 await expect(page.locator('.aevora-dialog[open] .chat-detail-status')).toContainText('等待确认');
 await page.keyboard.press('Escape');
 const approvalCalls=requests.length;
 await page.reload();await expect(page.locator('.daily-stream')).toHaveCount(0);
 await expect(page.locator('.daily-message.assistant').last().locator('.chat-message-presentation')).toHaveCount(1);
 assert.equal(requests.length,approvalCalls);
 results.push('审批暂停时间线只显示一次，结果摘要与弹窗均保持等待确认，刷新不执行工具');
 const pausedCount=await page.locator('.daily-message.assistant').count();
 await page.locator('.daily-composer textarea').fill('审批暂停后续答');
 await page.getByRole('button',{name:'发送',exact:true}).click();
 await expect(page.locator('.daily-message.assistant')).toHaveCount(pausedCount+1,{timeout:10000});
 await waitAnswer();
 assert.equal(requests.length,approvalCalls+1);
 const pausedMessage=page.locator('.daily-message.assistant').nth(pausedCount-1);
 await expect(pausedMessage.locator('.chat-tool-attention')).toContainText('等待确认');
 const pausedToggle=pausedMessage.locator('.chat-process-group > .chat-process-toggle');
 if(await pausedToggle.getAttribute('aria-expanded')!=='true')await pausedToggle.click();
 await expect(pausedMessage.locator('.chat-tool-line')).toHaveCount(1);
 await expect(pausedMessage.locator('.chat-tool-call')).toContainText('call_package_tool');
 await expect(page.locator('.daily-message.assistant').last()).toContainText('第二段接续完成');
 results.push('审批暂停后刷新再发送续答，旧工具证据保留且不重执行，新增回答一次');
 await sendAndSave('工具失败提醒测试');
 const failedTool=page.locator('.daily-message.assistant').last();
 await expect(failedTool.locator('.chat-tool-attention')).toContainText('失败');
 const failedToggle=failedTool.locator('.chat-process-group > .chat-process-toggle');
 if(await failedToggle.getAttribute('aria-expanded')==='true')await failedToggle.click();
 await expect(failedTool.locator('.chat-tool-attention')).toBeVisible();
 results.push('工具失败提醒在简洁折叠模式与正式时间线中均可见');
 await sendAndSave('空白工具过程测试');
 const blankProcess=page.locator('.daily-message.assistant').last();
 assert(await blankProcess.locator('.chat-public-text').evaluateAll(nodes=>nodes.every(node=>!!node.textContent.trim())));
 await expect(blankProcess.locator('.chat-process-group')).toHaveCount(1);
 results.push('DSML 前空白过程不产生空段或拆散工具分组');
 await api('/daily/model-profiles/assistant_primary',{base_url:`http://127.0.0.1:${modelPort}/v1`,model:'gpt-5',max_input_tokens:120000,hard_input_tokens:180000},'PUT');
 await page.getByRole('button',{name:'打开会话列表',exact:true}).click();
 await page.getByRole('button',{name:'功能中心',exact:true}).click();
 await page.getByRole('button',{name:/模型配置/}).click();
 const modelDialog=page.getByRole('dialog',{name:'模型配置',exact:true});
 const panelRequests=requests.length;
 for(let i=0;i<6;i++){
  await expect(modelDialog).toBeVisible();
  await expect(modelDialog.getByRole('heading',{name:'主聊天模型',exact:true})).toHaveCount(1);
  await page.keyboard.press('Escape');
  await expect(modelDialog).toHaveCount(0);
  await page.getByRole('button',{name:/模型配置/}).click();
 }
 assert.equal(requests.length,panelRequests);
 results.push('模型设置反复打开关闭6轮，卡片与对话框不重复、不触发模型');
 const primary=modelDialog.locator('.aevora-model-card').filter({has:page.getByRole('heading',{name:'主聊天模型',exact:true})});
 const effort=primary.getByRole('combobox',{name:'思考设置',exact:true});
 await expect(effort.locator('option[value="high"]')).toHaveCount(1);
 await effort.selectOption('high');
 await primary.getByRole('combobox',{name:'后台思考设置',exact:true}).selectOption('low');
 await primary.getByRole('button',{name:'保存模型配置',exact:true}).click();
 await expect(primary).toContainText('模型配置已保存');
 assert.equal((await api('/daily/model-profiles')).profiles.find(p=>p.role==='assistant_primary').reasoning_effort,'high');
 assert.equal((await api('/daily/model-profiles')).profiles.find(p=>p.role==='assistant_primary').background_reasoning_effort,'low');
 await page.screenshot({path:path.join(OUT,'reasoning-settings-mobile.png')});
 await page.keyboard.press('Escape');
 if(await page.getByRole('button',{name:'返回聊天',exact:true}).count())await page.getByRole('button',{name:'返回聊天',exact:true}).click();
 const effortRequestCount=requests.length;
 await page.locator('.daily-composer textarea').fill('思考参数真实接线测试');await page.getByRole('button',{name:'发送',exact:true}).click();
 await expect(page.locator('.daily-stream')).toHaveCount(1);await expect(page.locator('.daily-stream')).toHaveCount(0,{timeout:10000});
 assert.equal(requests.length,effortRequestCount+1);assert.equal(requests.at(-1).reasoning_effort,'high');
 results.push('模型配置思考等级可保存，下一轮真实出站携带参数');
 // Delay real responses across SPA navigation; do not replace the API/data.
 const image=Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aL1sAAAAASUVORK5CYII=','base64');
 const form=new FormData();form.set('persona_id',persona.id);form.set('kind','image');
 form.set('file',new Blob([image],{type:'image/png'}),'late-thumbnail.png');
 const uploaded=await fetch(base+'/api/daily/conversations/'+conv.id+'/assets',{
  method:'POST',headers:{Authorization:'Bearer '+token},body:form});
 assert(uploaded.ok,await uploaded.clone().text());
 const asset=(await uploaded.json()).asset;
 await api('/daily/conversations/'+conv.id+'/turns',{content:'附件会话唯一标记',idempotency_key:'browser-late-thumbnail',asset_ids:[asset.id]});
 await api('/daily/conversations/'+other.id+'/turns',{content:'另一会话唯一标记',idempotency_key:'browser-other-marker'});
 const assetRequestCount=requests.length;
 let releaseThumbnail,thumbnailStarted;
 const thumbnailGate=new Promise(r=>releaseThumbnail=r);
 const thumbnailSeen=new Promise(r=>thumbnailStarted=r);
 const lateRoute=async route=>{
  const response=await route.fetch();assert.equal(response.status(),200);
  thumbnailStarted();await thumbnailGate;await route.fulfill({response});
 };
 await page.route('**/assets/'+asset.id+'/thumbnail*',lateRoute);
 await page.reload();
 await Promise.race([thumbnailSeen,sleep(15000).then(()=>{throw Error('real thumbnail not requested');})]);
 await expect(page.locator('.daily-messages')).toContainText('附件会话唯一标记');
 let releaseMessages,oldMessagesStarted;
 const messageGate=new Promise(r=>releaseMessages=r);
 const messageSeen=new Promise(r=>oldMessagesStarted=r);
 await page.route(url=>url.pathname==='/api/daily/conversations/'+conv.id+'/messages',async route=>{
  const response=await route.fetch();oldMessagesStarted();await messageGate;await route.fulfill({response});
 },{times:1});
 for(const id of [other.id,conv.id,other.id]){
  await page.goto(base+'/#/daily/'+persona.id+'?conversation='+id);
  if(id===conv.id)await Promise.race([messageSeen,sleep(15000).then(()=>{throw Error('old messages not requested');})]);
  else await expect(page.locator('.daily-messages')).toContainText('另一会话唯一标记');
 }
 releaseThumbnail();releaseMessages();
 await page.unroute('**/assets/'+asset.id+'/thumbnail*',lateRoute);
 await sleep(500);
 await expect(page.locator('.daily-messages')).not.toContainText('附件会话唯一标记');
 await expect(page.locator('.daily-message-image')).toHaveCount(0);
 await expect(page.locator('.daily-messages')).toContainText('另一会话唯一标记');
 await page.goto(base+'/#/daily/'+persona.id+'?conversation='+conv.id);
 await expect(page.locator('.daily-message-image img')).toHaveCount(1);
 await expect(page.locator('.daily-message-image img')).toHaveJSProperty('complete',true);
 await expect(page.locator('.daily-messages')).not.toContainText('另一会话唯一标记');
 assert.equal(requests.length,assetRequestCount);
 results.push('快速切换会话时旧消息与真实缩略图迟到不串内容，切回图片可见且不重复模型');
 assert.equal(errors.length,0,errors.join('\n'));results.push('无浏览器异常，思考只在独立折叠区展示');
 fs.writeFileSync(path.join(OUT,'result.json'),JSON.stringify({passed:results,model_requests:requests.length,errors,root},null,2));
 await page.screenshot({path:path.join(OUT,'mobile.png'),fullPage:true});
 console.log('QA 输出目录:',OUT);
 console.log(JSON.stringify({passed:results.length,root,errors}));
})().catch(e=>{console.error(e.stack);process.exitCode=1;}).finally(async()=>{
 if(browser)await browser.close();
 if(apiProc&&apiProc.exitCode===null&&apiProc.signalCode===null){
  const exited=new Promise(r=>apiProc.once('exit',r));apiProc.kill('SIGTERM');
  await Promise.race([exited,sleep(5000)]);
  if(apiProc.exitCode===null&&apiProc.signalCode===null){apiProc.kill('SIGKILL');await exited;}
 }
 model.closeAllConnections();model.close();
 fs.writeFileSync(path.join(OUT,'processes.json'),JSON.stringify({root,processes:processEvidence,passed:results},null,2));
 fs.writeFileSync(path.join(OUT,'api.log'),apiLogs);
});
