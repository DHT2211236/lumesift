import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import vm from 'node:vm';
import test from 'node:test';
const source=readFileSync(new URL('../static/app.js',import.meta.url),'utf8');
const html=readFileSync(new URL('../static/index.html',import.meta.url),'utf8');
const between=(start,end)=>source.slice(source.indexOf(start),source.indexOf(end,source.indexOf(start)));
function harness() {
  const nodes=new Map(),requests=[],rendered=[],listeners={};
  const node=id=>{if(!nodes.has(id))nodes.set(id,{dataset:{},classList:{toggle(){},add(){}},setAttribute(){},addEventListener(type,fn){listeners[id+':'+type]=fn;}});return nodes.get(id);};
  const ctx=vm.createContext({$:node,aiReviewData:{mode:'rate',groups:[{index:1,is_multi:true}],photo_items:[{preserve_original:true}]},
    aiReviewMode:'rate',aiRedoSet:new Set(),aiArenaOpening:false,aiAcceptBusy:false,updateSupplementActions(){},
    aiReviewCounts:()=>({pendingArena:0,flagged:ctx.aiRedoSet.size,totalPhotos:1,pendingConfirm:1,reviewPending:0,
      pendingApplyPhotos:0,appliedPhotos:0,writableGroups:0,skippedGroups:0}),
    aiGroupCanRedo:()=>true,fetchJSON:(...args)=>requests.push(args),
    renderAiReview:data=>{rendered.push(data);ctx.updateAiReviewActions();}});
  vm.runInContext(between('function updateAiReviewActions(', 'async function enterAiReview('),ctx);
  vm.runInContext(between('function handleAiReviewGroupAction(', '// 次按钮：放弃所有重选勾选'),ctx);
  return {ctx,node,requests,rendered,clickGroup(id='ai-review-groups'){listeners[id+':click']({target:{closest:selector=>selector==='.ai-redo'?{dataset:{index:'1'}}:null}});}};
}
test('arena batch action is initially hidden and appears only while a group is selected',()=>{
  const h=harness();h.ctx.updateAiReviewActions();assert.equal(h.node('btn-ai-arena').hidden,true);
  h.clickGroup();assert.equal(h.node('btn-ai-arena').hidden,false);assert.equal(h.node('btn-ai-arena').textContent,'所选进入擂台 (1)');
  h.clickGroup('ai-photo-inspector');assert.equal(h.node('btn-ai-arena').hidden,true);assert.equal(h.ctx.aiRedoSet.size,0);
  assert.equal(h.rendered.length,2);assert.equal(h.requests.length,0);assert.equal(h.ctx.aiReviewData.photo_items[0].preserve_original,true);
});
test('original-star protection never counts as arena selection or reveals the batch action',()=>{
  const h=harness();for(const preserve of [true,false,true]) {
    h.ctx.aiReviewData.photo_items[0].preserve_original=preserve;h.ctx.updateAiReviewActions();
    assert.equal(h.node('btn-ai-arena').hidden,true);assert.equal(h.ctx.aiRedoSet.size,0);
  }
  assert.equal(h.requests.length,0);
});
test('refresh after protecting a marked solo or group clears its manual selection',()=>{
  const marked = new Set([1, 2, 3]);
  const ctx = vm.createContext({aiRedoSet:marked, aiScoreNeedsReview:()=>true, aiGroupCanAccept:()=>false, ratingWriteCompleted:()=>false});
  // Part 24：独照入口规则拆到 aiSoloRedoState（R18），与 aiGroupCanRedo 一起载入。
  vm.runInContext(between('function aiSoloRedoState(', 'function aiGroupCanRedo('), ctx);
  vm.runInContext(between('function aiGroupCanRedo(', 'function renderAiReviewProgress('), ctx);
  ctx.aiReviewCounts({groups:[
    {index:1, is_multi:false, images:[{path:'solo',preserve_original:true}]},
    {index:2, is_multi:true, can_redo:false, images:[{path:'one'},{path:'two'}]},
    {index:3, is_multi:true, can_redo:true, images:[{path:'three'},{path:'four'}]},
  ]});
  assert.deepEqual([...marked], [3]);
});
test('clearing selection hides the batch action even when another group has an unfinished arena',()=>{
  const h=harness();h.ctx.aiReviewCounts=()=>({pendingArena:2,flagged:h.ctx.aiRedoSet.size});
  h.clickGroup();assert.equal(h.node('btn-ai-arena').hidden,false);h.clickGroup();assert.equal(h.node('btn-ai-arena').hidden,true);
  assert.equal(h.node('review-arena-continue').hidden,false);
});
test('continuing an unfinished group does not submit, accept, or consume other marked groups',async()=>{
  const requests=[],loads=[];
  const ctx=vm.createContext({aiReviewData:{groups:[{index:1,is_multi:false}]},aiRedoSet:new Set([1]),$:()=>({}),
    decideSoloScore:()=>assert.fail('resume must not process selected solos'),aiReviewCounts:()=>({pendingArena:1,flagged:1}),
    fetchJSON:async(url,opts)=>{requests.push({url,opts});return {};},loadCurrent:async open=>loads.push(open),lastSession:null});
  vm.runInContext(between('async function enterSelectedAiArena(', 'async function openSelectedAiArena('),ctx);
  await ctx.enterSelectedAiArena(true);
  assert.equal(requests.length,0);
  assert.deepEqual([...ctx.aiRedoSet],[1]);assert.deepEqual(loads,[true]);
});

function openingHarness() {
  const requests=[],views=[],messages=[],rendered=[],busy=[],button={},mounts=[];
  const document={body:{dataset:{view:'ai-review'}}};
  let generation=1;
  const ctx=vm.createContext({$:()=>button,document,arenaPage:null,imgUrl:()=>'',currentMode:'rate',
    aiReviewData:{job_id:'arena-fixture',groups:[{index:1,is_multi:true}]},
    aiRedoSet:new Set([1]),aiArenaOpening:false,aiAcceptBusy:false,lastSession:{old:true},
    TaskSwitch:{generation:()=>generation,owner:()=> 'arena-fixture'},
    aiReviewCounts:()=>({pendingArena:1,flagged:1}),updateAiReviewActions(){button.disabled=ctx.aiArenaOpening;},
    setAiBusy:value=>busy.push(value),refreshTasks:async()=>{},toast:message=>messages.push(message),
    showView(view){views.push(view);document.body.dataset.view=view;},
    enterAiReview:async status=>{assert.equal(status.tycoon_ai,true);views.push('ai-review');},
    enterDone:async()=>views.push('done'),
    ArenaPage:{headers:{'X-LumeSift-Arena':'2.4'},mount(host,{current}) {
      const mount={unmounted:false};
      mounts.push(mount);
      return {
        update(payload,status,origin){
          assert.equal(current(),true);
          assert.equal(document.body.dataset.view,'ai-review');
          ctx.renderGroup(payload.group,status,origin);
        },
        unmount(){mount.unmounted=true;},
      };
    }},
    renderGroup:(group,status,origin)=>rendered.push({group,status,origin}),
    fetchJSON:async(url,opts)=>{requests.push({url,opts});return url.includes('enter_arena')
      ? {ok:true,redo:1,manual_pending:1}:url.includes('/api/group')?{done:false,group:{left:'one.jpg',right:'two.jpg'}}:{ready:true,tycoon_ai:true};}});
  vm.runInContext(between('async function enterSelectedAiArena(', '$("btn-ai-arena").addEventListener'),ctx);
  vm.runInContext(between('async function readTaskEntry(', 'function fmtBytes('),ctx);
  vm.runInContext(between('async function loadCurrent(', '\n// ==='),ctx);
  return {ctx,requests,views,messages,rendered,busy,button,mounts,switchTask(){generation++;}};
}

test('arena entry retries a busy read and stops at a task switch', async () => {
  const h = openingHarness();
  const generation = h.ctx.TaskSwitch.generation();
  let calls = 0;
  h.ctx.sleep = async () => {};
  h.ctx.fetchJSON = async () => {
    if (++calls < 3) throw Object.assign(new Error("任务正忙"), {code:"TASK_BUSY"});
    return {ready:true};
  };
  assert.equal((await h.ctx.readTaskEntry("/api/status", {}, generation)).ready, true);
  assert.equal(calls, 3);
  h.ctx.fetchJSON = async () => {
    h.switchTask();
    throw Object.assign(new Error("任务正忙"), {code:"TASK_BUSY"});
  };
  assert.equal(await h.ctx.readTaskEntry("/api/status", {}, generation), undefined);
});

test('completion reads retry task contention, then stop when the completion view closes', async () => {
  const h = openingHarness();
  let shown = true, calls = 0;
  h.ctx.sleep = async () => {};
  h.ctx.fetchJSON = async () => {
    if (++calls === 1 || !shown) throw Object.assign(new Error('任务正忙'), {code:'TASK_BUSY'});
    return {skipped:[]};
  };
  const read = () => h.ctx.readTaskEntry('/api/skipped', {}, h.ctx.TaskSwitch.generation(), () => shown);
  assert.deepEqual(await read(), {skipped:[]});
  assert.equal(calls, 2);
  h.ctx.sleep = async () => { shown = false; };
  h.ctx.fetchJSON = async () => { calls++; throw Object.assign(new Error('任务正忙'), {code:'TASK_BUSY'}); };
  assert.equal(await read(), undefined);
  assert.equal(calls, 3);
});

test('selected arena waits for both serialized reads before showing a populated arena',async()=>{
  const h=openingHarness(),fetch=h.ctx.fetchJSON;
  let releaseGroup;
  h.ctx.fetchJSON=async(url,opts)=>{
    const result=await fetch(url,opts);
    if(url.includes('/api/group')) await new Promise(resolve=>{releaseGroup=resolve;});
    return result;
  };
  const flight=h.ctx.openSelectedAiArena();
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(h.requests.length,2);assert.match(h.requests[1].url,/\/api\/group/);
  assert.deepEqual(h.views,[]);assert.equal(h.button.disabled,true);
  releaseGroup();await flight;
  assert.deepEqual(h.requests.map(r=>r.url),['/api/ai_review/enter_arena','/api/group?job_id=arena-fixture','/api/status?job_id=arena-fixture']);
  assert.equal(h.requests[1].opts.headers['X-LumeSift-Arena'],'2.4');
  assert.equal(h.rendered.length,1);assert.equal(h.rendered[0].group.left,'one.jpg');
  assert.equal(h.rendered[0].origin,'review');
  assert.deepEqual(h.views,['arena']);assert.equal(h.button.disabled,false);
});

test('pending arena submission never changes view or permits a duplicate submission',async()=>{
  const h=openingHarness(),fetch=h.ctx.fetchJSON;
  let releasePost;
  h.ctx.fetchJSON=async(url,opts)=>{
    const result=await fetch(url,opts);
    if(url.includes('enter_arena')) await new Promise(resolve=>{releasePost=resolve;});
    return result;
  };
  const flight=h.ctx.openSelectedAiArena();await new Promise(resolve=>setImmediate(resolve));
  await h.ctx.openSelectedAiArena();
  assert.equal(h.requests.length,1);assert.deepEqual(h.views,[]);assert.equal(h.button.disabled,true);
  releasePost();await flight;
  assert.deepEqual(h.views,['arena']);assert.equal(h.requests.filter(r=>r.opts?.method==='POST').length,1);
});

test('a failed render never exposes a blank arena and the same selection can be retried',async()=>{
  const h=openingHarness(),render=h.ctx.renderGroup;
  h.ctx.renderGroup=()=>{throw Error('合成渲染失败');};
  await h.ctx.openSelectedAiArena();
  assert.deepEqual(h.views,[]);assert.equal(h.button.disabled,false);assert.deepEqual([...h.ctx.aiRedoSet],[1]);
  assert.equal(h.mounts[0].unmounted,true);
  h.ctx.renderGroup=render;await h.ctx.openSelectedAiArena();assert.deepEqual(h.views,['arena']);
});

for(const failed of ['enter_arena','/api/group','/api/status']) {
  test(`arena ${failed} failure stays in review, keeps selection and allows retry`,async()=>{
    const h=openingHarness(),fetch=h.ctx.fetchJSON;
    h.ctx.fetchJSON=async(url,opts)=>{
      if(url.includes(failed)) throw Object.assign(Error('目标任务正在保存或处理'),{status:409,data:{code:'TASK_BUSY'}});
      return fetch(url,opts);
    };
    await h.ctx.openSelectedAiArena();
    assert.equal(h.views.includes('arena'),false);assert.deepEqual([...h.ctx.aiRedoSet],[1]);
    assert.equal(h.ctx.aiArenaOpening,false);assert.equal(h.button.disabled,false);
    assert.match(h.messages[0],/失败/);assert.equal(h.busy.at(-1),false);
    h.ctx.fetchJSON=fetch;await h.ctx.openSelectedAiArena();
    assert.equal(h.views.at(-1),'arena');assert.equal(h.rendered.length,1);
  });
}

test('failed continuation stays in review and resets the opening guard',async()=>{
  const h=openingHarness();h.ctx.fetchJSON=async()=>{throw Error('暂时无法加载');};
  await h.ctx.openSelectedAiArena(true);
  assert.equal(h.views.includes('arena'),false);assert.equal(h.ctx.aiArenaOpening,false);
  assert.equal(h.button.disabled,false);assert.deepEqual([...h.ctx.aiRedoSet],[1]);
});

for(const stage of ['enter_arena','/api/group','/api/status']) {
  test(`task switch during ${stage} cannot open or overwrite another task`,async()=>{
    const h=openingHarness(),fetch=h.ctx.fetchJSON;
    h.ctx.fetchJSON=async(url,opts)=>{const result=await fetch(url,opts);if(url.includes(stage))h.switchTask();return result;};
    await h.ctx.openSelectedAiArena();
    assert.deepEqual(h.views,[]);assert.deepEqual(h.rendered,[]);assert.equal(h.ctx.lastSession.old,true);
    assert.equal(h.messages.length,0);
    assert.equal(h.requests.length,stage==='enter_arena'?1:stage==='/api/group'?2:3);
  });
}

test('finished arena routes using authoritative AI status instead of opening an empty arena',async()=>{
  const h=openingHarness(),fetch=h.ctx.fetchJSON;
  h.ctx.fetchJSON=async(url,opts)=>url.includes('/api/group')?{done:true}:fetch(url,opts);
  await h.ctx.openSelectedAiArena();assert.deepEqual(h.views,['ai-review']);assert.equal(h.rendered.length,0);
});
test('finished normal arena returns to tasks while file writes remain pending',async()=>{
  const h=openingHarness();
  await h.ctx.enterArena({ready:true,tycoon_ai:false}, {done:true,awaiting_write:true,queue:[]});
  assert.deepEqual(h.views,['tasks']);assert.equal(h.mounts.length,0);
});
test('local tasks without any remaining arena groups go directly to results', async () => {
  for (const [engine, source] of [['fast', 'preview'], ['expert', 'preview'], ['expert', 'done']]) {
    const h = openingHarness();
    h.ctx.fetchJSON = async url => {
      assert.equal(url, '/api/group');
      return {done:true};
    };
    await h.ctx.enterArena({ready:true, tycoon_ai:false, engine}, undefined, source);
    assert.deepEqual(h.views, ['done']);
    assert.equal(h.mounts.length, 0);
  }
});
test('malformed group stays in review without mounting an empty page',async()=>{
  const h=openingHarness(),fetch=h.ctx.fetchJSON;
  h.ctx.fetchJSON=async(url,opts)=>url.includes('/api/group')?{done:false,group:{}}:fetch(url,opts);
  await h.ctx.openSelectedAiArena();
  assert.deepEqual(h.views,[]);assert.equal(h.mounts.length,0);assert.match(h.messages[0],/请重试/);
});
test('initial HTML hides the contextual actions and locates the review entries',()=>{
  assert.match(html,/id="btn-ai-arena"[^>]* hidden/);
  assert.match(html,/id="review-arena-continue"[^>]* hidden/);
  const start=html.indexOf('<section id="view-ai-review"');
  const head=html.indexOf('<div class="rv-head"',start);
  assert.ok(start>=0 && head>start);
  const review=html.slice(start,head);
  assert.match(review,/<a href="#tasks" id="btn-ai-back-tasks"/);
  const header=html.slice(head,html.indexOf('<section id="ai-archive-location"',head));
  assert.match(header,/id="btn-ai-rating-undo"[^>]* hidden/);
  assert.match(header,/id="btn-ai-apply"[\s\S]*id="btn-ai-accept"/);
});
