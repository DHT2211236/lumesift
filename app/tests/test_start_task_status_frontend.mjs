import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import vm from "node:vm";
import test from "node:test";

const source = readFileSync(new URL("../static/app.js", import.meta.url), "utf8");
const settings = readFileSync(new URL("../static/advanced-settings.js", import.meta.url), "utf8");
const startCode = source.slice(source.indexOf("function startPreference("), source.indexOf('$("start-btn").addEventListener'));
const taskCode = source.slice(source.indexOf("const TASK_RUNNING ="), source.indexOf("function taskHasApiError("));

function harness(overrides = {}) {
  const nodes = new Map();
  const node = id => {
    if (!nodes.has(id)) nodes.set(id, {value:"1", checked:true, textContent:"", innerHTML:"开始选片 <svg></svg>", disabled:false, addEventListener(){}, focus(){}});
    return nodes.get(id);
  };
  node("folder-input").value = "/photos";
  node("pref-archive-directory").value = "";
  const requests = [], entered = [], errors = [], statuses = [], previews = [];
  const body = {dataset:{view:"landing"}};
  const ctx = vm.createContext({$});
  function $(id) { return node(id); }
  Object.assign(ctx, {
    $, clearTimeout, peekTimer:null, document:{body, getElementById:$, querySelectorAll:()=>[], querySelector:q => q.includes('name="mode"') ? {value:"copy"} : null},
    localStorage:{getItem:()=>"1", setItem(){}},
    currentEngine:()=>"fast", currentRuntime:()=>"auto", collectFileTypes:()=>["jpg"],
    selectionValues:()=>({weights:{sharpness:1}}), saveFileTypePrefs(){}, pushRecent(){}, basename:path=>path.split("/").at(-1),
    preferenceKey:el=>el.id,
    CONFIRM_RATE_KEY:"rate", CONFIRM_MOVE_KEY:"move", CONFIRM_REAL_KEY:"real",
    confirmDialog:async()=>true, historyChoiceDialog:async()=>"cancel", lastJobs:[],
    readHomeFolder:async()=>true, homeProviderUnavailable:()=>false, syncHomeProviderWarning(){}, openProviderSettings(){},
    setStatus:(...args)=>statuses.push(args),
    fetchJSON:async(url,opts)=>{
      if(url==="/api/archive/preview") {const b=JSON.parse(opts.body);previews.push(b);return {ok:true,archive_parent:b.archive_parent,archive_root:b.archive_parent+"/拾光归档-新任务",archive_layout:"task_root_v2",root_pending:true,preview:[b.archive_parent+"/拾光归档-新任务/winners"]};}
      requests.push([url,opts]);return {job_id:"new"};},
    enterProcessing:(folder,id)=>{entered.push(id);body.dataset.view="processing";},
    enterTask:async id=>{entered.push(id);body.dataset.view="preview";},
    resumeTask:async id=>entered.push(id), refreshTasks:async()=>{}, bootstrap:async()=>{},
    toast:value=>errors.push(value), ...overrides,
  });
  Object.assign(ctx, {window:overrides.window || {}, navigator:overrides.navigator || {platform:'Win32'}});
  ctx.homeControl = selector => ctx.document.querySelector(selector);
  ctx.homeControls = selector => ctx.document.querySelectorAll(selector);
  const archiveCode = source.slice(source.indexOf('let archiveDestination ='), source.indexOf('$("archive-root-change")?.addEventListener'));
  vm.runInContext(archiveCode + settings + startCode, ctx);
  return {ctx,node,requests,entered,statuses,body};
}

test("blocked preference storage still starts and restores button", async()=>{
  const ui = harness({localStorage:{getItem(){throw Error("SecurityError");},setItem(){throw Error("QuotaExceededError");}}});
  await ui.ctx.handleStart({preventDefault(){}});
  assert.equal(ui.requests.length,1);
  assert.equal(ui.requests[0][0],"/api/start");
  assert.ok(JSON.parse(ui.requests[0][1].body).start_request_id);
  assert.deepEqual(ui.entered,["new"]);
  assert.equal(ui.node("start-btn").disabled,false);
  assert.match(ui.node("start-btn").innerHTML,/<svg>/);
});

test("double click shares one startup and gives immediate feedback", async()=>{
  let finish;
  const pending = new Promise(resolve=>finish=resolve);
  const requests=[];
  const ui=harness({fetchJSON:async(url,opts)=>{requests.push([url,opts]);return pending;}});
  const first=ui.ctx.handleStart();
  assert.equal(ui.node("start-btn").textContent,"正在启动…");
  assert.equal(ui.node("start-btn").disabled,true);
  await ui.ctx.handleStart();
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(requests.length,1);
  finish({job_id:"new"});await first;
  assert.equal(ui.node("start-btn").disabled,false);
});

test("failure before request is visible and permits retry", async()=>{
  const ui=harness({localStorage:{getItem:()=>null,setItem(){}},confirmDialog:async()=>{throw Error("确认窗口无法打开");}});
  await ui.ctx.handleStart();
  assert.equal(ui.node("start-error").textContent,"确认窗口无法打开");
  assert.equal(ui.node("start-btn").disabled,false);
  assert.equal(ui.requests.length,0);
  ui.ctx.confirmDialog=async()=>true;
  await ui.ctx.handleStart();
  assert.deepEqual(ui.entered,["new"]);
});

test("missing model and invalid folder show nearby errors", async()=>{
  const ui=harness({currentEngine:()=>"tycoon"});
  ui.node("llm-model-select").value="";
  await ui.ctx.handleStart();
  assert.match(ui.node("start-error").textContent,/选择一个视觉模型/);
  ui.node("folder-input").value="";
  await ui.ctx.handleStart();
  assert.equal(ui.node("start-error").textContent,"先选择照片文件夹。");
  assert.equal(ui.requests.length,0);
  assert.equal(ui.node("start-btn").disabled,false);
});

test("timed out start finds its created task rather than posting again", async()=>{
  let requestId;
  const calls=[];
  const ui=harness({fetchJSON:async(url,opts)=>{
    calls.push(url);
    if(url==="/api/start") {
      requestId=JSON.parse(opts.body).start_request_id;
      const error=Error("timeout");error.name="AbortError";throw error;
    }
    return {jobs:[{job_id:"already-created",start_request_id:requestId}]};
  }});
  await ui.ctx.handleStart();
  assert.deepEqual(calls,["/api/start","/api/jobs"]);
  assert.deepEqual(ui.entered,["already-created"]);
  assert.equal(ui.node("start-error").textContent,"");
});

test("unconfirmed timeout retry retains request id across history restart", async()=>{
  const ids=[];
  let attempt=0;
  const ui=harness({historyChoiceDialog:async()=>"restart",fetchJSON:async(url,opts)=>{
    if(url==="/api/jobs") return {jobs:[]};
    const data=JSON.parse(opts.body);ids.push(data.start_request_id);attempt++;
    if(attempt===1) return {needs_history_choice:true,job_id:"old"};
    if(attempt===2) {const err=Error("timeout");err.name="AbortError";throw err;}
    return {job_id:"existing",existing:true};
  }});
  await ui.ctx.handleStart();
  assert.match(ui.node("start-error").textContent,/连接超时/);
  await ui.ctx.handleStart();
  assert.equal(new Set(ids).size,1);
  assert.deepEqual(ui.entered,["existing"]);
});

test("history resume opens finished results without rerunning", async()=>{
  const resumed=[];
  const ui=harness({historyChoiceDialog:async()=>"resume",resumeTask:async id=>resumed.push(id),fetchJSON:async url=>
    url==="/api/start" ? {needs_history_choice:true,job_id:"old"}
      : {jobs:[{job_id:"old",status:"done",session_phase:"selection"}]}});
  await ui.ctx.handleStart();
  assert.deepEqual(ui.entered,["old"]);
  assert.deepEqual(resumed,[]);
});

test("task badges distinguish local selection, scores, writing and complete",()=>{
  const ctx=vm.createContext({});vm.runInContext(taskCode,ctx);
  for(const engine of ["fast","expert"]) {
    const old={engine,status:"done(ai-review)"};
    assert.equal(ctx.taskPhase(old),"selection");
    const job={engine,status:"done",session_phase:"selection"};
    assert.equal(ctx.taskNeedsReview(job),true);
    assert.equal(ctx.taskCanDelete(job),false);
  }
  assert.equal(ctx.taskPhase({engine:"tycoon",status:"done(ai-review)"}),"ai-review");
  assert.equal(ctx.taskNeedsReview({status:"done",session_phase:"write"}),true);
  assert.equal(ctx.taskCanDelete({status:"done",session_phase:"complete"}),true);
  assert.equal(ctx.taskNeedsReview({status:"grouping",session_phase:"selection"}),false);
  assert.equal(ctx.taskCanDelete({status:"done",session_phase:"complete",worker_active:true}),false);
});

test("request timeout aborts response reading and always clears timer",async()=>{
  const code=source.slice(source.indexOf("async function fetchJSON("),source.indexOf("function fmtElapsed("));
  let timer, cleared=false;
  const ctx=vm.createContext({AbortController,setTimeout:fn=>{timer=fn;return 1;},clearTimeout:()=>cleared=true,
    fetch:async(url,opts)=>({ok:true,text:()=>new Promise((resolve,reject)=>{
      opts.signal.addEventListener("abort",()=>{const error=Error("aborted");error.name="AbortError";reject(error);});
    })})});
  vm.runInContext(code,ctx);
  const pending=ctx.fetchJSON("/api/start",{timeoutMs:1});
  await new Promise(resolve=>setImmediate(resolve));timer();
  await assert.rejects(pending,{name:"AbortError"});assert.equal(cleared,true);
});

test('Mac blocks a new copy job when neither a selected nor a default parent exists',async()=>{
  const ui=harness({navigator:{platform:'MacIntel'}});await ui.ctx.handleStart();
  assert.equal(ui.requests.length,0);assert.match(ui.node('start-error').textContent,/归档目标根目录/);assert.equal(ui.node('start-btn').disabled,true);
});
test('Mac submits only selected parent, leaves layout to backend, resets after start',async()=>{
  const ui=harness({navigator:{platform:'MacIntel'},selectionValues:()=>({weights:{sharpness:1},archive_layout:'levels_0123'})});
  vm.runInContext('archiveDestination.root="/fixture/archive";archiveDestination.context=archiveContext();',ui.ctx);
  await ui.ctx.handleStart();const payload=JSON.parse(ui.requests[0][1].body);
  assert.equal(payload.archive_parent,'/fixture/archive');assert.equal(payload.archive_root,undefined);assert.equal(payload.archive_layout,undefined);assert.equal(payload.selection_config.archive_layout,'levels_0123');
  assert.equal(ui.ctx.selectedArchiveRoot(),'');assert.equal(ui.node('start-btn').disabled,true);
});
test('Mac validates the saved parent before using it for a new copy job',async()=>{
  const ui=harness({navigator:{platform:'MacIntel'}});
  ui.node('pref-archive-directory').value='/fixture/default';
  await ui.ctx.handleStart();
  assert.equal(ui.requests.length,1);
  assert.equal(JSON.parse(ui.requests[0][1].body).archive_parent,'/fixture/default');
  assert.equal(ui.ctx.selectedArchiveRoot(),'');
});
test('Mac rate ignores a previous root and never adds archive parameters',async()=>{
  const ui=harness({navigator:{platform:'MacIntel'},document:{body:{dataset:{view:'landing'}},querySelectorAll:()=>[],querySelector:q=>q.includes('name="mode"')?{value:'rate'}:null}});
  vm.runInContext('archiveDestination.root="/fixture/archive";archiveDestination.context=archiveContext();',ui.ctx);
  await ui.ctx.handleStart();const payload=JSON.parse(ui.requests[0][1].body);assert.equal(payload.archive_root,undefined);assert.equal(payload.archive_layout,undefined);
});
test('Mac history entry bypasses new-root authorization and never posts a new job',async()=>{
  const ui=harness({navigator:{platform:'MacIntel'},TaskParts:{enterSelected:async()=>true,isProject:()=>true}});await ui.ctx.handleStart();assert.equal(ui.requests.length,0);assert.equal(ui.node('start-btn').disabled,false);
});

function useRealSelection(ui,mode) {
  vm.runInContext(source.slice(source.indexOf('function selectionValues('),source.indexOf('function selectionRatios(')),ui.ctx);
  ui.node('file-check-mode').value=mode;
}

test('new starts and history restart requests carry the selected mode in selection_config',async()=>{
  for(const mode of ['content','filename']) {
    let posts=0;const requests=[];
    const ui=harness({historyChoiceDialog:async()=> 'restart',TaskParts:{
      enterSelected:async()=>false,startPayload:async()=>({part_plan_id:'approved-plan'}),matchesPlan:()=>true,started:async()=>{},
    },fetchJSON:async(url,opts)=>{
      assert.equal(url,'/api/start');const b=JSON.parse(opts.body);requests.push(b);
      return ++posts===1?{needs_history_choice:true,job_id:'old'}:{job_id:'new'};
    }});
    useRealSelection(ui,mode);await ui.ctx.handleStart();
    assert.equal(ui.node('start-error').textContent,'');
    assert.equal(requests.length,2);
    for(const request of requests) {
      assert.equal(request.selection_config.file_check_mode,mode);
      assert.equal(request.part_plan_id,'approved-plan');
    }
    assert.equal(requests[1].history_choice,'restart');
  }
});

test('changing mode during a confirmation never submits the previously confirmed plan',async()=>{
  const ui=harness({localStorage:{getItem:()=>null,setItem(){}},confirmDialog:async()=>{
    ui.node('file-check-mode').value='filename';return true;
  },TaskParts:{enterSelected:async()=>false,startPayload:async()=>({part_plan_id:'content-plan'}),matchesPlan:()=>false}});
  useRealSelection(ui,'content');await ui.ctx.handleStart();
  assert.equal(ui.requests.length,0);
  assert.match(ui.node('start-error').textContent,/检查方式或照片范围已变化/);
});

test('history dialog mode changes block restart but never change a saved task resume',async()=>{
  for(const choice of ['resume','restart']) {
    let posts=0;const resumed=[];
    const ui=harness({historyChoiceDialog:async()=>{ui.node('file-check-mode').value='content';return choice;},
      resumeTask:async id=>resumed.push(id),fetchJSON:async(url,opts)=>{
        if(url==='/api/jobs')return {jobs:[{job_id:'saved',status:'interrupted',file_check_mode:'content'}]};
        posts++;assert.equal(JSON.parse(opts.body).selection_config.file_check_mode,'filename');
        return {needs_history_choice:true,job_id:'saved'};
      }});
    useRealSelection(ui,'filename');await ui.ctx.handleStart();
    assert.equal(posts,1);
    if(choice==='resume')assert.deepEqual(resumed,['saved']);
    else assert.match(ui.node('start-error').textContent,/检查方式或照片范围已变化/);
  }
});

test('redo sends the saved task mode with top-level precedence and legacy content fallback',async()=>{
  const redo=source.slice(source.indexOf('$("btn-redo-folder").addEventListener'),source.indexOf('async function reopenGroup('));
  for(const [fields,mode] of [
    [{file_check_mode:'filename',selection_config:{file_check_mode:'content',rating_policy:'use_ai'}},'filename'],
    [{file_check_mode:'content',selection_config:{file_check_mode:'filename'}},'content'],
    [{selection_config:{file_check_mode:'filename'}},'filename'],
    [{},'content'],
  ]) {
    let callback;const requests=[],task={folder:'/fixture',mode:'rate',...fields},before=JSON.stringify(task);
    const ctx=vm.createContext({
      $:()=>({addEventListener:(type,fn)=>callback=fn}),lastSession:task,openGlobalDialog:async()=>true,
      document:{createElement:()=>({append(){}})},basename:path=>path.split("/").at(-1),
      macArchiveFlow:()=>false,localStorage:{getItem:()=>null},RUNTIME_KEY:'runtime',toast:message=>assert.fail(message),
      // A changed new-task preference must never be consulted by redo.
      selectionValues:()=>assert.fail('saved-task reanalysis must not read global preferences'),
      fetchJSON:async(url,opts)=>{requests.push([url,JSON.parse(opts.body)]);return {job_id:'redone'};},enterProcessing(){},
    });
    vm.runInContext(redo,ctx);await callback();
    assert.equal(requests.length,1);assert.equal(requests[0][0],'/api/start');
    assert.equal(requests[0][1].selection_config.file_check_mode,mode);
    assert.equal(requests[0][1].history_choice,"restart");
    assert.equal(JSON.stringify(task),before);
    if(fields.selection_config?.rating_policy)assert.equal(requests[0][1].selection_config.rating_policy,'use_ai');
  }
});
