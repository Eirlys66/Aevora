// Full chat UI + isolated real API/model protocol. Executor is a recording fake.
const {chromium,expect}=require('playwright/test');
const http=require('node:http'),fs=require('node:fs'),path=require('node:path'),assert=require('node:assert/strict');
const {spawn}=require('node:child_process');
const REPO=path.resolve(__dirname,'../../..'),OUT=process.env.AEVORA_QA_OUT;
if(!OUT||!OUT.startsWith(path.join(REPO,'audit/')))throw Error('Set AEVORA_QA_OUT to an isolated audit directory');
const root=fs.mkdtempSync(path.join(OUT,'chat-runtime-')),dist=path.join(OUT,'dist');
const token='synthetic-approval-browser-token',command="printf '%s' '只运行已批准的完整命令'";
let browser,proc,logs='',requestCount=0;
const frame=(delta={},finish=null)=>`data: ${JSON.stringify({choices:[{index:0,delta,finish_reason:finish}]})}\n\n`;
const model=http.createServer(async(req,res)=>{
 if(req.url==='/v1/models'){res.setHeader('content-type','application/json');res.end(JSON.stringify({data:[{id:'approval-browser',context_window:256000}]}));return;}
 req.setEncoding('utf8');
 let raw='';for await(const part of req)raw+=part;const body=JSON.parse(raw);requestCount++;
 const last=body.messages.at(-1);
 res.setHeader('content-type','text/event-stream');
 if(last?.role==='tool'&&String(last.content).includes('APPROVAL_EXECUTION_RESULT')){
  res.end(frame({content:'已执行批准的命令，结果是 APPROVAL_EXECUTION_RESULT。'})+frame({},'stop')+'data: [DONE]\n\n');return;
 }
 res.end(frame({tool_calls:[{index:0,id:'browser-shell-'+requestCount,type:'function',function:{name:'run_shell',arguments:JSON.stringify({command,cwd:'.',timeout:30})}}]})+frame({},'tool_calls')+'data: [DONE]\n\n');
});
const sleep=ms=>new Promise(r=>setTimeout(r,ms));
async function main(){
 await new Promise(r=>model.listen(0,'127.0.0.1',r));
 const chooser=http.createServer();await new Promise(r=>chooser.listen(0,'127.0.0.1',r));const port=chooser.address().port;await new Promise(r=>chooser.close(r));
 const env={PATH:process.env.PATH,LANG:'C.UTF-8',HOME:process.env.HOME,PYTHONDONTWRITEBYTECODE:'1',AEVORA_ROOT:root,
 AEVORA_DB_PATH:path.join(root,'data/aevora.db'),AEVORA_PROJECTS_DIR:path.join(root,'projects'),AEVORA_ARTIFACTS_DIR:path.join(root,'artifacts'),
 AEVORA_DAILY_MEDIA_DIR:path.join(root,'media'),AEVORA_FRONTEND_DIST:dist,AEVORA_API_TOKEN:token,AEVORA_EXEC_ENABLED:'1',AEVORA_SANDBOX_EXECUTOR_ENABLED:'0',AEVORA_RUN_SHELL_REQUIRE_APPROVAL:'1'};
 const code=`from pathlib import Path
import json,os
from app.services import daily_executor
def record(settings,persona,conversation,name,arguments):
    with (Path(os.environ['AEVORA_ROOT'])/'executions.jsonl').open('a') as f:f.write(json.dumps(dict(name=name,arguments=arguments),ensure_ascii=False)+'\\n')
    return dict(ok=True,stdout='APPROVAL_EXECUTION_RESULT')
daily_executor.call=record
import uvicorn
uvicorn.run('app.main:app',host='127.0.0.1',port=${port},log_level='warning')`;
 proc=spawn(path.join(REPO,'backend/.venv/bin/python'),['-c',code],{cwd:path.join(REPO,'backend'),env,stdio:['ignore','pipe','pipe']});
 proc.stdout.on('data',b=>logs+=b);proc.stderr.on('data',b=>logs+=b);
 const base='http://127.0.0.1:'+port;
 const api=async(url,body,method=body?'POST':'GET')=>{const r=await fetch(base+'/api'+url,{method,headers:{Authorization:'Bearer '+token,'content-type':'application/json'},body:body?JSON.stringify(body):undefined});assert(r.ok,`${url}: ${r.status} ${await r.clone().text()}`);return r.json();};
 try{
  for(let i=0;i<100;i++){try{if((await fetch(base+'/api/access')).ok)break;}catch{}await sleep(100);if(i===99)throw Error(logs);}
  await api('/daily/model-profiles/assistant_primary',{base_url:`http://127.0.0.1:${model.address().port}/v1`,model:'approval-browser',max_input_tokens:120000,hard_input_tokens:180000},'PUT');
  const persona=await api('/daily/personas',{label:'确认链路合成验收',ai_persona:'如实说明工具结果。'});
  const conv=await api('/daily/conversations',{persona_id:persona.id});
  browser=await chromium.launch({headless:true,args:['--no-sandbox']});const ctx=await browser.newContext({viewport:{width:390,height:844},reducedMotion:'reduce'});
  await ctx.addInitScript(t=>sessionStorage.setItem('aevora_access_token',t),token);const page=await ctx.newPage();const errors=[];page.on('pageerror',e=>errors.push(e.message));
  await page.goto(base+'/#/daily/'+persona.id+'?conversation='+conv.id);
  await page.locator('.daily-composer textarea').fill('合成测试：请运行命令');
  await page.getByRole('button',{name:'发送',exact:true}).click();
  await expect(page.getByRole('button',{name:'同意并执行'})).toBeVisible({timeout:15000});
  await expect(page.locator('.tool-approval-card pre')).toHaveText(command);
  assert(!fs.existsSync(path.join(root,'executions.jsonl')),'批准前不可执行');
  await page.reload();await expect(page.getByRole('button',{name:'同意并执行'})).toBeVisible();
  await page.getByRole('button',{name:'拒绝',exact:true}).click();
  await expect(page.getByText(/已拒绝，本次不执行/)).toBeVisible();
  assert(!fs.existsSync(path.join(root,'executions.jsonl')),'拒绝后不可执行');
  await page.locator('.daily-composer textarea').fill('合成测试：再次请求命令');
  await page.getByRole('button',{name:'发送',exact:true}).click();
  await expect(page.getByRole('button',{name:'同意并执行'})).toBeVisible();
  // Approval commits but its HTTP response is lost. Polling may observe, never re-dispatch.
  await page.route('**/tool-approvals/*',async route=>{await route.fetch();await route.abort();},{times:1});
  await page.getByRole('button',{name:'同意并执行'}).click();
  await expect(page.locator('.daily-message.assistant').filter({hasText:'已执行批准的命令，结果是 APPROVAL_EXECUTION_RESULT。'})).toHaveCount(1,{timeout:15000});
  await expect(page.locator('.daily-composer textarea')).toBeEnabled();
  const executions=fs.readFileSync(path.join(root,'executions.jsonl'),'utf8').trim().split('\n').map(JSON.parse);
  assert.equal(executions.length,1);assert.deepEqual(executions[0].arguments,{command,cwd:'.',timeout:30});
  await page.reload();
  await expect(page.locator('.daily-message.assistant').filter({hasText:'已执行批准的命令，结果是 APPROVAL_EXECUTION_RESULT。'})).toHaveCount(1);
  assert.equal((await api('/daily/conversations/'+conv.id+'/messages')).messages.filter(m=>m.role==='user').length,2);
  assert.deepEqual(errors,[]);
  fs.writeFileSync(path.join(OUT,'chat-browser-results.json'),JSON.stringify({passed:true,requestCount,executions,checks:['full_command','refresh_pending','reject_no_execution','approve_exactly_once','lost_approval_response_observe_only','automatic_stream_reply','single_answer_after_refresh','no_synthetic_user_message']},null,2));
  await page.screenshot({path:path.join(OUT,'chat-approved.png'),fullPage:true});
  console.log('完整聊天确认验收：8 项通过；拒绝不执行，同意后原命令执行一次并自动续答。');
 }finally{
  fs.writeFileSync(path.join(OUT,'chat-api.log'),logs);
  if(browser)await browser.close();if(proc){proc.kill('SIGTERM');await new Promise(r=>proc.once('exit',r));}
  await new Promise(r=>model.close(r));
 }
}
main().catch(error=>{console.error(error);process.exitCode=1;});
