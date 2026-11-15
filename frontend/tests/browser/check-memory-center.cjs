// Real isolated API + built frontend. Only newly-created synthetic data is used.
const { chromium, expect } = require('playwright/test');
const fs = require('node:fs'), path = require('node:path'), os = require('node:os'), net = require('node:net');
const {spawn,spawnSync} = require('node:child_process');
const repo = path.resolve(__dirname,'../../..');
const root = fs.mkdtempSync(path.join(os.tmpdir(),'aevora-memory-browser-'));
const python = process.env.AEVORA_QA_PYTHON || '/opt/aevora/venv312/bin/python';
const env = Object.fromEntries(Object.entries(process.env).filter(([k])=>!k.startsWith('AEVORA_')));
Object.assign(env,{PYTHONPATH:`${repo}/backend:${repo}/backend/tests`,AEVORA_ROOT:root,AEVORA_DB_PATH:path.join(root,'data/aevora.db'),AEVORA_PROJECTS_DIR:path.join(root,'projects'),AEVORA_ARTIFACTS_DIR:path.join(root,'artifacts'),AEVORA_FRONTEND_DIST:path.join(repo,'frontend/dist'),AEVORA_API_TOKEN:'synthetic-memory-browser-access',AEVORA_OWNER_TIMEZONE:'Asia/Shanghai'});
const checks=[],errors=[],unexpected=[];
let api,browser;
function check(text){checks.push(text);console.log(text);}
async function freePort(){const server=net.createServer();await new Promise(r=>server.listen(0,'127.0.0.1',r));const port=server.address().port;await new Promise(r=>server.close(r));return port;}
async function openCenter(page,label='记忆总览'){
  await page.getByRole('button',{name:'打开会话列表',exact:true}).click();
  await page.getByRole('button',{name:'功能中心',exact:true}).click();
  await page.getByRole('button',{name:new RegExp(`^${label}`)}).click();
  await expect(page.locator('.memory-stages')).toBeVisible();
}
async function stage(page,label){await page.locator('.memory-stages').getByRole('button',{name:new RegExp(`^${label}`)}).click();await expect(page.locator('.memory-list button').first()).toBeVisible();}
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
  for(const theme of ['light','dark'])for(const [width,height] of [[320,568],[390,844],[768,1024],[1440,1000]]){
    const page=await browser.newPage({viewport:{width,height}});
    await page.addInitScript(({theme,token})=>{localStorage.setItem('aevora_theme',theme);sessionStorage.setItem('aevora_access_token',token);},{theme,token:env.AEVORA_API_TOKEN});
    page.on('pageerror',e=>errors.push(e.message));
    page.on('request',r=>{if(!r.url().startsWith(origin)&&!r.url().startsWith('data:'))unexpected.push(r.url());});
    await page.goto(`${origin}/#/daily/${data.p}`);
    await openCenter(page);
    for(const name of ['整理批次','批次记忆','材料与归属','主题摘要','心语卡','认知','核心记忆']){
      await stage(page,name);
      await page.locator('.memory-list button').first().click();
      await expect(page.locator('.memory-detail h3')).toBeVisible();
      const overflow=await page.evaluate(()=>document.documentElement.scrollWidth>innerWidth+1||[...document.querySelectorAll('.memory-center')].some(e=>e.scrollWidth>e.clientWidth+1));
      if(overflow)throw Error(`Overflow ${theme} ${width} ${name}`);
    }
    if(width===390||width===1440)await page.screenshot({path:path.join(root,`${theme}-${width}.png`),fullPage:true});
    check(`${theme} ${width}×${height}：七阶段真实列表／详情可用，页面不横溢`);
    await page.close();
  }
  const page=await browser.newPage({viewport:{width:390,height:844}});
  page.on('pageerror',e=>errors.push(e.message));
  page.on('request',r=>{if(!r.url().startsWith(origin)&&!r.url().startsWith('data:'))unexpected.push(r.url());});
  await page.addInitScript(token=>sessionStorage.setItem('aevora_access_token',token),env.AEVORA_API_TOKEN);
  await page.goto(`${origin}/#/daily/${data.p}`);await openCenter(page,'材料池');
  await expect(page.locator('.memory-stages [aria-current]')).toContainText('材料与归属');
  await page.locator('.memory-list button').first().click();
  await page.getByRole('button',{name:/材料对应的批次记忆版本/}).click();
  await expect(page.locator('.memory-detail .daily-markdown')).toContainText('出行计划');
  await page.getByRole('button',{name:'来源整理批次',exact:false}).click();
  await page.getByRole('button',{name:'原始用户消息',exact:false}).click();
  await expect(page.locator('.memory-detail')).toContainText('用户第 1 句。');
  await expect(page.locator('.memory-detail')).toContainText('已核对批次冻结的正文哈希');
  check('现有材料池入口复用同一界面；材料→冻结记忆→批次→原始消息可追溯');
  await stage(page,'批次记忆');await page.locator('.memory-list button').first().click();
  await page.getByRole('button',{name:/保存过本版召回快照的回复/}).click();
  await page.locator('.memory-detail').getByRole('button',{name:/点击查看本条召回了什么/}).click();
  await expect(page.locator('.memory-detail').getByText('当时召回的片段',{exact:true})).toBeVisible();
  await page.getByRole('button',{name:'返回上一条记录',exact:true}).click();
  check('记忆版本可反查成功回复并复用当时的召回快照，不重新检索');
  await page.getByRole('button',{name:'编辑当前版本'}).click();
  await page.getByRole('textbox',{name:'正文',exact:true}).fill('我在手机上修订了出行时间。');
  page.once('dialog',d=>d.dismiss());await page.keyboard.press('Escape');
  await expect(page.getByRole('textbox',{name:'正文',exact:true})).toHaveValue('我在手机上修订了出行时间。');
  await page.getByRole('button',{name:'保存为新版本'}).click();
  await expect(page.locator('.memory-detail')).toContainText('已保存新版本');
  await expect(page.locator('.memory-detail header')).toContainText('版本 2');
  await page.getByRole('button',{name:/^版本 1/}).click();
  await expect(page.locator('.memory-detail .daily-markdown')).toContainText('出行计划');
  await expect(page.getByRole('button',{name:'编辑当前版本'})).toHaveCount(0);
  check('手机编辑保存新版；关闭保护有效；历史正文保留且历史页不可编辑');
  await stage(page,'主题摘要');await page.locator('.memory-list button').first().click();
  await expect(page.locator('.memory-detail header')).toContainText('版本 1');
  await page.getByRole('button',{name:'编辑当前版本'}).click();
  await page.getByRole('textbox',{name:'正文',exact:true}).fill('我把主题摘要改为更准确的说明。');
  await page.getByRole('button',{name:'保存为新版本'}).click();
  await expect(page.locator('.memory-detail header')).toContainText('版本 2');
  await expect(page.locator('.memory-detail')).toContainText('沿革来源');
  check('修改批次记忆未立即重写主题；主题自身可修订并保留沿革来源');
  // Simulate a delayed response from a source no longer available.
  await page.route('**/memory-center/items/user/**',route=>route.fulfill({status:404,contentType:'application/json',body:JSON.stringify({error:{code:'not_found',message:'来源已不可用'}})}));
  await stage(page,'批次记忆');await page.locator('.memory-list button').first().click();
  await page.getByRole('button',{name:/用户原话/}).click();
  await expect(page.locator('.memory-error')).toBeVisible();
  await expect(page.locator('.memory-detail')).toHaveCount(0);
  check('来源不可用显示局部错误，不残留上一份正文');
  if(errors.length||unexpected.length)throw Error(JSON.stringify({errors,unexpected}));
  fs.writeFileSync(path.join(root,'result.json'),JSON.stringify({checks,errors,unexpected,root},null,2));
  console.log(JSON.stringify({checks:checks.length,root}));
})().catch(e=>{console.error(e);process.exitCode=1;}).finally(async()=>{
  if(browser)await browser.close();
  if(api&&!api.killed){api.kill('SIGTERM');await Promise.race([new Promise(r=>api.once('exit',r)),new Promise(r=>setTimeout(r,3000))]);if(api.exitCode===null)api.kill('SIGKILL');}
});
