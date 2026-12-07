import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import vm from 'node:vm';
import test from 'node:test';
const source=readFileSync(new URL('../static/app.js',import.meta.url),'utf8');
const html=readFileSync(new URL('../static/index.html',import.meta.url),'utf8');
const between=(a,b)=>source.slice(source.indexOf(a),source.indexOf(b,source.indexOf(a)));
const completion=between('let archiveActionBusy =', '$("btn-restart").addEventListener');
const failedState={ready:true,job_id:'task',folder:'/temporary/source',engine:'fast',mode:'copy',
  archive_layout:'task_root_v2',archive_root:'/temporary/source/拾光归档-task',archive_owner:'',
  total_groups:3,finished_groups:3,applied_groups:0,unfinished_groups:0,winner_count:0,loser_count:3};
const resultResponses={
 '/api/winners':{winners:[]},'/api/auto_rejected':{items:[]},'/api/skipped':{skipped:[]},
};
function harness(options={}) {
 const nodes=new Map(),views=[],statuses=[],review=[],requests=[],toasts=[];
 const node=id=>{if(!nodes.has(id))nodes.set(id,{dataset:{},textContent:'',innerHTML:'',style:{},disabled:false,
   classList:{toggle(){},remove(){},add(){}},replaceChildren(){this.textContent='';},addEventListener(event,fn){this[event]=fn;}});return nodes.get(id);};
 const document=options.document || {body:{dataset:{}}};
 const ctx=vm.createContext({$:node,lastSession:failedState,lastJobs:[{job_id:'task',folder:failedState.folder}],
   document,showView:view=>{document.body.dataset.view=view;views.push(view);},setStatus:(...args)=>statuses.push(args),
   openTaskPanel(){},enterAiReview:async s=>review.push(s),enterArena:async()=>views.push('arena'),
   fetchJSON:async url=>{requests.push(url);return url.startsWith('/api/status')?failedState:resultResponses[url];},
   basename:p=>p.split('/').pop(),toast:s=>toasts.push(s),sleep:async()=>{},...options,
   TaskSwitch:{owner:()=> 'task',generation:()=>1,blocked:()=>false,scope:url=>({url,validate(){}}),...options.TaskSwitch}});
 vm.runInContext(between('async function readTaskEntry(', 'async function enterArena(') + completion,ctx);
 return {ctx,node,views,statuses,review,requests,toasts};
}

test('real failure shape: three finished, zero applied, empty owner/receipts must not enter done',async()=>{
 const h=harness();await h.ctx.enterDone(failedState);
 assert.deepEqual(h.views,['archive-error']);assert.match(h.node('archive-error-message').textContent,/归档结果尚未全部确认/);
 assert.equal(h.statuses.at(-1)[0],'归档未完成，可重新检查');assert.equal(h.node('path-win').textContent,'');
 assert.equal(h.requests.length,0);assert.equal(h.node('archive-error-recheck').dataset.job,'task');
 assert.equal(h.node('archive-error-title').textContent,'归档没有全部完成');
 assert.equal(h.node('archive-error-operation').textContent,'复制到 /temporary/source/拾光归档-task');
 assert.equal(h.node('archive-error-complete').textContent,'0 / 3 组');
 assert.equal(h.node('archive-error-incomplete').textContent,'3 组');
});

for(const mode of ['copy','move'])test(`${mode} completion requires explicit applied state, not an output path`,async()=>{
 const h=harness();await h.ctx.enterDone({...failedState,mode,applied_groups:undefined,archive_owner:'present'});
 assert.deepEqual(h.views,['archive-error']);assert.equal(h.statuses.some(([s])=>s.startsWith('完成')),false);
 assert.equal(h.node('archive-error-complete').textContent,'待核对');
 assert.equal(h.node('archive-error-incomplete').textContent,'待核对');
});

test('all applied completed copy reaches the normal completion view',async()=>{
 const h=harness();await h.ctx.enterDone({...failedState,applied_groups:3});
 assert.deepEqual(h.views,['done']);assert.equal(h.statuses.at(-1)[1],'done');
 assert.deepEqual(h.requests,Object.keys(resultResponses));
 assert.match(h.node('done-sub').textContent,/已复制到 \/temporary\/source\/拾光归档-task/);
 assert.equal(h.node('skipped-count').textContent,'0 张');
});

test('completion keeps failure details readable after a temporary task lock',async()=>{
 let skippedReads=0;
 const h=harness({fetchJSON:async url=>{
  if(url==='/api/skipped' && ++skippedReads===1) throw Object.assign(new Error('任务正忙'),{code:'TASK_BUSY'});
  return resultResponses[url];
 }});
 await h.ctx.enterDone({...failedState,applied_groups:3});
 assert.equal(skippedReads,2);
 assert.equal(h.node('skipped-count').textContent,'0 张');
});

for(const override of [{mode:'rate'}, {dry_run:true}])test(`rate/dry-run semantics preserved ${JSON.stringify(override)}`,async()=>{
 const h=harness();await h.ctx.enterDone({...failedState,...override});assert.deepEqual(h.views,['done']);
});

test('unaccepted AI photos go to the existing review flow without requiring their archive',async()=>{
 const h=harness();await h.ctx.enterDone({...failedState,tycoon_ai:true,ai_pending_groups:2});
 assert.deepEqual(h.views,[]);assert.equal(h.review.length,1);assert.equal(h.review[0].ai_pending_groups,2);
});

test('incomplete error page recheck is read-only and stays incomplete until applied catches up',async()=>{
 let applied=0;
 const h=harness({fetchJSON:async(url,opts)=>{
  assert.equal(opts?.method,undefined);h.requests.push(url);
  return url.startsWith('/api/status')?{...failedState,applied_groups:applied}:resultResponses[url];
 }});
 await h.ctx.enterDone(failedState);await h.node('archive-error-recheck').click();
 assert.deepEqual(h.views,['archive-error','archive-error']);assert.equal(h.node('archive-error-recheck').disabled,false);
 applied=3;await h.node('archive-error-recheck').click();assert.equal(h.views.at(-1),'done');
 assert.deepEqual(h.requests,['/api/status?job_id=task','/api/status?job_id=task',...Object.keys(resultResponses)]);
});

test('HTTP409 ARCHIVE_INCOMPLETE displays reason/pending shape and never renders done',async()=>{
 const h=harness({AbortController,URLSearchParams,fetch:async()=>({ok:false,status:409,text:async()=>JSON.stringify({
   job_id:'task',code:'ARCHIVE_INCOMPLETE',error:'归档未完成：目标目录归属失效',done:false,pending_groups:[0,1,2]})})});
 vm.runInContext(between('async function fetchJSON(', 'function fmtElapsed('),h.ctx);
 await assert.rejects(h.ctx.fetchJSON('/api/group?job_id=task'),e=>e.code==='ARCHIVE_INCOMPLETE' && e.data.done===false && e.data.pending_groups.length===3);
 assert.deepEqual(h.views,['archive-error']);assert.match(h.node('archive-error-message').textContent,/归属失效/);
});

for(const asynchronous of [false,true])test(`prescreen ${asynchronous?'async':'sync'} cannot complete 3 finished/0 applied`,async()=>{
 const h=harness({TaskParts:{activeId:()=> 'task',isProject:()=>false},
  document:{body:{dataset:{view:'prescreen'},scrollTop:0},documentElement:{scrollTop:0},querySelectorAll:()=>[]},
  window:{scrollTo(){}},requestAnimationFrame:fn=>fn(),sleep:async()=>{},
  enterPreview:async()=>h.ctx.enterDone(failedState),
  fetchJSON:async url=>url==='/api/confirm_prescreen'?{async:asynchronous,all_paths:[]}
    :url.startsWith('/api/grouping_progress')?{status:'done',groups:[],multi:0}:failedState});
 vm.runInContext(between('async function confirmPrescreenAndContinue()', '$("btn-prescreen-continue").addEventListener'),h.ctx);
 await h.ctx.confirmPrescreenAndContinue();assert.deepEqual(h.views,['archive-error']);
});

test('redacted grouping error is classified by the saved task archive failure and exposes retry',async()=>{
 const h=harness({TaskParts:{activeId:()=> 'task',isProject:()=>false},
  document:{body:{dataset:{view:'prescreen'},scrollTop:0},documentElement:{scrollTop:0},querySelectorAll:()=>[]},
  window:{scrollTo(){}},requestAnimationFrame:fn=>fn(),sleep:async()=>{},
  fetchJSON:async(url,opts)=>{
    if(url==='/api/confirm_prescreen')return {async:true,all_paths:[]};
    if(url.startsWith('/api/status')){assert.equal(url,'/api/status?job_id=task');return failedState;}
    if(url.startsWith('/api/group?')){
      assert.equal(url,'/api/group?job_id=task');assert.equal(opts.handleArchiveError,false);
      throw Object.assign(new Error('归档未完成，请检查目标目录后重试'),{status:409,code:'ARCHIVE_INCOMPLETE',
        data:{job_id:'task',done:false,pending_groups:[0,1,2]}});
    }
    return {status:'error',groups:[],error:'操作暂未成功，请检查设置后重试。'};
  },
  lastSession:{...failedState,total_groups:0,finished_groups:0}});
 vm.runInContext(between('async function confirmPrescreenAndContinue()', '$("btn-prescreen-continue").addEventListener'),h.ctx);
 await h.ctx.confirmPrescreenAndContinue();assert.deepEqual(h.views,['archive-error']);
 assert.match(h.node('archive-error-message').textContent,/归档未完成，请检查目标目录后重试/);
 assert.equal(h.node('archive-error-retry').hidden,false);
 assert.equal(h.statuses.some(([label])=>label.startsWith('完成')),false);
});

test('archive error has actual navigation and retry-check controls in HTML',()=>{
 for(const id of ['view-archive-error','archive-error-message','archive-error-retry','archive-error-recheck','archive-error-tasks'])assert.ok(html.includes(`id="${id}"`));
 assert.match(source,/"done", "archive-error"/);
});

for(const engine of ['fast','expert'])for(const mode of ['copy','move'])test(`${engine}/${mode} exposes retry for an existing decided unapplied group`,()=>{
 const h=harness();h.ctx.showArchiveIncomplete({...failedState,engine,mode});
 assert.equal(h.node('archive-error-retry').hidden,false);
 assert.equal(h.node('archive-error-retry').dataset.job,'task');
});

for(const override of [{tycoon_ai:true},{engine:'tycoon'},{mode:'rate'},{dry_run:true},{total_groups:0},
 {finished_groups:0},{applied_groups:undefined},{applied_groups:3},{ready:false}])test(`retry excludes unsafe/nonexisting cases ${JSON.stringify(override)}`,async()=>{
 const h=harness();h.ctx.showArchiveIncomplete({...failedState,...override});
 assert.equal(h.node('archive-error-retry').hidden,true);
 await h.node('archive-error-retry').click();assert.equal(h.requests.length,0);
});

const deferred=()=>{let resolve,reject;const promise=new Promise((a,b)=>{resolve=a;reject=b;});return {promise,resolve,reject};};
test('retry preflights bound task, posts once with explicit ID, blocks repeat/recheck, then requires applied status',async()=>{
 const post=deferred();let applied=0;
 const h=harness({fetchJSON:async(url,opts={})=>{
  h.requests.push({url,opts});
  if(url==='/api/confirm_prescreen'){await post.promise;applied=3;return {ok:true,async:false};}
  return url.startsWith('/api/status')?{...failedState,applied_groups:applied}:resultResponses[url];
 }});
 h.ctx.showArchiveIncomplete(failedState);const first=h.node('archive-error-retry').click();
 await Promise.resolve();await h.node('archive-error-retry').click();await h.node('archive-error-recheck').click();
 assert.equal(h.node('archive-error-retry').disabled,true);assert.equal(h.node('archive-error-recheck').disabled,true);
 assert.equal(h.requests.filter(r=>r.opts.method==='POST').length,1);
 const request=h.requests.find(r=>r.opts.method==='POST');assert.equal(request.url,'/api/confirm_prescreen');
 assert.equal(request.opts.headers['X-Task-ID'],'task');assert.equal(request.opts.body,undefined);
 assert.equal(h.requests[0].url,'/api/status?job_id=task');
 post.resolve();await first;assert.equal(h.views.at(-1),'done');assert.equal(h.node('archive-error-retry').disabled,false);
 assert.ok(h.requests.every(r=>!r.url.includes('/start')&&!r.url.includes('/ai_review/')));
});

for(const failure of [Object.assign(new Error('归档未完成：原目录无法写入'),{code:'ARCHIVE_INCOMPLETE'}),
 Object.assign(new Error('请求超时，服务尚未及时响应'),{code:'REQUEST_TIMEOUT'})])test(`retry ${failure.code} preserves error in place, no automatic repost`,async()=>{
 const h=harness({fetchJSON:async(url,opts={})=>{h.requests.push({url,opts});if(opts.method==='POST')throw failure;return failedState;}});
 h.ctx.showArchiveIncomplete(failedState);await h.node('archive-error-retry').click();
 assert.equal(h.views.at(-1),'archive-error');assert.equal(h.node('archive-error-message').textContent,failure.message);
 assert.equal(h.requests.filter(r=>r.opts.method==='POST').length,1);assert.equal(h.node('archive-error-retry').disabled,false);
 assert.equal(h.views.includes('done'),false);
});

for(const override of [{total_groups:0,finished_groups:0},{tycoon_ai:true},{mode:'rate'},{job_id:'other'}])test(`fresh preflight prevents unsafe confirm ${JSON.stringify(override)}`,async()=>{
 const h=harness({fetchJSON:async(url,opts={})=>{h.requests.push({url,opts});return {...failedState,...override};}});
 h.ctx.showArchiveIncomplete(failedState);await h.node('archive-error-retry').click();
 assert.equal(h.requests.some(r=>r.opts.method==='POST'),false);
});

for(const phase of ['preflight','post'])test(`switch away during ${phase} stops old retry/results`,async()=>{
 let generation=1,owner='task';const wait=deferred();
 const h=harness({TaskSwitch:{owner:()=>owner,generation:()=>generation},fetchJSON:async(url,opts={})=>{
  h.requests.push({url,opts});if((phase==='preflight'&&url.startsWith('/api/status'))||opts.method==='POST')return wait.promise;
  return failedState;
 }});
 h.ctx.showArchiveIncomplete(failedState);const pending=h.node('archive-error-retry').click();await new Promise(setImmediate);
 generation++;owner='new-task';const before=h.views.length;
 wait.resolve(phase==='preflight'?failedState:{ok:true,async:false});await pending;
 assert.equal(h.views.length,before);assert.equal(h.requests.filter(r=>r.opts.method==='POST').length,phase==='post'?1:0);
});

test('unknown switch blocks retry before any request',async()=>{
 const h=harness({TaskSwitch:{owner:()=> 'task',generation:()=>1,blocked:()=>true}});
 h.ctx.showArchiveIncomplete(failedState);await h.node('archive-error-retry').click();
 assert.equal(h.node('archive-error-retry').disabled,true);assert.equal(h.requests.length,0);
});

for(const result of [{ok:true,async:true},{ok:false,async:false}])test(`nonfinal confirm response cannot claim success ${JSON.stringify(result)}`,async()=>{
 const h=harness({fetchJSON:async(url,opts={})=>opts.method==='POST'?result:failedState});
 h.ctx.showArchiveIncomplete(failedState);await h.node('archive-error-retry').click();
 assert.equal(h.views.at(-1),'archive-error');assert.match(h.node('archive-error-message').textContent,/尚未确认/);
});

test('HTTP success alone cannot override still-unapplied state',async()=>{
 const h=harness({fetchJSON:async(url,opts={})=>opts.method==='POST'?{ok:true,async:false}:failedState});
 h.ctx.showArchiveIncomplete(failedState);await h.node('archive-error-retry').click();assert.equal(h.views.at(-1),'archive-error');
 assert.equal(h.views.includes('done'),false);
});

test('retry uses real fetchJSON parsing/header path for backend ARCHIVE_INCOMPLETE response',async()=>{
 const calls=[];
 const h=harness({AbortController,URLSearchParams,setTimeout,clearTimeout,fetch:async(url,opts)=>{
  calls.push({url,opts});const post=opts.method==='POST';
  return {ok:!post,status:post?409:200,text:async()=>JSON.stringify(post
   ?{job_id:'task',code:'ARCHIVE_INCOMPLETE',error:'归档未完成：共享目录暂不可用',done:false,pending_groups:[0,1,2]}
   :failedState)};
 }});
 vm.runInContext(between('async function fetchJSON(', 'function fmtElapsed('),h.ctx);
 h.ctx.showArchiveIncomplete(failedState);await h.node('archive-error-retry').click();
 assert.equal(calls.length,2);assert.equal(calls[0].url,'/api/status?job_id=task');
 assert.equal(calls[1].url,'/api/confirm_prescreen');assert.equal(calls[1].opts.headers['X-Task-ID'],'task');
 assert.equal(h.views.at(-1),'archive-error');assert.match(h.node('archive-error-message').textContent,/共享目录暂不可用/);
 assert.equal(h.views.includes('done'),false);assert.equal(h.node('archive-error-retry').disabled,false);
});

function groupingErrorHarness(options={}) {
 const h=harness({TaskParts:{activeId:()=> 'task',isProject:()=>false},
  document:{body:{dataset:{view:'prescreen'},scrollTop:0},documentElement:{scrollTop:0},querySelectorAll:()=>[]},
  window:{scrollTo(){}},requestAnimationFrame:fn=>fn(),sleep:async()=>{},...options});
 vm.runInContext(between('async function confirmPrescreenAndContinue()', '$("btn-prescreen-continue").addEventListener'),h.ctx);
 return h;
}
const archiveFailure={job_id:'task',error:'归档未完成，任务记录已保留，请检查目标目录后重试',
 code:'ARCHIVE_INCOMPLETE',done:false,pending_groups:[0,1,2]};

for(const probe of [{done:false,group:{id:1}},{done:true},
 {status:500,code:'HTTP_500',done:false,pending_groups:[0]},
 {status:409,code:'ARCHIVE_INCOMPLETE',done:true,pending_groups:[0]},
 {status:409,code:'ARCHIVE_INCOMPLETE',done:false,pending_groups:[]},
 {status:409,code:'ARCHIVE_INCOMPLETE',done:false,pending_groups:'0'},
 {status:409,code:'OTHER_ERROR',done:false,pending_groups:[0]},
 {status:409,code:'ARCHIVE_INCOMPLETE',done:false,pending_groups:[0],job_id:'other'}])test(`ordinary/malformed grouping failure cannot become archive failure ${JSON.stringify(probe)}`,async()=>{
 const h=groupingErrorHarness({fetchJSON:async(url)=>{
  h.requests.push(url);
  if(url==='/api/confirm_prescreen')return {async:true,all_paths:[]};
  if(url.startsWith('/api/grouping_progress'))return {status:'error',groups:[],error:'归档未完成只是普通错误文本，不是执行证明'};
  if(url.startsWith('/api/group?')){
   if(probe.status)throw Object.assign(new Error('普通分组故障'),{status:probe.status,code:probe.code,data:{job_id:'task',...probe}});
   return probe;
  }
  throw new Error('unexpected status fetch');
 }});
 await h.ctx.confirmPrescreenAndContinue();assert.equal(h.views.length,0);
 assert.equal(h.statuses.at(-1)[0],'分组未完成，可重试');assert.match(h.toasts.at(-1),/^分组失败：/);
 assert.equal(h.requests.filter(url=>url.startsWith('/api/status')).length,0);
});

test('probe transport failure keeps genuine grouping error, not stale lastSession archive counts',async()=>{
 const h=groupingErrorHarness({fetchJSON:async(url)=>{
  if(url==='/api/confirm_prescreen')return {async:true,all_paths:[]};
  if(url.startsWith('/api/grouping_progress'))return {status:'error',groups:[],error:'相似度分析失败'};
  throw Object.assign(new Error('请求超时'),{code:'REQUEST_TIMEOUT'});
 }});
 await h.ctx.confirmPrescreenAndContinue();assert.equal(h.views.length,0);
 assert.equal(h.toasts.at(-1),'分组失败：相似度分析失败');
});

for(const phase of ['probe','status'])test(`async classification cannot paint another task after switching during ${phase}`,async()=>{
 const wait=deferred();let generation=1,owner='task';
 const h=groupingErrorHarness({TaskSwitch:{generation:()=>generation,owner:()=>owner},fetchJSON:async(url)=>{
  h.requests.push(url);
  if(url==='/api/confirm_prescreen')return {async:true,all_paths:[]};
  if(url.startsWith('/api/grouping_progress'))return {status:'error',groups:[],error:'操作暂未成功，请检查设置后重试。'};
  if(url.startsWith('/api/group?')){
   if(phase==='probe')await wait.promise;
   throw Object.assign(new Error(archiveFailure.error),{status:409,code:archiveFailure.code,data:archiveFailure});
  }
  await wait.promise;return failedState;
 }});
 const pending=h.ctx.confirmPrescreenAndContinue();await new Promise(setImmediate);
 generation++;owner='other';wait.resolve();await pending;
 assert.equal(h.views.length,0);assert.equal(h.toasts.length,0);
 if(phase==='probe')assert.equal(h.requests.some(url=>url.startsWith('/api/status')),false);
});

for(const statusFails of [false,true])test(`real fetchJSON structured probe defers rendering until classification; status failure=${statusFails}`,async()=>{
 const calls=[];
 const h=groupingErrorHarness({AbortController,URLSearchParams,setTimeout,clearTimeout,
  lastSession:{...failedState,total_groups:0,finished_groups:0},
  fetch:async(url,opts)=>{
   calls.push({url,opts});assert.equal('handleArchiveError' in opts,false);
   let data,code=200;
   if(url==='/api/confirm_prescreen')data={async:true,all_paths:[]};
   else if(url.startsWith('/api/grouping_progress'))data={job_id:'task',status:'error',groups:[],error:'操作暂未成功，请检查设置后重试。'};
   else if(url.startsWith('/api/group?')){code=409;data=archiveFailure;}
   else {assert.equal(h.views.length,0);code=statusFails?503:200;data=statusFails?{error:'状态暂不可用'}:failedState;}
   return {ok:code===200,status:code,text:async()=>JSON.stringify(data)};
  }});
 vm.runInContext(between('async function fetchJSON(', 'function fmtElapsed('),h.ctx);
 await h.ctx.confirmPrescreenAndContinue();assert.deepEqual(h.views,['archive-error']);
 assert.equal(h.node('archive-error-retry').hidden,statusFails);
 assert.equal(calls.filter(c=>c.opts.method==='POST').length,1);
 assert.equal(calls.find(c=>c.url.startsWith('/api/group?')).url,'/api/group?job_id=task');
 assert.match(h.node('archive-error-message').textContent,/归档未完成/);
});

test('genuine similarity grouping error with no persisted archive failure keeps grouping retry meaning',async()=>{
 const h=groupingErrorHarness({fetchJSON:async(url)=>{
  h.requests.push(url);
  if(url==='/api/confirm_prescreen')return {async:true,all_paths:[]};
  if(url.startsWith('/api/grouping_progress'))return {status:'error',groups:[],error:'相似度分析失败'};
  assert.equal(url,'/api/group?job_id=task');return {job_id:'task',done:false,group:{id:0}};
 }});
 await h.ctx.confirmPrescreenAndContinue();assert.equal(h.views.length,0);
 assert.equal(h.statuses.at(-1)[0],'分组未完成，可重试');assert.equal(h.toasts.at(-1),'分组失败：相似度分析失败');
 assert.equal(h.requests.some(url=>url.startsWith('/api/status')),false);
});
