// Synthetic, isolated real-DOM checks; never loads app bootstrap or a production API.
import assert from 'node:assert/strict';
import {readFileSync, writeFileSync, mkdirSync} from 'node:fs';
import {createServer} from 'node:http';
import {execFile} from 'node:child_process';
import {promisify} from 'node:util';
import {resolve} from 'node:path';
const exec = promisify(execFile);
const root = resolve(import.meta.dirname, '..');
const evidence = process.env.FRONTEND_EVIDENCE_DIR || resolve(root, '../work/archive-progress-2308-20261110/frontend');
mkdirSync(evidence, {recursive:true});
const read = path => readFileSync(resolve(root, path), 'utf8');
const app = read('static/app.js'), html = read('static/index.html');
const between = (source, start, end) => source.slice(source.indexOf(start), source.indexOf(end, source.indexOf(start)));
const markup = '<main id="stage" tabindex="-1">' + between(html, '<div id="ai-busy"', '<!-- ============ 整理分组过渡') +
  between(html, '<section id="view-ai-review"', '    <div class="rv" id="review-layout">').replace('id="view-ai-review" hidden', 'id="view-ai-review" class="active"') +
  '<div class="rv" id="review-layout"><div id="rv-grid"><div id="synthetic-photos" style="min-height:100vh;display:flex;align-items:flex-end"><span id="synthetic-last-photo">合成最后一张照片</span></div></div></div></div></section>' +
  '<select id="file-check-mode" hidden><option value="content">内容检查</option><option value="filename">文件名检查</option></select><p id="file-check-mode-status" hidden></p></main>' +
  between(html, '<div id="layer">', '<div id="toasts"');
const fixture = `<!doctype html><html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>合成归档进度测试</title><link rel="stylesheet" href="/legacy.css"><link rel="stylesheet" href="/lumesift-ui.css"><body data-view="ai-review">${markup}<div id="task-fab" class="task-fab"><button class="task-fab-btn"><span id="task-fab-text">任务</span><span id="task-fab-count"></span></button></div><script>
let aiReviewData, lastSession=null, aiAcceptBusy = false, aiReviewMode = 'copy', drawerSummary={};
const $ = id => document.getElementById(id);
let notes=[], toastAction, renders=[], statuses=[], done=[], failures=[], refreshes=0;
const renderAiReview = data => { aiReviewData=data; renders.push(data); ArchiveOperation.sync(); };
const updateAiReviewActions = () => {
  const pending = !!globalThis.ArchiveOperation?.blocked(aiReviewData?.job_id);
  $('btn-ai-apply').disabled = !pending && (aiAcceptBusy || !!globalThis.AcceptOperation?.blocked(aiReviewData?.job_id));
};
const toast = (text, action) => { notes.push(text); toastAction = action; };
const persistUiPreferences=()=>{window.savedMode=$('file-check-mode').value;};
const setStatus = (...args) => statuses.push(args);
const enterDone = data => done.push(data);
const refreshTasks = () => refreshes++;
const photoOperationUndoAction = () => undefined;
const showArchiveIncomplete = (_, error) => failures.push(error);
const showView = () => {};
const archiveDescription = () => '合成目标';
let confirmDialog = async () => true;
const writeRatingsV2 = () => { throw Error('unexpected rating write'); };
const aiReviewCounts = () => ({complete:true,pendingConfirm:0,flagged:0,skippedGroups:0,pendingApply:1,pendingApplyPhotos:2});
${between(app, 'const TASK_RUNNING =', 'let tasksPollHandle =')}
${between(app, 'function taskDisplayJobs(', 'const TASK_BADGE =')}
${between(app, 'function taskIsRunning(', 'function taskHasApiError(')}
${between(app, 'function renderTaskFab(', 'let workspaceTaskFolder =')}
${between(app, 'async function fetchJSON(', 'function fmtElapsed(')}
${between(app, 'function setAiBusy(', 'function aiScoreNeedsReview(')}
${between(app, 'async function applyAiDecisions(', '$("btn-ai-accept").addEventListener')}
${between(app, 'async function finishArchiveOperation(', 'globalThis.AcceptOperation?.configure(')}
</script><script src="/task-switch.js"></script><script src="/archive-operation.js"></script><script src="/accept-operation.js"></script><script src="/operation-check.js"></script><script src="/operation-menu.js"></script><script>
AcceptOperation.configure({getData:()=>aiReviewData,render:renderAiReview,update:updateAiReviewActions,busy:setAiBusy,toast});
${between(app, 'globalThis.ArchiveOperation?.configure(', 'function reviewFileOperationSummary(')}
OperationMenu.configure({
  getData:() => aiReviewData, busy:() => aiAcceptBusy, active:() => !!aiReviewData,
  defaultMode:() => aiReviewMode, merged:() => false,
  summary:() => ({ready:1,pending:0,written:0,failed:0,kept:0,blocked:0,...drawerSummary}),
  destination:(_, root) => root, output:(_, root) => root, confirmMove:() => confirmDialog(),
  render:renderAiReview, execute:mode => applyAiDecisions(mode !== 'rate', true), toast,
  savePreferences:persistUiPreferences
});
$('btn-ai-apply').addEventListener('click', OperationMenu.open);
</script></body></html>`;
writeFileSync(resolve(evidence, 'fixture.html'), fixture);
const server = createServer((req, res) => {
  const paths = {'/':'fixture.html','/legacy.css':'static/legacy.css','/lumesift-ui.css':'static/lumesift-ui.css','/task-switch.js':'static/task-switch.js','/archive-operation.js':'static/archive-operation.js','/accept-operation.js':'static/accept-operation.js','/operation-check.js':'static/operation-check.js','/operation-menu.js':'static/operation-menu.js'};
  const pathname = new URL(req.url, 'http://localhost').pathname;
  const path = paths[pathname] || (/^\/(?:vendor\/driverjs-1\.14\.0\/)?[\w.-]+\.css$/.test(pathname) ? 'static' + pathname : null);
  if (!path) {res.writeHead(404).end();return;}
  res.setHeader('Content-Type', pathname.endsWith('.js')?'application/javascript':pathname.endsWith('.css')?'text/css':'text/html');
  res.end(path === 'fixture.html' ? fixture : read(path));
});
await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
const session = `archive-2308-frontend-${process.pid}`;
const browser = async (...args) => {
  const result = await exec('agent-browser', ['--session',session,...args], {maxBuffer:1024*1024});
  return result.stdout;
};
const evaluate = async code => {
  const child = execFile('agent-browser', ['--session',session,'eval','--stdin'], {maxBuffer:1024*1024});
  child.stdin.end(code);
  return new Promise((resolve,reject) => {
    let stdout='',stderr='';
    child.stdout.on('data', chunk=>stdout+=chunk);
    child.stderr.on('data', chunk=>stderr+=chunk);
    child.on('error',reject);
    child.on('exit', code=>code ? reject(Error(stderr || stdout)) : resolve(stdout));
  });
};
try {
  await browser('open', `http://127.0.0.1:${server.address().port}/`);
  const result = await evaluate(`(async()=>{
    const check = (ok, message) => {if(!ok)throw Error(message);};
    const cases=[];
    const realSetTimeout = window.setTimeout, realClearTimeout = window.clearTimeout;
    const realFetch=window.fetch, realLocks=navigator.locks;
    let clock=0, next=0, timers=new Map(), calls=[], response, pending=0, maxPending=0;
    window.setTimeout=(fn,ms)=>{const id=++next;timers.set(id,{fn,at:clock+ms});return id;};
    window.clearTimeout=id=>timers.delete(id);
    const flush=async()=>{for(let i=0;i<35;i++)await Promise.resolve();};
    const tick=async(ms=1000)=>{
      const target=clock+ms;
      for(let n=0;n<100;n++){
        await flush();
        const item=[...timers].filter(([,t])=>t.at<=target).sort((a,b)=>a[1].at-b[1].at)[0];
        if(!item)break;
        clock=item[1].at;timers.delete(item[0]);item[1].fn();
      }
      clock=target;await flush();
    };
    Object.defineProperty(navigator,'locks',{configurable:true,value:{request:async(_,cb)=>cb()}});
    window.fetch=async(url,options={})=>{
      const call={url,options,at:clock};calls.push(call);
      if(url.includes('/apply/status')){pending++;maxPending=Math.max(maxPending,pending);}
      try{return await response(url,options);}finally{if(url.includes('/apply/status'))pending--;}
    };
    const reply=(data,status=200)=>({ok:status<400,status,text:async()=>JSON.stringify(data)});
    const operation=()=>JSON.parse(localStorage.getItem('pic_selecter.archive_operation.v1.synthetic-A'));
    const state=(extra={})=>({job_id:'synthetic-A',operation_id:operation()?.operation_id,status:'running',stage:'archiving',total:2,completed:0,failed_count:0,skipped:0,elapsed_ms:0,...extra});
    const result={ok:true,failed:[],applied_groups:1,pending_groups:[]};
    const review={job_id:'synthetic-A',edition:'2.3',mode:'copy',pipeline_version:'v2',groups:[],photo_items:[]};
    const reset=async(mode='copy',pipeline=true)=>{
      OperationMenu.close(false);ArchiveOperation.leave();localStorage.clear();timers.clear();clock=0;calls=[];notes=[];toastAction=null;renders=[];statuses=[];done=[];failures=[];pending=0;maxPending=0;delete window.savedMode;
      aiReviewData={...review,mode,pipeline_version:pipeline?'v2':undefined,edition:pipeline?'2.3':undefined};aiReviewMode=mode;drawerSummary={};
      TaskSwitch.started('synthetic-A');ArchiveOperation.sync();
      response=async(url,options)=>url.includes('/apply')?reply(state()):url.startsWith('/api/ai_review')?reply({...aiReviewData}):reply({job_id:'synthetic-A'});
      await flush();
    };
    const test=async(name,fn)=>{
      let deadline;
      try {
        await Promise.race([
          (async()=>{await reset();await fn();})(),
          new Promise((_,reject)=>deadline=realSetTimeout(()=>reject(Error('Timed out')),2500))
        ]);
        cases.push(name);
      } catch(error) { throw Error(name+': '+error.message); }
      finally { realClearTimeout(deadline); }
    };
    const start=async()=>{$('btn-ai-apply').click();const p=applyAiDecisions(true);await flush();return {p};};
    const visible=id=>($(id)?.getClientRects().length ?? 0)>0;
    const posts=()=>calls.filter(c=>c.options.method==='POST');
    const gets=()=>calls.filter(c=>c.url.includes('/apply/status'));
    await test('default rate drawer mounts just its controls, with native details',async()=>{
      await reset('move');
      $('btn-ai-apply').click();
      const drawer=$('ai-operation-menu'), chooseMode=mode=>drawer.querySelector('[data-ui-act="op-mode"][data-value="'+mode+'"]').click();
      check(drawer.querySelector('[data-value="rate"]').getAttribute('aria-pressed')==='true','unsafe default mode');
      const conditional=['op-active','op-stop','op-check','op-pending','op-offline','ai-operation-destination','op-last'];
      check(conditional.every(id=>!$(id)),'irrelevant branch still mounted in default drawer');
      const details=$('ai-archive-operation-details'), summary=details.querySelector('summary');
      summary.click();
      check(details.open && !summary.hasAttribute('data-ui-act'),'native details failed or added a duplicate audit action');
      chooseMode('copy');
      check(visible('ai-operation-destination'),'copy destination not mounted');
      chooseMode('move');
      check(visible('ai-operation-destination'),'move destination not mounted');
      $('btn-ai-operation-folder').focus();
      chooseMode('rate');
      check(!$('ai-operation-destination') && document.activeElement===drawer.querySelector('.dlg-h button'),'unmounted destination left focus outside dialog');
      check(posts().length===0,'draft choices wrote file settings');
    });
    await test('exception branches mount from the current task and detach when resolved',async()=>{
      drawerSummary={pending:2,offline:'/synthetic/source'};
      aiReviewData.last_operation={kind:'copy'};
      $('btn-ai-apply').click();
      check(['op-pending','op-offline','op-last'].every(visible),'missing actual warning or recovery choice');
      check($('op-pending-count').textContent==='2' && $('op-offline-path').textContent==='/synthetic/source','warning detail mismatch');
      const offline=$('op-offline');
      drawerSummary={};
      aiReviewData.last_operation={kind:'accept'};
      OperationMenu.sync();
      check(['op-pending','op-offline','op-last'].every(id=>!$(id)),'resolved branches remain mounted');
      drawerSummary={offline:'/synthetic/source-two'};
      OperationMenu.sync();
      check($('op-offline')===offline && $('op-offline-path').textContent==='/synthetic/source-two','offline branch was replaced or stale');
    });
    await test('accepted snapshot and released wait show the saved latest action in the real footer',async()=>{
      let operationId;
      response=async(url,opts)=>{
        if(url.includes('/scores/accept')){
          operationId=JSON.parse(opts.body).operation_id;
          return reply({job_id:'synthetic-A',operation_id:operationId,status:'completed',stage:'completed',result:{accepted:['one'],unchanged:[],skipped:[]}});
        }
        return reply({...review,last_operation:{operation_id:operationId,kind:'accept',can_undo:true}});
      };
      const p=AcceptOperation.start();await tick();await p;
      check(!AcceptOperation.blocked('synthetic-A'),'accept wait not released');
      check($('ai-accept-operation').hidden,'accept warning remains');
      check($('ai-archive-operation-title').textContent==='最近一次接受建议','accept footer not resynchronized');
      check($('ai-archive-operation-text').textContent==='操作记录已保存','saved receipt missing');
      check(posts().length===1,'accept was submitted twice');
    });
    await test('stop subsequent photos uses exact IDs and waits for actual safe completion',async()=>{
      let cancelReply, stopped=false;
      response=async(url,opts)=>{
        if(url==='/api/cancel_job')return new Promise(resolve=>cancelReply=()=>resolve(reply({ok:true,...JSON.parse(opts.body),cancel_requested:true})));
        if(url.includes('/apply'))return reply(state(stopped?{status:'failed',stage:'failed',completed:1,skipped:1,
          cancel_requested:true,code:'ARCHIVE_CANCELLED',error:'已停止安排新照片',result:{...result,ok:false,cancelled:true}}:{}));
        return reply(review);
      };
      const {p}=await start();await tick();
      const id=operation().operation_id, button=$('op-stop');
      check(visible('op-stop') && !button.disabled,'no reachable cancel control for running archive');
      button.click();button.click();await flush();
      const cancellations=posts().filter(c=>c.url==='/api/cancel_job');
      check(cancellations.length===1,'duplicate cancellation request');
      check(JSON.parse(cancellations[0].options.body).operation_id===id && JSON.parse(cancellations[0].options.body).job_id==='synthetic-A','cancel scope missing');
      check(cancellations[0].options.headers['X-Task-ID']==='synthetic-A','cancel header missing');
      cancelReply();await flush();await tick();
      check(button.disabled && $('op-progress-label').textContent.includes('收尾后停止'),'confirmed request not shown');
      check($('op-progress-label').title.includes('当前照片将安全收尾'),'safe completion explanation missing');
      check(ArchiveOperation.blocked('synthetic-A') && ArchiveOperation.state('synthetic-A')==='running','cancel acknowledgment falsely ended archive');
      check(!notes.some(s=>s.startsWith('已停止')),'cancellation declared before final receipt');
      stopped=true;await tick();await p;
      check(!ArchiveOperation.blocked('synthetic-A'),'final receipt did not release pending operation');
      check($('ai-archive-operation-title').textContent==='归档已停止','final cancellation missing');
      check(!visible('ai-operation-menu') && !visible('op-stop') && $('ai-archive-operation-text').textContent.includes('撤销记录已保留'),'final result or retained history missing');
      check(posts().filter(c=>c.url==='/api/ai_review/apply').length===1,'cancellation resubmitted archive');
      check(document.querySelectorAll('.rv-head :is(#btn-ai-accept,#btn-ai-apply,#btn-ai-rating-undo)').length===3,'primary actions missing');
      check(document.querySelectorAll('.rv-head #btn-ai-rating-undo').length===1,'undo control missing or duplicated');
    });
    await test('lost and mismatched cancellation replies remain uncertain and keep polling the original operation',async()=>{
      for(const mismatch of [false,true]){
        await reset();
        response=async(url)=>{
          if(url==='/api/cancel_job'){
            if(!mismatch)throw TypeError('合成连接中断');
            return reply({ok:true,job_id:'synthetic-A',operation_id:'foreign-operation',cancel_requested:true});
          }
          return url.includes('/apply')?reply(state()):reply(review);
        };
        const {p}=await start();await tick();const id=operation().operation_id;
        $('op-stop').click();await flush();await tick();
        check(!operation().cancel_requested && operation().operation_id===id,'uncertain cancellation changed operation');
        check($('op-progress-label').textContent.includes('停止请求状态待确认'),'uncertain cancellation hidden');
        check(ArchiveOperation.blocked('synthetic-A') && gets().length>0,'cancel error stopped recovery polling');
        check(posts().filter(c=>c.url==='/api/cancel_job').length===1,'cancellation auto retried');
        ArchiveOperation.leave();await p;
      }
    });
    await test('late cancel reply after leaving cannot change a new operation or cancel it',async()=>{
      let release;
      response=async(url,opts)=>url==='/api/cancel_job'?new Promise(resolve=>release=()=>resolve(reply({ok:true,...JSON.parse(opts.body),cancel_requested:true}))):reply(state());
      const {p}=await start();await tick();$('op-stop').click();await flush();
      ArchiveOperation.leave();await p;
      localStorage.setItem('pic_selecter.archive_operation.v1.synthetic-A',JSON.stringify({job_id:'synthetic-A',operation_id:'replacement'}));
      release();await flush();
      check(operation().operation_id==='replacement' && !operation().cancel_requested,'late cancel modified replacement');
      check(posts().filter(c=>c.url==='/api/cancel_job').length===1,'late cancel sent another request');
    });
    await test('ten physical parts resolve to one archive task with the original child IDs',async()=>{
      const jobs=Array.from({length:10},(_,i)=>({job_id:'child-'+i,project_id:'p',part_index:i+1,part_count:10,
        photo_count:i===9?17:100,folder:'/synthetic/photos',status:'done(ai-review)',session_phase:'ai-review',engine:'tycoon',mode:'copy',project_merged:true,deletable:false}));
      const parent={...jobs[0],job_id:'project:p',merged:true,part_index:0,photo_count:917,child_job_ids:jobs.map(j=>j.job_id)};
      window.TaskParts={projectInfo:()=>({p:{merged:true,task:parent}})};
      const merged=taskDisplayJobs(jobs);
      renderTaskFab(jobs);
      check(merged.length===1 && merged[0].job_id==='project:p' && merged[0].photo_count===917,'incorrect merged identity or count');
      check(merged[0].child_job_ids.length===10 && merged[0].child_job_ids.every((child,index)=>child===jobs[index].job_id),'archiving lost physical part IDs');
      check($('task-fab-text').textContent==='1 个任务待处理','badge duplicates child tasks');
      delete window.TaskParts;
    });
    await test('copy and move show confirmed counts and reopen the drawer without resubmitting',async()=>{
      for(const mode of ['copy','move']){
        await reset(mode);let completed=0;
        response=async(url,opts)=>url.includes('/apply')?reply(state({completed,total:4})):reply(review);
        const {p}=await start();await tick();
        const label=mode==='copy'?'复制':'移动';
        check(visible('ai-operation-menu') && visible('op-progress-label'),'running drawer missing');
        check(!visible('ai-busy'),'legacy modal covered drawer');
        check(visible('op-stop') && !visible('op-footer'),'wrong controls while archiving');
        check($('op-progress-label').textContent==='正在'+label+' 0 / 4 张','incorrect initial count');
        const close=[...$('op-active').querySelectorAll('[data-ui-act="drawer-close"]')].find(button=>button.textContent==='收起进度');
        close.click();await flush();
        check(!visible('ai-operation-menu') && ArchiveOperation.blocked('synthetic-A'),'collapse ended the operation');
        check(notes.at(-1)==='已收起进度，后台仍在运行。' && toastAction?.action==='查看当前进度','collapse is not reopenable');
        completed=1;await tick();
        toastAction.fn();await flush();
        check(visible('ai-operation-menu') && $('op-progress-label').textContent==='正在'+label+' 1 / 4 张','incorrect confirmed count after reopening');
        const bar=$('op-progress-bar');
        check(bar.getAttribute('aria-valuenow')==='1' && bar.getAttribute('aria-valuemax')==='4' && bar.firstElementChild.style.width==='25%','progress attributes');
        check(bar.getAttribute('aria-label')==='照片归档进度','progress accessible name');
        check(posts().length===1 && JSON.parse(posts()[0].options.body).job_id==='synthetic-A','unpinned mutation');
        check(posts()[0].options.headers['X-Task-ID']==='synthetic-A','unpinned header');
        ArchiveOperation.leave();await p;
      }
    });
    await test('preparing reports file checks and current filename before transfer begins',async()=>{
      response=async()=>reply(state({stage:'preparing',total:0,check_done:73,check_total:917,current_file:'7R504613.HIF',elapsed_ms:23000}));
      const {p}=await start();await tick();
      check($('op-progress-label').textContent==='正在检查文件 73 / 917 项','missing preparation counts');
      check(/准备中.*7R504613.HIF.*23 秒/.test($('op-progress-label').title),'missing current preparation filename');
      check($('op-progress-bar').getAttribute('aria-valuemax')==='917' && $('op-progress-bar').getAttribute('aria-valuenow')==='73','incorrect preparation progress');
      check(!renders.length && !statuses.length,'preparation counted as archive success');
      ArchiveOperation.leave();await p;
    });
    await test('transferring uses 636 pending photos and keeps failure and skip counts visible',async()=>{
      let transferring=false;
      response=async()=>reply(state(transferring
        ? {stage:'transferring',total:636,completed:12,current_file:'photo012.HIF',failed_count:1,skipped:2}
        : {stage:'preparing',total:0,check_done:917,check_total:917,current_file:'photo917.HIF'}));
      const {p}=await start();await tick();transferring=true;await tick();
      check($('op-progress-label').textContent==='正在复制 12 / 636 张','preparation total leaked into transfer');
      check($('op-progress-bar').getAttribute('aria-valuemax')==='636','transfer progress has wrong total');
      check(/photo012.HIF.*失败 1 张.*跳过 2 张/.test($('op-progress-label').title),'missing transfer details');
      ArchiveOperation.leave();await p;
    });
    await test('unknown totals show preparing; large files do not advance with elapsed time',async()=>{
      let total=null;
      response=async()=>reply(state({total,elapsed_ms:clock}));
      const {p}=await start();await tick();
      check($('op-progress-label').textContent==='正在复制' && !visible('op-progress-bar'),'fabricated total');
      total=1;await tick(20000);
      check($('op-progress-label').textContent==='正在复制 0 / 1 张','large-file fake progress');
      check(maxPending===1,'overlapping polls');ArchiveOperation.leave();await p;
    });
    await test('100 percent with finalizing is not terminal success',async()=>{
      let terminal=false;
      response=async(url)=>url.includes('/apply')?reply(state({status:terminal?'completed':'running',stage:terminal?'completed':'finalizing',completed:2,result:terminal?result:undefined})):reply(review);
      const {p}=await start();await tick(3000);
      check(!renders.length && !statuses.length && visible('op-progress-label'),'premature success');
      response=async(url)=>url.includes('/apply')?reply(state({status:'completed',stage:'finalizing',completed:2,result})):reply(review);
      await tick();check(!renders.length,'completed but still finalizing accepted');
      terminal=true;response=async(url)=>url.includes('/apply')?reply(state({status:'completed',stage:'completed',completed:2,result})):reply(review);
      await tick();await p;
      check(renders.length===1 && statuses.length===1 && !ArchiveOperation.blocked('synthetic-A'),'terminal receipt not refreshed');
      check(timers.size===0,'leaked timers');
    });
    await test('lost POST response only polls the original operation',async()=>{
      response=async(url,opts)=>{
        if(opts.method==='POST')throw TypeError('lost response');
        return url.includes('/apply/status')?reply(state({status:'completed',stage:'completed',completed:2,result})):reply(review);
      };
      const {p}=await start();await tick();await p;
      check(posts().length===1 && gets().length===1 && renders.length===1,'resubmission or lost receipt');
      check(gets()[0].url.includes(JSON.parse(posts()[0].options.body).operation_id),'operation changed');
    });
    await test('POST timeout does not cancel work or auto-resubmit',async()=>{
      response=async(url,opts)=>{
        if(opts.method==='POST')return new Promise((_,reject)=>opts.signal.addEventListener('abort',()=>reject(Object.assign(Error('abort'),{name:'AbortError'})),{once:true}));
        return reply(state());
      };
      const {p}=await start();await tick(12000);
      check(posts().length===1 && ArchiveOperation.blocked('synthetic-A'),'timeout resubmitted');
      check(visible('op-progress-label'),'timeout ended ongoing polling');
      ArchiveOperation.leave();await p;
    });
    await test('finite status retries use 1s and 2s backoff and retain identity',async()=>{
      response=async(url,opts)=>{if(opts.method==='POST')return reply(state());throw TypeError('offline');};
      const {p}=await start();await tick(9000);await p;
      check(gets().length===3 && posts().length===1,'unbounded retry');
      check(gets()[1].at-gets()[0].at===1000 && gets()[2].at-gets()[1].at===2000,'backoff not bounded');
      check(/状态尚未核对/.test(notes.at(-1)) && ArchiveOperation.blocked('synthetic-A'),'failure not explicit');
      check(timers.size===0 && $('op-progress-label').textContent.includes('进度待确认') && visible('op-check'),'retry leaked wait');
    });
    await test('unknown and conflict replies preserve ID and never create a new mutation',async()=>{
      for(const [status,code] of [[404,'OPERATION_NOT_FOUND'],[409,'OPERATION_CONFLICT']]){
        await reset();response=async(url,opts)=>url.endsWith('/recover')
          ? reply(state({status:'failed',stage:'failed',recovery_required:true,error:'文件核对未完成',result:{ok:false,failed:[{reason:'冲突'}]}}))
          : opts.method==='POST'?reply(state()):reply({error:code,code},status);
        const {p}=await start();await tick(4000);await p;
        const id=operation().operation_id;await applyAiDecisions(true);await flush();
        check(operation().operation_id===id && posts().filter(c=>c.url==='/api/ai_review/apply').length===1,'unknown operation resubmitted');
        check(/不会自动重复提交/.test(notes.at(-1)),'unknown result misreported');
      }
    });
    await test('double clicks and manual rechecks never overlap polling',async()=>{
      const {p}=await start();await applyAiDecisions(true);$('op-check').click();await tick(4000);
      check(posts().length===1 && maxPending===1,'duplicate mutation or query');
      ArchiveOperation.leave();await p;check(timers.size===0,'stopped wait leaked timer');
      const id=operation().operation_id;
      $('op-check').click();await flush();await tick();
      check(operation().operation_id===id && posts().length===1,'manual recheck resubmitted');ArchiveOperation.leave();await flush();
    });
    await test('task switch and late response cannot paint another task',async()=>{
      let release;response=async(url,opts)=>opts.method==='POST'?reply(state()):new Promise(resolve=>release=resolve);
      const {p}=await start();await tick();
      const old=state({status:'completed',stage:'completed',completed:2,result});
      TaskSwitch.started('synthetic-B');aiReviewData={...review,job_id:'synthetic-B'};ArchiveOperation.sync();
      release(reply(old));await flush();await p;
      check(!renders.length && !notes.length && $('ai-archive-operation-title').textContent==='尚未执行' && !$('ai-archive-operation-error').textContent.includes('synthetic-A'),'late paint');
      check(!visible('ai-operation-menu') && timers.size===0,'switch leaked wait');
    });
    await test('closing the window ends only polling and retains the operation',async()=>{
      const {p}=await start();await tick();const id=operation().operation_id;
      window.dispatchEvent(new Event('pagehide'));await p;
      check(operation().operation_id===id && /不会取消/.test(operation().message),'close discarded identity');
      check(posts().filter(c=>c.url==='/api/ai_review/apply').length===1,'close resubmitted archive');
      check($('ai-archive-operation-title').textContent==='归档状态待确认','unknown status shown as running');
      check($('ai-archive-operation-text').textContent==='上次查看已结束，归档结果尚未确认。','close lost concise status');
      check($('ai-archive-operation-error').textContent.includes(id),'details lost original operation ID');
      check(timers.size===0 && posts().length===1,'close resubmitted or leaked timer');
    });
    await test('wrong operation response and malformed final receipt are rejected',async()=>{
      for(const invalid of [{operation_id:'wrong'}, {status:'completed',stage:'completed',result:{}}, {status:'completed',stage:'completed',failed_count:1,result}]){
        await reset();response=async()=>reply(state(invalid));
        const {p}=await start();await tick();await p;
        check(!renders.length && ArchiveOperation.blocked('synthetic-A'),'invalid receipt accepted');
      }
    });
    await test('partial failures retain failure text and never claim full success',async()=>{
      response=async(url)=>url.includes('/apply')?reply(state({status:'failed',stage:'failed',completed:1,failed_count:1,code:'ARCHIVE_FAILED',result:{...result,ok:false,failed:[{reason:'synthetic disk full'}]}})):reply(review);
      const {p}=await start();await tick();await p;
      check(!statuses.length && /1 项未完成/.test(notes.at(-1)) && /synthetic disk full/.test(notes.at(-1)),'partial failure claimed success');
      check(!ArchiveOperation.blocked('synthetic-A'),'confirmed failure cannot recover');
    });
    await test('terminal failure preserves original error and precheck recovery',async()=>{
      response=async(url)=>url.includes('/apply')?reply(state({status:'failed',stage:'failed',error:'synthetic failure',result:{error:'synthetic failure',problems:['fixture']}})):reply(review);
      const {p}=await start();await tick();await p;
      check(/请先完成全部照片/.test(notes.at(-1)) && renders.length===1,'precheck recovery missing');
      check(!ArchiveOperation.blocked('synthetic-A') && !statuses.length,'failure cannot recover');
    });
    await test('completed receipt with refresh failure remains recheckable without false failure',async()=>{
      response=async(url)=>url.includes('/apply')?reply(state({status:'completed',stage:'completed',completed:2,result})):Promise.reject(TypeError('refresh offline'));
      const {p}=await start();await tick();await p;
      check(/处理已结束，界面刷新失败/.test(notes.at(-1)) && ArchiveOperation.blocked('synthetic-A'),'saved receipt misreported');
      check(!statuses.length,'unrefreshed state claimed success');
      response=async(url)=>url.includes('/apply')?reply(state({status:'completed',stage:'completed',completed:2,result})):reply(review);
      $('op-check').click();await flush();check(posts().length===1 && renders.length===1,'refresh recovery resubmitted');
    });
    await test('legacy direct responses and legacy group archives reach the same drawer completion',async()=>{
      for(const pipeline of [true,false]){
        await reset('move',pipeline);
        response=async(url,opts)=>opts.method==='POST'?reply(result):reply(review);
        const {p}=await start();await tick();await p;
        check(posts().length===1 && renders.length===1 && !ArchiveOperation.blocked('synthetic-A'),'legacy response failed');
        check(/归档/.test(notes.at(-1)),'legacy archive feedback missing');
      }
    });
    await test('uncertain archives block unrelated writes while allowing status reads',async()=>{
      const {p}=await start();await tick();ArchiveOperation.leave();await p;
      let error;try{await fetchJSON('/api/ai_review/archive/undo',{method:'POST',body:'{}'});}catch(e){error=e;}
      check(error?.code==='ARCHIVE_UNCONFIRMED','uncertain archive allowed mutation');
      check(posts().length===1,'guard issued mutation');
    });
    await test('failed HTTP POST carries the terminal receipt and original archive error',async()=>{
      response=async(url,opts)=>opts.method==='POST'?reply(state({status:'failed',stage:'failed',code:'ARCHIVE_FAILED',result:{error:'synthetic archive incomplete',code:'ARCHIVE_INCOMPLETE'}}),409):reply(review);
      const {p}=await start();await tick();await p;
      check(failures.length===1 && /synthetic archive incomplete/.test(notes.at(-1)),'original archive error lost');
      check(!ArchiveOperation.blocked('synthetic-A'),'known failure blocked recovery');
    });
    await test('changing task while confirmation is open never submits for the new task',async()=>{
      const confirm=confirmDialog;let resolveConfirm;
      confirmDialog=()=>new Promise(resolve=>resolveConfirm=resolve);
      const p=applyAiDecisions(true);await flush();
      TaskSwitch.started('synthetic-B');aiReviewData={...review,job_id:'synthetic-B'};
      resolveConfirm(true);await p;confirmDialog=confirm;
      check(posts().length===0,'old confirmation authorized new task');
    });
    await test('cross-window replacement stops old polling without restoring the old ID',async()=>{
      const {p}=await start();await tick();const old=operation().operation_id;
      localStorage.setItem('pic_selecter.archive_operation.v1.synthetic-A',JSON.stringify({job_id:'synthetic-A',operation_id:'replacement'}));
      window.dispatchEvent(new StorageEvent('storage',{key:'pic_selecter.archive_operation.v1.synthetic-A'}));await p;
      check(operation().operation_id==='replacement' && operation().operation_id!==old,'old waiter resurrected ID');
      check(timers.size===0 && !visible('op-stop'),'cross-window wait leaked');
    });
    await test('missing Web Locks or storage failure cannot send an untracked mutation',async()=>{
      const locks=navigator.locks,setItem=Storage.prototype.setItem;
      Object.defineProperty(navigator,'locks',{value:undefined});await applyAiDecisions(true);
      check(posts().length===0 && /任务锁/.test(notes.at(-1)),'missing lock submitted');
      Object.defineProperty(navigator,'locks',{value:locks});
      Storage.prototype.setItem=()=>{throw Error('synthetic storage full');};
      await applyAiDecisions(true);Storage.prototype.setItem=setItem;
      check(posts().length===0 && /无法保存归档操作编号/.test(notes.at(-1)),'untracked operation submitted');
    });
    await test('early POST identity conflict remains read-only and never becomes success',async()=>{
      response=async()=>reply({code:'OPERATION_CONFLICT',error:'synthetic input conflict'},409);
      const {p}=await start();await tick();await p;
      const id=operation().operation_id;await applyAiDecisions(true);
      check(operation().operation_id===id && posts().length===1 && !renders.length,'identity conflict released or resubmitted');
    });
    await test('pending accept or task change during lock allocation creates no orphan archive',async()=>{
      window.AcceptOperation={blocked:()=>true};await applyAiDecisions(true);delete window.AcceptOperation;
      check(posts().length===0 && !operation(),'pending acceptance created archive');
      const locks=navigator.locks;
      Object.defineProperty(navigator,'locks',{value:{request:async(_,cb)=>{cb();TaskSwitch.started('synthetic-B');aiReviewData={...review,job_id:'synthetic-B'};}}});
      await applyAiDecisions(true);Object.defineProperty(navigator,'locks',{value:locks});
      check(posts().length===0 && !operation(),'abandoned allocation left orphan operation');
    });
    await test('current-task mode saves without reanalysis and synchronizes the shared preference',async()=>{
      aiReviewData.file_check_mode='content';aiReviewData.operation_check_mode='content';
      aiReviewData.photo_items=[{score:{value:3}}];OperationCheck.sync();
      response=async(url,opts)=>reply({job_id:'synthetic-A',operation_check_mode:JSON.parse(opts.body).operation_check_mode});
      $('operation-file-check-mode').value='filename';$('operation-file-check-mode').dispatchEvent(new Event('change',{bubbles:true}));await flush();
      check(posts().length===1 && posts()[0].url==='/api/ai_review/operation_check_mode','wrong mode endpoint');
      check(aiReviewData.operation_check_mode==='filename' && aiReviewData.file_check_mode==='content' && aiReviewData.photo_items[0].score.value===3,'analysis changed');
      check($('file-check-mode').value==='filename' && window.savedMode==='filename','shared preference not saved');
    });
    await test('unconfirmed archive blocks its own policy but not the new-task default',async()=>{
      const {p}=await start();await tick();ArchiveOperation.leave();await p;
      check(!$('file-check-mode').disabled && $('operation-file-check-mode').disabled,'wrong policy scope');
      $('operation-file-check-mode').value='filename';$('operation-file-check-mode').dispatchEvent(new Event('change',{bubbles:true}));await flush();
      check(posts().length===1 && posts()[0].url==='/api/ai_review/apply','pending changed policy');
      check($('ai-archive-operation').dataset.state==='unknown','unknown shown as running');
    });
    await test('terminal partial and completed receipts remain visually distinct',async()=>{
      for(const partial of [true,false]){
        await reset();
        response=async(url)=>url.includes('/apply')?reply(state({status:'completed',stage:'completed',completed:partial?1:2,
          failed_count:partial?1:0,result:partial?{...result,failed:[{path:'/synthetic/remaining.HIF',reason:'磁盘空间不足'}]}:result})):reply(review);
        const {p}=await start();await tick();await p;
        check(ArchiveOperation.state('synthetic-A')===(partial?'partial':'completed'),'terminal status confused');
        check($('ai-archive-operation-title').textContent===(partial?'归档部分完成':'归档已完成'),'wrong terminal label');
        check(!ArchiveOperation.blocked('synthetic-A') && $('btn-ai-archive-check').hidden,'terminal still pending');
        const id=JSON.parse(posts()[0].options.body).operation_id;
        ArchiveOperation.recordUndo('synthetic-A',id,{restored:['one'],failed:partial?[{reason:'合成撤销冲突'}]:[]});
        check($('ai-archive-operation-title').textContent===(partial?'撤销部分完成':'撤销已完成'),'archive receipt hides undo result');
        check($('ai-archive-operation-text').textContent==='已还原 1 张 · 失败 '+(partial?1:0)+' 项','undo counts missing');
        if(partial)check($('ai-archive-operation-error').textContent.includes('合成撤销冲突'),'undo failure details missing');
      }
    });
    await test('archive is complete when all operation photos finished despite other task groups',async()=>{
      response=async(url)=>url.includes('/apply')?reply(state({
        status:'completed',stage:'completed',total:2,completed:1,skipped:1,
        result:{...result,pending_groups:[4]},
      })):reply(review);
      const {p}=await start();await tick();await p;
      check($('ai-archive-operation-title').textContent==='归档已完成','task-wide pending groups marked a complete operation partial');
    });
    let policyCase=0;
    const stoppedPolicy=()=>{
      localStorage.setItem('pic_selecter.archive_operation.v1.synthetic-A',JSON.stringify({job_id:'synthetic-A',operation_id:'policy-timing-original-'+(++policyCase)}));
      response=async()=>reply(state({status:'failed',stage:'failed',recovery_required:true}));
    };
    await test('policy initial sync waits for ready review data and committed task switching',async()=>{
      stoppedPolicy();lastSession={...review};aiReviewData=null;OperationCheck.sync();await flush();
      check(gets().length===0,'pre-ready sync consumed policy query');
      const ticket=TaskSwitch.begin('synthetic-A');aiReviewData={...review};OperationCheck.sync();await flush();
      check(gets().length===0,'pending switch consumed policy query');
      TaskSwitch.commit(ticket);ArchiveOperation.sync();await flush();
      check(gets().length===1 && !$('operation-file-check-mode').disabled,'ready task did not unlock');
      check(posts().length===0,'readiness check wrote production state');lastSession=null;
    });
    await test('policy query discarded by a new generation retries once after old query finishes',async()=>{
      stoppedPolicy();let resolveOld;response=()=>new Promise(resolve=>{resolveOld=resolve;});ArchiveOperation.sync();await flush();
      TaskSwitch.started('synthetic-A');ArchiveOperation.sync();await flush();
      check(gets().length===1,'in-flight policy query overlapped');
      response=async()=>reply(state({status:'failed',stage:'failed',recovery_required:true}));
      resolveOld(reply(state({status:'failed',stage:'failed',recovery_required:true})));await flush();
      check(gets().length===2 && !$('operation-file-check-mode').disabled,'new generation remained locked');
      ArchiveOperation.sync();await flush();check(gets().length===2 && posts().length===0,'policy retry loop or write');
    });
    await test('failed policy GET retries once on app focus without automatic looping',async()=>{
      stoppedPolicy();response=async()=>{throw Error('synthetic policy offline');};ArchiveOperation.sync();await flush();
      for(let i=0;i<5;i++)ArchiveOperation.sync();await flush();
      check(gets().length===1 && $('operation-file-check-mode').disabled,'failed probe looped or unlocked');
      response=async()=>reply(state({status:'failed',stage:'failed',recovery_required:true}));
      window.dispatchEvent(new Event('focus'));await flush();
      check(gets().length===2 && !$('operation-file-check-mode').disabled,'focus failed to unlock');
      window.dispatchEvent(new Event('focus'));await flush();
      check(gets().length===2 && posts().length===0,'confirmed policy queried again or wrote state');
    });
    await test('reopened drawer switches a confirmed stopped operation to filename, then checks the same ID',async()=>{
      const original='stopped-original-operation';
      let releaseSave;
      aiReviewData.file_check_mode='content';aiReviewData.operation_check_mode='content';
      localStorage.setItem('pic_selecter.archive_operation.v1.synthetic-A',JSON.stringify({job_id:'synthetic-A',operation_id:original,pipeline:true,mode:'move',action:'移动归档',message:'原始错误：/synthetic/照片.HIF 权限不足'}));
      response=async(url,opts)=>{
        if(url==='/api/ai_review/operation_check_mode')return new Promise(resolve=>releaseSave=resolve);
        if(url.endsWith('/recover'))return reply(state({operation_id:original,status:'completed',stage:'completed',completed:2,result:{...result,recovered:true}}));
        if(url.includes('/apply/status'))return reply(state({operation_id:original,status:'failed',stage:'failed',recovery_required:true,error:'原操作已停止'}));
        return reply({...review,mode:'move',file_check_mode:'content',operation_check_mode:'filename'});
      };
      ArchiveOperation.sync();await flush();
      check(calls[0].url.includes('/apply/status') && !calls[0].options.method,'policy not verified by GET');
      $('btn-ai-apply').click();await flush();
      check(visible('op-check-mode') && !visible('op-footer') && posts().length===0,'drawer auto-recovered or hid the check mode');
      const filename=$('op-check-mode').querySelector('[data-value="filename"]');
      const content=$('op-check-mode').querySelector('[data-value="content"]');
      check(content.getAttribute('aria-pressed')==='true','drawer lost saved current policy');
      filename.click();filename.click();$('op-check').click();await ArchiveOperation.show();await flush();
      const policyPost=posts().find(c=>c.url==='/api/ai_review/operation_check_mode');
      check(posts().length===1 && $('op-check').disabled,'write or recovery raced the policy save');
      check(policyPost.options.headers['X-Task-ID']==='synthetic-A' && JSON.parse(policyPost.options.body).operation_id===original,'policy lost task or original ID');
      check(content.getAttribute('aria-pressed')==='true','unsaved policy shown as committed');
      releaseSave(reply({job_id:'synthetic-A',operation_check_mode:'filename'}));await flush();
      check(filename.getAttribute('aria-pressed')==='true' && !$('op-check').disabled,'saved policy missing or recheck still locked');
      check(aiReviewData.file_check_mode==='content' && aiReviewData.operation_check_mode==='filename' && ArchiveOperation.blocked('synthetic-A'),'policy changed analysis or archive lock');
      $('op-check').click();await flush();
      check(posts().filter(c=>c.url==='/api/ai_review/apply').length===0,'recovery resubmitted archive');
      const recovery=posts().find(c=>c.url.endsWith('/recover'));
      check(recovery && JSON.parse(recovery.options.body).operation_id===original,'recovery changed ID');
      check(!ArchiveOperation.blocked('synthetic-A'),'successful recovery retained lock');
    });
    await test('opening an unconfirmed archive only reads status and exposes settings once its stop is confirmed',async()=>{
      const original='unknown-until-open';
      localStorage.setItem('pic_selecter.archive_operation.v1.synthetic-A',JSON.stringify({job_id:'synthetic-A',operation_id:original,mode:'copy'}));
      let stopped=false;
      response=async()=>reply(state(stopped ? {status:'failed',stage:'failed',recovery_required:true} : {}));
      $('btn-ai-apply').click();await flush();
      check(!$('op-check-mode') && !$('op-config') && !$('op-footer') && visible('op-stop'),'running operation mounts incompatible controls');
      $('op-stop').focus();
      stopped=true;await tick();
      check(visible('op-check-mode') && !$('op-stop') && posts().length===0,'observing a stop did not expose policy or started recovery');
      check(document.activeElement===$('ai-operation-menu').querySelector('.dlg-h button'),'unmounted stop lost drawer focus');
    });
    await test('failed save keeps the confirmed mode and a late save never changes a switched task',async()=>{
      let releaseSave, deny=true;
      stoppedPolicy();
      aiReviewData.operation_check_mode='content';
      const statusResponse=response;
      response=async(url, opts)=>url.endsWith('/operation_check_mode') ?
        deny ? reply({error:'原归档仍在运行'},409) : new Promise(resolve=>releaseSave=resolve) : statusResponse(url,opts);
      ArchiveOperation.sync();await flush();
      $('btn-ai-apply').click();await flush();
      const filename=$('op-check-mode').querySelector('[data-value="filename"]');
      const content=$('op-check-mode').querySelector('[data-value="content"]');
      filename.click();await flush();
      check(content.getAttribute('aria-pressed')==='true' && /检查方式未更改/.test(notes.at(-1)) && !window.savedMode,'failed save changed the policy or preference');
      deny=false;filename.click();await flush();
      TaskSwitch.started('synthetic-B');aiReviewData={...review,job_id:'synthetic-B',operation_check_mode:'content'};
      ArchiveOperation.sync();releaseSave(reply({job_id:'synthetic-A',operation_check_mode:'filename'}));await flush();
      check(!visible('ai-operation-menu') && aiReviewData.operation_check_mode==='content' && !window.savedMode,'late policy save changed the switched task');
    });
    await reset('move');
    response=async()=>reply(state({stage:'preparing',total:0,check_done:73,check_total:917,
      current_file:'/synthetic/照片归档验证/2026-11-10/RAW与HIF配对/7R504613.HIF',elapsed_ms:23000}));
    await start();await tick();
    window.archiveTestResult={passed:cases.length,cases,maxPending};
    window.archiveTestReset=reset;
    window.archiveTestShowStopped=async()=>{
      await reset('move');
      aiReviewData.operation_check_mode='content';
      localStorage.setItem('pic_selecter.archive_operation.v1.synthetic-A',JSON.stringify({job_id:'synthetic-A',operation_id:'stopped-for-screenshot',mode:'move'}));
      response=async()=>reply(state({status:'failed',stage:'failed',recovery_required:true}));
      ArchiveOperation.sync();await flush();
      $('btn-ai-apply').click();await flush();
      return visible('op-check-mode');
    };
    window.archiveTestCleanup=()=>{ArchiveOperation.leave();window.setTimeout=realSetTimeout;window.clearTimeout=realClearTimeout;window.fetch=realFetch;Object.defineProperty(navigator,'locks',{value:realLocks});};
    return window.archiveTestResult;
  })()`);
  writeFileSync(resolve(evidence, 'real-dom-results.json'), result);
  assert.match(result, /"passed"\s*:\s*41/, result);
  writeFileSync(resolve(evidence, 'real-dom-snapshot.txt'), await browser('snapshot'));
  await browser('screenshot', resolve(evidence, 'archive-progress.png'));
  assert.equal((await evaluate('window.archiveTestShowStopped()')).trim(),'true');
  writeFileSync(resolve(evidence, 'archive-recovery-check-mode.txt'), await browser('snapshot'));
  await browser('screenshot', resolve(evidence, 'archive-recovery-check-mode.png'));
  await evaluate(`OperationMenu.close(false);ArchiveOperation.leave();document.getElementById('ai-action-summary').textContent='已接受 636 张 · 待移动 202 张 · 已完成 434 张';document.getElementById('ai-archive-operation-error').textContent+='\\n'+('/synthetic/很长照片归档目录/'.repeat(30))+'原始错误：访问被拒绝';document.getElementById('ai-archive-legacy-details').open=false;'ready'`);
  const layouts=[];
  for(const [width,height] of [[1280,900],[1280,720],[390,700],[600,480],[720,520]]){
    await browser('set','viewport',String(width),String(height));
    const measured=JSON.parse(await evaluate(`(()=>{
      const actions=document.querySelector('.aireview-actions'),card=$('ai-archive-operation'),photos=$('synthetic-photos');
      const header=document.querySelector('.rv-head'),buttons=header.querySelector('.row');
      const a=actions.getBoundingClientRect(),c=card.getBoundingClientRect(),b=buttons.getBoundingClientRect();
      return {width:innerWidth,height:innerHeight,actionsPosition:getComputedStyle(actions).position, actionsWidth:a.width,
        actionsRight:a.right,cardRight:c.right,buttonsRight:b.right,headerRight:header.getBoundingClientRect().right,
        actionsBottom:a.bottom,photosTop:photos.getBoundingClientRect().top,scrollWidth:document.documentElement.scrollWidth,
        detailsWrap:getComputedStyle($('ai-archive-operation-error')).overflowWrap};
    })()`));
    assert.ok(measured.actionsWidth>0 && measured.cardRight<=measured.actionsRight+1 && measured.buttonsRight<=measured.headerRight+1,JSON.stringify(measured));
    assert.ok(measured.actionsPosition==='static' && measured.actionsBottom<=measured.photosTop,JSON.stringify(measured));
    assert.ok(measured.scrollWidth<=width && measured.detailsWrap==='anywhere',JSON.stringify(measured));
    const navigation=await evaluate(`(()=>{$('task-fab').classList.remove('hidden');return getComputedStyle($('task-fab')).display==='none' && $('btn-ai-back-tasks').getBoundingClientRect().width>0;})()`);
    assert.equal(navigation.trim(),'true','floating task tool must not cover the review page');
    const visible=await evaluate(`new Promise(resolve=>{$('synthetic-last-photo').scrollIntoView({block:'end'});requestAnimationFrame(()=>{const r=$('synthetic-last-photo').getBoundingClientRect();resolve(r.bottom<=innerHeight+1 && r.top>=0);});})`);
    assert.equal(visible.trim(),'true','last photo cannot be scrolled into view');
    layouts.push(measured);await browser('screenshot',resolve(evidence,`archive-status-${width}x${height}.png`));
  }
  writeFileSync(resolve(evidence,'layout-results.json'),JSON.stringify(layouts,null,2));
  for (const width of [1320, 390]) {
    await browser('set', 'viewport', String(width), '700');
    const fits = await evaluate(`(async () => {
      await window.archiveTestReset('rate');
      aiReviewData.archive_root = '/synthetic/' + '长路径'.repeat(100) + '/results';
      $('btn-ai-apply').click();
      const drawer = $('ai-operation-menu');
      for (const mode of ['copy', 'move']) {
        drawer.querySelector('[data-ui-act="op-mode"][data-value="' + mode + '"]').click();
        await new Promise(resolve => requestAnimationFrame(resolve));
        const body = drawer.querySelector('.dlg-b');
        if (body.scrollWidth > body.clientWidth + 1) {
          return {mode, scrollWidth:body.scrollWidth, clientWidth:body.clientWidth,
            grid:getComputedStyle(body).gridTemplateColumns,
            overflow:[...body.querySelectorAll('*')].filter(node => node.clientWidth > 0 && node.scrollWidth > 500)
              .slice(0, 12).map(node => [node.id || node.className, node.clientWidth, node.scrollWidth,
                getComputedStyle(node).display, getComputedStyle(node).overflowWrap, getComputedStyle(node).whiteSpace])};
        }
        const rightEdge = body.getBoundingClientRect().right;
        for (const node of [$('btn-ai-operation-folder'), $('ai-archive-copy'), $('op-blocked-count')]) {
          const bounds = node.getBoundingClientRect();
          if (!bounds.width || bounds.right > rightEdge + 1) {
            return {mode, element:node.id, bounds:bounds.toJSON(), rightEdge};
          }
        }
      }
      return true;
    })()`);
    assert.equal(fits.trim(), 'true', `archive drawer clipped a long path at width ${width}: ${fits}`);
    await browser('screenshot', resolve(evidence, `archive-long-destination-${width}.png`));
  }
  await evaluate('OperationMenu.close(false); true');
  await browser('set','viewport','390','700');
  await evaluate(`document.getElementById('ai-archive-legacy-details').open=true;'expanded'`);
  await browser('screenshot',resolve(evidence,'archive-status-details-390x700.png'));
  await browser('set','viewport','720','520');
  const detailFits=await evaluate(`new Promise(resolve=>requestAnimationFrame(()=>resolve($('ai-archive-legacy-details').open && document.documentElement.scrollWidth<=innerWidth)))`);
  assert.equal(detailFits.trim(),'true','expanded details overflow the viewport');
  await browser('screenshot',resolve(evidence,'archive-status-details-scrolled-720x520.png'));
  await evaluate('window.archiveTestCleanup(); "cleaned"');
  console.log('PASS: 41 synthetic real-DOM archive progress, policy and display cases; 5 V4 viewport layouts; 2 long-path drawer layouts');
  console.log(`Evidence: ${evidence}`);
} finally {
  try {await browser('close');} catch {}
  await new Promise(resolve=>server.close(resolve));
}
