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
const root=fs.mkdtempSync(path.join(os.tmpdir(),'aevora-markdown-browser-'));
const checks=[],requests=[],errors=[],external=[];let apiProc,browser;
const token='synthetic-markdown-browser-token';const sleep=ms=>new Promise(r=>setTimeout(r,ms));
const longCode='print("'+('long_code_segment_'.repeat(35))+'")';
const first='## 流式 Markdown\n\n**加粗文字** 与 `inline_code`。\n\n```python\n'+longCode+'\n';
const second='print("追加行")\nprint("more text follows here")\n';
const finalPart='```\n\n> 引用内容\n\n- 第一项\n- 第二项\n\n1. 步骤一\n2. 步骤二\n\n| 名称 | 说明 | 路径 |\n| :--- | ---: | --- |\n| 示例 | '+('宽表格列内容'.repeat(15))+' | /some/long/path |\n\n[安全链接](https://example.invalid/docs) 与 [邮件](mailto:test@example.invalid)。\n\n[危险链接](javascript:alert%281%29) [实体链接](jav&#x61;script:alert%281%29) [数据链接](data:text/html;base64,PHNjcmlwdD4=)\n\n![远程图片](https://image.invalid/pixel.png)\n\n<img src="https://image.invalid/raw.png" onerror="window.__markdownXSS=1">\n<script>window.__markdownXSS=1</script>\n<iframe src="https://image.invalid/frame"></iframe>\n\n```html\n<script>literal_code_only</script>\n```\n';
const complete=first+second+finalPart;
function frame(delta={},finish=null){return `data: ${JSON.stringify({choices:[{index:0,delta,finish_reason:finish}]})}\r\n\r\n`;}
const model=http.createServer(async(req,res)=>{
 if(req.url==='/v1/models'){res.writeHead(200,{'Content-Type':'application/json'});res.end(JSON.stringify({data:[{id:'markdown-test',context_window:256000}]}));return;}
 req.setEncoding('utf8');
 let raw='';for await(const p of req)raw+=p;const body=JSON.parse(raw);requests.push(body);
 const input=String(body.messages.filter(m=>m.role==='user').at(-1)?.content??'');
 res.writeHead(200,{'Content-Type':'text/event-stream','Cache-Control':'no-cache'});
 try{
  if(input.includes('工具Markdown')&&body.messages.at(-1)?.role!=='tool'){
   res.write(frame({content:'### 工具前说明\n\n**正在查询记忆**。'}));await sleep(600);
   res.write(frame({tool_calls:[{index:0,id:'markdown-tool',type:'function',function:{name:'list_memories',arguments:'{"limit":1}'}}]}));res.write(frame({},'tool_calls'));res.end('data: [DONE]\n\n');return;
  }
  res.write(frame({content:first}));await sleep(input.includes('停止Markdown')?10000:900);if(res.destroyed)return;
  res.write(frame({content:second}));await sleep(1100);if(res.destroyed)return;
  res.write(frame({content:finalPart}));await sleep(1500);if(res.destroyed)return;
  res.write(frame({},'stop'));res.end('data: [DONE]\n\n');
 }catch{res.destroy();}
});
(async()=>{
 await new Promise(r=>model.listen(0,'127.0.0.1',r));const modelPort=model.address().port;
 const env={...process.env};for(const key of Object.keys(env))if(key.startsWith('AEVORA_'))delete env[key];
 Object.assign(env,{AEVORA_ROOT:root,AEVORA_DB_PATH:path.join(root,'data/aevora.db'),AEVORA_PROJECTS_DIR:path.join(root,'projects'),AEVORA_ARTIFACTS_DIR:path.join(root,'artifacts'),AEVORA_DAILY_MEDIA_DIR:path.join(root,'media'),AEVORA_FRONTEND_DIST:DIST,AEVORA_API_TOKEN:token,AEVORA_EXEC_ENABLED:'0',AEVORA_SANDBOX_EXECUTOR_ENABLED:'0',PYTHONDONTWRITEBYTECODE:'1'});
 const chooser=http.createServer();await new Promise(r=>chooser.listen(0,'127.0.0.1',r));const port=chooser.address().port;await new Promise(r=>chooser.close(r));const base='http://127.0.0.1:'+port;
 apiProc=spawn(PYTHON,['-m','uvicorn','app.main:app','--host','127.0.0.1','--port',String(port),'--log-level','warning'],{cwd:BACKEND,env,stdio:['ignore','pipe','pipe']});
 let logs='';apiProc.stdout.on('data',b=>logs+=b);apiProc.stderr.on('data',b=>logs+=b);
 const api=async(url,body,method=body?'POST':'GET')=>{const response=await fetch(base+'/api'+url,{method,headers:{Authorization:'Bearer '+token,'Content-Type':'application/json'},body:body?JSON.stringify(body):undefined});assert(response.ok,`${url}: HTTP ${response.status}`);return response.json();};
 for(let i=0;i<100;i++){try{if((await fetch(base+'/api/access')).ok)break;}catch{}await sleep(100);if(i===99)throw Error(logs);}
 await api('/daily/model-profiles/assistant_primary',{base_url:`http://127.0.0.1:${modelPort}/v1`,model:'markdown-test',max_input_tokens:120000,hard_input_tokens:180000},'PUT');
 const persona=await api('/daily/personas',{label:'Markdown合成验收',ai_persona:'准确，所有数据均为虚构。'});
 browser=await launchBrowser();const ctx=await browser.newContext({viewport:{width:390,height:844},reducedMotion:'reduce'});
 await ctx.addInitScript(t=>sessionStorage.setItem('aevora_access_token',t),token);
 const page=await ctx.newPage();page.on('pageerror',e=>errors.push(e.message));
 page.on('request',req=>{if(req.url().startsWith('http')&&!req.url().startsWith(base+'/'))external.push(req.url());});
 const newConvo=async()=>{const c=await api('/daily/conversations',{persona_id:persona.id});await page.goto(base+'/#/daily/'+persona.id+'?conversation='+c.id);await expect(page.locator('.daily-composer textarea')).toBeEnabled();return c.id;};
 const send=async text=>{await page.locator('.daily-composer textarea').fill(text);await page.getByRole('button',{name:'发送',exact:true}).click();};
 const done=async()=>expect(page.locator('.daily-stream')).toHaveCount(0,{timeout:15000});
 let conv=await newConvo();await send('普通Markdown合成验收');
 const stream=page.locator('.daily-stream .daily-markdown');
 await expect(stream.locator('h2')).toHaveText('流式 Markdown');await expect(stream.locator('pre')).toHaveCount(1);
 const originalPre=await stream.locator('pre').elementHandle();
 await expect(stream.locator('pre code').first()).toContainText('追加行');assert(await originalPre.evaluate(el=>el===document.querySelector('.daily-stream pre')));
 checks.push('未闭合代码块可提前显示，追加正文保留同一代码块DOM');
 await expect(stream.locator('table')).toBeVisible();
 const signature=el=>['h2','strong','blockquote','ul','ol','table','pre'].map(selector=>el.querySelector(selector).outerHTML);
 const draftHTML=await stream.evaluate(signature);await done();
 const saved=page.locator('.daily-message.assistant .daily-markdown');assert.deepEqual(await saved.evaluate(signature),draftHTML);
 await expect(saved.locator('strong')).toHaveText('加粗文字');await expect(saved.locator('blockquote')).toContainText('引用内容');
 await expect(saved.locator('ul li')).toHaveCount(2);await expect(saved.locator('ol li')).toHaveCount(2);await expect(saved.locator('table')).toHaveCount(1);
 await expect(saved.locator('pre')).toHaveCount(2);await expect(saved.locator('code').first()).toHaveText('inline_code');
 const messages=(await api('/daily/conversations/'+conv+'/messages')).messages;assert.equal(messages.find(m=>m.role==='assistant').content,complete.trim());
 await page.reload();await expect(saved.locator('h2')).toHaveText('流式 Markdown');await expect(saved.locator('table')).toHaveCount(1);assert.equal(requests.length,1);
 checks.push('标题、粗体、列表、引用、链接、表格与代码块；流中完整块与正式DOM一致，原文保存且刷新历史正常');
 const safe=saved.getByRole('link',{name:'安全链接',exact:true});await expect(safe).toHaveAttribute('target','_blank');await expect(safe).toHaveAttribute('rel','noopener noreferrer');
 assert.equal(await saved.getByRole('link',{name:/危险链接|实体链接|数据链接/}).count(),0);
 assert.equal(await saved.locator('script,iframe,img').count(),0);assert.equal(await page.evaluate(()=>window.__markdownXSS),undefined);
 await expect(saved.getByRole('link',{name:'图片：远程图片',exact:true})).toHaveAttribute('href','https://image.invalid/pixel.png');
 assert.equal(external.length,0);checks.push('HTML与危险URL不执行，外链隔离，Markdown图片不自动请求');
 for(const theme of ['light','dark']){
  await page.evaluate(t=>{localStorage.setItem('aevora_theme',t);window.dispatchEvent(new StorageEvent('storage',{key:'aevora_theme',newValue:t,storageArea:localStorage}));},theme);
  await expect(page.locator('html')).toHaveAttribute('data-aevora-theme',theme);
  assert.equal(await saved.evaluate(el=>getComputedStyle(el).whiteSpace),'normal');
  for(const [width,height] of [[320,568],[390,844],[768,1024],[1440,1000]]){
   await page.setViewportSize({width,height});await sleep(80);
   const sizes=await page.evaluate(()=>{
    const messages=document.querySelector('.daily-messages'),pre=document.querySelector('.daily-markdown pre'),table=document.querySelector('.daily-markdown-table');
    return {screen:innerWidth,page:document.documentElement.scrollWidth,messages:messages.clientWidth,messageScroll:messages.scrollWidth,pre:pre.clientWidth,preScroll:pre.scrollWidth,table:table.clientWidth,tableScroll:table.scrollWidth};
   });
   assert(sizes.page<=sizes.screen+1,JSON.stringify(sizes));assert(sizes.messageScroll<=sizes.messages+1,JSON.stringify(sizes));
   assert(sizes.preScroll>sizes.pre,JSON.stringify(sizes));assert(sizes.tableScroll>sizes.table,JSON.stringify(sizes));
   if(width===320){
    for(const selector of ['pre','.daily-markdown-table']){
     const element=saved.locator(selector).first();await element.focus();await page.keyboard.press('ArrowRight');await sleep(160);assert(await element.evaluate(el=>el.scrollLeft)>0);
    }
   }
   checks.push(`${theme} ${width}×${height}：页面不横溢，长代码和表格独立滚动`);
   if(width===390||width===1440){
    await page.evaluate(()=>{document.querySelector('.daily-messages').scrollTop=0;});await sleep(100);
    await page.screenshot({path:path.join(OUT,`markdown-${theme}-${width}.png`),fullPage:true});
   }
  }
 }
 await page.setViewportSize({width:390,height:844});conv=await newConvo();const before=requests.length;await send('工具Markdown合成验收');
 // Public process text and the final answer both render through the same timeline.
 await expect(page.locator('.daily-stream .chat-public-text h3')).toHaveText('工具前说明',{timeout:15000});
 await expect(page.locator('.daily-stream .chat-public-text strong')).toHaveText('正在查询记忆');
 const processToggle=page.locator('.daily-stream').getByRole('button',{name:/思考与工具调用/});
 await expect(processToggle).toHaveCount(1);await processToggle.click();
 await expect(page.locator('.daily-stream')).toContainText('list_memories');
 await expect(page.locator('.daily-stream .chat-public-text h2')).toHaveText('流式 Markdown',{timeout:15000});
 await done();assert.equal(requests.length,before+2);
 checks.push('工具前过程说明使用相同Markdown，工具后续答正常');
 conv=await newConvo();await send('刷新Markdown合成验收');await expect(page.locator('.daily-stream pre')).toHaveCount(1);const count=requests.length;
 await page.reload();await expect(page.locator('.daily-stream pre')).toHaveCount(1);await done();assert.equal(requests.length,count);
 checks.push('未闭合代码块生成中刷新，恢复同一Markdown草稿且不重跑模型');
 conv=await newConvo();await send('停止Markdown合成验收');await expect(page.locator('.daily-stream pre')).toHaveCount(1);
 await page.getByRole('button',{name:'停止',exact:true}).click();await expect(page.locator('.daily-composer textarea')).toBeEnabled({timeout:7000});
 await done();
 // The live card unmounts once the saved attempt arrives. A stopped turn is
 // saved as a completed attempt whose body is the interruption notice, so the
 // hint lives in the message text, not in .chat-incomplete-note.
 const stopped=page.locator('.daily-message.assistant').last();
 await expect(stopped).toContainText(/被中断|未完成/,{timeout:10000});
 await expect(stopped.locator('h2')).toHaveText('流式 Markdown');
 await expect(stopped.locator('pre code')).toContainText('long_code_segment_');
 await page.reload();
 const restored=page.locator('.daily-message.assistant').last();
 await expect(restored).toContainText(/被中断|未完成/,{timeout:10000});
 await expect(restored.locator('h2')).toHaveText('流式 Markdown');
 await expect(restored.locator('pre code')).toContainText('long_code_segment_');
 checks.push('停止后草稿内容保留，未完成提示在保存视图与刷新后均可见');
 assert.equal(errors.length,0);assert.equal(external.length,0);
 fs.writeFileSync(path.join(OUT,'result.json'),JSON.stringify({passed:true,checks,model_mock_requests:requests.length,page_errors:errors,external_requests:external,root},null,2));
 console.log('QA 输出目录:',OUT);
 console.log(JSON.stringify({passed:true,checks,model_mock_requests:requests.length,page_errors:errors,external_requests:external},null,2));
})().catch(e=>{console.error(e.stack);process.exitCode=1;}).finally(async()=>{
 if(browser)await browser.close();if(apiProc){apiProc.kill('SIGTERM');await Promise.race([new Promise(r=>apiProc.once('exit',r)),sleep(5000)]);if(apiProc.exitCode===null)apiProc.kill('SIGKILL');}
 model.closeAllConnections();model.close();
});
