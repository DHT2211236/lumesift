import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import vm from "node:vm";
import test from "node:test";

const source = readFileSync(new URL("../static/app.js", import.meta.url), "utf8");
const between = (start, end) => source.slice(source.indexOf(start), source.indexOf(end));

function harness(overrides = {}) {
  const nodes = new Map(), cleared = [], images = [], events = {}, entered = [];
  const reviewMain = {hidden:false};
  function node(id) {
    if (id === "wm-modal" || id.startsWith("workspace-")) return null;
    if (id === "review-main") return reviewMain;
    if (id === "lightbox-content") return {content:{append(){}}};
    if (!nodes.has(id)) nodes.set(id, {id, value:"",children:[{}], attrs:{src:"photo",srcset:"photo2"},
      classList:{add(){},remove(){},toggle(){},contains(){return true;}}, style:{},dataset:{},
      replaceChildren(){this.children=[];}, removeAttribute(name){delete this.attrs[name];},
      remove(){this.removed=true;}, focus(){}, querySelector:()=>null});
    return nodes.get(id);
  }
  for (let i=0; i<20; i++) images.push(node(`photo-${i}`));
  const context = vm.createContext({$:node, photoViewsReleased:false, photoViewEpoch:0, arenaPage:null, statisticsPage:null,
    SETTINGS_VIEWS:["prefs","providers","storage","about"],VIEWS:["landing","processing","ai-review","prefs","providers","storage","about"],history:{state:{},pushState(){}},location:{pathname:"/"},
    PARKABLE_VIEWS:[],parkedViews:{querySelectorAll:()=>[]},
    window:{addEventListener:(name,fn)=>events[name]=fn,scrollTo(){}},
    document:{getElementById:node,querySelectorAll:()=>images,querySelector:()=>null,documentElement:{dataset:{}},body:{dataset:{},classList:{remove(){}}}},
    wallCells:[{}],wallByPath:new Map([["photo",{}]]),wallBatchByPath:new Map([["photo",{}]]),wallGroupByPath:new Map([["photo",{}]]),wallQueue:[{}],
    currentAiBatch:{paths:["photo"]},currentAiBatchPaths:new Set(["photo"]),
    currentAiGroupPaths:new Set(["photo"]),currentAiPath:"photo",currentAiGroupBest:"photo",
    aiReratePollTimer:7,clearInterval:id=>cleared.push(id),stopJobPolling:()=>cleared.push("job"),
    stopWallDrain:()=>cleared.push("wall"),updateTitle(){},renderArchiveDestination(){},updateWorkspaceSummary(){},refreshHomeEstimates(){},aiReviewData:{job_id:"job",photo_items:[{}]},
    aiRerateTask:{status:"running"},lastSession:{},currentGroup:{},
    aiRedoSet:new Set([0]),prescreenItems:[{}],recentWinners:["photo"],
    lbItem:{},lbItems:[{}],lbIndex:0,lbScrollPosition:null,lbPending:null,lbFocus:null,clearArenaAllPreview(){},
    lastJobs:[{job_id:"job",active:true}],taskDisplayJobs:jobs=>jobs,enterTask:async id=>entered.push(id),toast(){},...overrides});
  vm.runInContext(between("function showView(", "// =================================================================\n// 基础工具"), context);
  vm.runInContext(between("function resetScoreCards(", "function appendTerminalRow("), context);
  vm.runInContext(between("function closeLightbox(", "function stepLightbox("), context);
  return {context,node,images,cleared,events,entered};
}

test("home releases images, DOM, observations and display timers", () => {
  const h = harness();
  h.context.showView("landing");
  assert.equal(h.context.aiReviewData,null);
  assert.equal(h.context.lastSession,null);
  assert.equal(h.context.currentGroup,null);
  assert.equal(h.context.wallByPath.size,0);
  assert.equal(h.context.wallBatchByPath.size,0);
  assert.equal(h.context.wallGroupByPath.size,0);
  assert.equal(h.context.lbItems.length,0);
  assert.equal(h.context.lbIndex,-1);
  assert.equal(h.context.aiRedoSet.size,0);
  assert.ok(h.images.every(image=>!image.attrs.src&&!image.attrs.srcset));
  assert.equal(h.node("ai-review-groups").children.length,0);
  assert.equal(h.node("proc-wall").children.length,0);
  assert.deepEqual(h.cleared,[7,"job","wall"]);
  assert.equal(h.context.photoViewsReleased,true);
});

test("back navigation reloads released task through normal task entry", async () => {
  const h = harness();
  h.context.showView("landing");
  h.events.popstate({state:{view:"ai-review"}});
  await Promise.resolve();
  assert.deepEqual(h.entered,["job"]);
});

test("entering review releases processing resources and keeps new review data", () => {
  const h = harness();
  h.context.showView("ai-review");
  assert.equal(h.context.aiReviewData.job_id,"job");
  assert.equal(h.context.wallCells.length,0);
  assert.equal(h.context.photoViewsReleased,false);
});

test("returning home invalidates an in-flight review response", async () => {
  let finish;
  const pending = new Promise(resolve=>finish=resolve);
  let rendered = 0;
  const h = harness({fetchJSON:()=>pending,currentMode:"rate",renderAiReview:()=>rendered++});
  vm.runInContext(between("async function enterAiReview(", "function aiReviewPhotoState("), h.context);
  const entering = h.context.enterAiReview({mode:"rate"});
  h.context.showView("landing");
  finish({ready:true,job_id:"job",groups:[],photo_items:Array.from({length:1000},()=>({}))});
  await entering;
  assert.equal(rendered,0);
  assert.equal(h.context.aiReviewData,null);
});

test("late supplementary polling cannot repopulate an unloaded page", async () => {
  let finish;
  const pending = new Promise(resolve=>finish=resolve);
  let rendered = 0;
  const h = harness({fetchJSON:()=>pending,aiReratePollTimer:null,setInterval:()=>9,
    updateAiReviewActions(){},renderAiReview:()=>rendered++});
  vm.runInContext(between("function pollAiRerate(", '$("btn-ai-rerate")?.addEventListener'),h.context);
  h.context.pollAiRerate("job");
  h.context.showView("landing");
  finish({task:{status:"done"}});
  await Promise.resolve();
  await Promise.resolve();
  assert.equal(rendered,0);
  assert.equal(h.context.aiRerateTask,null);
});
