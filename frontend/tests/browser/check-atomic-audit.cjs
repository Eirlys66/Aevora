// Real isolated API + built frontend. Only newly-created synthetic data is used.
const { chromium, expect } = require('playwright/test');
const fs = require('node:fs'), path = require('node:path'), os = require('node:os'), net = require('node:net');
const {spawn,spawnSync} = require('node:child_process');
const repo = path.resolve(__dirname,'../../..');
const root = fs.mkdtempSync(path.join(os.tmpdir(),'aevora-atomic-audit-'));
const python = process.env.AEVORA_QA_PYTHON || path.join(repo,'backend/.venv/bin/python');
const env = Object.fromEntries(Object.entries(process.env).filter(([k])=>['PATH','LANG','LC_ALL'].includes(k)));
Object.assign(env,{PYTHONPATH:`${repo}/backend:${repo}/backend/tests`,AEVORA_ROOT:root,AEVORA_DB_PATH:path.join(root,'data/aevora.db'),AEVORA_PROJECTS_DIR:path.join(root,'projects'),AEVORA_ARTIFACTS_DIR:path.join(root,'artifacts'),AEVORA_FRONTEND_DIST:process.env.AEVORA_QA_DIST || path.join(repo,'frontend/dist'),AEVORA_API_TOKEN:'synthetic-memory-browser-access',AEVORA_OWNER_TIMEZONE:'Asia/Shanghai'});
const checks=[],errors=[],unexpected=[];
let api,browser;
function check(text){checks.push(text);console.log(text);}
async function freePort(){const server=net.createServer();await new Promise(r=>server.listen(0,'127.0.0.1',r));const port=server.address().port;await new Promise(r=>server.close(r));return port;}
async function openCenter(page,label='记忆总览'){
  await page.getByRole('button',{name:'打开会话列表',exact:true}).click();
  await page.getByRole('button',{name:'功能中心',exact:true}).click();
  await page.getByRole('button',{name:new RegExp(`^${label}`)}).click();
  await expect(page.locator('.memory-nav-groups')).toBeVisible();
}
async function stage(page,label){await page.locator('.memory-nav-groups').getByRole('button',{name:new RegExp(`^${label}`)}).click();await expect(page.locator('.atomic-panel .am-card-body-btn').first()).toBeVisible();}
(async()=>{
  const seeded=spawnSync(python,['-c',`
import json
from fastapi.testclient import TestClient
from app.config import get_settings
from app.main import create_app
from cleanup_fixtures import seed_atomic
s=get_settings()
assert str(s.db_path).startswith(${JSON.stringify(root)})
with TestClient(create_app(),headers={'Authorization':'Bearer '+s.api_token}) as c:
 a=seed_atomic(c,s,'合成记忆 Alpha')
 b=seed_atomic(c,s,'合成记忆 Beta',persona=a['p'])
 print('SEED_JSON:'+json.dumps({'p':a['p'],'a':a['atomic']['id'],'b':b['atomic']['id']}))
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
  const page=await browser.newPage({viewport:{width:1280,height:960}});
  await page.addInitScript(token=>sessionStorage.setItem('aevora_access_token',token),env.AEVORA_API_TOKEN);
  page.on('pageerror',e=>errors.push(e.message));
  page.on('request',r=>{if(!r.url().startsWith(origin)&&!r.url().startsWith('data:'))unexpected.push(r.url());});
  await page.goto(`${origin}/#/daily/${data.p}`); await openCenter(page); await stage(page,'原子记忆');
  const item = name => page.locator('.atomic-panel .am-card-body-btn').filter({hasText:name});
  const body=page.locator('.memory-body');
  const back=()=>page.getByRole('button',{name:'返回列表',exact:true}).click();
  function deferred(){let resolve;const promise=new Promise(r=>resolve=r);return {promise,resolve};}
  async function hold(pattern, method='GET') {
    const entered=deferred(), release=deferred(), done=deferred();
    const handler=async route=>{
      if(route.request().method()!==method)return route.continue();
      const response=await route.fetch();entered.resolve();await release.promise;
      await route.fulfill({response});done.resolve();
    };
    await page.route(pattern,handler);
    return {entered,release,done,remove:()=>page.unroute(pattern,handler)};
  }
  const delayed=await hold(`**/atomic/${data.a}`);
  await item('Alpha').click(); await delayed.entered.promise;
  await expect(page.getByRole('button',{name:'编辑修订',exact:true})).toHaveCount(0);
  await item('Beta').click(); await expect(body).toContainText('Beta');
  delayed.release.resolve();await delayed.done.promise;await delayed.remove();
  // Wait for the delivered network response to be consumed by React.
  await page.waitForTimeout(150);
  await expect(body).toContainText('Beta');
  check('H09: delayed Alpha cannot overwrite the selected Beta detail');

  await page.getByRole('button',{name:'编辑修订',exact:true}).click();
  await page.getByLabel('日期精度').selectOption('range');
  await page.getByLabel('事件日期',{exact:true}).fill('2024-02-29');
  await page.getByLabel('结束日期',{exact:true}).fill('2024-03-01');
  await page.getByRole('button',{name:'保存新修订',exact:true}).click();
  await expect(item('Beta')).toBeVisible();await item('Beta').click();
  await page.getByRole('button',{name:'编辑修订',exact:true}).click();
  await expect(page.getByLabel('结束日期',{exact:true})).toHaveValue('2024-03-01');
  await expect(page.getByLabel('日期精度')).toHaveValue('range');
  check('H07: range saves through the real API and refills on reopen');
  await page.getByLabel('结束日期',{exact:true}).fill('');
  const rejected = page.waitForResponse(r=>r.request().method()==='POST' && r.url().endsWith(`/atomic/${data.b}/revisions`));
  await page.getByRole('button',{name:'保存新修订',exact:true}).click();
  if((await rejected).status()!==422)throw Error('Empty range end must be rejected');
  await expect(page.getByRole('button',{name:'保存新修订',exact:true})).toBeEnabled();
  check('H07: clearing an existing range end is rejected with 422, not silently preserved');
  await page.getByLabel('日期精度').selectOption('day');
  await page.getByRole('button',{name:'保存新修订',exact:true}).click();
  await expect(item('Beta')).toBeVisible();await item('Beta').click();
  await page.getByRole('button',{name:'编辑修订',exact:true}).click();
  await expect(page.getByLabel('日期精度')).toHaveValue('day');
  await page.getByLabel('日期精度').selectOption('range');
  await expect(page.getByLabel('结束日期',{exact:true})).toHaveValue('');
  await page.getByRole('button',{name:'取消',exact:true}).click();await back();
  check('H07: range to day clears the stored end; switching back requires an end');

  await item('Beta').click();await page.getByRole('button',{name:'编辑修订',exact:true}).click();
  await page.getByLabel('正文（AI 第一人称）').fill('合成记忆 Beta updated');
  const saved=await hold(`**/atomic/${data.b}/revisions`,'POST');
  await page.getByRole('button',{name:'保存新修订',exact:true}).click();await saved.entered.promise;
  await back();await item('Alpha').click();await expect(body).toContainText('Alpha');
  saved.release.resolve();await saved.done.promise;await saved.remove();await page.waitForTimeout(150);
  await expect(body).toContainText('Alpha');
  check('H09: returning to list and selecting Alpha during Beta save preserves Alpha');
  const deletes=[]; page.on('request',r=>{if(r.method()==='DELETE')deletes.push(r.url());});
  page.once('dialog',dialog=>dialog.accept());
  await page.getByRole('button',{name:'删除',exact:true}).click();
  await expect(item('Beta')).toBeVisible(); await expect(item('Alpha')).toHaveCount(0);
  if(deletes.length!==1||!deletes[0].endsWith(`/atomic/${data.a}`))throw Error('Wrong delete target '+JSON.stringify(deletes));
  check('H09: delete affects only the current Alpha selection, Beta remains');
  if(errors.length||unexpected.length)throw Error(JSON.stringify({errors,unexpected}));
  fs.writeFileSync(path.join(root,'result.json'),JSON.stringify({checks,errors,unexpected,root,pid:api.pid},null,2));
  console.log(JSON.stringify({checks:checks.length,root}));
})().catch(e=>{console.error(e);process.exitCode=1;}).finally(async()=>{
  if(browser)await browser.close();
  if(api&&!api.killed){api.kill('SIGTERM');await Promise.race([new Promise(r=>api.once('exit',r)),new Promise(r=>setTimeout(r,3000))]);if(api.exitCode===null)api.kill('SIGKILL');}
});
