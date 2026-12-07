import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import vm from "node:vm";
import test from "node:test";

const source = readFileSync(new URL("../static/app.js", import.meta.url), "utf8");
const helpers = source.slice(source.indexOf("function aiProgressUnit("), source.indexOf("let modelDecisionJob ="));
const header = source.slice(source.indexOf("let processingSnapshot ="), source.indexOf("const CAT_LABEL ="));
const context = vm.createContext({Date});
vm.runInContext(helpers, context);

test("idle engine badge leaves room for the workspace while actionable status stays visible", () => {
  const badge = {hidden:false, classList:{remove(){}, add(){}}};
  const text = {};
  const status = vm.createContext({$:id => id === "status-badge" ? badge : text});
  vm.runInContext(source.slice(source.indexOf("function setStatus("),
    source.indexOf("function showView(")), status);
  status.setStatus("引擎就绪");
  assert.equal(badge.hidden, true);
  status.setStatus("API 配置需要检查，断点已保存", "waiting");
  assert.equal(badge.hidden, false);
  assert.match(text.textContent, /API 配置/);
  status.setStatus("准备就绪");
  assert.equal(badge.hidden, true);
  status.setStatus("已读取 500 个文件 · 待处理");
  assert.equal(badge.hidden, false);
});

function installProcessingTests(ctx) {
  Object.assign(ctx, {lastJobs:[], renderRunningJob(){}, mountWhenVisible(){}, basename:path=>(path || "").split("/").pop()});
  for (const id of ["btn-cancel-job", "skip-notice"])
    ctx.$(id).classList.toggle = () => {};
  vm.runInContext(helpers + header + source.slice(source.indexOf("async function refreshJob("), source.indexOf('$("btn-cancel-job").addEventListener')), ctx);
}

test("phase counters use batches, groups and photos", () => {
  assert.equal(context.aiProgressUnit({ai_stage:"grouping"}), "批");
  assert.equal(context.aiProgressUnit({ai_stage:"picking"}), "组");
  assert.equal(context.aiProgressUnit({ai_stage:"scoring"}), "张");
});

test("old inflated checkpoint counts use explicit phase progress", () => {
  const old = {checkpoint_completed:26, ai_done:13, ai_total:14, ai_stage:"grouping"};
  assert.equal(context.checkpointLabel(old), " · 已保存 13 批进度");
  assert.equal(context.checkpointLabel({...old, checkpoint_unit:"批", checkpoint_completed:12}), " · 已保存 12 批进度");
  assert.equal(context.checkpointLabel({checkpoint_completed:26}), "");
  assert.equal(context.autosaveLabel({status:"paused", autosave_status:"已保存"}), "已保存，任务已暂停");
  assert.equal(context.autosaveLabel({status:"error", autosave_status:"失败"}), "已保存，任务已中断");
  assert.equal(context.autosaveLabel({status:"error", autosave_status:"保存失败"}), "保存失败");
});

test("paused tasks suppress retry countdown and active waits expire clearly", () => {
  const job = {status:"grouping",retry_status:{reason:"模型限流",retry_at:1010}};
  assert.equal(context.retryWaitText(job,1000), "模型限流 · 10 秒后自动重试");
  assert.match(context.retryWaitText(job,1011), /正在重试或等待请求名额/);
  assert.equal(context.retryWaitText({...job,status:"paused"},1000), "");
});

test("pause summary distinguishes capacity from auth and quota errors", () => {
  assert.match(context.modelFailureText({error_kind:"content_rejected"}), /内容审核拒绝.*继续其余任务/);
  assert.match(context.modelFailureText({pause_reason:"400 - {'error':{'code':'1301'}}"}), /内容审核拒绝/);
  assert.match(context.modelFailureText({pause_reason:"Error code: 429 - 1305 当前访问量过大"}), /访问量过大/);
  assert.match(context.modelFailureText({pause_reason:"429 insufficient_quota 余额不足"}), /余额或额度不足/);
  assert.match(context.modelFailureText({error:"401 authentication"}), /认证失败/);
  assert.doesNotMatch(context.modelFailureText({pause_reason:"429 {'error':{'code':1305}}"}), /\{|1305/);
});

test("v42 saved stages are not shown as completed scores", () => {
  assert.match(context.checkpointLabel({checkpoint_stage:"v42_stages",checkpoint_completed:226}), /226 条中间记录/);
  const label = context.checkpointLabel({checkpoint_stage:"v42_stages",checkpoint_completed:226,
    scoring_progress:{classified:180,scored:0}});
  assert.match(label, /已分类 180 张/);
  assert.match(label, /已出分 0 张/);
  assert.doesNotMatch(label, /226 张/);
  assert.match(context.modelFailureText({pause_reason:"模型响应连续未通过评分合同校验：输出额度耗尽"}), /任务已暂停并保存进度/);
});

test("pause rendering clears stale ETA and refreshes saved status", async () => {
  const nodes = new Map();
  const node = id => {
    if (!nodes.has(id)) nodes.set(id, {textContent:"old ETA",style:{},dataset:{},classList:{add(){},remove(){}}});
    return nodes.get(id);
  };
  const job = {status:"paused",ai_stage:"grouping",ai_done:13,ai_total:14,
    scan_done:98,scan_total:98,autosave_status:"paused",events:[],skipped_count:0};
  const ctx = vm.createContext({Date, Map, Set,
    $:node, document:{body:{dataset:{}},getElementById:node},
    fetchJSON:async()=>job,streamSeq:0,jobPollFailStreak:0,jobPollFailToasted:false,
    jobPollEpoch:0,cancellingJob:false,processingJobId:"",
    wallByPath:new Map(),lastAiStage:"grouping",fmtElapsed:()=>"2分钟",
    stopPreviewDrain(){},bumpCounter(){},setStatus(){},refreshTasks(){},
  });
  installProcessingTests(ctx);
  await ctx.refreshJob();
  assert.equal(node("proc-eta").textContent, "");
  assert.equal(node("progress-count").textContent, "13 / 14 批");
  assert.match(node("proc-autosave").textContent,/已保存，任务已暂停/);
  assert.match(node("proc-sub").textContent,/已暂停/);
});

test('failed poll switches the processing button to continue before returning', async()=>{
  const nodes=new Map();
  const node=id=>{
    if (!nodes.has(id)) nodes.set(id,{textContent:'',style:{},dataset:{},classList:{add(){},remove(){}}});
    return nodes.get(id);
  };
  const job={job_id:'failed-cache',status:'error',worker_active:false,events:[],error:'disk full'};
  const resumed=[];
  const ctx=vm.createContext({Date,Map,Set,$:node,document:{body:{dataset:{}},getElementById:node},
    fetchJSON:async()=>job,streamSeq:0,jobPollFailStreak:0,jobPollFailToasted:false,jobPollEpoch:0,
    cancellingJob:false,processingJobId:'failed-cache',lastAiStage:'',ProcessingView:{update(){}},
    stopPreviewDrain(){},stopJobPolling(){},bumpCounter(){},setStatus(){},refreshTasks(){},
    resumeTask:async id=>resumed.push(id)});
  ctx.fmtElapsed = () => "0秒";
  installProcessingTests(ctx);
  await ctx.refreshJob();
  assert.equal(node('btn-cancel-job').textContent,'继续任务');
  assert.equal(node('btn-cancel-job').dataset.resumeJob,'failed-cache');
  assert.match(node('proc-error').textContent,/disk full/);
  assert.doesNotMatch(node('proc-sub').textContent,/断点已保存/);
  job.autosave_at = 100;
  job.autosave_status = "已保存";
  await ctx.refreshJob();
  assert.match(node('proc-sub').textContent,/断点已保存/);
  job.autosave_status = "保存失败";
  await ctx.refreshJob();
  assert.doesNotMatch(node('proc-sub').textContent,/断点已保存/);
  ctx.fetchJSON=()=>assert.fail('continue must not post cancel');
  await ctx.cancelProcessingJob();
  assert.deepEqual(resumed,['failed-cache']);
});

test("automatic supplements use one top-left status and clear it after recovery or task change", async () => {
  const nodes = new Map();
  const node = id => {
    if (!nodes.has(id)) nodes.set(id, {textContent:"",style:{},dataset:{},classList:{add(){},remove(){}}});
    return nodes.get(id);
  };
  const job = {job_id:"auto",status:"grouping",ai_stage:"scoring",ai_done:21,ai_total:372,
    scan_done:372,scan_total:372,events:[],skipped_count:0,scoring_progress:{retrying:6}};
  const ctx = vm.createContext({Date,Map,Set,$:node,document:{body:{dataset:{}},getElementById:node},
    fetchJSON:async()=>job,streamSeq:0,jobPollFailStreak:0,jobPollFailToasted:false,jobPollEpoch:0,
    cancellingJob:false,processingJobId:"auto",wallByPath:new Map(),lastAiStage:"scoring",
    fmtElapsed:()=>"",stopPreviewDrain(){},bumpCounter(){},setStatus(){},refreshTasks(){}});
  installProcessingTests(ctx);
  await ctx.refreshJob();
  assert.equal(node("proc-score-status").hidden,false);
  assert.equal(node("proc-score-status").textContent,"正在评分 21/372 · 自动补评 6 张 · 进度已保存");
  assert.doesNotMatch(node("proc-phase-status").textContent,/未经人工校准|暂定|待复核/);
  job.scoring_progress.retrying=0;
  await ctx.refreshJob();
  assert.equal(node("proc-score-status").hidden,true);
  assert.equal(node("proc-score-status").textContent,"");
  job.ai_stage="picking";job.scoring_progress.retrying=6;
  ctx.lastAiStage="picking";
  await ctx.refreshJob();
  assert.equal(node("proc-score-status").hidden,true);
});

test("resume ETA uses new results rather than historical completed counts", async()=>{
  const nodes=new Map();
  const node=id=>{
    if (!nodes.has(id)) nodes.set(id,{textContent:"",style:{},dataset:{},classList:{add(){},remove(){}}});
    return nodes.get(id);
  };
  const job={status:"grouping",ai_stage:"scoring",ai_done:149,ai_total:380,ai_run_done:0,ai_elapsed:5,
    scan_done:908,scan_total:908,events:[],skipped_count:0};
  const ctx=vm.createContext({Date,Map,Set,$:node,document:{body:{dataset:{}},getElementById:node},
    fetchJSON:async()=>job,streamSeq:0,jobPollFailStreak:0,jobPollFailToasted:false,jobPollEpoch:0,
    cancellingJob:false,processingJobId:"",wallByPath:new Map(),lastAiStage:"scoring",fmtElapsed:n=>`${Math.round(n)}秒`,
    stopPreviewDrain(){},bumpCounter(){},setStatus(){},refreshTasks(){}});
  installProcessingTests(ctx);
  await ctx.refreshJob();
  assert.equal(node("progress-count").textContent,"149 / 380 张");
  assert.match(node("proc-eta").textContent,/估算/);
  job.ai_done=152; job.ai_run_done=3; job.ai_elapsed=30;
  await ctx.refreshJob();
  assert.match(node("proc-eta").textContent,/2280秒/);
});

for (const status of ["pending","checking","hashing","grouping"]) {
  test(`continued scoring stays in scoring view during ${status}`,async()=>{
    const nodes=new Map();
    const node=id=>{
      if (!nodes.has(id)) nodes.set(id,{textContent:"",style:{},dataset:{},classList:{add(){},remove(){}}});
      return nodes.get(id);
    };
    const job={status,ai_stage:"scoring",ai_done:11,ai_total:226,scan_done:246,scan_total:246,
      autosave_status:"已保存",events:[],skipped_count:0,label:"继续照片评分",
      folder:"/photos", display_progress:{stage:"scoring"}};
    const ctx=vm.createContext({Date,Map,Set,$:node,document:{body:{dataset:{}},getElementById:node},
      fetchJSON:async()=>job,streamSeq:0,jobPollFailStreak:0,jobPollFailToasted:false,jobPollEpoch:0,
      cancellingJob:false,processingJobId:"",wallByPath:new Map(),lastAiStage:"scoring",fmtElapsed:()=>"2分钟",
      stopPreviewDrain(){},bumpCounter(){},setStatus(){},refreshTasks(){}});
    installProcessingTests(ctx);
    await ctx.refreshJob();
    assert.equal(node("proc-title").textContent,"photos");
    assert.match(node("proc-sub").textContent,/正在评级/);
    assert.equal(node("proc-title-eyebrow").textContent,"照片评分");
    assert.equal(node("progress-count").textContent,"11 / 226 张");
    assert.match(node("progress-label").textContent,/评分目标 226/);
    assert.doesNotMatch(node("proc-phase-status").textContent,/分组/);
  });
}
