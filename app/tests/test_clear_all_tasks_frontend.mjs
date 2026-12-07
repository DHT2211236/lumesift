import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import vm from "node:vm";
import test from "node:test";

const source = readFileSync(new URL("../static/app.js", import.meta.url), "utf8");
const code = source.slice(source.indexOf("async function deleteTasks("), source.indexOf("function openTaskPanel("));

function harness(overrides = {}) {
  const button = {disabled:false, textContent:"清空全部任务"};
  const calls = [], messages = [], views = [], resumes = [];
  const ctx = vm.createContext({$:()=>button, tasksClearPending:false,
    document:{body:{dataset:{view:"landing"}},createDocumentFragment:()=>({append(){}}),createElement:()=>({})},
    basename:()=>"",
    lastJobs:[{job_id:"review"},{job_id:"running"}], taskNotifyQueue:[{job_id:"review"}],
    prevJobStates:new Map([["review",{}]]), notifiedJobStates:new Set(['["review","done"]']),
    TASK_NOTICE_STORAGE:"notices", localStorage:{setItem(){}},
    confirmDialog:async()=>true, fetchJSON:async(url,opts)=>{
      calls.push(JSON.parse(opts.body));
      return {deleted:["review","running"],active_deleted:true};
    }, setTimeout:fn=>fn(), stopJobPolling(){},currentGroup:{},lastSession:{},
    showView:view=>views.push(view),setStatus(){},renderTaskList(){},renderTaskFab(){},
    renderLandingResume:jobs=>resumes.push(jobs.map(j=>j.job_id)),
    refreshTasks:async()=>{},toast:message=>messages.push(message),...overrides});
  vm.runInContext(code,ctx);
  return {ctx,button,calls,messages,views,resumes};
}

test("clear all sends every task and clears active view, notices and resume entry", async()=>{
  const h=harness();
  await h.ctx.deleteTasks(["review","running"],{clearAll:true});
  assert.deepEqual(h.calls,[{job_ids:["review","running"],clear_all:true}]);
  assert.equal(h.ctx.lastJobs.length,0);
  assert.equal(h.ctx.taskNotifyQueue.length,0);
  assert.equal(h.ctx.prevJobStates.size,0);
  assert.equal(h.ctx.notifiedJobStates.size,0);
  assert.deepEqual(h.views,["landing"]);
  assert.equal(h.resumes[0].length,0);
  assert.equal(h.button.disabled,true);
  assert.equal(h.ctx.tasksClearPending,false);
});

test('deleting a merged parent submits its physical child IDs only',async()=>{
  const h=harness({lastJobs:[{job_id:'review'},{job_id:'running'}],
    taskDisplayJobs:()=>[{job_id:'project:p',child_job_ids:['review','running']}]});
  await h.ctx.deleteTasks(['project:p']);
  assert.deepEqual(h.calls,[{job_ids:['review','running'],clear_all:false}]);
  assert.equal(h.calls[0].job_ids.some(id=>id.startsWith('project:')),false);
});

test("clear all waits for stopped workers using the same confirmed snapshot", async()=>{
  const payloads=[];
  const h=harness({fetchJSON:async(url,opts)=>{
    payloads.push(JSON.parse(opts.body));
    return payloads.length===1 ? {pending:["running"],deleted:[]}
      : {deleted:["review","running"],active_deleted:true};
  }});
  await h.ctx.deleteTasks(["review","running"],{clearAll:true});
  assert.equal(payloads.length,2);
  assert.deepEqual(payloads[0],payloads[1]);
  assert.equal(h.ctx.lastJobs.length,0);
  assert.equal(h.button.textContent,"清空全部任务");
});

test("cancel confirmation leaves all tasks untouched", async()=>{
  const h=harness({confirmDialog:async()=>false});
  await h.ctx.deleteTasks(["review","running"],{clearAll:true});
  assert.equal(h.calls.length,0);
  assert.equal(h.ctx.lastJobs.length,2);
  assert.equal(h.button.disabled,false);
});

test("duplicate clicks cannot create overlapping confirmations or deletes", async()=>{
  let resolve, confirmations=0;
  const h=harness({confirmDialog:()=>{confirmations++;return new Promise(done=>resolve=done);}});
  const first=h.ctx.deleteTasks(["review","running"],{clearAll:true});
  await h.ctx.deleteTasks(["review","running"],{clearAll:true});
  assert.equal(confirmations,1);
  resolve(true);await first;
  assert.equal(h.calls.length,1);
});

test("server failure preserves tasks and restores button for retry", async()=>{
  const h=harness({fetchJSON:async()=>{throw Error("保存失败");}});
  await h.ctx.deleteTasks(["review","running"],{clearAll:true});
  assert.equal(h.ctx.lastJobs.length,2);
  assert.equal(h.views.length,0);
  assert.equal(h.button.disabled,false);
  assert.match(h.messages[0],/未能确认清理结果.*保存失败/);
});

test("clear button uses the complete list rather than the old deletion filter",()=>{
  assert.match(source,/task-clear-old"\)\.addEventListener\("click", \(\) => deleteTasks\(lastJobs\.map/);
  assert.match(source,/disabled = tasksClearPending \|\| !jobs.length/);
});
