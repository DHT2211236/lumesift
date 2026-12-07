import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import vm from "node:vm";
import test from "node:test";

const source = readFileSync(new URL("../static/app.js",import.meta.url),"utf8");
const settingsViews = source.match(/^const SETTINGS_VIEWS = .+$/m)[0] + "\n";
const helpers = source.slice(source.indexOf("function latestResumableJob("),source.indexOf("async function openResumeConfirmation("));
const displayHelpers = source.slice(source.indexOf('function taskDisplayJobs('),source.indexOf('const TASK_BADGE ='));
const archiveHelpers = source.slice(source.indexOf('function archiveStars('), source.indexOf('function renderArchiveDestination('));
const cancel = source.slice(source.indexOf("async function cancelProcessingJob("),source.indexOf('$("btn-cancel-job").addEventListener'));
const processing = source.slice(source.indexOf("function enterProcessing("),source.indexOf("const CAT_LABEL ="));
const apiDecision = source.slice(source.indexOf("function taskRequiresApiDecision("),source.indexOf("function renderApiConfigurationNotice("));
const running = source.slice(source.indexOf("const TASK_RUNNING"),source.indexOf("// Display parents"))
  + source.slice(source.indexOf("const TASK_BADGE"),source.indexOf("let tasksPollHandle"))
  + source.match(/^function taskIsRunning\(.+$/m)[0];

for (const status of ['done(ai-review)','grouping','interrupted']) {
  test(`startup stays home and restores task cards for ${status}`,async()=>{
    const views=[],requests=[],restored=[],jobs=[{job_id:'saved',status}],projects={p:{ready:true}};
    const ctx=vm.createContext({renderRecent(){},setStatus(){},restoreUiPreferences:async()=>{},
      $:()=>({value:"/existing-task-folder"}),
      showView:v=>views.push(v),history:{replaceState(){}},location:{pathname:'/'},
      TaskParts:{updateJobs:(j,p)=>{assert.equal(j,jobs);assert.equal(p,projects);},restoreHome:id=>restored.push(id)},
      renderLandingResume:j=>assert.equal(j,jobs),
      fetchJSON:async url=>{requests.push(url);return {jobs,projects,active_job:'saved'};},
      enterTask:()=>assert.fail('startup must not activate a task'),enterProcessing:()=>assert.fail('startup must not switch views')});
    vm.runInContext(settingsViews + source.slice(source.indexOf("async function bootstrap("),source.indexOf("const WM =")),ctx);
    await ctx.bootstrap();
    assert.deepEqual(views,['landing']);assert.deepEqual(requests,['/api/jobs']);assert.deepEqual(restored,['saved']);
  });
}

test('unavailable task registry leaves startup on home with a visible notice',async()=>{
  const views=[],notices=[];
  const ctx=vm.createContext({renderRecent(){},setStatus:t=>notices.push(t),showView:v=>views.push(v),
    history:{replaceState(){}},location:{pathname:'/'},fetchJSON:async()=>{throw Error('offline');}});
  vm.runInContext(settingsViews + source.slice(source.indexOf('async function bootstrap('),source.indexOf('const WM =')),ctx);
  await ctx.bootstrap();assert.deepEqual(views,['landing']);assert.match(notices.at(-1),/暂时无法读取/);
});
function context(overrides={}) {
  const nodes = new Map();
  const element = (id="") => {
    const children = [], parts = new Map();
    return {id,textContent:"",disabled:false,dataset:{},style:{},children,replaceChildren(){children.length=0;},
      querySelector(selector){if (!parts.has(selector)) parts.set(selector,element());return parts.get(selector);},
      insertBefore(item, before){const i=children.indexOf(item);if(i>=0) children.splice(i,1);
        const at=children.indexOf(before);children.splice(at<0?children.length:at,0,item);item.remove=()=>children.splice(children.indexOf(item),1);},
      classList:{toggle(){}}};
  };
  const node = id => {
    if (!nodes.has(id)) nodes.set(id,element(id));
    return nodes.get(id);
  };
  const calls = [], views = [], notices = [];
  const ctx = vm.createContext({$:node,basename:p=>p.split("/").pop(),aiProgressUnit:()=>"批",checkpointLabel:()=>"",
    cancellingJob:false,processingJobId:"visible-job",fetchJSON:async(url,opts)=>{calls.push([url,opts]);return {};},
    confirmDialog:async()=>true,document:{body:{dataset:{view:"processing"}},createElement:()=>element()},startJobPolling(){},
    setStatus(){},stopJobPolling(){},stopWallDrain(){},closeTaskPanel(){},showView:v=>views.push(v),
    toast:t=>notices.push(t),refreshTasks:async()=>{},...overrides});
  vm.runInContext(archiveHelpers+displayHelpers+helpers+cancel+running+apiDecision,ctx);
  return {ctx,node,calls,views,notices};
}

test("home highlights the most recently stopped task and disables during save",()=>{
  const {ctx,node} = context();
  const jobs=[{job_id:"old",folder:"/a",status:"cancelled",finished_at:1},
    {job_id:"latest",folder:"/b",status:"cancelled",finished_at:3,worker_active:true},
    {job_id:"done",folder:"/c",status:"done",mode:"rate",session_phase:"complete",finished_at:8}];
  ctx.renderLandingResume(jobs);
  assert.equal(node("landing-resume-btn").dataset.job,"latest");
  assert.equal(node("landing-resume-btn").disabled,true);
  assert.equal(node("landing-resume-btn").textContent,"正在保存断点…");
  assert.equal(node("home-recent-tasks").children.length,2);
  jobs[1].worker_active=false;
  jobs[1].autosave_at=12;
  ctx.renderLandingResume(jobs);
  assert.equal(node("landing-resume-btn").disabled,false);
  assert.equal(node("landing-resume-btn").textContent,"继续任务");
  assert.match(node("landing-resume-summary").textContent,/断点已保存/);
});

test("cancel sends the visible job once and polls in place for the save result",async()=>{
  let finish;
  const pending=new Promise(resolve=>{finish=resolve;});
  const calls=[];let polls=0;
  const {ctx,node,views}=context({startJobPolling(){polls++;},fetchJSON:async(url,opts)=>{calls.push([url,opts]);await pending;return {};}});
  const one=ctx.cancelProcessingJob();
  await ctx.cancelProcessingJob();
  assert.equal(node("btn-cancel-job").disabled,true);
  assert.match(node("btn-cancel-job").textContent,/正在停止/);
  assert.equal(calls.length,1);
  assert.equal(JSON.parse(calls[0][1].body).job_id,"visible-job");
  finish();await one;
  assert.deepEqual(views,[]);
  assert.equal(polls,1);
});

test('failed grouping summary never labels local measurements as completed API batches',()=>{
  const {ctx,node}=context();
  ctx.renderLandingResume([{job_id:'fifth',folder:'/photos',status:'error',ai_stage:'grouping',ai_done:19,ai_total:19,
    display_progress:{stage:'grouping',failed:true,label:'本地特征与技术测量',done:19,total:19,unit:'张'}}]);
  assert.match(node('landing-resume-summary').textContent,/本地分组中断/);
  assert.doesNotMatch(node('landing-resume-summary').textContent,/19\/19|批/);
  assert.equal(node('home-resume-count').textContent,"");
});

for (const status of ['error','interrupted']) {
  test(`opening the fifth ${status} part shows its processing details without restarting`, async()=>{
    const job={job_id:'fifth',project_id:'project',part_index:5,status,worker_active:false,folder:'/photos'};
    const requests=[],entered=[],adopted=[];
    const ticket={jobId:'fifth',body:{request_id:'r',switch_seq:1,switch_epoch:'e'}};
    const ctx=vm.createContext({photoViewEpoch:0,aiReratePollTimer:null,aiRerateTask:null,$:()=>null,fetchJSON:async(url,opts)=>{
      requests.push([url,opts]);
      if (url.startsWith('/api/activate')) return {state:'committed',job_id:'fifth',request_id:'r',switch_seq:1,switch_epoch:'e',activation_id:'a'};
      assert.equal(url,'/api/job?job_id=fifth');return job;
    },closeTaskPanel(){},stopJobPolling(){},taskIsRunning:()=>false,
    TaskSwitch:{begin:()=>ticket,allocate:async()=>ticket.body,current:()=>true,readOptions:()=>({}),commit(){}},
    TaskParts:{adopt:j=>adopted.push(j),home:()=>assert.fail('Failed parts must open')},
    enterProcessing:(folder,id,snapshot)=>entered.push([folder,id,snapshot]),refreshTasks(){},
    showView:()=>assert.fail('Must not bounce to home'),toast:()=>assert.fail('Unexpected notice')});
    vm.runInContext(source.slice(source.indexOf('let unconfirmedSwitch ='),source.indexOf('// ---- 事件绑定 ----',source.indexOf('let unconfirmedSwitch ='))),ctx);
    await ctx.enterTask('fifth',{throwOnError:true});
    assert.equal(entered.length,1);assert.equal(entered[0][1],'fifth');assert.equal(entered[0][2],job);
    assert.deepEqual(adopted,[job]);assert.equal(requests.length,3);
  });
}

test("failed cancel unlocks button and does not claim cancellation",async()=>{
  const {ctx,node,views,notices}=context({fetchJSON:async()=>{throw new Error("offline");}});
  await ctx.cancelProcessingJob();
  assert.equal(node("btn-cancel-job").disabled,false);
  assert.equal(ctx.cancellingJob,false);
  assert.deepEqual(views,[]);
  assert.match(notices[0],/中止失败/);
});

test('stopped processing action resumes the visible task instead of cancelling again', async()=>{
  const {ctx,node,calls}=context();
  const resumed=[];ctx.resumeTask=async id=>resumed.push(id);
  node('btn-cancel-job').dataset.resumeJob='visible-job';
  await ctx.cancelProcessingJob();
  assert.deepEqual(resumed,['visible-job']);assert.equal(calls.length,0);
  assert.equal(ctx.cancellingJob,false);
});

test("pending poll response cannot overwrite a cancelled or newly selected view",async()=>{
  let finish;
  const response=new Promise(resolve=>{finish=resolve;});
  const {ctx,node}=context({fetchJSON:()=>response,jobPollEpoch:1,streamSeq:0,jobPollFailStreak:0,jobPollFailToasted:false});
  vm.runInContext(source.slice(source.indexOf("async function refreshJob("),source.indexOf("async function cancelProcessingJob(")),ctx);
  const request=ctx.refreshJob();
  ctx.jobPollEpoch=2;
  finish({status:"grouping",job_id:"visible-job"});
  await request;
  assert.equal(node("progress-label").textContent,"");
});

test("multiple continue clicks share the same confirmation flow",async()=>{
  let finish;
  const pending=new Promise(resolve=>{finish=resolve;});
  let openings=0;
  const ctx=vm.createContext({lastJobs:[{job_id:"job",status:"cancelled"}],showModelDecision(){},toast(){},
    openResumeConfirmation:async()=>{openings++;await pending;}});
  const policy = source.slice(source.indexOf("function taskRequiresApiDecision("), source.indexOf("let modelDecisionJob ="));
  vm.runInContext(policy + source.slice(source.indexOf("async function resumeTask("),source.indexOf("function latestResumableJob(")),ctx);
  const one=ctx.resumeTask("job");const two=ctx.resumeTask("job");
  assert.equal(openings,1);
  finish();await Promise.all([one,two]);
});

function confirmationContext(info, postError=null, settings={}) {
  const nodes = new Map();
  const make = () => ({textContent:"",disabled:false,hidden:false,dataset:{},options:[],value:"",events:{},classList:{toggle(){}},focus(){},
    add(option){this.options.push(option);this.value ||= option.value;},
    appendChild(item){this.options.push(...(item.options || [item]));},after(item){this.afterNode=item;},
    addEventListener(name, fn){this.events[name]=fn;}});
  const get = selector => {
    if (!nodes.has(selector)) nodes.set(selector,make());
    return nodes.get(selector);
  };
  const events = {}, posts = [], entered = [], requests=[];
  const restartButton = get('[data-resume="restart"]');
  const dialog = {setAttribute(){},querySelector:get,isConnected:false,
    querySelectorAll:()=>[get('[data-resume="go"]'),get('[data-resume="close"]'),restartButton],
    addEventListener:(name,fn)=>{events[name]=fn;},showModal(){},close(){},remove(){this.isConnected=false;}};
  const ctx = vm.createContext({
    document:{createElement:tag=>tag === "dialog" ? dialog : make(),
      body:{appendChild(node){node.isConnected=true;}}},
    Option:function(text,value){return {text,value};},shortenHome:s=>s,basename:s=>s.split("/").pop(),toast(){},
    $:()=>({value:settings.homeModel || "home-model"}),
    selectionValues:()=>assert.fail('resume must preserve its saved task config'),
    enterTask:async id=>entered.push(id),
    fetchJSON:async(url,opts)=>{
      if (url.startsWith("/api/resume_info")) return info;
      if (url.startsWith("/api/resume_models")) {
        requests.push(url);
        const source = new URL(url,"http://localhost").searchParams.get("source");
        if (settings.catalog) return settings.catalog(source);
        return {sources:[{source,revision:source+"-revision",provider:"custom",base_url:`https://${source}.invalid/v1`,
          model:source === "current" ? "home-model" : "offline",
          models:[{id:source === "current" ? "home-model" : "offline"}]}]};
      }
      posts.push(JSON.parse(opts.body));
      if (postError) throw postError;
      return {job_id:"job"};
    },
  });
  vm.runInContext(archiveHelpers + source.slice(source.indexOf("async function openResumeConfirmation("),source.indexOf("function renderTaskFab(")),ctx);
  const job={job_id:"job",folder:"/offline",engine:"tycoon",llm_model:"offline",...settings.job};
  const flow=ctx.openResumeConfirmation(job);
  const click = async (selector, force=false)=>{
    const button=selector === "restart" ? restartButton : get(`[data-resume="${selector}"]`);
    button.dataset.resume=selector;
    if (force || (!button.disabled && !button.hidden)) await events.click({target:{closest:()=>button}});
  };
  const changeModel = (source, model) => {
    const select=get('[aria-label="继续任务使用的模型"]');
    select.value=JSON.stringify([source,model]);select.events.change();
  };
  return {get,posts,entered,flow,click,requests,changeModel};
}

test("continue defaults to the home model and submits its complete config reference",async()=>{
  const ui=confirmationContext({can_resume:true,reason:"复用已有结果",progress:{v42_stages:226,classified:198,scored:0}});
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(ui.get('[aria-label="继续任务使用的模型"]').value,JSON.stringify(["current","home-model"]));
  assert.match(ui.get(".resume-source").textContent,/当前配置.*current.invalid/);
  // 规格 02 T17：进度在「断点」一行，原因在「暂停原因」一行。
  assert.match(ui.get(".resume-checkpoint").textContent,/0 \/ \d+ 张已评级.*198 张已分类/);
  assert.doesNotMatch(ui.get(".resume-checkpoint").textContent,/226/);
  assert.match(ui.get(".resume-reason").textContent,/复用已有结果/);
  await ui.click("go");await ui.flow;
  assert.equal(ui.posts[0].model,"home-model");
  assert.equal(ui.posts[0].config_source,"current");
  assert.equal(ui.posts[0].config_revision,"current-revision");
});

test("same model IDs from different sources remain distinct and original is selectable",async()=>{
  const ui=confirmationContext({can_resume:true,reason:"复用"},null,{catalog:source=>({sources:[{source,revision:source,
    base_url:`https://${source}.invalid/v1`,model:"same-id",models:[{id:"same-id"}]}]})});
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(ui.get('[aria-label="继续任务使用的模型"]').options.length,3);
  ui.changeModel("original","same-id");
  assert.match(ui.get(".resume-source").textContent,/原任务配置.*original.invalid/);
  await ui.click("go");await ui.flow;
  assert.equal(ui.posts[0].config_source,"original");
  assert.equal(ui.posts[0].config_revision,"original");
});

test("pooled resume clearly selects every enabled supplier instead of one model",async()=>{
  const ui=confirmationContext({can_resume:true,reason:"复用"},null,{catalog:source=>({sources:[{source,
    revision:source,provider_pool:true,model:"a",models:[{id:"a"},{id:"b"}]}]})});
  await new Promise(resolve=>setImmediate(resolve));
  const select=ui.get('[aria-label="继续任务使用的模型"]');
  assert.equal(select.options.length,3);
  assert.equal(select.options[1].text,"当前勾选供应商并发（2 个配置）");
  assert.match(ui.get(".resume-source").textContent,/每个供应商使用各自配置的模型/);
  await ui.click("go");await ui.flow;
  assert.equal(ui.posts[0].config_source,"current");
});

test("identical original pool is omitted and an unstarted part does not claim lost scores",async()=>{
  const ui=confirmationContext({can_resume:true,reason:"该部分尚未开始",progress:{classified:0,scored:0}},null,
    {catalog:source=>({sources:[{source,revision:"same",same_as_current:source==="original",provider_pool:true,
      model:"a",models:[{id:"a"},{id:"b"}]}]})});
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(ui.get('[aria-label="继续任务使用的模型"]').options.length,2);
  assert.doesNotMatch(ui.get(".resume-reason").textContent,/有效评分：0/);
  await ui.click("close");await ui.flow;
});

test("continue chooses the earliest unfinished part of the latest project",()=>{
  const {ctx}=context();
  const jobs=[{job_id:"part10",project_id:"p",part_index:10,status:"cancelled",finished_at:30},
    {job_id:"part3",project_id:"p",part_index:3,status:"cancelled",finished_at:29},
    {job_id:"part1",project_id:"p",part_index:1,status:"done",finished_at:28}];
  assert.equal(ctx.latestResumableJob(jobs).job_id,"part3");
});

test("original catalogue failure does not hold up a ready current configuration",async()=>{
  let finish;const pending=new Promise(resolve=>{finish=resolve;});
  const ui=confirmationContext({can_resume:true,reason:"复用"},null,{catalog:source=>source==="original"?pending:
    {sources:[{source,revision:"current",base_url:"https://current.invalid/v1",model:"new",models:[{id:"new"}]}]}});
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(ui.get('[data-resume="go"]').disabled,false);
  finish({sources:[{source:"original",error:"旧服务商不可用"}]});
  await new Promise(resolve=>setImmediate(resolve));
  assert.match(ui.get(".decision-error").textContent,/旧服务商不可用/);
  assert.equal(ui.get('[data-resume="go"]').disabled,false);
  await ui.click("close");await ui.flow;
});

test("failed current catalogue is visible and never silently selects the original",async()=>{
  const ui=confirmationContext({can_resume:true,reason:"复用"},null,{catalog:source=>source==="current"?
    {sources:[{source,error:"无调用权限"}]}:{sources:[{source,revision:source,base_url:"https://original.invalid",model:"old",models:[{id:"old"}]}]}});
  await new Promise(resolve=>setImmediate(resolve));
  assert.match(ui.get(".decision-error").textContent,/无调用权限/);
  assert.equal(ui.get('[data-resume="go"]').disabled,true);
  await ui.click("go");assert.equal(ui.posts.length,0);
  ui.changeModel("original","old");
  await ui.click("go");await ui.flow;
  assert.equal(ui.posts[0].config_source,"original");
});

test("saved manual review requires no catalogue or API configuration",async()=>{
  const ui=confirmationContext({can_resume:true,restore_only:true,reason:"恢复人工复核"});
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(ui.requests.length,0);
  assert.equal(ui.get(".resume-model-label").hidden,true);
  await ui.click("go");await ui.flow;
  assert.equal(ui.posts[0].config_source,undefined);
});

test("changed API configuration requires reopening and cannot be resubmitted silently",async()=>{
  const error=Object.assign(new Error("API 配置已变化，请重新打开"),{data:{config_changed:true}});
  const ui=confirmationContext({can_resume:true,reason:"复用"},error);
  await new Promise(resolve=>setImmediate(resolve));
  await ui.click("go");
  assert.match(ui.get(".decision-error").textContent,/重新打开/);
  assert.equal(ui.get('[data-resume="go"]').disabled,true);
  await ui.click("go");assert.equal(ui.posts.length,1);
  await ui.click("close");await ui.flow;
});

test("returning from restart options restores the separate continue action",async()=>{
  const ui=confirmationContext({can_resume:true,can_restart:true,reason:"复用已有结果"});
  await new Promise(resolve=>setImmediate(resolve));
  await ui.click("restart");
  assert.equal(ui.get('[data-resume="go"]').textContent,"确认重新分析");
  assert.equal(ui.posts.length,0);
  await ui.click("restart");
  assert.equal(ui.get('[data-resume="go"]').textContent,"确认继续");
  await ui.click("go");await ui.flow;
  assert.equal(ui.posts.length,1);
  assert.equal(ui.posts[0].restart,false);
});

test("invalid checkpoint requires independent restart choice and second confirmation",async()=>{
  const ui=confirmationContext({can_resume:false,can_restart:true,reason:"断点损坏",photo_count:16,
    progress:{groups:1}});
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(ui.get('[data-resume="go"]').disabled,true);
  assert.match(ui.get(".resume-checkpoint").textContent,/1 批分组/);
  assert.match(ui.get(".resume-reason").textContent,/断点损坏/);
  await ui.click("go");assert.equal(ui.posts.length,0);
  await ui.click("restart");assert.equal(ui.posts.length,0);
  assert.equal(ui.get('[data-resume="go"]').textContent,"确认重新分析");
  assert.match(ui.get(".decision-cost").textContent,/16 张照片/);
  await ui.click("go");await ui.flow;
  assert.equal(ui.posts.length,1);assert.equal(ui.posts[0].restart,true);
  assert.deepEqual(ui.entered,["job"]);
});

test("resume conflict never silently turns the next continue click into restart",async()=>{
  const error=Object.assign(new Error("恢复校验失败"),{data:{restart_required:true}});
  const ui=confirmationContext({can_resume:true,can_restart:true,reason:"复用已有结果"},error);
  await new Promise(resolve=>setImmediate(resolve));
  await ui.click("go");
  assert.equal(ui.posts.length,1);assert.equal(ui.posts[0].restart,false);
  assert.equal(ui.get('[data-resume="go"]').disabled,true);
  assert.equal(ui.get('[data-resume="go"]').textContent,"确认继续");
  await ui.click("go");assert.equal(ui.posts.length,1);
  await ui.click("close");await ui.flow;
});

test("processing view initializes from saved progress before its first poll",()=>{
  const nodes=new Map();
  const node=id=>{
    if (!nodes.has(id)) nodes.set(id,{textContent:"",style:{},dataset:{},classList:{add(){},remove(){},toggle(){}}});
    return nodes.get(id);
  };
  let polls=0;
  const ctx=vm.createContext({$:node,document:{getElementById:()=>null},showView(){},mountWhenVisible(){},
    currentEngine:()=>"tycoon",stopPreviewDrain(){},buildPhotoWall(){},setStatus(){},
    startJobPolling(){polls++;},aiProgressUnit:()=>"批",basename:()=> "offline",fmtElapsed:()=> "0秒"});
  vm.runInContext(source.slice(source.indexOf("function resetScoreCards("),source.indexOf("function appendTerminalRow(")) + processing + apiDecision,ctx);
  ctx.enterProcessing("/offline","job",{folder:"/offline",ai_total:35,ai_done:32,label:"已恢复32批"});
  assert.equal(node("progress-count").textContent,"32 / 35 批");
  assert.equal(node("progress-pct").textContent,"91%");
  assert.equal(node("progress-label").textContent,"已恢复32批");
  assert.equal(polls,1);
});

test("continued scoring initializes title and photo counters before polling",()=>{
  const nodes=new Map();
  const node=id=>{
    if (!nodes.has(id)) nodes.set(id,{textContent:"",style:{},dataset:{},classList:{add(){},remove(){},toggle(){}}});
    return nodes.get(id);
  };
  const ctx=vm.createContext({$:node,document:{getElementById:node},showView(){},mountWhenVisible(){},
    currentEngine:()=>"tycoon",stopPreviewDrain(){},buildPhotoWall(){},setStatus(){},
    startJobPolling(){},aiProgressUnit:()=>"张",basename:()=> "offline",fmtElapsed:()=> "0秒"});
  vm.runInContext(source.slice(source.indexOf("function resetScoreCards("),source.indexOf("function appendTerminalRow(")) + processing + apiDecision,ctx);
  ctx.enterProcessing("/offline","job",{folder:"/offline",status:"pending",ai_stage:"scoring",ai_total:226,ai_done:11,label:"继续照片评分",display_progress:{stage:"scoring"}});
  assert.equal(node("proc-title").textContent,"offline");
  assert.match(node("proc-sub").textContent,/正在评级/);
  assert.equal(node("proc-title-eyebrow").textContent,"照片评分");
  assert.equal(node("progress-count").textContent,"11 / 226 张");
  assert.equal(node("proc-phase-status").textContent,"继续照片评分");
});

test("grouping lines distinguish failed, unknown and valid zero-group results",()=>{
  const rows=[];
  const ctx=vm.createContext({document:{getElementById:()=>({}),
    createElement:()=>({querySelector:()=>null})},escapeHtml:s=>s,appendTerminalRow:row=>rows.push(row)});
  vm.runInContext(source.slice(source.indexOf("function pushAiLine("),source.indexOf("function pushTerminalLine(")),ctx);
  for (const ai of [{group_status:"pending_retry"},{},{found_groups:0}]) {
    ctx.pushAiLine({ai_stage:"grouping",ai:{batch:1,total_batches:2,...ai}});
  }
  assert.match(rows[0].innerHTML,/待重试，成功结果已保留/);
  assert.match(rows[1].innerHTML,/识别中/);
  assert.doesNotMatch(rows[0].innerHTML+rows[1].innerHTML,/组相似/);
  assert.match(rows[2].innerHTML,/<strong>0<\/strong> 组相似/);
  ctx.pushAiLine({ai_stage:"picking", name:"solo.jpg", ai:{group_size:1}});
  assert.match(rows[3].innerHTML,/独照/);
  assert.doesNotMatch(rows[3].innerHTML,/1 张连拍组/);
});

test('resume and original-task reanalysis keep the task mode and send no preference override',async()=>{
  for(const restart of [false,true]) {
    for(const [fields,label] of [
      [{file_check_mode:'filename',selection_config:{file_check_mode:'content'}},'文件名检查'],
      [{file_check_mode:'content',selection_config:{file_check_mode:'filename'}},'内容检查'],
      [{selection_config:{file_check_mode:'filename'}},'文件名检查'],
      [{},'内容检查'],
    ]) {
      const ui=confirmationContext({can_resume:!restart,can_restart:true,reason:'fixture'},null,
        {job:{engine:'fast',mode:'rate',...fields}});
      await new Promise(resolve=>setImmediate(resolve));
      assert.match(ui.get('.resume-folder').textContent,new RegExp(label));
      if(restart)await ui.click('restart');
      await ui.click('go');await ui.flow;
      assert.equal(ui.posts.length,1);
      assert.equal(ui.posts[0].job_id,'job');
      assert.equal(ui.posts[0].restart,restart);
      assert.equal(Object.hasOwn(ui.posts[0],'selection_config'),false);
      assert.equal(Object.hasOwn(ui.posts[0],'file_check_mode'),false);
      assert.deepEqual(ui.entered,['job']);
    }
  }
});

test('home does not claim a checkpoint has been saved without a valid record',()=>{
  const {ctx,node}=context();
  const job = {job_id:'saved',folder:'/fixture',status:'interrupted'};
  ctx.renderLandingResume([job]);
  assert.equal(node('landing-resume-summary').textContent,'已中止');
  ctx.renderLandingResume([{...job,autosave_at:12,autosave_status:"保存失败"}]);
  assert.equal(node('landing-resume-summary').textContent,'已中止');
});

test('running chip points at the working part, not a queued later part of the same project',()=>{
  const fn = source.slice(source.indexOf('function renderRunningJob('), source.indexOf('function renderLandingResume('));
  const parts = new Map();
  const chip = {hidden:true,dataset:{},querySelector:sel=>{if(!parts.has(sel)) parts.set(sel,{textContent:'',classList:{toggle(){}}});return parts.get(sel);}};
  const ctx = vm.createContext({$:()=>chip,basename:p=>p.split('/').pop(),processingJobId:'',document:{body:{dataset:{view:'landing'}}},
    taskNeedsReview:j=>j.status==='done(ai-review)'});
  vm.runInContext(running + fn, ctx);
  // 列表按创建时间倒序：排队的第 3 部分排在正在评级的第 2 部分前面，且被激活。
  const jobs = [
    {job_id:'sea-p3',project_id:'sea',part_index:3,status:'queued',active:true,folder:'/x/sea',total:8},
    {job_id:'sea-p2',project_id:'sea',part_index:2,status:'grouping',ai_stage:'scoring',ai_done:3,ai_total:8,folder:'/x/sea',total:8},
    {job_id:'sea-p1',project_id:'sea',part_index:1,status:'done',folder:'/x/sea'}];
  ctx.renderRunningJob(jobs);
  assert.equal(chip.hidden,false);
  assert.equal(chip.dataset.job,'sea-p2');
  assert.equal(parts.get('.num').textContent,'3 / 8');
  assert.match(parts.get('.lbl').textContent,/第 2 部分/);
  // 没有正在处理的部分时，仍显示排队的部分（行为不变）。
  ctx.renderRunningJob([jobs[0], jobs[2]]);
  assert.equal(chip.dataset.job,'sea-p3');
  // 另一个任务正在处理时，不跨任务替换被激活的排队部分。
  ctx.renderRunningJob([jobs[0], {job_id:'other',status:'grouping',folder:'/x/o',total:2,done:1}]);
  assert.equal(chip.dataset.job,'sea-p3');
});

test('a fresh scan starts the log with 开始读取照片文件夹; continued or progressed jobs do not',()=>{
  const nodes=new Map(),rows=[];
  const node=id=>{if(!nodes.has(id))nodes.set(id,{textContent:"",style:{},dataset:{},classList:{add(){},remove(){},toggle(){}}});return nodes.get(id);};
  const el=()=>({dataset:{},append(...items){this.items=items;},set textContent(v){this._t=v;},get textContent(){return this._t;}});
  const ctx=vm.createContext({$:node,document:{getElementById:node,createElement:()=>({dataset:{},children:[],append(...c){this.children.push(...c);},textContent:""})},
    showView(){},mountWhenVisible(){},currentEngine:()=>"fast",stopPreviewDrain(){},buildPhotoWall(){},setStatus(){},startJobPolling(){},
    aiProgressUnit:()=>"张",basename:()=>"day",fmtElapsed:()=>"0秒",appendTerminalRow:row=>rows.push(row)});
  vm.runInContext(source.slice(source.indexOf("function resetScoreCards("),source.indexOf("function appendTerminalRow(")) + processing + apiDecision,ctx);
  ctx.enterProcessing("/photos/day","job",{folder:"/photos/day",status:"scanning",done:0,total:0});
  assert.equal(rows.length,1);assert.equal(rows[0].children[1].textContent,"开始读取照片文件夹");
  for (const snap of [{status:"pending",ai_stage:"scoring",ai_done:11,ai_total:226},{status:"scanning",scan_done:40,total:200},{status:"grouping",done:3}]) {
    rows.length=0;ctx.enterProcessing("/photos/day","job",{folder:"/photos/day",...snap});assert.equal(rows.length,0,JSON.stringify(snap));
  }
});

for (const [search, expected] of [['?switched=1&backup=1','已切换数据目录，设置已备份。'],['?switched=1&backup=0','已切换数据目录。'],['',null],['?switched=0',null]]) {
  test(`data directory switch notice from native reload: ${search || 'none'}`, async()=>{
    const notes=[],urls=[];
    const ctx=vm.createContext({renderRecent(){},setStatus(){},restoreUiPreferences:async()=>{},$:()=>({value:""}),showView(){},
      history:{replaceState:(_s,_t,url)=>urls.push(url)},location:{pathname:'/',search,hash:''},URLSearchParams,toast:t=>notes.push(t),
      TaskParts:{updateJobs(){},restoreHome(){}},renderLandingResume(){},fetchJSON:async()=>({jobs:[],projects:{}})});
    vm.runInContext(settingsViews + source.slice(source.indexOf("async function bootstrap("),source.indexOf("const WM =")),ctx);
    await ctx.bootstrap();
    assert.deepEqual(notes.filter(n=>/数据目录/.test(n)), expected ? [expected] : []);
    assert.equal(urls[0],'/'); // 参数随即去掉，刷新不会再提示
  });
}
