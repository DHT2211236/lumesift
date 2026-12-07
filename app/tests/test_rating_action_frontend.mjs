import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import vm from 'node:vm';
import test from 'node:test';
const source = readFileSync(new URL('../static/app.js', import.meta.url), 'utf8');
const between = (a,b) => source.slice(source.indexOf(a), source.indexOf(b));

function actionHarness(fetch) {
  const notes=[], renders=[], calls=[];
  const ctx=vm.createContext({aiAcceptBusy:false, aiReviewData:{job_id:'a'},
    setAiBusy(){}, updateScoreActionsV2(){}, updateAiReviewActions(){},
    fetchJSON:async (...args)=>{calls.push(args);return fetch(...args);},
    renderAiReview:(...args)=>renders.push(args), toast:s=>notes.push(s)});
  vm.runInContext(between('async function scoreActionV2(', 'async function acceptScoresV2('),ctx);
  return {ctx,notes,renders,calls};
}

test('accept refresh reuses photo cards and unlocks controls', async()=>{
  const h=actionHarness(async (_, options)=>options?.method ? {accepted:['1']} : {job_id:'a'});
  const result=await h.ctx.scoreActionV2('/api/ai_review/scores/accept',{},'接受');
  assert.equal(result.accepted[0],'1');
  assert.equal(h.renders[0][1].reusePhotos,true);
  assert.equal(h.ctx.aiAcceptBusy,false);
});

test('failed save leaves the old UI intact and allows retry', async()=>{
  const h=actionHarness(async()=>{throw Error('磁盘已满');});
  await h.ctx.scoreActionV2('/api/ai_review/scores/accept',{},'接受');
  assert.equal(h.renders.length,0);
  assert.match(h.notes[0],/磁盘已满/);
  assert.equal(h.ctx.aiAcceptBusy,false);
});

test('successful save followed by refresh failure is not reported as a failed save', async()=>{
  const h=actionHarness(async(_,options)=>{if(options?.method)return {accepted:['1']};throw Error('连接断开');});
  await h.ctx.scoreActionV2('/api/ai_review/scores/accept',{},'接受');
  assert.match(h.notes[0],/操作已保存，界面刷新失败/);
  assert.equal(h.ctx.aiAcceptBusy,false);
});

test('repeated clicks submit one mutation', async()=>{
  let release;
  const h=actionHarness(async(_,options)=>options?.method ? new Promise(resolve=>release=resolve) : {job_id:'a'});
  const pending=h.ctx.scoreActionV2('/api/ai_review/scores/accept',{},'接受');
  await h.ctx.scoreActionV2('/api/ai_review/scores/accept',{},'接受');
  release({accepted:['1']});
  await pending;
  assert.equal(h.calls.filter(([,o])=>o?.method==='POST').length,1);
});

test('switching tasks during save never fetches or paints the old task', async()=>{
  const h=actionHarness(async()=>{h.ctx.aiReviewData={job_id:'b'};return {accepted:['1']};});
  await h.ctx.scoreActionV2('/api/ai_review/scores/accept',{},'接受');
  assert.equal(h.calls.length,1);
  assert.equal(h.renders.length,0);
});

test('rating action pins body and task header to the displayed result', async()=>{
  const h=actionHarness(async(_,options)=>options?.method ? {} : {job_id:'a'});
  await h.ctx.scoreActionV2('/api/ai_review/scores/accept',{job_id:'b'},'接受');
  const options=h.calls[0][1];
  assert.equal(options.headers['X-Task-ID'],'a');
  assert.equal(JSON.parse(options.body).job_id,'a');
});

test('switching tasks during refresh does not overwrite the new task', async()=>{
  const h=actionHarness(async(_,options)=>{if(options?.method)return {};h.ctx.aiReviewData={job_id:'b'};return {job_id:'a'};});
  await h.ctx.scoreActionV2('/api/ai_review/scores/accept',{},'接受');
  assert.equal(h.renders.length,0);
});

test('returning to the same task with a newer route never paints an old action reply', async()=>{
  let generation=1;
  const h=actionHarness(async()=>{generation++;return {written:[]};});
  h.ctx.TaskSwitch={generation:()=>generation};
  await h.ctx.scoreActionV2('/api/ai_review/ratings/write',{},'写星');
  assert.equal(h.calls.length,1);
  assert.equal(h.renders.length,0);
});

test('writing and moving files request a fresh photo render', async()=>{
  const h=actionHarness(async(_,options)=>options?.method ? {} : {job_id:'a'});
  await h.ctx.scoreActionV2('/api/ai_review/ratings/write',{},'写星');
  assert.equal(h.renders[0][1].reusePhotos,false);
});

function cardHarness() {
  const element=()=>({dataset:{},innerHTML:'',fields:new Map(),labels:{},parentElement:{},
    get firstElementChild(){return this.querySelector('button');},
    querySelectorAll:()=>[],addEventListener(){},focus(){},
    setAttribute(key,value){this.labels[key]=value;},querySelector(selector){
      if(!this.fields.has(selector)) this.fields.set(selector,element());
      return this.fields.get(selector);
    }});
  const appended=[], previousCells=new Map(), renderedCards=new Map(), actions=[], notes=[];
  const inspector=element(), detail=element();
  const ctx=vm.createContext({aiAcceptBusy:false,aiReviewData:{},aiReviewMode:'rate',
    document:{createElement:element},
    $:id=>id==='ai-photo-inspector'?inspector:detail, scoreReason:()=>'', aiGroupCanRedo:()=>false, aiSoloRedoState:()=>'hidden',
    starMini:n=>'★'.repeat(n),ordinalValid:()=>false,photoScoreContent:()=> '未送评',
    escapeHtml:s=>String(s??''),imgUrl:()=>'/synthetic-image',basename:()=> 'synthetic',
    toast:text=>notes.push(text),
    scoreActionV2:async(url,body)=>{actions.push({url,body});return {updated:[body.photo_id]};}});
  vm.runInContext(between('function photoIdKnown(', 'function filteredScorePhotosV2(')
    + between('function originalStars(', '// V4 review actions')
    + between('function reviewPhotoArg(', 'function updateAiPhotoInspectorVisibility(')
    + between('function reviewOrdinalLevel(', 'function pollAiRerate('),ctx);
  return {ctx,appended,previousCells,renderedCards,actions,notes,inspector,
    patch:im=>ctx.appendReviewCard({appendChild:node=>appended.push(node)},im,null,previousCells,renderedCards,()=>{},()=>[im]),
    inspect:im=>ctx.renderAiPhotoInspector(im,null,[im])};
}

test('rating updates retain the photo node and refresh inspector protection with the latest identity',async()=>{
  const h=cardHarness();
  const old={path:'/a',photo_id:'old',score:{evaluation_id:'score-1'},effective_stars:1};
  h.patch(old);
  const cell=h.appended[0], image=cell.firstElementChild.querySelector('img');
  h.previousCells.set(old.path,cell);
  const latest={...old,photo_id:'new',effective_stars:4,preserve_original:true};
  h.patch(latest);
  assert.equal(h.appended.at(-1),cell);
  assert.equal(cell.firstElementChild.querySelector('img'),image);
  assert.equal(cell._reviewPhoto,latest);
  h.inspect(latest);
  const checkbox=h.inspector.querySelector('.ai-photo-checkbox');
  assert.equal(checkbox.checked,true);
  assert.match(cell.firstElementChild.querySelector('.tr').innerHTML,/★ 4/);
  checkbox.checked=false;
  await checkbox.onchange();
  assert.equal(h.actions[0].body.photo_id,'new');
});

test('server HTML errors are summarized while structured error explanations survive',async()=>{
  const ctx=vm.createContext({fetch:async()=>({ok:false,status:500,text:async()=>'<html>Internal Server Error</html>'})});
  vm.runInContext(between('async function fetchJSON(', 'function fmtElapsed('),ctx);
  await assert.rejects(ctx.fetchJSON('/test'),error=>/HTTP 500/.test(error.message) && !error.message.includes('<html>'));
  ctx.fetch=async()=>({ok:false,status:409,text:async()=>JSON.stringify({error:'磁盘已满，请清理空间'})});
  await assert.rejects(ctx.fetchJSON('/test'),/磁盘已满，请清理空间/);
});

test('new and reused photo cards display unknown originals separately from known zero stars',async()=>{
  const {ctx,patch,inspect,inspector,appended,previousCells,actions}=cardHarness();
  patch({path:'/synthetic',photo_id:null,photo_id_known:false,score_status:'not_requested',original_stars_known:false,original_stars:null,preserve_original:true});
  const card=appended[0];
  assert.equal(ctx.ratingPreviewText(card._reviewPhoto),'原星级未知 → 保留原星级（待核对）');
  assert.equal(card.firstElementChild.querySelector('.tr').innerHTML,'');
  assert.match(card.firstElementChild.querySelector('.st').textContent,/待核对/);
  inspect(card._reviewPhoto);
  const checkbox=inspector.querySelector('.ai-photo-checkbox');
  assert.equal(checkbox.disabled,true);assert.equal(checkbox.dataset.identityKnown,'false');
  checkbox.checked=false;await checkbox.onchange();
  assert.equal(actions.length,0);assert.equal(checkbox.checked,true);
  previousCells.set('/synthetic',card);
  patch({path:'/synthetic',photo_id:'s',photo_id_known:true,original_stars_known:true,original_stars:0,preserve_original:true});
  assert.equal(appended.at(-1),card);
  inspect(card._reviewPhoto);
  assert.equal(checkbox.disabled,false);
  assert.match(card.firstElementChild.querySelector('.st').textContent,/0 星/);
  checkbox.checked=false;await checkbox.onchange();
  assert.equal(actions[0].body.photo_id,'s');
  assert.equal(ctx.ratingPreviewText(card._reviewPhoto),'原0星 → 保留0星');
  patch({path:'/synthetic',photo_id:'s',original_stars_known:false,original_stars:null,score:{original_stars:5},preserve_original:true});
  assert.equal(ctx.ratingPreviewText(appended.at(-1)._reviewPhoto),'原星级未知 → 保留原星级（待核对）');
});

test('legacy inspector checks only the selected path when the task confirms it can locate the photo',async()=>{
  const {inspect,inspector,actions}=cardHarness();
  inspect({path:'/legacy.jpg',photo_id_known:false,rating_protection_can_locate:true,
    score:{stars:2},original_stars_known:false,original_stars:null});
  const checkbox=inspector.querySelector('.ai-photo-checkbox');
  assert.equal(checkbox.disabled,false);
  assert.match(checkbox.title,/核对这张照片/);
  checkbox.checked=true;
  await checkbox.onchange();
  assert.equal(actions[0].body.photo_path,'/legacy.jpg');
  assert.equal(actions[0].body.preserve_original,true);
  assert.equal('photo_id' in actions[0].body,false);
});

test('write versions exclude null and conflicted IDs while retaining legacy known IDs and separate versions',async()=>{
  const calls=[],notes=[];
  const ctx=vm.createContext({crypto:{randomUUID:()=> 'write-operation'},aiReviewData:{photo_items:[
    {photo_id:null,photo_id_known:false,rating_decision:{version:'null-one'},preserve_original:true},
    {photo_id:null,photo_id_known:false,rating_decision:{version:'null-two'}},
    {photo_id:'conflicted',photo_id_known:false,rating_decision:{version:'conflict'}},
    {photo_id:'known-a',photo_id_known:true,rating_decision:{version:'version-a'},preserve_original:true},
    {photo_id:'known-b',rating_decision:{version:'version-b'}},
    {photo_id:'completed',rating_decision:{version:'last'},rating_write:{status:'written',version:'last'}}
  ].map(im=>({...im,can_write_rating:true})).concat({photo_id:'unconfirmed',rating_decision:{version:'no-write'},can_write_rating:false})},
    scoreActionV2:async(url,body)=>{calls.push({url,body});return {written:['known-a','known-b'],skipped:[],failed:[]};},
    toast:text=>notes.push(text), photoOperationUndoAction:()=>({}),
    RatingWriteSource:{prepare(){},availability:data=>({ready:ctx.pendingRatingWrites(data.photo_items)}),
      record:(_result,text)=>notes.push(text)}});
  vm.runInContext(between('function photoIdKnown(', 'function filteredScorePhotosV2(')
    + between('async function writeRatingsV2(', '\ndocument.querySelectorAll("#ai-result-filters'),ctx);
  await ctx.writeRatingsV2();
  assert.deepEqual(JSON.parse(JSON.stringify(calls[0].body)),{versions:{'known-a':'version-a','known-b':'version-b'},operation_id:'write-operation'});
  assert.doesNotMatch(JSON.stringify(calls[0].body),/null|conflict|completed|unconfirmed/);
  assert.match(notes[0],/本次写入 1 张 · 保留原星级 1 张/);
  assert.match(notes[1],/1 张已写入星级/);
  ctx.aiReviewData.photo_items=[{photo_id:null,photo_id_known:false,rating_decision:{version:'old'}}];
  await ctx.writeRatingsV2();assert.equal(calls.length,1);
  assert.match(notes.at(-1),/核对评级/);
});

test('accepting a legacy unknown-ID snapshot refreshes saved IDs and permits a subsequent write without generating IDs',async()=>{
  const calls=[],notes=[];
  const old={photo_id:null,photo_id_known:false,score_accepted:true,rating_decision:{version:'old'}};
  const latest={job_id:'a',photo_items:[{photo_id:'server-saved-id',photo_id_known:true,score_accepted:true,can_write_rating:true,rating_decision:{version:'new'}}]};
  let ctx, confirmed = false;
  ctx=vm.createContext({crypto:{randomUUID:()=> 'write-operation'},aiAcceptBusy:false,aiReviewData:{job_id:'a',photo_items:[old]},setAiBusy(){},updateScoreActionsV2(){},updateAiReviewActions(){},
    document:{createElement:()=>({}),body:{dataset:{view:'ai-review'}}},scoreComplete:()=>false,
    openGlobalDialog:async()=>confirmed,
    fetchJSON:async(url,options)=>{
      calls.push([url,options]);
      if(url==='/api/ai_review/scores/accept')return {accepted:['server-saved-id'],unchanged:[],skipped:[]};
      if(url==='/api/ai_review?job_id=a')return latest;
      if(url==='/api/ai_review/ratings/write')return {written:['server-saved-id'],skipped:[],failed:[]};
      assert.fail('unexpected request');
    },renderAiReview:data=>ctx.aiReviewData=data,toast:text=>notes.push(text),photoOperationUndoAction:()=>({})});
  vm.runInContext(between('function photoIdKnown(', 'function filteredScorePhotosV2(')
    +between('async function scoreActionV2(', '\ndocument.querySelectorAll("#ai-result-filters'),ctx);
  await ctx.writeRatingsV2();assert.equal(calls.length,0);
  await ctx.acceptScoresV2();
  assert.equal(calls.length,0);
  confirmed = true;
  await ctx.acceptScoresV2();
  assert.deepEqual(JSON.parse(calls[0][1].body),{policy:'preserve_manual',selected_photo_ids:[],job_id:'a'});
  assert.equal(ctx.aiReviewData.photo_items[0].photo_id,'server-saved-id');
  await ctx.writeRatingsV2();
  const write=calls.find(([url])=>url==='/api/ai_review/ratings/write');
  assert.deepEqual(JSON.parse(write[1].body),{versions:{'server-saved-id':'new'},job_id:'a',operation_id:'write-operation'});
});

test('accept confirmation survives an equivalent refresh and expires when decisions or the task change', async () => {
  const snapshot = {job_id:'a', selection_config:{rating_policy:'preserve_manual'}, groups:[],
    photo_items:[{path:'/a', photo_id:'a', score:{evaluation_id:'eval-a'}, rating_decision:{version:'decision-a'}}]};
  for (const change of [null, 'evaluation', 'decision', 'scope']) {
    let generation = 1;
    const requests = [], notes = [];
    const ctx = vm.createContext({
      aiReviewData:structuredClone(snapshot), aiAcceptBusy:false,
      document:{body:{dataset:{view:'ai-review'}},createElement:()=>({})},
      TaskSwitch:{generation:()=>generation, blocked:()=>false},
      AcceptOperation:{blocked:()=>false, start:()=>requests.push('submit')},
      scoreComplete:()=>true, ratingWriteCompleted:()=>false, aiReviewRole:()=>false,
      toast:message=>notes.push(message),
      openGlobalDialog:async () => {
        ctx.aiReviewData = structuredClone(snapshot);
        if (change === 'evaluation') ctx.aiReviewData.photo_items[0].score.evaluation_id = 'eval-b';
        if (change === 'decision') ctx.aiReviewData.photo_items[0].rating_decision.version = 'decision-b';
        if (change === 'scope') generation++;
        return true;
      }
    });
    vm.runInContext(between('async function scoreActionV2(', 'function showAcceptedRatings('), ctx);
    await ctx.acceptScoresV2();
    assert.equal(requests.length, change ? 0 : 1, change || 'equivalent refresh');
    if (change === 'evaluation' || change === 'decision') assert.match(notes[0], /重新确认/);
  }
});

test('the accept notification reports partial identity failures and preserves the action buttons', () => {
  const notes = [];
  const job = 'a', operationId = 'saved';
  const ctx = vm.createContext({
    aiReviewData:{job_id:job,last_operation:{kind:'accept',operation_id:operationId,can_undo:true}},
    window:{addEventListener(){}},
    toast:(message, options)=>notes.push({message,options})
  });
  vm.runInContext(readFileSync(new URL('../static/accept-operation.js', import.meta.url), 'utf8'),ctx);
  vm.runInContext(between('function showAcceptedRatings(', 'async function writeRatingsV2('),ctx);
  const result = {accepted:['one'],unchanged:[],skipped:[]};
  ctx.showAcceptedRatings(result,operationId,job,1);
  assert.equal(notes[0].message,'已接受 1 张评级，尚未写入原片。');
  assert.equal(notes[0].options.ms,undefined);
  result.skipped = [
    {code:'source_identity',reason:'照片在分析后发生变化，请新建任务'},
    {code:'source_identity',reason:'磁盘离线，请连接磁盘'},
    {reason:'未评分'}
  ];
  ctx.showAcceptedRatings(result,operationId,job,1);
  assert.match(notes[1].message,/已接受 1 张评级.*1 张未接受（照片在分析后发生变化，请新建任务）.*1 张未接受（磁盘离线，请连接磁盘）/);
  assert.doesNotMatch(notes[1].message,/未评分/);
  assert.equal(notes[1].options.ms,12000);
  assert.equal(notes[1].options.action,'撤销');
  assert.equal(notes[1].options.action2,'写入／归档…');
});

test('filtering and original-order sorting keep distinct path-based decisions with unknown IDs',()=>{
  const ctx=vm.createContext({aiResultFilter:'disputed',ordinalValid:()=>false});
  vm.runInContext(between('function filteredScorePhotosV2(', 'function originalStars(')
    +between('function orderedAiReviewPhotos(', 'function aiReviewRole('),ctx);
  const a={path:'/b',index:1,photo_id:null,photo_id_known:false,can_supplement:true,rating_decision:{version:'b'}};
  const b={path:'/a',index:0,photo_id:null,photo_id_known:false,can_supplement:true,rating_decision:{version:'a'}};
  const data={photo_items:[a,b]};
  const sorted=ctx.orderedAiReviewPhotos(ctx.filteredScorePhotosV2(data));
  assert.equal(sorted.length,2);assert.equal(sorted[0],b);assert.equal(sorted[1],a);
  assert.equal(data.photo_items[0],a);assert.equal(a.rating_decision.version,'b');assert.equal(b.rating_decision.version,'a');
  assert.equal(a.photo_id,null);assert.equal(b.photo_id,null);
});
