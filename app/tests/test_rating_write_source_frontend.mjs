import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import vm from 'node:vm';
import test from 'node:test';

const src = readFileSync(new URL('../static/rating-write-source.js', import.meta.url), 'utf8');
const app = readFileSync(new URL('../static/app.js', import.meta.url), 'utf8');
const between = (a,b) => app.slice(app.indexOf(a), app.indexOf(b));
const photo = (photo_id, extra) => ({photo_id, can_write_rating:true, score_accepted:true, rating_decision:{version:`v-${photo_id}`}, ...extra});
const issue = (photo_id, code, reason) => ({photo_id, code, reason});
const offline = id => issue(id,'source_offline','原片所在磁盘未连接');
const checked = (job_id, pending, blocked) => ({ok:true,job_id,summary:{pending,ready:pending-blocked.length},blocked,
  sources:[{folder:'/Volumes/Fixture/Photos',code:blocked.some(i=>i.code==='source_offline')?'source_offline':'available'}]});

function harness({photos=[photo('first')], mode='rate'}={}) {
  const nodes = new Map(), writes=[], requests=[], notes=[];
  const node = id => {
    if (!nodes.has(id)) nodes.set(id,{hidden:true,textContent:'',handlers:{},addEventListener(k,fn){this.handlers[k]=fn;}});
    return nodes.get(id);
  };
  let generation=1, active=true, busy=false, reply=async()=>checked('task-a',photos.length,[]);
  const ctx=vm.createContext({document:{getElementById:node},aiReviewData:{job_id:'task-a',mode,photo_items:photos},
    TaskSwitch:{generation:()=>generation,blocked:()=>false},crypto:{randomUUID:()=> 'write-id'},
    fetchJSON:async (url, options)=>{requests.push([url,options]);return reply(url,options);},
    scoreActionV2:async (...args)=>{writes.push(args);return {summary:{written:1,preserved:0,blocked:0,failed:0}};},
    photoOperationUndoAction:()=>undefined,toast:text=>notes.push(text)});
  vm.runInContext(src + between('function photoIdKnown(', 'function filteredScorePhotosV2(')
    +between('async function writeRatingsV2(', '\ndocument.querySelectorAll("#ai-result-filters'),ctx);
  const api=ctx.RatingWriteSource;
  api.configure({targets:data=>ctx.pendingRatingWrites(data?.photo_items || []),data:()=>ctx.aiReviewData,
    active:()=>active,busy:()=>busy,update:()=>api.sync()});
  return {api,ctx,node,writes,requests,notes,setReply:fn=>reply=fn,leave(){active=false;generation++;api.sync();},
    setBusy(value){busy=value;api.sync();},change(data){generation++;ctx.aiReviewData=data;api.sync();}};
}

test('all original files offline: shows saved rating, no write, then read-only recheck enables continuation', async()=>{
  const h=harness({photos:Array.from({length:729},(_,i)=>photo(String(i))).concat(photo('ignored',{can_write_rating:false,score_accepted:false}))});
  h.setReply(async()=>checked('task-a',729,Array.from({length:729},(_,i)=>offline(String(i)))));
  await h.api.prepare();
  assert.equal(h.api.availability(h.ctx.aiReviewData).ready.length,0);
  assert.match(h.node('ai-rating-source-text').textContent,/原片未连接，729 张评级已保存/);
  assert.match(h.node('ai-rating-source-details').textContent,/729 张 · 原片所在磁盘未连接/);
  assert.match(h.node('ai-rating-source-details').textContent,/不是重新定位应用数据目录/);
  assert.equal(h.node('btn-ai-rating-source-check').hidden,false);
  await h.ctx.writeRatingsV2();
  assert.equal(h.writes.length,0);
  h.setReply(async()=>checked('task-a',729,[]));
  h.node('btn-ai-rating-source-check').handlers.click();
  await h.api.prepare();
  assert.equal(h.writes.length,0);
  assert.equal(h.node('ai-rating-source').hidden,true);
  assert.equal(h.api.availability(h.ctx.aiReviewData).ready.length,729);
  assert.deepEqual(h.requests.map(([path,options])=>[path, options.headers['X-Task-ID'],JSON.parse(options.body)]),
    Array.from({length:2},()=>['/api/ai_review/ratings/source','task-a',{job_id:'task-a'}]));
});

test('relocation only appears offline; cancel and wrong candidates do not commit; confirmation makes sources available', async()=>{
  const h=harness(), origin='/Volumes/Fixture/Photos', newFolder='/Volumes/New/Photos';
  let pick={cancelled:true}, canUse=false;
  h.ctx.webkit={messageHandlers:{chooseFolder:{postMessage:async ({purpose, requestId})=>({purpose, requestId, ...pick})}}};
  h.setReply(async (path, {body})=>{
    if (path.endsWith('/ratings/source')) return checked('task-a',1,[offline('first')]);
    const data=JSON.parse(body);
    assert.equal(data.source,origin);
    if (data.confirmation) {
      assert.equal(data.confirmation,'proof');
      return checked('task-a',1,[]);
    }
    return {ok:true,job_id:'task-a',folder:newFolder,can_use:canUse,matched:canUse?1:0,missing:canUse?0:1,token:'proof'};
  });
  await h.api.prepare();
  const locate=h.node('btn-ai-source-locate'), confirm=h.node('btn-ai-source-use');
  assert.equal(locate.hidden,false);
  assert.equal(h.api.unavailable(h.ctx.aiReviewData),true);
  await locate.handlers.click();
  assert.equal(h.requests.length,1);
  pick={folder:newFolder};
  await locate.handlers.click();
  assert.equal(h.node('ai-source-match').textContent,'匹配 0 张 · 缺失 1 张');
  assert.equal(confirm.hidden,true);
  await confirm.handlers.click();
  assert.equal(h.requests.length,2);
  canUse=true;
  await locate.handlers.click();
  assert.equal(confirm.hidden,false);
  assert.equal(h.api.unavailable(h.ctx.aiReviewData),true);
  await confirm.handlers.click();
  assert.equal(h.node('ai-source-choice').hidden,true);
  assert.equal(locate.hidden,true);
  assert.equal(h.api.unavailable(h.ctx.aiReviewData),false);
  assert.equal(h.writes.length,0);
});

test('a merged task submits only online valid unsent version IDs, never blocked, completed, or unconfirmed photos', async()=>{
  const h=harness({photos:[photo('online'),photo('off'),photo('pair'),photo('already',{
    rating_write:{status:'written',version:'v-already'}}),photo('never',{score_accepted:false,can_write_rating:false})]});
  h.setReply(async()=>checked('task-a',3,[offline('off'),issue('pair','companion_missing','配对照片缺失')]));
  await h.api.prepare();
  assert.match(h.node('ai-rating-source-text').textContent,/可处理 1 张 · 2 张暂不能写星/);
  assert.match(h.node('ai-rating-source-details').textContent,/配对照片缺失/);
  await h.ctx.writeRatingsV2();
  assert.equal(h.writes.length,1);
  assert.deepEqual(JSON.parse(JSON.stringify(h.writes[0][1])),{versions:{online:'v-online'},operation_id:'write-id'});
  assert.match(h.node('ai-rating-write-result').textContent,/本次写入 1 张/);
});

test('zero writes with blocked results is not rendered as success or as unconfirmed bulk skips', async()=>{
  const h=harness();
  h.ctx.scoreActionV2=async()=>({summary:{written:0,preserved:0,blocked:1,failed:0,unconfirmed:799},blocked:[offline('first')]});
  await h.ctx.writeRatingsV2();
  assert.match(h.notes[0],/本次写入 0 张 · 受阻 1 张/);
  assert.doesNotMatch(h.notes[0],/799|失败 0 张/);
  assert.match(h.node('ai-rating-write-result').textContent,/1 张 · 原片所在磁盘未连接/);
});

test('failed or mismatched check cannot authorize a speculative write; retry stays available',async()=>{
  const h=harness();
  h.setReply(async()=>checked('different-task',1,[]));
  await h.ctx.writeRatingsV2();
  assert.equal(h.writes.length,0);
  assert.equal(h.node('btn-ai-rating-source-check').hidden,false);
  assert.match(h.node('ai-rating-source-text').textContent,/暂时无法核对原片/);
  assert.doesNotMatch(h.node('ai-rating-source-text').textContent,/未连接/);
});

test('source checks coalesce and late replies cannot change the next task, including returning to the same ID',async()=>{
  const h=harness();let release;
  h.setReply(()=>new Promise(resolve=>release=resolve));
  const {aiReviewData:original}=h.ctx;
  const first=h.api.prepare(), write=h.ctx.writeRatingsV2();
  assert.equal(h.requests.length,1);
  h.setReply(async()=>checked('task-a',1,[offline('first')]));
  h.change({...original});
  await h.api.prepare();
  release(checked('task-a',1,[]));
  await first;await write;
  assert.equal(h.writes.length,0);
  assert.equal(h.api.availability(h.ctx.aiReviewData).ready.length,0);
  assert.match(h.node('ai-rating-source-text').textContent,/原片未连接/);
});

test('archive, no targets, active accept, and outside result view never start an unrelated source query',async()=>{
  const archive=harness({mode:'copy'}), empty=harness({photos:[]}), busy=harness(), hidden=harness();
  busy.setBusy(true);hidden.leave();
  for (const h of [archive,empty,busy,hidden]) {
    h.api.sync(); await h.api.prepare();
    assert.equal(h.requests.length,0);
  }
});
