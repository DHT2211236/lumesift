import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import vm from "node:vm";
import test from "node:test";

const source = readFileSync(new URL("../static/app.js", import.meta.url), "utf8");
const policy = source.slice(source.indexOf("function taskRequiresApiDecision("), source.indexOf('let modelDecisionJob ='));
const notices = source.slice(source.indexOf("function taskNoticeKey("), source.indexOf("function drainTaskNotify("));

test("only backend-approved account pauses may open a decision popup", () => {
  const context = vm.createContext({});
  vm.runInContext(policy, context);
  const allowed = {status:"paused", api_popup:true, error_kind:"api_balance"};
  assert.equal(context.taskRequiresApiDecision(allowed), true);
  assert.equal(context.taskRequiresApiDecision({...allowed,error_kind:"api_authentication"}),true);
  for (const kind of ["retry","content_rejected","api_configuration",""]) {
    assert.equal(context.taskRequiresApiDecision({...allowed,error_kind:kind}), false);
  }
  assert.equal(context.taskRequiresApiDecision({...allowed,status:"error"}), true);
  assert.equal(context.taskRequiresApiDecision({...allowed,status:"done"}), false);
  assert.equal(context.taskRequiresApiDecision({...allowed,api_popup:false}), false);
  assert.equal(context.taskRequiresApiDecision({status:"paused",pause_reason:"429 timeout"}), false);
});

test("polling suppresses all nonaccount notices and deduplicates one pause", () => {
  const context = vm.createContext({Map,Set,JSON,prevJobStates:new Map(),taskNotifyArmed:false,
    taskNotifyQueue:[],notifiedJobStates:new Set(),drainTaskNotify(){}});
  vm.runInContext(policy + notices, context);
  const jobs = ["done","done(ai-review)","done(prescreen)","error","interrupted"].map((status,index)=>({job_id:String(index),status}));
  jobs.push({job_id:"format",status:"paused",api_popup:false,error_kind:"retry"});
  jobs.push({job_id:"moderation",status:"paused",api_popup:false,error_kind:"content_rejected"});
  jobs.push({job_id:"balance",status:"paused",api_popup:true,error_kind:"api_balance",paused_at:100});
  context.detectJobTransitions(jobs);
  context.detectJobTransitions(jobs);
  assert.equal(context.taskNotifyQueue.length,1);
  assert.equal(context.taskNotifyQueue[0].job_id,"balance");
});

test("direct decision entry also refuses nonaccount failures", async () => {
  const toasts = [];
  const context = vm.createContext({toast:value=>toasts.push(value)});
  const start = source.indexOf("async function showModelDecision(");
  const end = source.indexOf("\n}\n",start)+3;
  vm.runInContext(policy + source.slice(start,end),context);
  await context.showModelDecision({status:"paused",api_popup:false,error_kind:"retry"});
  assert.equal(toasts.length,1);
});

test("configuration failure uses inline controls and clears them when task changes", () => {
  const actions = {hidden:true,dataset:{}}, labels=[];
  const context = vm.createContext({document:{getElementById:()=>actions},setStatus:label=>labels.push(label)});
  vm.runInContext(policy,context);
  context.renderApiConfigurationNotice([{active:true,status:"error",error_kind:"api_configuration",job_id:"cfg"}]);
  assert.equal(actions.hidden,false);
  assert.equal(actions.dataset.job,"cfg");
  assert.match(labels[0],/断点已保存/);
  context.renderApiConfigurationNotice([{active:true,status:"grouping",job_id:"running"}]);
  assert.equal(actions.hidden,true);
  assert.equal(actions.dataset.job,"");
});

test("queued notices are checked again before display", () => {
  const body = source.slice(source.indexOf("function drainTaskNotify("),source.indexOf("async function showTaskNotifyDialog("));
  assert.match(body,/taskRequiresApiDecision\(j\)/);
});

test("all API settings entries share a route without changing the new task mode", () => {
  const handlers={}, providers={focus(){this.focused=true;}};
  const actions={dataset:{job:"cfg"}}, resumed=[];
  let refreshed=0, view="";
  const element = id => id === "provider-manager" ? providers : id === "api-config-actions" ? actions :
    {addEventListener:(_name,fn)=>handlers[id]=fn};
  const context=vm.createContext({document:{getElementById:element},$:element,
    window:{refreshProviders:async()=>{refreshed++;}},showView:value=>view=value,
    resumeTask:(...args)=>resumed.push(args)});
  const start=source.indexOf('function openProviderSettings()');
  const end=source.indexOf("if (keyBtn) {",start);
  vm.runInContext(source.slice(start,end),context);
  const apiEntries = ["api-config-settings", "workspace-provider-settings", "home-api-settings", "proc-api-settings"];
  for (const id of apiEntries) {
    assert.equal(handlers[id], handlers["api-config-settings"]);
    handlers[id]();
  }
  assert.equal(view,"providers");
  assert.equal(refreshed,apiEntries.length);
  assert.equal(providers.focused,true);
  handlers["api-config-resume"]();
  assert.deepEqual(resumed,[["cfg",true]]);
});

test("background account notices leave navigation available and still show in the matching task", async () => {
  const job = {job_id:"paused",status:"paused",api_popup:true,error_kind:"api_authentication"};
  const shown = [];
  const context = vm.createContext({document:{body:{dataset:{view:"landing"}},querySelector:()=>null},
    localStorage:{setItem(){}},TASK_NOTICE_STORAGE:"notice",lastJobs:[job],taskNotifyShowing:false,
    taskNotifyQueue:[job],notifiedJobStates:new Set(),processingJobId:job.job_id,
    showTaskNotifyDialog:async item=>shown.push(item.job_id)});
  const start = source.indexOf("function drainTaskNotify(");
  const end = source.indexOf("async function showTaskNotifyDialog(",start);
  vm.runInContext(policy + notices + source.slice(start,end),context);
  context.drainTaskNotify();
  assert.deepEqual(shown,[]);
  context.document.body.dataset.view = "processing";
  context.processingJobId = "another-task";
  context.drainTaskNotify();
  assert.deepEqual(shown,[]);
  context.processingJobId = job.job_id;
  context.drainTaskNotify();
  assert.deepEqual(shown,[job.job_id]);
  assert.equal(context.taskNotifyQueue.length,0);
});


