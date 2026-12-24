// Real isolated API + built frontend. Only newly-created synthetic data is used.
const { chromium, expect } = require('playwright/test');
const fs = require('node:fs'), path = require('node:path'), os = require('node:os'), net = require('node:net');
const {spawn,spawnSync} = require('node:child_process');
const repo = path.resolve(__dirname,'../../..');
const root = fs.mkdtempSync(path.join(process.env.AEVORA_QA_OUTPUT || os.tmpdir(),'aevora-memory-browser-'));
const python = process.env.AEVORA_QA_PYTHON || path.join(repo,'backend/.venv/bin/python');
const env = Object.fromEntries(Object.entries(process.env).filter(([k])=>!k.startsWith('AEVORA_')));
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
async function clickStage(page,label){
  const nav=page.locator('.memory-nav-groups');
  if(!await nav.isVisible()){
    const backDetail=page.locator('.memory-detail-topbar button').first();
    for(let i=0;i<6&&await backDetail.isVisible();i++){await backDetail.click();}
    const backHome=page.locator('.memory-mobile-back');
    if(await backHome.isVisible())await backHome.click();
    await expect(nav).toBeVisible();
  }
  await nav.getByRole('button',{name:new RegExp(`^${label}`)}).click();
}
async function stage(page,label){await clickStage(page,label);await expect(page.locator('.memory-list button').first()).toBeVisible();}
(async()=>{
  const seeded=spawnSync(python,['-c',`
import json
from fastapi.testclient import TestClient
from app.config import get_settings
from app.main import create_app
from test_memory_browser import seed
from app.services import daily_private_letters
s=get_settings()
assert str(s.db_path).startswith(${JSON.stringify(root)})
with TestClient(create_app(),headers={'Authorization':'Bearer '+s.api_token}) as c:
 data=seed.__wrapped__(c,s)
 from app.services import daily_memory_imports
 from app.db import connect
 import hashlib
 from contextlib import closing
 text='【2026-11-03。来源于opereit】'+chr(10)+'冻结的导入证据。'+('记'*8100)+'最后一页证据。'
 imports_root=s.db_path.parent/'memory_imports'/data['p']
 imports_root.mkdir(parents=True)
 (imports_root/'旧记忆.md').write_text(text,encoding='utf-8')
 with closing(connect(s.db_path)) as db:
  domain=db.execute("SELECT id FROM daily_domains WHERE persona_id=? AND system_key='life'",(data['p'],)).fetchone()[0]
 daily_memory_imports.create_topic(s,data['p'],name='外部导入测试',domain_id=domain,body='保留的旧时散步回忆。',evidence=[dict(path='旧记忆.md',sha256=hashlib.sha256(text.encode()).hexdigest(),offset_chars=0,excerpt=text[:40],source_time='2026-11-03',source_label='opereit')],idempotency_key='browser-memory-import')
 (imports_root/'旧记忆.md').unlink()

 daily_private_letters.create_letter(s,data['p'],body='给你的合成信件正文。',idempotency_key='browser-letter-001',title='一封测试信')
 empty=c.post('/api/daily/personas',json={'label':'空态人格'}).json()['id']
 print('SEED_JSON:'+json.dumps({'p':data['p'],'c':data['c'],'empty':empty}))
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
    for(const name of ['整理批次','主题摘要','心语卡','认知','核心记忆']){
      await stage(page,name);
      if(name==='整理批次'){
        await expect(page.locator('.memory-list button').first()).toContainText(data.c);
        await expect(page.getByPlaceholder('按会话 ID 查找')).toBeVisible();
      }
      await page.locator('.memory-list button').first().click();
      await expect(page.locator('.memory-detail > header h3')).toBeVisible();
      if(name==='整理批次')await expect(page.locator('.memory-detail')).toContainText(`会话 ID：${data.c}`);
      const overflow=await page.evaluate(()=>document.documentElement.scrollWidth>innerWidth+1||[...document.querySelectorAll('.memory-center')].some(e=>e.scrollWidth>e.clientWidth+1));
      if(overflow)throw Error(`Overflow ${theme} ${width} ${name}`);
    }
    if(width===390||width===1440)await page.screenshot({path:path.join(root,`${theme}-${width}.png`),fullPage:true});
    check(`${theme} ${width}×${height}：批次、主题、卡片、认知、核心的真实列表／详情可用，页面不横溢`);
    await page.close();
  }
  const page=await browser.newPage({viewport:{width:390,height:844}});
  page.on('pageerror',e=>errors.push(e.message));
  page.on('request',r=>{if(!r.url().startsWith(origin)&&!r.url().startsWith('data:'))unexpected.push(r.url());});
  await page.addInitScript(token=>sessionStorage.setItem('aevora_access_token',token),env.AEVORA_API_TOKEN);
  await page.goto(`${origin}/#/daily/${data.p}`);await openCenter(page);
  await expect(page.locator('.memory-nav-groups')).not.toContainText('批次记忆');
  await expect(page.locator('.memory-nav-groups')).not.toContainText('材料与归属');
  await stage(page,'整理批次');await page.locator('.memory-list button').first().click();
  await page.getByRole('button',{name:/原子记忆 1 · 查看初始版本/}).click();
  await expect(page.locator('.memory-detail .daily-markdown')).toContainText('出行计划');
  await page.getByRole('button',{name:/用户原话/}).click();
  await expect(page.locator('.memory-detail')).toContainText('用户第 1 句。');
  await expect(page.locator('.memory-detail')).toContainText(`会话 ID：${data.c}`);
  check('批次→冻结原子版本→T0 原话可追溯，来源显示会话 ID；旧阶段已移除');

  await stage(page,'原子记忆');await page.locator('.atomic-panel .memory-list button').first().click();
  await expect(page.locator('.memory-body')).toContainText('出行计划');
  await expect(page.locator('summary').filter({hasText:'用户原话'})).toContainText(`会话 ID：${data.c}`);
  await page.locator('summary').filter({hasText:'用户原话'}).click();
  await expect(page.locator('.memory-source')).toContainText('用户第 1 句。');
  const sourceOverflow=await page.evaluate(()=>document.documentElement.scrollWidth>innerWidth+1||[...document.querySelectorAll('.atomic-panel summary')].some(e=>e.scrollWidth>e.clientWidth+1));
  if(sourceOverflow)throw Error('Conversation ID source overflows the mobile layout');
  await expect(page.getByText('挂靠的心语卡（1）',{exact:true})).toBeVisible();
  await page.getByText('历史修订（1）',{exact:true}).click();
  await expect(page.getByText(/v1 \[当前/)).toBeVisible();
  check('独立原子入口保留正文、会话 ID 来源、挂卡及版本目录，手机来源不横溢');

  await stage(page,'主题摘要');
  await page.getByRole('tab',{name:'跨域连线与后台概览'}).click();
  await page.getByText('后台整理状态与全人格摘要速览',{exact:true}).click();
  await expect(page.locator('.daily-topic-digest')).toContainText('夜间巩固配置');
  await expect(page.locator('.daily-topic-digest')).not.toContainText('候选');
  await page.locator('.daily-topic-digest .daily-material-group').filter({hasText:'出行'}).getByRole('button',{name:'查看摘要正文与来源'}).click();
  await expect(page.locator('.daily-topic-digest')).toContainText('原子记忆来源（1）');
  await expect(page.locator('.daily-topic-digest')).toContainText('出行计划');
  await page.getByRole('tab',{name:'主题列表'}).click();
  check('主题概览展示夜间巩固心跳与冻结原子来源，旧候选面板已移除');

  await stage(page,'主题摘要');await page.locator('.memory-list button').filter({hasText:'出行'}).click();
  await page.getByRole('button',{name:/保存过本版召回快照的回复/}).click();
  await page.locator('.memory-detail').getByRole('button',{name:/点击查看本条召回了什么/}).click();
  await expect(page.locator('.memory-detail').getByText('当时召回的片段',{exact:true})).toBeVisible();
  await page.getByRole('button',{name:/返回上一条记录/}).click();
  check('主题可反查成功回复并复用当时的召回快照');

  for(const name of ['心语卡','认知','核心记忆','主题摘要']){
    await stage(page,name);await (name==='主题摘要' ? page.locator('.memory-list button').filter({hasText:'出行'}) : page.locator('.memory-list button').first()).click();
    await expect(page.locator('.memory-detail header')).toContainText('版本 1');
    await page.getByRole('button',{name:'编辑当前版本'}).click();
    await page.getByRole('textbox',{name:'正文',exact:true}).fill(`我修订了${name}的说明。`);
    if(name==='心语卡'){
      page.once('dialog',d=>d.dismiss());await page.keyboard.press('Escape');
      await expect(page.getByRole('textbox',{name:'正文',exact:true})).toHaveValue(`我修订了${name}的说明。`);
    }
    await page.getByRole('button',{name:'保存为新版本'}).click();
    await expect(page.locator('.memory-detail header')).toContainText('版本 2');
    if(name==='主题摘要')await expect(page.locator('.memory-detail')).toContainText('沿革来源');
    await page.getByRole('button',{name:/^版本 1/}).click();
    await expect(page.locator('.memory-detail header')).toContainText('版本 1');
    await expect(page.getByRole('button',{name:'编辑当前版本'})).toHaveCount(0);
    check(`${name}可保存新版本，历史可读且不可编辑，来源保留`);
  }
  await stage(page,'核心记忆');await page.locator('.memory-list button').first().click();
  await page.getByRole('button',{name:/关联认知/}).click();
  await expect(page.locator('.memory-detail')).toContainText('认知');
  check('核心与认知关联跳转可用');

  await clickStage(page,'暗房信箱');
  await expect(page.locator('.letter-list')).toContainText('一封测试信');
  await expect(page.locator('.letter-body')).toHaveCount(0);
  await page.getByRole('button',{name:'拆开这封信'}).click();
  await expect(page.locator('.letter-body')).toContainText('给你的合成信件正文。');
  check('独立信箱入口与拆封正文可用，不混入普通记忆');

  await page.route('**/memory-center/items/user/**',route=>route.fulfill({status:404,contentType:'application/json',body:JSON.stringify({error:{code:'not_found',message:'来源已不可用'}})}));
  await stage(page,'心语卡');await page.locator('.memory-list button').first().click();
  await page.getByRole('button',{name:/用户原话/}).click();
  await expect(page.locator('.memory-error')).toBeVisible();
  await expect(page.locator('.memory-detail')).toHaveCount(0);
  check('来源不可用显示局部错误，不残留上一份正文');
  await page.close();

  const empty=await browser.newPage({viewport:{width:390,height:844}});
  await empty.addInitScript(token=>sessionStorage.setItem('aevora_access_token',token),env.AEVORA_API_TOKEN);
  empty.on('pageerror',e=>errors.push(e.message));
  await empty.goto(`${origin}/#/daily/${data.empty}`);await openCenter(empty);
  for(const name of ['整理批次','原子记忆','主题摘要','心语卡','认知','核心记忆','暗房信箱']){
    await clickStage(empty,name);
    await expect(empty.getByText(name==='原子记忆'?'当前筛选下还没有原子记忆。':name==='暗房信箱'?'信箱是空的。等它想跟你说点什么的时候，信会出现在这里。':'这个人格还没有这类记录。',{exact:true})).toBeVisible();
    check(`${name}空态可用`);
  }
  await empty.close();
  const management=await browser.newPage({viewport:{width:390,height:844}});
  await management.addInitScript(token=>sessionStorage.setItem('aevora_access_token',token),env.AEVORA_API_TOKEN);
  management.on('pageerror',e=>errors.push(e.message));
  management.on('request',r=>{if(!r.url().startsWith(origin)&&!r.url().startsWith('data:'))unexpected.push(r.url());});
  await management.goto(`${origin}/#/daily/${data.empty}`);
  await management.getByRole('button',{name:'新建会话',exact:true}).click();
  await management.getByLabel('会话名称（可选）',{exact:true}).fill('手机自定义会话');
  await management.getByRole('radio',{name:'手动整理',exact:true}).check();
  let created=management.waitForResponse(r=>r.request().method()==='POST'&&r.url().endsWith('/daily/conversations'));
  await management.getByRole('button',{name:'创建',exact:true}).click();
  const firstConversation=await (await created).json();
  await expect(management.getByRole('dialog',{name:'新建会话',exact:true})).toHaveCount(0);
  await management.getByRole('button',{name:'打开会话列表',exact:true}).click();
  await management.getByRole('button',{name:'管理会话：手机自定义会话',exact:true}).click();
  await expect(management.getByRole('dialog',{name:'管理会话',exact:true})).toContainText(firstConversation.id);
  await management.getByLabel('会话名称',{exact:true}).fill('   ');
  await expect(management.getByRole('button',{name:'保存名称',exact:true})).toBeDisabled();
  await management.getByLabel('会话名称',{exact:true}).fill('改名后的窗口');
  await management.getByRole('button',{name:'保存名称',exact:true}).click();
  await expect(management.locator('.chat-conversation-title').filter({hasText:'改名后的窗口'})).toBeVisible();
  await management.reload();
  await management.getByRole('button',{name:'打开会话列表',exact:true}).click();
  await expect(management.locator('.chat-conversation-title').filter({hasText:'改名后的窗口'})).toBeVisible();
  check('手机真实 API 新建自定义名称、空白改名拦截、改名刷新保留');

  await management.getByRole('button',{name:'新建会话',exact:true}).click();
  await expect(management.getByLabel('会话名称（可选）',{exact:true})).toHaveValue('');
  await management.getByLabel('会话名称（可选）',{exact:true}).fill('另一会话');
  await management.getByRole('radio',{name:'手动整理',exact:true}).check();
  created=management.waitForResponse(r=>r.request().method()==='POST'&&r.url().endsWith('/daily/conversations'));
  await management.getByRole('button',{name:'创建',exact:true}).click();
  const secondConversation=await (await created).json();
  await expect(management.getByRole('dialog',{name:'新建会话',exact:true})).toHaveCount(0);
  await management.getByRole('button',{name:'打开会话列表',exact:true}).click();
  await management.getByRole('button',{name:'管理会话：改名后的窗口',exact:true}).click();
  await management.getByRole('button',{name:'删除会话',exact:true}).click();
  await expect(management.getByRole('region',{name:'删除确认',exact:true})).toContainText('保留');
  await management.getByRole('button',{name:'取消删除',exact:true}).click();
  const auth={Authorization:'Bearer '+env.AEVORA_API_TOKEN};
  let retained=await management.request.get(`${origin}/api/daily/conversations/${firstConversation.id}`,{headers:auth});
  if((await retained.json()).archived_at)throw Error('Cancel deletion must leave the conversation active');
  await management.getByRole('button',{name:'删除会话',exact:true}).click();
  await management.getByRole('button',{name:'确认删除窗口',exact:true}).click();
  await expect(management.getByRole('dialog',{name:'会话列表',exact:true})).toBeVisible();
  await expect(management.locator('.chat-conversation-title').filter({hasText:'改名后的窗口'})).toHaveCount(0);
  await expect(management.locator('.chat-conversation[aria-current="true"]')).toContainText('另一会话');
  retained=await management.request.get(`${origin}/api/daily/conversations/${firstConversation.id}`,{headers:auth});
  if(!(await retained.json()).archived_at)throw Error('Delete window must archive, not remove, the stored conversation');
  check('删除先预览并可取消；删除非当前窗口不切换正在查看的会话，后端保留归档记录');

  await management.getByRole('button',{name:'管理会话：另一会话',exact:true}).click();
  await expect(management.getByRole('dialog',{name:'管理会话',exact:true})).toContainText(secondConversation.id);
  await management.getByRole('button',{name:'删除会话',exact:true}).click();
  await management.getByRole('button',{name:'确认删除窗口',exact:true}).click();
  await expect(management.getByRole('dialog',{name:'会话列表',exact:true})).toBeVisible();
  await expect(management.locator('.chat-conversation-row')).toHaveCount(0);
  await management.getByRole('button',{name:'收起会话列表',exact:true}).click();
  await expect(management.getByText('准备好开始聊天',{exact:true})).toBeVisible();
  await expect(management.locator('.daily-composer textarea')).toHaveCount(0);
  await management.reload();
  await expect(management.getByText('准备好开始聊天',{exact:true})).toBeVisible();
  const remaining=await management.request.get(`${origin}/api/daily/personas/${data.empty}/conversations`,{headers:auth});
  if((await remaining.json()).conversations.length)throw Error('Archived windows reappeared after reload');
  check('删除最后一个窗口后清空聊天界面，刷新不复现已归档窗口，保留新建入口');
  await management.close();
  for (const width of [320,1440]) {
    const importedPage=await browser.newPage({viewport:{width,height:900}});
    importedPage.on('pageerror',e=>errors.push(e.message));
    await importedPage.addInitScript(token=>sessionStorage.setItem('aevora_access_token',token),env.AEVORA_API_TOKEN);
    await importedPage.goto(`${origin}/#/daily/${data.p}`);await openCenter(importedPage);await stage(importedPage,'主题摘要');
    await importedPage.getByRole('tab',{name:'跨域连线与后台概览'}).click();
    await importedPage.getByText('后台整理状态与全人格摘要速览',{exact:true}).click();
    const importOverview=importedPage.locator('.daily-topic-digest .daily-material-group').filter({hasText:'外部导入测试'});
    await expect(importOverview).toContainText('外部记忆 · 夜间锁定');
    await importOverview.getByRole('button',{name:'查看摘要正文与来源'}).click();
    await expect(importOverview).toContainText('冻结文件证据（1）');
    await importOverview.locator('.memory-import-evidence summary').click();
    await expect(importOverview.locator('.memory-import-evidence')).toContainText('SHA-256');
    if(await importedPage.evaluate(()=>document.documentElement.scrollWidth>innerWidth+1||[...document.querySelectorAll('.memory-center')].some(e=>e.scrollWidth>e.clientWidth+1)))throw Error(`Import overview overflow ${width}`);
    await importedPage.getByRole('tab',{name:'主题列表'}).click();
    await importedPage.locator('.memory-list button').filter({hasText:'外部导入测试'}).click();
    await expect(importedPage.locator('.memory-detail')).toContainText('永久排除夜间整理');
    await expect(importedPage.locator('.memory-detail')).toContainText('【2026-11-03。来源于opereit】');
    await importedPage.locator('.memory-links button').filter({hasText:'旧记忆.md'}).click();
    await expect(importedPage.locator('.memory-source')).toContainText('冻结的导入证据');
    await expect(importedPage.getByRole('button',{name:'上一段证据',exact:true})).toBeDisabled();
    await importedPage.getByRole('button',{name:'下一段证据',exact:true}).click();
    await expect(importedPage.locator('.memory-source')).toContainText('最后一页证据');
    await expect(importedPage.getByRole('button',{name:'下一段证据',exact:true})).toBeDisabled();
    await importedPage.getByRole('button',{name:'上一段证据',exact:true}).click();
    await expect(importedPage.locator('.memory-source')).toContainText('冻结的导入证据');
    await expect(importedPage.getByRole('button',{name:'编辑当前版本',exact:true})).toHaveCount(0);
    const overflow=await importedPage.evaluate(()=>document.documentElement.scrollWidth>innerWidth+1||[...document.querySelectorAll('.memory-center')].some(e=>e.scrollWidth>e.clientWidth+1));
    if(overflow)throw Error(`Import source overflow ${width}`);
    await importedPage.screenshot({path:path.join(root,`import-source-${width}.png`),fullPage:true});
    check(`${width}px：导入原文件删除后仍可浏览冻结证据、前后分页、保持只读与夜间锁定提示`);
    await importedPage.close();
  }
  const domainPage=await browser.newPage({viewport:{width:390,height:844}});
  domainPage.on('pageerror',e=>errors.push(e.message));
  await domainPage.addInitScript(token=>sessionStorage.setItem('aevora_access_token',token),env.AEVORA_API_TOKEN);
  await domainPage.goto(`${origin}/#/daily/${data.p}`);await openCenter(domainPage);
  const domainResponse=await domainPage.request.get(`${origin}/api/daily/personas/${data.p}/memory-center/domains`,{headers:auth});
  const domainRows=(await domainResponse.json()).domains;
  const populated=domainRows.find(d=>d.atomic_count>0&&d.topic_count>0);
  if(!populated)throw Error('Synthetic populated domain is missing');
  await stage(domainPage,'原子记忆');
  await domainPage.locator('.memory-filter-toggle').click();
  await domainPage.locator('.memory-filter-aside .memory-domain-pill').filter({hasText:populated.name}).first().click();
  await domainPage.getByRole('button',{name:'收起筛选栏'}).click();
  await expect(domainPage.locator('.atomic-panel .memory-list')).toContainText(populated.name);
  await stage(domainPage,'主题摘要');
  await domainPage.locator('.memory-filter-toggle').click();
  await domainPage.locator('.memory-filter-aside .memory-domain-pill').filter({hasText:populated.name}).first().click();
  await domainPage.getByRole('button',{name:'收起筛选栏'}).click();
  const filtered=await domainPage.request.get(`${origin}/api/daily/personas/${data.p}/memory-center/items/topic?domain_id=${encodeURIComponent(populated.id)}`,{headers:auth});
  const topicRows=(await filtered.json()).items;
  for(const item of topicRows)await expect(domainPage.locator('.memory-main .memory-list')).toContainText(item.title);
  await domainPage.screenshot({path:path.join(root,'domain-topics-390.png'),fullPage:true});
  const emptyDomain=domainRows.find(d=>!d.atomic_count&&!d.topic_count&&d.system_key!=='private');
  await stage(domainPage,'原子记忆');
  await domainPage.locator('.memory-filter-toggle').click();
  await domainPage.locator('.memory-filter-aside .memory-domain-pill').filter({hasText:emptyDomain.name}).first().click();
  await domainPage.getByRole('button',{name:'收起筛选栏'}).click();
  await expect(domainPage.locator('.atomic-panel')).toContainText('当前筛选下还没有原子记忆');
  check('按域入口的实际API计数、原子列表、主题筛选和空域浏览可用');
  await domainPage.close();
  if(errors.length||unexpected.length)throw Error(JSON.stringify({errors,unexpected}));
  fs.writeFileSync(path.join(root,'result.json'),JSON.stringify({checks,errors,unexpected,root},null,2));
  console.log(JSON.stringify({checks:checks.length,root}));
})().catch(e=>{console.error(e);process.exitCode=1;}).finally(async()=>{
  if(browser)await browser.close();
  if(api&&!api.killed){api.kill('SIGTERM');await Promise.race([new Promise(r=>api.once('exit',r)),new Promise(r=>setTimeout(r,3000))]);if(api.exitCode===null)api.kill('SIGKILL');}
});
