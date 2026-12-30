// Real isolated API + built frontend. Only newly-created synthetic data is used.
const { chromium, expect } = require('playwright/test');
const fs = require('node:fs'), path = require('node:path'), os = require('node:os'), net = require('node:net');
const {spawn,spawnSync} = require('node:child_process');
const repo = path.resolve(__dirname,'../../..');
const root = fs.mkdtempSync(path.join(os.tmpdir(),'aevora-prompts-browser-'));
const python = process.env.AEVORA_QA_PYTHON || path.join(repo,'backend/.venv/bin/python');
const env = Object.fromEntries(Object.entries(process.env).filter(([k])=>!k.startsWith('AEVORA_')));
Object.assign(env,{PYTHONPATH:`${repo}/backend:${repo}/backend/tests`,AEVORA_ROOT:root,AEVORA_DB_PATH:path.join(root,'data/aevora.db'),AEVORA_PROJECTS_DIR:path.join(root,'projects'),AEVORA_ARTIFACTS_DIR:path.join(root,'artifacts'),AEVORA_FRONTEND_DIST:process.env.AEVORA_QA_DIST || path.join(repo,'frontend/dist'),AEVORA_API_TOKEN:'synthetic-prompts-browser-access',AEVORA_OWNER_TIMEZONE:'Asia/Shanghai'});
const checks=[],errors=[],unexpected=[];
let api,browser;
function check(text){checks.push(text);console.log(text);}
async function freePort(){const server=net.createServer();await new Promise(r=>server.listen(0,'127.0.0.1',r));const port=server.address().port;await new Promise(r=>server.close(r));return port;}
async function openCenter(page,label='记忆总览'){
  await page.getByRole('button',{name:'打开会话列表',exact:true}).click();
  await page.getByRole('button',{name:'功能中心',exact:true}).click();
  await page.getByRole('button',{name:new RegExp(`^${label}`)}).click();
  await expect(page.locator(label === '记忆提示词' ? '.prompt-editor' : '.memory-nav-groups')).toBeVisible();
}
async function stage(page,label){await page.locator('.memory-nav-groups').getByRole('button',{name:new RegExp(`^${label}`)}).click();await expect(page.locator('.memory-list button').first()).toBeVisible();}
async function selectPrompt(page,label){if(await page.getByLabel('选择提示词环节',{exact:true}).isVisible())await page.getByLabel('选择提示词环节',{exact:true}).selectOption({label});else await page.locator('.prompt-nav').getByRole('button',{name:label,exact:true}).click();}

(async()=>{
  const seeded=spawnSync(python,['-c',`
import json
from fastapi.testclient import TestClient
from app.config import get_settings
from app.main import create_app
from test_memory_browser import seed
s=get_settings()
assert str(s.db_path).startswith(${JSON.stringify(root)})
with TestClient(create_app(),headers={'Authorization':'Bearer '+s.api_token}) as c:
 data=seed.__wrapped__(c,s)
 print('SEED_JSON:'+json.dumps({'p':data['p'],'c':data['c']}))
`],{cwd:repo,env,encoding:'utf8'});
  if(seeded.status!==0)throw Error(seeded.stderr+seeded.stdout);
  const data=JSON.parse(seeded.stdout.split('SEED_JSON:')[1].trim());
  const port=await freePort();
  const output=fs.openSync(path.join(root,'api.log'),'a');
  api=spawn(python,['-m','uvicorn','app.main:app','--host','127.0.0.1','--port',String(port)],{cwd:repo,env,stdio:['ignore',output,output]});
  fs.closeSync(output);
  const origin=`http://127.0.0.1:${port}`;
  for(let i=0;i<100;i++){try{const r=await fetch(origin+'/api/access');if(r.ok)break;}catch{}await new Promise(r=>setTimeout(r,100));if(i===99)throw Error('Isolated API not ready');}
  browser=await chromium.launch({headless:true,args:['--no-sandbox']});
  const headers={'Authorization':`Bearer ${env.AEVORA_API_TOKEN}`,'Content-Type':'application/json'};
  const read=async()=>{const r=await fetch(origin+'/api/daily/memory-prompts',{headers});if(!r.ok)throw Error(await r.text());return (await r.json()).items;};
  const original=await read();
  const labels=original.map(i=>i.label);
  async function prepare(width=390,height=844,theme='light'){
    const page=await browser.newPage({viewport:{width,height}});
    await page.addInitScript(({theme,token})=>{localStorage.setItem('aevora_theme',theme);sessionStorage.setItem('aevora_access_token',token);},{theme,token:env.AEVORA_API_TOKEN});
    page.on('pageerror',e=>errors.push(e.message));
    page.on('request',r=>{if(!r.url().startsWith(origin)&&!r.url().startsWith('data:'))unexpected.push(r.url());});
    await page.goto(`${origin}/#/daily/${data.p}`);return page;
  }
  for(const theme of ['light','dark'])for(const [width,height] of [[320,568],[390,844],[768,1024],[1440,1000]]){
    const page=await prepare(width,height,theme);await openCenter(page,'记忆提示词');
    for(const name of labels){
      await selectPrompt(page,name);
      await expect(page.locator('.prompt-editor h3')).toHaveText(name);
      await expect(page.getByLabel('整理要求',{exact:true})).toHaveValue(original.find(i=>i.label===name).body);
      if(await page.evaluate(()=>document.documentElement.scrollWidth>innerWidth+1))throw Error(`Overflow ${theme} ${width} ${name}`);
    }
    await selectPrompt(page,'原子记忆抽取');
    await page.screenshot({path:path.join(root,`${theme}-${width}.png`),fullPage:true});
    await page.close();check(`${theme} ${width}×${height}：${labels.length}项提示词可读，手机与桌面无横溢`);
  }
  const page=await prepare();await openCenter(page,'记忆提示词');
  const editor=page.getByLabel('整理要求',{exact:true});
  const save=page.getByRole('button',{name:'保存并应用',exact:true});
  const rollback=page.getByRole('button',{name:'回退到上一版',exact:true});
  const a=original.find(i=>i.key==='distill_atomic');
  await expect(rollback).toBeDisabled();
  await page.locator('.prompt-fixed summary').click();
  await expect(page.locator('.prompt-fixed pre')).toContainText('"items"');
  await expect(page.locator('.prompt-fixed textarea')).toHaveCount(0);
  check('JSON格式只读展示，整理要求独立编辑，初始没有可回退版本');
  await editor.fill('草稿：请保留有依据的决定。');
  page.once('dialog',dialog=>dialog.dismiss());
  await page.keyboard.press('Escape');await expect(editor).toBeVisible();
  page.once('dialog',dialog=>dialog.dismiss());
  await selectPrompt(page,'夜间主题摘要生成');
  await expect(editor).toHaveValue('草稿：请保留有依据的决定。');
  await page.getByRole('button',{name:'撤销草稿',exact:true}).click();await expect(editor).toHaveValue(a.body);
  check('未保存草稿在Esc与切换环节时受保护，可以撤销');
  // Exercise HTTP-access compatibility even when crypto.randomUUID is unavailable.
  await page.evaluate(()=>Object.defineProperty(crypto,'randomUUID',{value:undefined,configurable:true}));
  let lose=true;
  await page.route('**/api/daily/memory-prompts/distill_atomic',async route=>{
    if(lose && route.request().method()==='PUT'){lose=false;await route.fetch();await new Promise(r=>setTimeout(r,600));await route.abort('failed');}
    else await route.continue();
  });
  const b='版本B：优先记录纠正、明确决定和没有完成的计划。';
  await editor.fill(b);await save.click();await page.keyboard.press('Escape');await expect(editor).toBeVisible();check('保存进行中不能通过Esc关掉编辑页，完成后恢复正常关闭');await expect(page.locator('.prompt-error')).toBeVisible();await expect(editor).toHaveValue(b);
  await save.click();await expect(page.locator('.prompt-notice')).toContainText('已保存');
  await expect(rollback).toBeEnabled();
  let persisted=(await read()).find(i=>i.key==='distill_atomic');
  if(persisted.body!==b || persisted.previous.body!==a.body)throw Error('Lost-response retry changed previous slot');
  check('保存响应丢失后重试不会重复覆盖上一版；无randomUUID的HTTP访问也可保存');
  await page.locator('.prompt-previous summary').click();await expect(page.locator('.prompt-previous pre')).toHaveText(a.body);
  await page.reload();await openCenter(page,'记忆提示词');await expect(editor).toHaveValue(b);
  page.once('dialog',dialog=>dialog.accept());await rollback.click();
  await expect(page.locator('.prompt-notice')).toContainText('已回退');await expect(editor).toHaveValue(a.body);await expect(rollback).toBeDisabled();
  persisted=(await read()).find(i=>i.key==='distill_atomic');if(persisted.previous!==null)throw Error('Rollback retained a third version');
  check('刷新保留已保存版本；B回退到A后按钮禁用，上一版被清除');
  await editor.fill('版本C：按事实主题整理。');await save.click();await expect(page.locator('.prompt-notice')).toContainText('已保存');await expect(rollback).toBeEnabled();
  persisted=(await read()).find(i=>i.key==='distill_atomic');if(persisted.previous.body!==a.body)throw Error('Editing after rollback did not retain A');
  check('回退后可继续编辑当前版本；保存C时重新保留A供一次回退');
  // Another editor saves first; this page must retain its draft rather than overwrite it.
  const other=await fetch(origin+'/api/daily/memory-prompts/distill_atomic',{method:'PUT',headers,body:JSON.stringify({body:'另一页面保存的要求。',expected_revision:persisted.revision,request_id:'browser-other-editor-001'})});
  if(!other.ok)throw Error(await other.text());
  await editor.fill('当前页面尚未保存的草稿。');await save.click();await expect(page.locator('.prompt-error')).toContainText('其他页面修改');
  await expect(editor).toHaveValue('当前页面尚未保存的草稿。');
  page.once('dialog',dialog=>dialog.accept());await page.getByRole('button',{name:'重新读取',exact:true}).click();await expect(editor).toHaveValue('另一页面保存的要求。');
  check('并发编辑提示冲突并保留草稿，明确重新读取后才更新');
  await page.keyboard.press('Escape');await expect(page.getByRole('dialog',{name:'功能中心',exact:true})).toBeVisible();
  await page.getByRole('button',{name:/^记忆总览/}).click();
  await expect(page.locator('.memory-nav-groups')).toBeVisible();
  await page.locator('.memory-nav-groups').getByRole('button',{name:/主题摘要/}).click();
  await page.getByRole('button',{name:/^筛选/}).click();
  await page.getByRole('button',{name:'查看本阶段提示词',exact:true}).click();await expect(page.locator('.prompt-editor h3')).toHaveText('夜间主题摘要生成');
  check('记忆总览对应阶段可直接打开提示词；世界书仍独立');
  // Save only changes prose, never the synthetic memories or source messages.
  const diff=spawnSync(python,['-c',`
from app.config import get_settings
from app.db import connect
s=get_settings();c=connect(s.db_path)
assert c.execute('select count(*) from daily_memory_prompts').fetchone()[0] == 1
assert c.execute("select count(*) from daily_memory_prompts where key='worldbook'").fetchone()[0] == 0
assert c.execute('select count(*) from daily_atomic_memory_revisions').fetchone()[0] > 0
print('two-slot storage verified')
`],{cwd:repo,env,encoding:'utf8'});if(diff.status!==0)throw Error(diff.stderr+diff.stdout);
  if(errors.length||unexpected.length)throw Error(JSON.stringify({errors,unexpected}));
  fs.writeFileSync(path.join(root,'result.json'),JSON.stringify({checks,errors,unexpected,root},null,2));console.log(JSON.stringify({checks:checks.length,root}));
})().catch(e=>{console.error(e);process.exitCode=1;}).finally(async()=>{
  if(browser)await browser.close();
  if(api&&!api.killed){api.kill('SIGTERM');await Promise.race([new Promise(r=>api.once('exit',r)),new Promise(r=>setTimeout(r,3000))]);if(api.exitCode===null)api.kill('SIGKILL');}
});
