// Real React components with deterministic HTTP races; no running instance or real data.
const {chromium,expect}=require('playwright/test');
const {build}=require('esbuild');
const path=require('node:path'),fs=require('node:fs'),http=require('node:http');
const assert=require('node:assert/strict');
const out=path.resolve(process.env.AEVORA_QA_OUT||'audit/20261210-notifications-implementation/targeted');
const stamp='2026-12-10T01:00:00Z';
const activity=(id='activity',read_at=null)=>({id,kind:'atomic',persona_id:'p1',persona_name:'测试人格',conversation_id:'c1',conversation_name:'窗口一',created_at:stamp,updated_at:stamp,read_at,target:'/daily/p1',stats:{state:'completed',batches:{total:3,succeeded:2,failed:1,running:0,staged:0},message_count:40,atomic_count:8,unknown_output_batches:0,empty_batches:1,remaining_messages:4,batch_id:'b1',issues:[{label:'第 3 批',stage:'检查记忆依据',message:'生成的记忆缺少可核对的对话来源。',outcome:'自动整理已暂停',next_step:'后台不会自动重试，请检查相关设置后手动整理。',at:stamp}]}});
const reply={id:1,category:'reply',kind:'reply',title:'合成未读回复',body:'等待查看',persona_id:'p1',persona_name:'测试人格',conversation_id:'c1',conversation_name:'窗口一',message_id:'m1',source_kind:'message',source_id:'m1',created_at:stamp,updated_at:stamp,read_at:null,target:'/daily/p1'};

(async()=>{
 fs.mkdirSync(out,{recursive:true});
 const bundle=await build({stdin:{resolveDir:path.resolve(__dirname,'../..'),loader:'tsx',contents:`
 import React,{useState} from 'react';import {createRoot} from 'react-dom/client';
 import Starcore from './src/components/Starcore';import MemoryCenter from './src/components/MemoryCenter';
 import {useSeenReplies} from './src/ui/useSeenReplies';import AevoraDialog from './src/ui/AevoraDialog';
 function Seen(){const [open,setOpen]=useState(true);const seen=useSeenReplies('c1',['m1'],true);
 return <><span data-seen-reply="m1" style={{display:'block',height:1,width:1}}/>{seen.error&&<p role="status">同步失败<button onClick={seen.retry}>重试已读</button></p>}
 <button onClick={()=>setOpen(true)}>打开详情</button>{open&&<AevoraDialog title="工具详情" description="合成测试" onClose={()=>setOpen(false)}>遮挡的内容</AevoraDialog>}</>;}
 const which=new URLSearchParams(location.search).get('view');
 createRoot(document.getElementById('root')).render(which==='seen'?<Seen/>:which==='memory'?<MemoryCenter personaId="p1" onError={()=>{}}/>:<Starcore/>);
 `},bundle:true,write:false,jsx:'automatic',format:'iife',loader:{'.css':'empty'}});
 const server=http.createServer((req,res)=>{res.setHeader('Content-Type',req.url==='/app.js'?'text/javascript':'text/html');res.end(req.url==='/app.js'?bundle.outputFiles[0].contents:'<div id="root"></div><script src="/app.js"></script>');});
 let browser,releaseReply,releaseAtomic;
 let read=false,activityRead=false,expanded=false,newActivity=false,holdReply=false,holdAtomic=false,failSeen=false,showNightly=false,privateAtoms=false;
 const seenRequests=[],errors=[],checks=[];
 try{
  await new Promise(r=>server.listen(0,'127.0.0.1',r));
  browser=await chromium.launch({headless:true,args:['--no-sandbox']});
  const page=await browser.newPage({viewport:{width:390,height:844}});page.on('pageerror',e=>errors.push(e.message));
  await page.route('**/api/**',async route=>{
   const req=route.request(),u=new URL(req.url()),p=u.pathname;
   let data={};
   if(p==='/api/starcore/counts')data={reply:{total:1,unread:read?0:1},action:{total:0,unread:0},recovered:{total:0,unread:0}};
   else if(p==='/api/starcore/notifications'){
    const snapshot=read?[]:[reply];
    if(u.searchParams.get('category')==='reply'){
     if(holdReply){holdReply=false;await new Promise(r=>releaseReply=r);}
     data={items:snapshot,next_before:null};
    }else data={items:[],next_before:null};
   }else if(p.endsWith('/seen')){
    seenRequests.push(req.postDataJSON());
    if(failSeen)return route.fulfill({status:503,json:{error:{message:'合成失败'}}});
    read=true;data={ok:true};
   }else if(p==='/api/starcore/activities'){
    if(u.searchParams.has('before')){expanded=true;data={items:[activity('older',activityRead?stamp:null)],next_before:null};}
    else data={items:[activity(newActivity?'newer':'activity',activityRead?stamp:null),...(showNightly?[{
      ...activity('night'),kind:'nightly',stats:{state:'completed',run_date:'2026-12-10',skip_reason:null,
      plans:{total:5,effective:4,merged:1,succeeded:2,no_change:1,failed:1,invalidated:0,planned:0,running:0,artifact_ready:0},
      digest_count:2,topic_count:2,new_topics:1,updated_topics:1,unknown_topic_items:0,
      materials:{total:7,absorbed:4,covered:2,considered:1,inspected:8,without_disposition:1},issues:[{label:'计划第 4 项',stage:'发布主题摘要',message:'摘要已暂存，但发布没有完成。',outcome:'结果已暂存',next_step:'夜间整理开关已关闭；后续自动续跑需先开启。已暂存的摘要会用于继续发布，无需重新生成。',at:stamp}]}
    }]:[])],next_before:'older-cursor'};
   }else if(p==='/api/starcore/activities/read'){activityRead=true;data={ok:true};}
   else if(p.endsWith('/memory-center/domains'))data={domains:[
    {id:'work',name:'工作域',system_key:'work',status:'active',atomic_count:1,topic_count:1},
    {id:'life',name:'生活域',system_key:'life',status:'active',atomic_count:1,topic_count:0},
    {id:'empty',name:'空域',system_key:null,status:'active',atomic_count:0,topic_count:0},
    {id:'private',name:'私密域',system_key:'private',status:'active',atomic_count:privateAtoms?1:0,topic_count:0}]};
   else if(p.endsWith('/memory-center'))data={counts:{batch:0,atomic:2,topic:1}};
   else if(p.endsWith('/domains'))data={domains:[]};
   else if(p.endsWith('/topics'))data={active:[],nightly_enabled_setting:false,worker:{seen:false,running:false}};
   else if(p.endsWith('/topic-links'))data={links:[]};
   else if(p.endsWith('/memory-center/atomic')){
    const domain=u.searchParams.get('domain_id')||'all';
    if(domain==='work'&&holdAtomic){holdAtomic=false;await new Promise(r=>releaseAtomic=r);}
    data={items:domain==='empty'?[]:[{id:domain,content:domain+'域的原子正文',domain_name:domain,revision_no:1,event_date:null,event_date_precision:'unknown',epistemic_status:'reported',triage_status:'pending'}],total:domain==='empty'?0:1};
   }else if(p.endsWith('/items/topic')){
    assert.equal(u.searchParams.get('domain_id'),'work');
    data={items:[{kind:'topic',id:'t1',title:'工作域主题正文入口',status:'active',created_at:stamp}],total:1};
   }else if(p.endsWith('/memory-center/atomic/work/revisions'))data={revisions:[]};
   else if(p.endsWith('/memory-center/atomic/work'))data={id:'work',persona_id:'p1',domain_id:'work',domain_name:'工作域',content:'work域的原子正文',revision_id:'r1',revision_no:1,content_sha256:'a'.repeat(64),event_date:null,event_date_end:null,event_date_precision:'unknown',epistemic_status:'reported',triage_status:'pending',importance:0.5,spoken_at:stamp,cues:[],entities:[],sources:[],assets:[]};
   else if(p.includes('/items/'))data={items:[],total:0};
   else if(p.includes('/private-letters'))data={letters:[],count:0,ready:0};
   try{await route.fulfill({json:data});}catch(e){if(!/closed|cancel|intercept|Invalid|handled/i.test(String(e)))throw e;}
  });
  const origin='http://127.0.0.1:'+server.address().port;
  await page.goto(origin);await page.bringToFront();
  await expect(page.locator('.starcore-activity')).toContainText('实际建立 3 批，完成 2 批，失败 1 批');
  await expect(page.locator('.starcore-activity')).toContainText('发布 8 条原子记忆');
  checks.push('activity displays committed count categories');
  holdReply=true;await page.evaluate(()=>window.dispatchEvent(new Event('focus')));
  await expect.poll(()=>!!releaseReply).toBe(true);
  await page.getByRole('button',{name:'这些回复已读',exact:true}).click();
  await expect(page.locator('.starcore-reply .starcore-notice')).toHaveCount(0);
  releaseReply();releaseReply=null;await page.waitForTimeout(200);
  await page.getByRole('button',{name:'刷新动态',exact:true}).click();
  await expect(page.locator('.starcore-reply .starcore-notice')).toHaveCount(0);
  assert.deepEqual(seenRequests[0],{message_ids:['m1']});
  checks.push('explicit reply receipt survives delayed pre-read GET and refresh');
  await page.locator('.starcore-activity').getByRole('button',{name:'已展示项标为已读'}).click();
  await page.reload();await expect(page.locator('.starcore-activity .starcore-unread-dot')).toHaveCount(0);
  checks.push('activity read persists across page reload');
  await page.getByRole('button',{name:'查看更早的后台记录'}).click();
  await expect.poll(()=>expanded).toBe(true);
  await expect(page.locator('.starcore-activity .starcore-notice')).toHaveCount(2);
  newActivity=true;await page.evaluate(()=>window.dispatchEvent(new Event('focus')));
  await expect(page.locator('.starcore-activity').getByRole('button',{name:'有新动态，回到最新'})).toBeVisible();
  await expect(page.locator('.starcore-activity .starcore-notice')).toHaveCount(2);
  await page.locator('.starcore-activity').getByRole('button',{name:'有新动态，回到最新'}).click();
  await expect(page.locator('.starcore-activity .starcore-notice')).toHaveCount(1);
  checks.push('older pages keep position and expose new activity banner');
  showNightly=true;await page.getByRole('button',{name:'刷新动态',exact:true}).click();
  await expect(page.locator('.starcore-activity')).toContainText('规划 5 项，合并 1 项');
  await expect(page.locator('.starcore-activity')).toContainText('已发布 2 版摘要');
  await page.getByText('原子材料去向',{exact:true}).click();
  await expect(page.locator('.starcore-activity')).toContainText('新增吸收 4 条，已被旧摘要覆盖 2 条，只审阅未吸收 1 条');
  checks.push('nightly publication, no-change and disjoint material outcomes render');
  await expect(page.locator('.starcore-activity')).toContainText('遇到问题的阶段：检查记忆依据');
  await expect(page.locator('.starcore-activity')).toContainText('后台不会自动重试');
  await expect(page.locator('.starcore-activity')).toContainText('夜间整理开关已关闭');
  await expect(page.locator('.starcore-activity')).toContainText('无需重新生成');
  checks.push('readable failure stages, pause, staged output and disabled recovery render');
  seenRequests.length=0;failSeen=true;
  await page.goto(origin+'?view=seen');await page.bringToFront();
  await expect(page.getByRole('dialog')).toBeVisible();await page.waitForTimeout(1000);
  assert.equal(seenRequests.length,0);
  await page.getByRole('button',{name:'关闭工具详情',exact:true}).click();
  await expect(page.getByRole('status')).toContainText('同步失败');
  failSeen=false;await page.getByRole('button',{name:'重试已读'}).click();
  await expect.poll(()=>seenRequests.length).toBeGreaterThanOrEqual(2);
  await expect(page.getByRole('status')).toHaveCount(0);
  checks.push('actual modal prevents auto-read; failed receipt is visible and retry succeeds');
  await page.goto(origin+'?view=memory');
  const domains=page.getByRole('region',{name:'按域查看记忆'});
  await expect(domains).toContainText('原子 1 · 主题 1');
  holdAtomic=true;await domains.getByRole('button',{name:/^工作域/}).click();
  await expect.poll(()=>!!releaseAtomic).toBe(true);
  await domains.getByRole('button',{name:/^生活域/}).click();
  await expect(page.locator('.atomic-panel')).toContainText('life域的原子正文');
  releaseAtomic();releaseAtomic=null;await page.waitForTimeout(150);
  await expect(page.locator('.atomic-panel')).not.toContainText('work域的原子正文');
  checks.push('domain navigation rejects late previous-domain atom list');
  await domains.getByRole('button',{name:/^工作域/}).click();
  await expect(page.locator('.atomic-panel')).toContainText('work域的原子正文');
  await page.locator('.atomic-panel .memory-item-btn').click();
  await page.getByRole('button',{name:'编辑修订',exact:true}).click();
  await page.locator('.memory-detail textarea').fill('尚未保存的修订草稿');
  page.once('dialog',d=>d.dismiss());await domains.getByRole('button',{name:/^生活域/}).click();
  await expect(page.locator('.memory-detail textarea')).toHaveValue('尚未保存的修订草稿');
  page.once('dialog',d=>d.accept());await domains.getByRole('button',{name:/^生活域/}).click();
  await expect(page.locator('.atomic-panel')).toContainText('life域的原子正文');
  await domains.getByRole('button',{name:/^工作域/}).click();
  await expect(page.locator('.atomic-panel')).toContainText('work域的原子正文');
  checks.push('domain switch preserves unsaved revision until explicitly discarded');
  await domains.getByRole('button',{name:'主题摘要（1）',exact:true}).click();
  await expect(page.locator('.memory-center > .memory-list')).toContainText('工作域主题正文入口');
  await domains.getByRole('button',{name:/^空域/}).click();
  await expect(page.locator('.atomic-panel')).toContainText('当前筛选下还没有原子记忆');
  await domains.getByRole('button',{name:/^私密域/}).click();
  await expect(page.getByRole('heading',{name:'暗房信箱',exact:true})).toBeVisible();
  checks.push('domain topic filter, zero-count domain and explicit private-mail entry');
  privateAtoms=true;await page.reload();
  await domains.getByRole('button',{name:/^私密域/}).click();
  await expect(page.locator('.atomic-panel')).toContainText('private域的原子正文');
  await domains.getByRole('button',{name:'进入暗房信箱',exact:true}).click();
  await expect(page.getByRole('heading',{name:'暗房信箱',exact:true})).toBeVisible();
  checks.push('owner private-domain atomic records remain browsable separately from letters');
  assert.deepEqual(errors,[]);
  fs.writeFileSync(path.join(out,'result.json'),JSON.stringify({checks,errors,productionTouched:false},null,2));
  console.log(JSON.stringify({checks:checks.length,errors,output:out}));
 }finally{releaseReply?.();releaseAtomic?.();await browser?.close();server.closeAllConnections();await new Promise(r=>server.close(r));}
})().catch(e=>{console.error(e);process.exitCode=1;});
