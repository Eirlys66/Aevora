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
const results=[],requests=[],disconnected=[];let apiProc,browser;
const token='synthetic-stream-browser-token';
function frame(delta={},finish=null){return `data: ${JSON.stringify({choices:[{index:0,delta,finish_reason:finish}]})}\r\n\r\n`;}
const sleep=ms=>new Promise(r=>setTimeout(r,ms));
const model=http.createServer(async(req,res)=>{
 if(req.url==='/v1/models'){res.writeHead(200,{'Content-Type':'application/json'});res.end(JSON.stringify({data:[{id:'browser-stream',context_window:256000}]}));return;}
 let raw='';for await(const c of req)raw+=c;const body=JSON.parse(raw);requests.push(body);
 const users=body.messages.filter(m=>m.role==='user');const input=String(users.at(-1)?.content??'');
 const afterTool=body.messages.at(-1)?.role==='tool';
 if(!body.stream){res.writeHead(200,{'Content-Type':'application/json'});res.end(JSON.stringify({choices:[{message:{content:'结构化兼容回复'},finish_reason:'stop'}]}));return;}
 res.writeHead(200,{'Content-Type':'text/event-stream','Cache-Control':'no-cache','Connection':'keep-alive'});
 res.on('close',()=>disconnected.push(input));
 try {
  if(input.includes('工具测试')&&!afterTool){
   res.write(frame({content:'我先查询一下相关记忆，然后给你回答。'}));await sleep(500);
   res.write(frame({tool_calls:[{index:0,id:'browser-tool-'+requests.length,type:'function',function:{name:'list_memories',arguments:'{"limit":'}}]}));await sleep(200);
   res.write(frame({tool_calls:[{index:0,function:{arguments:'1}'}}]}));res.write(frame({},'tool_calls'));res.end('data: [DONE]\n\n');return;
  }
  res.write(frame({reasoning_content:'HIDDEN_REASONING_NOT_PUBLIC',content:'第一段文字已经到达，这是真实分块响应。'}));
  await sleep(input.includes('停止测试')?10000:2500);
  if(res.destroyed)return;
  res.write(frame({content:'第二段接续完成。'}));await sleep(300);
  res.write(frame({},'stop'));res.end('data: [DONE]\n\n');
 }catch{res.destroy();}
});
(async()=>{
 await new Promise(r=>model.listen(0,'127.0.0.1',r));const modelPort=model.address().port;
 const env={...process.env};for(const k of Object.keys(env))if(k.startsWith('AEVORA_'))delete env[k];
 Object.assign(env,{AEVORA_ROOT:root,AEVORA_DB_PATH:path.join(root,'data/aevora.db'),AEVORA_PROJECTS_DIR:path.join(root,'projects'),AEVORA_ARTIFACTS_DIR:path.join(root,'artifacts'),AEVORA_DAILY_MEDIA_DIR:path.join(root,'media'),AEVORA_FRONTEND_DIST:DIST,AEVORA_API_TOKEN:token,AEVORA_EXEC_ENABLED:'0',AEVORA_SANDBOX_EXECUTOR_ENABLED:'0',PYTHONDONTWRITEBYTECODE:'1'});
 // Choose a free loopback port before starting the bounded test API.
 const chooser=http.createServer();await new Promise(r=>chooser.listen(0,'127.0.0.1',r));const port=chooser.address().port;await new Promise(r=>chooser.close(r));
 const base='http://127.0.0.1:'+port;
 apiProc=spawn(PYTHON,['-m','uvicorn','app.main:app','--host','127.0.0.1','--port',String(port),'--log-level','warning'],{cwd:BACKEND,env,stdio:['ignore','pipe','pipe']});
 let logs='';apiProc.stdout.on('data',b=>logs+=b);apiProc.stderr.on('data',b=>logs+=b);
 const api=async(url,body,method=body?'POST':'GET')=>{let r=await fetch(base+'/api'+url,{method,headers:{Authorization:'Bearer '+token,'Content-Type':'application/json'},body:body?JSON.stringify(body):undefined});assert(r.ok,`${url}: ${r.status} ${await r.clone().text()}`);return r.json();};
 for(let i=0;i<80;i++){try{if((await fetch(base+'/api/access')).ok)break;}catch{}await sleep(100);if(i===79)throw Error(logs);}
 await api('/daily/model-profiles/assistant_primary',{base_url:`http://127.0.0.1:${modelPort}/v1`,model:'browser-stream',max_input_tokens:120000,hard_input_tokens:180000},'PUT');
 const persona=await api('/daily/personas',{label:'流式浏览器验收',ai_persona:'准确，不调用未授权操作。'});
 const conv=await api('/daily/conversations',{persona_id:persona.id});
 const other=await api('/daily/conversations',{persona_id:persona.id});
 browser=await launchBrowser();const ctx=await browser.newContext({viewport:{width:390,height:844},reducedMotion:'reduce'});
 await ctx.addInitScript(t=>sessionStorage.setItem('aevora_access_token',t),token);
 const page=await ctx.newPage();const errors=[];page.on('pageerror',e=>errors.push(e.message));
 await page.goto(base+'/#/daily/'+persona.id+'?conversation='+conv.id);await page.locator('textarea').first().waitFor();
 // Empty conversation ordering may select either; use the sidebar by locating IDs in response.
 const ensureConv=async()=>{const messages=await api('/daily/conversations/'+conv.id+'/messages');return messages;};
 const input=page.locator('.daily-composer textarea');
 await input.fill('普通流式测试');await page.getByRole('button',{name:'发送',exact:true}).click();
 await expect(page.locator('.daily-stream')).toContainText('第一段文字已经到达',{timeout:10000});
 assert.equal(await page.locator('.daily-stream').getByText('第二段接续完成。',{exact:false}).count(),0);
 results.push('模型结束前真实正文已经显示');
 await expect(page.locator('.daily-stream')).toHaveCount(0,{timeout:10000});
 await expect(page.locator('.daily-message.assistant .daily-message-content')).toContainText(['第一段文字已经到达，这是真实分块响应。第二段接续完成。']);
 assert.equal(requests.length,1);results.push('正式保存后仅一条助手消息');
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
 await expect(page.locator('.daily-stream')).toContainText('list_memories',{timeout:10000});
 await expect(page.locator('.daily-stream')).toContainText('完成',{timeout:10000});
 await expect(page.locator('.daily-stream')).toHaveCount(0,{timeout:10000});assert.equal(requests.length,before+2);results.push('原生工具分片调用后继续流式回答');
 await page.locator('.daily-composer textarea').fill('停止测试');await page.getByRole('button',{name:'发送',exact:true}).click();
 await expect(page.locator('.daily-stream')).toContainText('第一段文字已经到达',{timeout:10000});
 await page.route('**/stop',async route=>{const response=await route.fetch();await sleep(1200);await route.fulfill({response});},{times:1});
 await page.getByRole('button',{name:'停止',exact:true}).click();await expect(page.locator('.daily-composer textarea')).toBeEnabled({timeout:7000});await expect(page.getByRole('button',{name:'停止',exact:true})).toHaveCount(0,{timeout:7000});
 await sleep(1500);await expect(page.locator('.daily-stream')).toContainText('已停止');await expect(page.locator('.daily-stream')).not.toContainText('正在停止');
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
 apiProc.stdout.on('data',b=>logs+=b);apiProc.stderr.on('data',b=>logs+=b);
 for(let i=0;i<100;i++){try{if((await fetch(base+'/api/access')).ok)break;}catch{}await sleep(100);if(i===99)throw Error(logs);}
 await page.reload();await expect(page.locator('.daily-composer textarea')).toBeEnabled({timeout:10000});
 await expect(page.locator('.daily-stream')).toContainText('第一段文字',{timeout:10000});
 await expect(page.locator('.daily-stream')).toContainText('中断',{timeout:10000});
 const restored=await api('/daily/conversations/'+conv.id+'/turns/'+interrupted.turn_id+'/status');
 assert.equal(restored.state,'interrupted');assert.equal(restored.turn_status,'failed');assert.equal(restored.assistant_message_id,null);
 assert.equal(requests.length,count+1);results.push('API进程意外退出后草稿保留，标记中断且不自动重跑');
 assert(!await page.locator('body').innerText().then(t=>t.includes('HIDDEN_REASONING_NOT_PUBLIC')));
 assert.equal(errors.length,0,errors.join('\n'));results.push('隐藏推理未展示，无浏览器异常');
 fs.writeFileSync(path.join(OUT,'result.json'),JSON.stringify({passed:results,model_requests:requests.length,errors,root},null,2));
 await page.screenshot({path:path.join(OUT,'mobile.png'),fullPage:true});
 console.log('QA 输出目录:',OUT);
 console.log(JSON.stringify({passed:results,root,errors},null,2));
})().catch(e=>{console.error(e.stack);process.exitCode=1;}).finally(async()=>{
 if(browser)await browser.close();if(apiProc){apiProc.kill('SIGTERM');await Promise.race([new Promise(r=>apiProc.once('exit',r)),sleep(5000)]);if(apiProc.exitCode===null)apiProc.kill('SIGKILL');}
 model.closeAllConnections();model.close();
});
