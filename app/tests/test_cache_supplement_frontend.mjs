import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import vm from "node:vm";
import test from "node:test";

const source = readFileSync(new URL("../static/app.js", import.meta.url), "utf8");
const between = (start, end) => source.slice(source.indexOf(start), source.indexOf(end));

function harness() {
  const nodes = new Map(), calls = [], messages = [], dialogs = [];
  const control = () => ({hidden:false, disabled:false, checked:false, textContent:"", handlers:{},dataset:{},focus(){},
    addEventListener(name, fn){this.handlers[name]=fn;}});
  const element = () => ({dataset:{}, hidden:false, disabled:false, textContent:"", handlers:{}, append(){},
    classList:{toggle(name, value){this[name]=value;}},
    setAttribute(){}, addEventListener(name, fn){this.handlers[name]=fn;},
    showModal(){this.open=true;}, close(){this.open=false;}, remove(){this.removed=true;},
    querySelector(selector){return this.nodes[selector];},
    querySelectorAll(selector){return selector === "button" ? [this.nodes.close,this.nodes["[data-dismiss]"],this.nodes["[data-clear]"]] : [this.nodes.close,this.nodes["[data-dismiss]"]];},
    nodes:Object.assign({".dlg-b":{children:[]}}, Object.fromEntries([".decision-error","close","[data-clear]","[data-dismiss]","[data-models]",
      "[data-model-warning]","[data-model-option]","[data-rating-backups]","[data-backup-option]",
      "[data-backup-warning]","[data-plan]","h2","span",".dlg-f",".dlg-h button","[data-cleaning]"].map(key=>[key,control()])))});
  const $ = id => {if(!nodes.has(id)) nodes.set(id, element());return nodes.get(id);};
  const context = vm.createContext({$,AbortController,Image:class{},document:{createElement:element,
    body:{dataset:{view:"ai-review"},appendChild:dialog=>{if(!dialog.innerHTML.includes("盘点进度")) dialogs.push(dialog);}},querySelectorAll:()=>[]},
    escapeHtml:String,basename:p=>p.split("/").at(-1),imgUrl:p=>p,fmtBytes:n=>`${n} B`,
    reviewPhotoStars:()=>null,scoreReason:()=>"",
    aiReviewData:{job_id:"fixture",groups:[{index:0,images:[{name:"photo.jpg",path:"/photo.jpg"}]}]},
    aiRedoSet:new Set([0]), aiAcceptBusy:false,aiRerateTask:null,
    setAiBusy(){},setStatus(){},renderAiReview(){},updateAiReviewActions(){},buildPhotoWall(){},
    refreshTasks:async()=>{},renderRunningJob(){},toast:m=>messages.push(m),window:{},peekToken:0,loadFolderSamples:async()=>{},
    fetchJSON:async(url, opts)=>{calls.push({url,opts});return {job_id:"fixture",groups:[]};}});
  return {context,$,calls,messages,dialogs};
}

async function showCache(h) {
  vm.runInContext(between("async function openCacheInventory(", "function loadRecent("), h.context);
  await h.context.openCacheInventory(h.$("btn-clear-cache"));
}

for (const action of ["cancel", "close", "escape", "keep", "reject"]) {
  test(`solo ${action} preserves cancel semantics and only explicit decisions POST`, async()=>{
    const h=harness();
    vm.runInContext(between("async function decideSoloScore(", "// 卡片「重选本组」"),h.context);
    let close;
    h.context.openGlobalDialog=(title,_body,{actions})=>{
      assert.equal(title,"独照确认 · photo.jpg");
      assert.deepEqual(Array.from(actions,button=>button.label),["取消","淘汰这张","保留这张"]);
      assert.equal(actions.find(button=>button.focus).value,"keep");
      return new Promise(resolve=>{close=resolve;});
    };
    const result=h.context.decideSoloScore(0,1);
    close(["close","escape"].includes(action)?null:action);
    assert.equal(await result,["keep","reject"].includes(action));
    assert.equal(h.calls.filter(c=>c.opts?.method === "POST").length,["keep","reject"].includes(action)?1:0);
    if(h.calls.length) assert.equal(JSON.parse(h.calls[0].opts.body).decision,action);
  });
}

test("cancelling a solo stops the remaining arena dialogs and preserves selected groups", async()=>{
  const h=harness(), seen=[];
  h.context.aiReviewData.groups=[0,1,2].map(index=>({index,is_multi:false}));
  h.context.aiRedoSet=new Set([0,1,2]);
  h.context.decideSoloScore=async index=>{seen.push(index);return index===0;};
  vm.runInContext(between("async function enterSelectedAiArena(",'$("btn-ai-arena").addEventListener'),h.context);
  await h.context.enterSelectedAiArena();
  assert.deepEqual(seen,[0,1]);assert.equal(h.calls.length,0);
  assert.deepEqual([...h.context.aiRedoSet],[0,1,2]);
});

test("supplement count ignores selection, and cancel stays visible until saved",()=>{
  const h=harness();
  h.context.aiReviewData.photo_items=[{can_supplement:true},{can_supplement:true},{can_supplement:false}];
  vm.runInContext(between("function updateSupplementActions(","function updateScoreActionsV2("),h.context);
  h.context.updateSupplementActions();
  assert.equal(h.$("btn-ai-rerate").querySelector("span").textContent,"2 张");
  assert.equal(h.$("btn-ai-rerate").disabled,false);
  h.context.aiRerateTask={status:"paused",done:1,total:2,cancel_requested:true};
  h.context.updateSupplementActions();
  assert.equal(h.$("btn-ai-rerate-cancel").textContent,"正在停止并保存…");
  assert.equal(h.$("btn-ai-rerate-cancel").disabled,true);
  assert.equal(h.$("btn-ai-rerate-cancel").classList.hidden,false);
});

test("offline notice remains deduplicated after reopening the page",async()=>{
  const h=harness(), saved=JSON.stringify(["fixture","source_offline"]);
  Object.assign(h.context, {tasksRefreshPending:false,tasksClearPending:false,lastJobs:[],renderLandingResume(){},
    detectJobTransitions(){},renderTaskFab(){},renderApiConfigurationNotice(){},console,
    localStorage:{getItem:()=>JSON.stringify([saved,JSON.stringify(["fixture","paused",1])])},
    fetchJSON:async()=>({jobs:[{job_id:"fixture",source_offline:true,status:"grouping"}]})});
  h.$("task-panel").classList.contains=()=>true;
  vm.runInContext(between("let prevJobStates =", "function taskNoticeKey("),h.context);
  vm.runInContext(between("function taskIsRunning(", "function taskCanDelete("),h.context);
  vm.runInContext('const TASK_RUNNING=["grouping"];'+between("async function refreshTasks(", "// ---- 后台任务状态跳变"),h.context);
  await h.context.refreshTasks();await h.context.refreshTasks();
  assert.equal(h.messages.length,0);
});

for(const outcome of ["cancel","success","error"]) {
  test(`cache ${outcome} requires confirmation and keeps preferences`,async()=>{
    const h=harness(), original={recent:"saved",api:"saved"};
    h.context.localStorage={clear(){throw Error("preferences must be preserved");},...original};
    h.context.fetchJSON=async(url,opts)=>{
      h.calls.push({url,opts});
      if(opts?.method !== "POST") return {cache_policy_version:3,bytes:300,categories:[{name:"分析预览",bytes:300}],unfinished_tasks:1,offline_tasks:1,revision:"test"};
      assert.deepEqual(JSON.parse(opts.body),{confirm:true,revision:"test",include_models:false,include_rating_backups:false});
      if(outcome === "error") throw Error("任务正在保存");
      return {removed_bytes:300,errors:[]};
    };
    await showCache(h);
    const dialog=h.dialogs[0];
    assert.match(dialog.nodes["[data-plan]"].innerHTML,/原磁盘离线/);
    assert.match(dialog.nodes["[data-plan]"].innerHTML,/原片、导出副本、任务进度、评级、人工选择、API 配置/);
    assert.equal(h.calls.length,1);
    const close=outcome === "cancel";
    await dialog.handlers.click({target:{closest:selector=>selector===(close?"[data-close]":"[data-clear]")?dialog.nodes[close?"close":"[data-clear]"]:null}});
    assert.equal(h.calls.filter(c=>c.opts?.method === "POST").length,close?0:1);
    if(outcome === "error"){
      assert.equal(dialog.nodes[".decision-error"].textContent,"任务正在保存");
      assert.notEqual(dialog.removed,true);
    } else if(close) assert.equal(dialog.removed,true);
    else {
      assert.equal(dialog.nodes.h2.textContent,"清理完成");
      assert.equal(dialog.nodes["[data-clear]"].hidden,true);
      assert.equal(dialog.nodes["[data-dismiss]"].textContent,"完成");
      assert.equal(dialog.nodes["[data-dismiss]"].disabled,false);
    }
    assert.equal(h.context.localStorage.recent,"saved");
    assert.equal(h.context.localStorage.api,"saved");
  });
}

const clickClear = dialog => dialog.handlers.click({target:{closest:selector=>selector === "[data-clear]" ? dialog.nodes["[data-clear]"] : null}});
const cachePlan = {cache_policy_version:3,bytes:300,categories:[],revision:"first",preserved_bytes:40,
  preserved_categories:[{name:"分析预览",bytes:40,reason:"未完成任务"}],notices:["已保留共享模型"]};

test("cache partial completion ends busy state and retries only failed paths",async()=>{
  const h=harness(), posts=[];
  let gets=0;
  h.context.fetchJSON=async(url,opts)=>{
    if(opts?.method !== "POST") return {...cachePlan,revision:++gets === 1?"first":"retry"};
    const body=JSON.parse(opts.body);posts.push(body);
    return posts.length === 1
      ? {...cachePlan,removed_bytes:200,errors:["permission denied"],failed_paths:["/cache/failure"]}
      : {...cachePlan,removed_bytes:100,errors:[],failed_paths:[]};
  };
  // A task refresh that never finishes must not hold the cleanup dialog busy.
  h.context.refreshTasks=()=>new Promise(()=>{});
  await showCache(h);
  const d=h.dialogs[0];
  await clickClear(d);
  assert.equal(d.nodes.h2.textContent,"部分清理完成");
  assert.equal(d.nodes["[data-clear]"].textContent,"重试失败项");
  assert.equal(d.nodes["[data-clear]"].disabled,false);
  assert.equal(d.nodes["[data-dismiss]"].disabled,false);
  assert.equal(d.nodes["[data-model-option]"].hidden,true);
  await clickClear(d);
  assert.deepEqual(posts[1],{confirm:true,revision:"retry",include_models:false,include_rating_backups:false,retry_paths:["/cache/failure"]});
  assert.equal(d.nodes.h2.textContent,"清理完成");
  assert.match(d.nodes["[data-plan]"].innerHTML,/300 B/);
  assert.equal(d.nodes["[data-clear]"].hidden,true);
  assert.equal(d.nodes[".decision-error"].textContent,"");
});

test("cache model deletion is opt in and gets its own confirmed inventory",async()=>{
  const h=harness(), seen=[];
  h.context.fetchJSON=async(url,opts)=>{
    seen.push({url,opts});
    return opts?.method === "POST" ? {...cachePlan,errors:[],removed_bytes:900} :
      {...cachePlan,revision:url.includes("include_models=1")?"models":"default"};
  };
  await showCache(h);
  const d=h.dialogs[0], checkbox=d.nodes["[data-models]"];
  assert.equal(checkbox.checked,false);
  checkbox.checked=true;
  await checkbox.handlers.change();
  assert.equal(d.nodes["[data-model-warning]"].hidden,false);
  assert.equal(seen[1].url,"/api/cache?include_models=1");
  await clickClear(d);
  assert.deepEqual(JSON.parse(seen[2].opts.body),{confirm:true,revision:"models",include_models:true,include_rating_backups:false});
  assert.equal(checkbox.disabled,true);
});

test("cache failed option scan restores the original selection",async()=>{
  const h=harness();let calls=0;
  h.context.fetchJSON=async()=>{if(++calls>1)throw Error("scan failed");return cachePlan;};
  await showCache(h);
  const d=h.dialogs[0], checkbox=d.nodes["[data-models]"];
  checkbox.checked=true;await checkbox.handlers.change();
  assert.equal(checkbox.checked,false);
  assert.equal(d.nodes["[data-clear]"].disabled,false);
  assert.equal(d.nodes[".decision-error"].textContent,"scan failed");
});

test("rating backups require an explicit selection, warning and refreshed confirmation",async()=>{
  const h=harness(), seen=[];
  h.context.fetchJSON=async(url,opts)=>{
    seen.push({url,opts});
    return opts?.method === "POST" ? {...cachePlan,errors:[],removed_bytes:900} :
      {...cachePlan,revision:url.includes("include_rating_backups=1")?"backups":"default"};
  };
  await showCache(h);
  const d=h.dialogs[0], checkbox=d.nodes["[data-rating-backups]"];
  assert.equal(checkbox.checked,false);
  assert.match(d.innerHTML,/旧版任务可能无法再撤销写星/);
  assert.match(d.innerHTML,/新版记录的原星级仍随任务保留/);
  checkbox.checked=true;await checkbox.handlers.change();
  assert.equal(d.nodes["[data-backup-warning]"].hidden,false);
  assert.equal(seen[1].url,"/api/cache?include_rating_backups=1");
  await clickClear(d);
  assert.deepEqual(JSON.parse(seen[2].opts.body),{confirm:true,revision:"backups",include_models:false,include_rating_backups:true});
  assert.equal(d.nodes["[data-backup-option]"].hidden,true);
});

test("backup option scan failure restores the previous choices",async()=>{
  const h=harness();let calls=0;
  h.context.fetchJSON=async()=>{if(++calls>1)throw Error("scan failed");return cachePlan;};
  await showCache(h);
  const d=h.dialogs[0], checkbox=d.nodes["[data-rating-backups]"];
  checkbox.checked=true;await checkbox.handlers.change();
  assert.equal(checkbox.checked,false);
  assert.equal(d.nodes["[data-clear]"].disabled,false);
});

for (const [bytes, label] of [[0,"0 B"],[8 * 1024 ** 3,"8.00 GB"]]) {
  test(`cache bytes ${bytes} displays ${label}`,async()=>{
    const h=harness();h.context.fetchJSON=async()=>({...cachePlan,bytes});
    await showCache(h);
    assert.ok(h.dialogs[0].nodes["[data-plan]"].innerHTML.includes(`<strong>${label}</strong>`));
  });
}

test("cache unknown network result never remains in busy state or retries blindly",async()=>{
  const h=harness();
  h.context.fetchJSON=async(url,opts)=>{
    if(opts?.method !== "POST")return cachePlan;
    const error=Error("aborted");error.name="AbortError";throw error;
  };
  await showCache(h);
  const d=h.dialogs[0];await clickClear(d);
  assert.match(d.nodes[".decision-error"].textContent,/结果暂未确认/);
  assert.equal(d.nodes["[data-dismiss]"].disabled,false);
  assert.equal(d.nodes["[data-clear]"].hidden,true);
});

test("cache hidden buttons override the generic inline flex button style",()=>{
  const css=readFileSync(new URL("../static/edition-v2.css",import.meta.url),"utf8");
  assert.match(css,/\.cache-clean-dialog \[hidden\]\s*\{\s*display:\s*none\s*!important/);
});

test("cache updated UI refuses an old backend before offering deletion",async()=>{
  const h=harness();
  h.context.fetchJSON=async()=>({bytes:300,categories:[],revision:"old"});
  await showCache(h);
  assert.equal(h.dialogs.length,0);
  assert.match(h.messages[0],/重新打开拾光/);
  assert.equal(h.$("btn-clear-cache").disabled,false);
});

test("CP21-G5: cache titles follow V4 only where real categories correspond; retries still use backend labels",async()=>{
  const h=harness(), posts=[];
  const plan={...cachePlan,bytes:300,revision:"titles",
    categories:[{name:"照片缩略图",bytes:100},{name:"图片特征缓存",bytes:50},{name:"分析预览与离线照片",bytes:150}],
    preserved_categories:[{name:"图片特征缓存",bytes:40,reason:"未完成任务需要的分析与离线缓存"}]};
  h.context.fetchJSON=async(url,opts)=>{
    if(opts?.method !== "POST") return plan;
    posts.push(JSON.parse(opts.body));
    return posts.length === 1
      ? {...plan,removed_bytes:200,errors:["[Errno 16] Device or resource busy"],failed_paths:["/w/a/_shiguang2/thumbs/x.jpg"],
         failed_categories:[{label:"照片缩略图",count:1,bytes:100,busy:true}]}
      : {...plan,removed_bytes:100,errors:[],failed_paths:[],failed_categories:[]};
  };
  await showCache(h);
  const d=h.dialogs[0];
  const table=d.nodes["[data-plan]"].innerHTML;
  assert.match(table,/<td>缩略图<\/td>/);
  assert.match(table,/<td>分组特征<\/td>/);
  assert.match(table,/<td>分析预览与离线照片<\/td>/);   // 无真实对应：保留真实名称
  assert.doesNotMatch(table,/照片缩略图|图片特征缓存/);
  await clickClear(d);
  // 期望值拼接构造：测试文件也在审计扫描范围内，不能让测试里的整句替产品过审
  assert.ok(d.nodes["[data-plan]"].innerHTML.includes(["部分目录暂时无法统计：", "缩略图", "目录被占用（100 B）。"].join("")));
  assert.match(d.nodes["[data-plan]"].innerHTML,/分组特征：40 B/);
  await clickClear(d);
  assert.deepEqual(posts[1].retry_paths,["/w/a/_shiguang2/thumbs/x.jpg"]);
  assert.match(d.nodes["[data-plan]"].innerHTML,/缩略图目录已重新统计并清理。/);
});
