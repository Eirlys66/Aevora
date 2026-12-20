// Deterministic synthetic HTTP fixture. Never contacts application services or models.
const http=require('node:http'),fs=require('node:fs'),path=require('node:path');
const iso='2026-12-12T00:00:00Z';
const markdown='### 合成项目记录\n\n'+('这是一段固定的合成长文，用于测量历史展示。'.repeat(20))+'\n\n|步骤|结果|\n|---|---|\n|读取|完成|\n\n```json\n{"ok":true,"items":[1,2,3]}\n```';
function createFixture(dist){
 const persona={id:'p',label:'合成测试人格',ai_persona:'',user_persona:'',status:'active',created_at:iso,updated_at:iso};
 const state={reads:[],approvals:[],fail:new Set(),hold:new Map(),held:[],distillCalls:0,distillResult:{status:'succeeded',message_count:20,remainder_messages:0},distillFailure:false,distillWait:0,delay:20,live:null,streams:new Set(),seq:0};
 const conversations=['long','short'].map(id=>({id,persona_id:'p',title:id==='long'?'长会话':'短会话',retain_count:40,distill_mode:'manual',created_at:iso,updated_at:iso}));
 const counts={long:2002,short:20},changes=new Map();
 const message=(cid,i)=>({id:cid+'-m'+i,conversation_id:cid,turn_id:cid+'-t'+Math.floor(i/2),role:i%2?'assistant':'user',content:i%2?markdown+'\n\n合成工具记录 '+i:'固定合成消息 '+i,created_at:iso,assets:[],...(i%20===1?{tool_call_count:1}:{}),...changes.get(cid+'-m'+i)});
 const status=()=>({mode:'manual',retain_count:40,effective_retain:40,auto_paused:false,pending_messages:20,undistilled_messages:20,triggered:false,latest_batch:null,context_capacity:{configured:false},...state.status});
 function json(res,value,code=200){if(res.destroyed)return;res.writeHead(code,{'Content-Type':'application/json','X-Fixture-Wait-Ms':String(state.delay)});res.end(JSON.stringify(value));}
 const server=http.createServer(async(req,res)=>{
  const url=new URL(req.url,'http://localhost'),ep=url.pathname;
  if(!ep.startsWith('/api/')){
   const file=path.resolve(dist,'.'+(ep==='/'?'/index.html':decodeURIComponent(ep)));
   if(!file.startsWith(dist+'/')||!fs.existsSync(file)||fs.statSync(file).isDirectory()){res.writeHead(404);res.end();return;}
   const mime={'.html':'text/html','.js':'text/javascript','.css':'text/css','.woff2':'font/woff2','.ttf':'font/ttf','.webp':'image/webp','.svg':'image/svg+xml'};
   res.setHeader('Content-Type',mime[path.extname(file)]||'application/octet-stream');fs.createReadStream(file).pipe(res);return;
  }
  const cid=ep.match(/\/conversations\/([^/]+)/)?.[1]||'long';
  state.reads.push({path:ep,query:url.search,method:req.method,at:Date.now()});
  if(ep.endsWith('/stream')){res.writeHead(200,{'Content-Type':'text/event-stream'});res.write(': connected\n\n');state.streams.add(res);req.on('close',()=>state.streams.delete(res));return;}
  let value={};
  if(ep==='/api/access')value={token_required:false};
  else if(ep==='/api/daily/home-cards')value={bindings:{soren:'p',astar:null}};
  else if(ep==='/api/daily/personas')value={personas:[persona]};
  else if(ep==='/api/daily/personas/p/conversations')value={conversations};
  else if(ep.endsWith('/home-card'))value={card:null};
  else if(ep.endsWith('/messages')){
   const total=counts[cid],limit=Number(url.searchParams.get('limit')||60);
   const index=key=>Number(url.searchParams.get(key)?.split('-m').at(-1));
   let start=Math.max(0,total-limit),end=total;
   if(url.searchParams.has('before')){end=index('before');start=Math.max(0,end-limit);}
   if(url.searchParams.has('after')){start=index('after')+1;end=Math.min(total,start+limit);}
   if(url.searchParams.has('around')){start=Math.max(0,index('around')-30);end=Math.min(total,start+limit);}
   value={messages:Array.from({length:end-start},(_,i)=>message(cid,i+start)),has_older:start>0,has_newer:end<total};
  }else if(ep.endsWith('/context-notice'))value={notice:null};
  else if(ep.endsWith('/distillations/latest'))value=status();
  else if(ep.endsWith('/distillations')&&req.method==='POST'){
   state.distillCalls++;await new Promise(r=>setTimeout(r,state.distillWait));
   if(state.distillFailure){json(res,{error:{code:'synthetic_failure',message:'合成整理调用失败，执行结果待核对'}},503);return;}
   value=state.distillResult;
  }else if(ep.endsWith('/tool-status'))value={approvals:structuredClone(state.approvals),pending_count:state.approvals.length,server_time:new Date().toISOString()};
  else if(ep.endsWith('/turns/current'))value={stream:state.live};
  else if(ep.endsWith('/status'))value=state.live;
  else if(ep.endsWith('/emotion-cards/unattached'))value={cards:[],count:0};
  else if(ep==='/api/starcore/counts')value={reply:{unread:0},action:{total:0},recovered:{total:0}};
  else if(ep.endsWith('/recall'))value={state:'empty',items:[]};
  else if(ep.endsWith('/tools'))value={state:'ready',items:[{name:'list_memories',status:'completed',content:'合成工具结果'}]};
  else if(ep.endsWith('/seen'))value={ok:true};
  else if(ep.endsWith('/events')){json(res,{error:{message:'不得请求完整事件历史'}},500);return;}
  const finish=()=>json(res,value,state.fail.has(ep)||state.fail.has(ep.split('/').at(-1))?503:200);
  if(state.hold.has(ep)||state.hold.has(ep.split('/').at(-1))){state.held.push(finish);return;}
  setTimeout(finish,state.delay);
 });
 const beginStream=()=>{state.seq=0;state.live={turn_id:'live',attempt_id:'attempt',conversation_id:'long',state:'generating',turn_status:'pending',seq:0,min_seq:0,display_mode:'streaming',stop_reason:null,segments:[],tools:[],retained:true,cancel_requested:false,user_message_id:'live-user',assistant_message_id:null,error:null};};
 const delta=text=>{for(const res of state.streams)res.write(`event: event\ndata: ${JSON.stringify({turn_id:'live',attempt_id:'attempt',seq:++state.seq,type:'text_delta',payload:{model_request_id:'r',phase:'generating',text}})}\n\n`);};
 return {server,state,counts,changes,beginStream,delta,status,async start(){await new Promise(r=>server.listen(0,'127.0.0.1',r));return 'http://127.0.0.1:'+server.address().port;},async close(){state.held.splice(0).forEach(r=>r());for(const res of state.streams)res.end();server.closeAllConnections();await new Promise(r=>server.close(r));}};
}
module.exports={createFixture};
