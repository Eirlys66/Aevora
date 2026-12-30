// Real settings + state hook, synthetic model configuration API; no model calls.
const {chromium, expect} = require('playwright/test');
const {build} = require('esbuild');
const http = require('node:http'), path = require('node:path'), fs = require('node:fs');
const assert = require('node:assert/strict');
const frontend = path.resolve(__dirname, '../..');
const out = process.env.AEVORA_QA_OUT;
const titles = {assistant_primary:'主聊天模型',memory_processing:'记忆处理模型',nightly_processing:'夜间整理模型',embedding:'向量模型',reranker:'重排模型'};
let profiles = Object.entries(titles).map(([role,title])=>({role,title,provider:'openai_compatible',base_url:'https://synthetic.invalid/v1',model:'synthetic',
  enabled:role!=='nightly_processing',credential_configured:true,used_in_daily_chat:true,max_input_tokens:200000,hard_input_tokens:900000,
  temperature:role==='assistant_primary'?.7:null,reasoning_effort:'default',background_reasoning_effort:'default',
  connections:role==='assistant_primary'?{openai_compatible:{temperature:.7,base_url:'https://synthetic.invalid/v1',model:'synthetic'},chatgpt_subscription:{model:'gpt-5'}}:null}));
const saves=[];

async function main(){
  const compiled=await build({stdin:{resolveDir:frontend,loader:'tsx',contents:`
    import React,{useState} from 'react';import{createRoot}from'react-dom/client';
    import Settings from './src/components/DailyModelSettings';import{useDailyModelSettings}from'./src/ui/useDailyModelSettings';
    function App(){const[open,setOpen]=useState(false);const{openModels,modelSettings}=useDailyModelSettings(()=>{},()=>setOpen(true));
      return <><button onClick={()=>openModels()}>打开设置</button>{open&&<Settings {...modelSettings} onClose={()=>setOpen(false)}/>}</>}
    createRoot(document.getElementById('root')).render(<App/>);
  `},bundle:true,write:false,format:'iife',jsx:'automatic',loader:{'.css':'empty'}});
  const css=['src/styles.css','src/ui/theme.css','src/ui/surfaces.css','src/components/DailyModelSettings.css'].map(f=>fs.readFileSync(path.join(frontend,f),'utf8')).join('\n');
  const server=http.createServer(async(req,res)=>{
    if(req.url==='/app.css'){res.setHeader('content-type','text/css');res.end(css);return;}
    if(req.url.startsWith('/ui/')||req.url.startsWith('/daily-home/')){
      const root=path.join(frontend,'public'),file=path.resolve(root,'.'+req.url.split('?')[0]);
      if(file.startsWith(root+path.sep)&&fs.existsSync(file)&&fs.statSync(file).isFile()){
        res.setHeader('content-type',file.endsWith('.ttf')?'font/ttf':file.endsWith('.woff2')?'font/woff2':'image/webp');res.end(fs.readFileSync(file));return;}
      res.statusCode=404;res.end();return;
    }
    if(req.url==='/app.js'){res.setHeader('content-type','text/javascript');res.end(compiled.outputFiles[0].contents);return;}
    res.setHeader('content-type','application/json');
    if(req.url==='/api/daily/model-profiles'){res.end(JSON.stringify({profiles,roles:titles}));return;}
    if(req.method==='PUT'&&req.url.startsWith('/api/daily/model-profiles/')){
      req.setEncoding('utf8');
      let raw='';for await(const chunk of req)raw+=chunk;const body=JSON.parse(raw);const role=req.url.split('/').pop();saves.push({role,body});
      profiles=profiles.map(p=>p.role===role?{...p,...body,enabled:!!body.model,api_key:undefined,connections:p.connections?{...p.connections,openai_compatible:{...p.connections.openai_compatible,...body,api_key:undefined}}:null}:p);
      res.end(JSON.stringify(profiles.find(p=>p.role===role)));return;
    }
    if(req.url.startsWith('/api/daily/model-reasoning-options')){res.end('{"options":["default"]}');return;}
    if(req.url==='/api/daily/search-api'){res.end('{"configured":false,"base_url":"https://synthetic.invalid","count":5}');return;}
    if(req.url.includes('/chatgpt/')){res.end('{"accounts":[],"models":[]}');return;}
    res.setHeader('content-type','text/html');res.end('<meta name="viewport" content="width=device-width"><link rel="stylesheet" href="/app.css"><div id="root"></div><script src="/app.js"></script>');
  });
  await new Promise(resolve=>server.listen(0,'127.0.0.1',resolve));let browser;
  try{
    browser=await chromium.launch({headless:true,args:['--no-sandbox']});
    const page=await browser.newPage({viewport:{width:390,height:844}});const errors=[];page.on('pageerror',e=>errors.push(e.message));
    await page.goto('http://127.0.0.1:'+server.address().port);await page.getByRole('button',{name:'打开设置'}).click();await page.evaluate(()=>document.fonts.ready);
    const mainCard=page.locator('section[aria-labelledby="model-profile-assistant_primary"]');
    const nightCard=page.locator('section[aria-labelledby="model-profile-nightly_processing"]');
    await expect(mainCard.getByLabel('温度',{exact:true})).toHaveValue('0.7');
    await expect(nightCard.getByText('夜间整理专用',{exact:true})).toBeVisible();
    await expect(nightCard.getByLabel('温度',{exact:true})).toHaveValue('');
    await nightCard.getByLabel('温度',{exact:true}).fill('0.2');
    await nightCard.getByRole('button',{name:'保存模型配置',exact:true}).click();
    await expect(nightCard.getByText('模型配置已保存。',{exact:true})).toBeVisible();
    assert.equal(saves[0].role,'nightly_processing');assert.equal(saves[0].body.temperature,.2);
    await expect(mainCard.getByLabel('温度',{exact:true})).toHaveValue('0.7');
    await mainCard.getByLabel('温度',{exact:true}).fill('0');
    await mainCard.getByRole('button',{name:'保存模型配置',exact:true}).click();
    await expect.poll(()=>saves.length).toBe(2);assert.equal(saves[1].body.temperature,0);
    await mainCard.getByLabel('温度',{exact:true}).fill('');
    await mainCard.getByRole('button',{name:'保存模型配置',exact:true}).click();
    await expect.poll(()=>saves.length).toBe(3);assert.equal(saves[2].body.temperature,null);
    await mainCard.getByLabel('温度',{exact:true}).fill('3');
    await mainCard.getByRole('button',{name:'保存模型配置',exact:true}).click();
    await expect(mainCard.getByRole('alert')).toContainText('温度必须在 0 到 2 之间');assert.equal(saves.length,3);
    await expect(page.locator('section[aria-labelledby="model-profile-embedding"]').getByLabel('温度',{exact:true})).toHaveCount(0);
    await expect(page.locator('section[aria-labelledby="model-profile-reranker"]').getByLabel('温度',{exact:true})).toHaveCount(0);
    await mainCard.getByRole('combobox',{name:'接入方式',exact:true}).selectOption('chatgpt_subscription');
    await expect(mainCard.getByLabel('温度',{exact:true})).toHaveCount(0);
    await mainCard.getByRole('combobox',{name:'接入方式',exact:true}).selectOption('openai_compatible');
    await expect(mainCard.getByLabel('温度',{exact:true})).toHaveValue('');
    await page.getByRole('button',{name:'关闭模型配置',exact:true}).click();
    await page.getByRole('button',{name:'打开设置'}).click();
    await expect(mainCard.getByLabel('温度',{exact:true})).toHaveValue('');
    await expect(nightCard.getByLabel('温度',{exact:true})).toHaveValue('0.2');
    const search=page.locator('#search-api-heading').locator('xpath=ancestor::section');
    const modes=search.getByLabel('搜索模式');
    await expect(modes).toHaveValue('deepseek');
    await modes.selectOption('alternative');
    await search.getByLabel('首选来源').selectOption('searxng');
    await search.locator('input[placeholder*="8080"]').fill('http://127.0.0.1:8080');
    await expect(search.getByLabel('DeepSeek 密钥')).toHaveCount(0);
    await page.route('**/api/daily/search-api', async route=>{
      const patch=route.request().postDataJSON();
      assert.equal(patch.api_key,undefined);
      if(patch.mode==='alternative'){
        assert.equal(patch.searxng_url,'http://127.0.0.1:8080');
        assert.equal(patch.source,'searxng');
      }else{
        assert.equal(patch.mode,'hybrid');assert.equal(patch.source,'tavily');
        assert.equal(patch.tavily_key,'synthetic-test');
      }
      return route.fulfill({json:{...patch,tavily_key:undefined,configured:true,can_fetch:patch.mode==='hybrid',
        credential_configured:true,base_url:'https://synthetic.invalid',tavily_configured:patch.mode==='hybrid'}});
    });
    await search.getByText('保存搜索 API').click();
    await expect(search.getByText('仅搜索',{exact:true})).toBeVisible();
    await modes.selectOption('hybrid');
    await search.getByLabel('首选来源').selectOption('tavily');
    await search.getByLabel('Tavily 密钥',{exact:true}).fill('synthetic-test');
    await search.getByText('保存搜索 API').click();
    await expect(search.getByText('搜索与正文',{exact:true})).toBeVisible();
    await expect(search.getByLabel('Tavily 密钥',{exact:true})).toHaveValue('');
    assert.ok(await search.evaluate(el=>el.scrollWidth<=el.clientWidth+1));
    if(out){fs.mkdirSync(out,{recursive:true});await page.setViewportSize({width:390,height:1350});await search.screenshot({path:path.join(out,'search-card.png')});await page.setViewportSize({width:390,height:844});}
    assert.deepEqual(errors,[]);
    await page.evaluate(()=>document.fonts.ready);
    assert.equal(await page.evaluate(()=>document.fonts.check('16px AevoraUISans','借承温')),true);
    if(out){fs.mkdirSync(out,{recursive:true});await nightCard.getByLabel('温度',{exact:true}).scrollIntoViewIfNeeded();
      await page.screenshot({path:path.join(out,'nightly-model-settings.png')});
      fs.writeFileSync(path.join(out,'model-settings-browser.json'),JSON.stringify({passed:true,checks:[
        'loaded_temperature','nightly_card','independent_save','zero_preserved','blank_clears','range_validation',
        'non_sampling_hidden','subscription_hidden','api_choice_restored','saved_values_reloaded','search_modes','searxng_search_only','hybrid_keys'],saves},null,2));}
    console.log('模型温度与夜间独立配置浏览器验收：13 项通过，无页面异常。');
  }finally{if(browser)await browser.close();await new Promise(resolve=>server.close(resolve));}
}
main().catch(error=>{console.error(error);process.exitCode=1;});
