// Real React panel with synthetic HTTP only. No production or model requests.
const {chromium,expect}=require('playwright/test'),{build}=require('esbuild');
const http=require('node:http'),fs=require('node:fs'),path=require('node:path'),assert=require('node:assert/strict');
const OUT=process.env.AEVORA_QA_OUT||path.resolve(__dirname,'../../../audit/20261210-user-profile');
(async()=>{
 fs.mkdirSync(OUT,{recursive:true});
 const built=await build({stdin:{resolveDir:path.resolve(__dirname,'../..'),loader:'tsx',contents:`
 import React from 'react';import {createRoot} from 'react-dom/client';import Panel from './src/components/UserProfilePanel';
 import './src/ui/theme.css';import './src/ui/surfaces.css';import './src/styles.css';import './src/components/DailyChat.css';
 const guard=(fn)=>{window.canLeave=fn};
 createRoot(document.getElementById('root')).render(<div className="chat-surface"><Panel onCloseGuard={guard} onModels={()=>window.opened='models'} onOpenPrompts={key=>window.opened=key}/></div>);
 `},bundle:true,write:false,outfile:'user-profile.js',jsx:'automatic',format:'iife',external:['/ui/*','/daily-home/*'],loader:{'.woff2':'dataurl','.png':'dataurl','.svg':'dataurl','.webp':'dataurl'}});
 const script=built.outputFiles.find(f=>f.path.endsWith('.js')).contents,css=built.outputFiles.find(f=>f.path.endsWith('.css'))?.contents||'';
 const server=http.createServer((req,res)=>{const name=new URL(req.url,'http://localhost').pathname.split('/').at(-1);if(req.url.startsWith('/ui/')&&['sans.ttf','serif.ttf','sampling-sans.ttf','memory-sans.ttf','memory-serif.ttf'].includes(name)){res.setHeader('Content-Type','font/ttf');return res.end(fs.readFileSync(path.resolve(__dirname,'../../public/ui',name)));}res.setHeader('Content-Type',req.url==='/app.js'?'text/javascript':req.url==='/app.css'?'text/css':'text/html');res.end(req.url==='/app.js'?script:req.url==='/app.css'?css:'<html data-theme="light"><meta name="viewport" content="width=device-width,initial-scale=1"><link rel="stylesheet" href="/app.css"><div id="root"></div><script src="/app.js"></script></html>');});
 let browser,release;const errors=[],requests=[],checks=[];
 let data={revision:1,epoch:1,enabled:false,updated_at:null,items:[],current_state:null,preview:'',preview_tokens:0,queue:{failed:1},jobs:[{epoch:1,seq:1,kind:'message',status:'failed',attempts:3,error:'近况维护未完成，来源已保留'}],initialization:null,model:{configured:false,model:''},worker:{running:false,enabled:false}};
 let failGet=false,failPut=false,holdPut=false;
 try{
  await new Promise(r=>server.listen(0,'127.0.0.1',r));browser=await chromium.launch({headless:true,args:['--no-sandbox']});
  const page=await browser.newPage({viewport:{width:390,height:844}});page.on('pageerror',e=>errors.push(String(e)));page.on('dialog',d=>d.accept());
  await page.route('**/api/daily/user-profile**',async route=>{
   const req=route.request(),url=new URL(req.url());
   if(url.pathname.includes('/sources/'))return route.fulfill({json:{id:'message_real',content:'真实用户来源：定了周六做项目',persona_id:'persona_b',conversation_id:'conversation_b',created_at:'2026-12-10T10:00:00Z',sha256:'a'.repeat(64)}});
   if(url.pathname.endsWith('/initialize')){requests.push(['initialize',req.postDataJSON()]);data={...data,revision:data.revision+1,initialization:{id:'i',window_start:'2026-12-03T10:00:00Z',window_end:'2026-12-10T10:00:00Z',total_batches:1,total_sources:1,batches:{queued:1}}};return route.fulfill({json:data});}
   if(url.pathname.includes('/retry')){requests.push(['retry']);data.jobs=[];return route.fulfill({json:data});}
   if(req.method()==='GET')return route.fulfill({status:failGet?503:200,json:failGet?{error:{message:'无法读取近况'}}:data});
   const body=req.postDataJSON();requests.push(body);
   if(holdPut)await new Promise(r=>release=r);
   if(failPut)return route.fulfill({status:409,json:{error:{message:'近况已被更新，请刷新核对；本地草稿仍保留'}}});
   data.revision++;
   if(body.op==='enabled')data.enabled=body.value;
   if(body.op==='save')data.items=[{...body.value,key:body.value.key||'recent_one',sources:['message_real'],source_ts:'2026-12-10T10:00:00Z',updated_at:'2026-12-10T10:00:00Z',included:data.enabled}];
   if(body.op==='delete'||body.op==='clear')data.items=[];
   if(body.op==='state')data.current_state=body.value?{...body.value,event_at:'2026-12-10T10:00:00Z',expires_at:'2026-12-10T11:00:00Z',sources:['manual']}:null;
   data.preview=data.enabled&&data.items.length?'【共享用户近况】\n'+data.items[0].content:'';
   return route.fulfill({json:data});
  });
  await page.goto('http://127.0.0.1:'+server.address().port);
  const toggle=page.getByRole('switch',{name:'是否开启用户近况维护'});
  await expect(toggle).toHaveAttribute('aria-checked','false');checks.push('默认关闭，缺配置可见');
  holdPut=true;await toggle.click();await expect(toggle).toBeDisabled();await expect(toggle).toHaveAttribute('aria-checked','false');await expect.poll(()=>!!release).toBe(true);release();release=undefined;holdPut=false;await expect(toggle).toHaveAttribute('aria-checked','true');checks.push('保存中防重，确认后切换');
  await page.reload();await expect(toggle).toHaveAttribute('aria-checked','true');checks.push('刷新保留开关');
  await page.getByRole('button',{name:'新建事项',exact:true}).click();await page.getByLabel('正文（最多160字）').fill('周六继续整理照片😀');
  failPut=true;await page.getByRole('button',{name:'保存事项',exact:true}).click();await expect(page.getByRole('alert')).toContainText('本地草稿仍保留');await expect(page.getByLabel('正文（最多160字）')).toHaveValue('周六继续整理照片😀');checks.push('版本冲突保留草稿');
  failPut=false;await page.getByRole('button',{name:'保存事项',exact:true}).click();await expect(page.getByRole('form',{name:'事项编辑'})).toHaveCount(0);await expect(page.getByText('周六继续整理照片😀',{exact:true})).toBeVisible();checks.push('人工保存与注入预览');
  await page.getByRole('button',{name:'来源 e_real'}).click();await expect(page.getByRole('region',{name:'近况来源'})).toContainText('persona_b');checks.push('跨人格真实来源');
  await page.getByRole('button',{name:'编辑活动',exact:true}).click();await page.getByLabel('活动正文').fill('准备睡觉');await page.getByRole('button',{name:'保存活动',exact:true}).click();await expect(page.getByText('准备睡觉',{exact:false})).toBeVisible();checks.push('活动独立编辑');
  await page.getByRole('button',{name:'从最近7天聊天初始化',exact:true}).click();await expect(page.getByText(/1 条来源，0\/1 批完成/)).toBeVisible();assert.equal(requests.filter(r=>Array.isArray(r)&&r[0]==='initialize').length,1);checks.push('显式初始化与进度');
  await page.getByText('维护记录与待处理项',{exact:true}).click();await page.getByRole('button',{name:'重试任务 1'}).click();await expect(page.getByRole('button',{name:'重试任务 1'})).toHaveCount(0);checks.push('失败任务重试');
  await page.getByRole('button',{name:'编辑近况提示词'}).click();assert.equal(await page.evaluate(()=>window.opened),'user_profile_rules');await page.getByRole('button',{name:'配置维护模型'}).click();assert.equal(await page.evaluate(()=>window.opened),'models');checks.push('模型及提示词入口');
  for(const width of [320,390,1440])for(const theme of ['light','dark']){await page.setViewportSize({width,height:900});await page.evaluate(t=>document.documentElement.dataset.theme=t,theme);assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth+1));await page.evaluate(()=>document.fonts.ready);await page.screenshot({path:path.join(OUT,`profile-${width}-${theme}.png`),fullPage:true});}checks.push('六组宽度主题无横溢');
  await page.getByRole('button',{name:'删除事项',exact:true}).click();await expect(page.getByText('暂时没有近期事项，允许清单为空。')).toBeVisible();checks.push('删除空态');
  failGet=true;await page.reload();await expect(page.getByRole('alert')).toContainText('无法读取');failGet=false;await page.getByRole('button',{name:'刷新近况'}).click();await expect(toggle).toBeEnabled();checks.push('读取失败重试');
  assert.deepEqual(errors,[]);fs.writeFileSync(path.join(OUT,'browser-component.json'),JSON.stringify({checks,errors,requests},null,2));console.log(`用户近况组件浏览器 ${checks.length} 组通过，页面异常0。`);
 }finally{if(release)release();await browser?.close();server.closeAllConnections();await new Promise(r=>server.close(r));}
})().catch(e=>{console.error(e);process.exitCode=1;});
