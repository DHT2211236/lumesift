import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import vm from 'node:vm';
import test from 'node:test';
const source=readFileSync(new URL('../static/app.js',import.meta.url),'utf8');
const undoSource=source.slice(source.indexOf('async function undoLatestPhotoOperation('),source.indexOf('$("btn-ai-rating-undo")?.addEventListener'));
const actionSource=source.slice(source.indexOf('async function scoreActionV2('),source.indexOf('async function acceptScoresV2('));
function harness(last={operation_id:'last-operation',kind:'archive',mode:'move',can_undo:true}) {
  const calls=[],dialogs=[],notes=[];let generation=1,pending=false,reply=async()=>true;
  const ctx=vm.createContext({aiReviewData:{job_id:'shown',mode:'copy',last_operation:last},aiAcceptBusy:false,
    TaskSwitch:{generation:()=>generation},ArchiveOperation:{blocked:()=>pending},
    confirmDialog:async(...args)=>{dialogs.push(args);return reply();},
    scoreActionV2:async(...args)=>{calls.push(args);return {restored:['one'],failed:[]};},toast:text=>notes.push(text)});
  vm.runInContext(undoSource,ctx);
  return {ctx,calls,dialogs,notes,reply(fn){reply=fn;},switchTask(){ctx.aiReviewData={job_id:'new',last_operation:last};generation++;},pending(){pending=true;}};
}
for(const [kind,mode,label,receipt] of [
  ['accept','move','接受建议','已还原接受前的决定。没有改动文件。'],
  ['write','copy','打星','已恢复写入前的星级。'],
  ['archive','move','移动','已把文件搬回原位并恢复原星级。'],
  ['archive','copy','复制','已移除本次生成且未被修改的副本，原片未动。'],
])test(`undo ${kind}/${mode} uses saved operation kind and exact ID`,async()=>{
  const h=harness({operation_id:'original',kind,mode,can_undo:true});await h.ctx.undoLatestPhotoOperation();
  assert.equal(h.calls[0][0],'/api/ai_review/operation/undo');assert.equal(h.calls[0][1].operation_id,'original');
  assert.equal(h.dialogs[0][0],`撤销最近一次${label}`);assert.equal(h.notes[0],receipt);
});
test('repeated undo click while confirmation is open produces one confirmation and mutation',async()=>{
  const h=harness();let release;h.reply(()=>new Promise(resolve=>release=resolve));const first=h.ctx.undoLatestPhotoOperation();
  await h.ctx.undoLatestPhotoOperation();assert.equal(h.dialogs.length,1);release(true);await first;assert.equal(h.calls.length,1);
});
test('task switch or changed latest operation while confirming cannot undo a different operation',async()=>{
  for(const change of [h=>h.switchTask(),h=>h.ctx.aiReviewData.last_operation={operation_id:'new'}]) {
    const h=harness();let release;h.reply(()=>new Promise(resolve=>release=resolve));const first=h.ctx.undoLatestPhotoOperation();
    change(h);release(true);await first;assert.equal(h.calls.length,0);
  }
});
test('pending file operation and absent/non-undoable histories never mutate',async()=>{
  const h=harness();h.pending();await h.ctx.undoLatestPhotoOperation();assert.equal(h.calls.length,0);
  for(const last of [null,{operation_id:'old',can_undo:false}]) {const h=harness(last);await h.ctx.undoLatestPhotoOperation();assert.equal(h.dialogs.length,0);}
});
test('an unconfirmed undo result never emits a success toast',async()=>{
  const h=harness();h.ctx.scoreActionV2=async()=>undefined;
  await h.ctx.undoLatestPhotoOperation();
  assert.equal(h.notes.length,0);
});
for(const failure of ['', 'snapshot', 'request'])test(`undo ${failure || 'partial result'} persists its outcome before task refresh`,async()=>{
  const records=[],result={restored:['one'],failed:[{reason:'目标冲突'}]};
  const ctx=vm.createContext({aiReviewData:{job_id:'shown'},aiAcceptBusy:false,
    ArchiveOperation:{recordUndo:(...args)=>records.push(args)},setAiBusy(){},updateScoreActionsV2(){},updateAiReviewActions(){},toast(){},
    renderAiReview(){},fetchJSON:async(url,opts={})=>{
      if(opts.method==='POST'){if(failure==='request')throw Error('连接中断');return result;}
      if(failure==='snapshot')throw Error('刷新失败');return {job_id:'shown'};
    }});
  vm.runInContext(actionSource,ctx);
  await ctx.scoreActionV2('/api/ai_review/operation/undo',{operation_id:'original'},'正在撤销移动…');
  assert.equal(records.length,1);assert.equal(records[0][0],'shown');assert.equal(records[0][1],'original');
  assert.deepEqual(JSON.parse(JSON.stringify(records[0][2])),failure==='request'?{error:'连接中断',unknown:true}:result);
});
test('manual arena winner uses mapping maximum and never displays hardcoded four-star metadata',()=>{
  const ctx=vm.createContext({});
  vm.runInContext(source.slice(source.indexOf('function aiReviewStars('),source.indexOf('function updateAiPhotoInspectorVisibility(')),ctx);
  const photo={path:'/synthetic',score:{stars:1}};
  const group={ai_picked:false,finished:true,winner:photo.path};
  for(const [mapping,stars] of [['123',3],['345',5],['main_alt',5]]) {
    assert.equal(ctx.aiReviewStars(photo,group,{star_mapping:mapping}),stars);
    assert.equal(ctx.aiReviewStars({...photo,effective_stars:stars},group,{}),stars);
    assert.equal(ctx.aiReviewStars({...photo,archive_level:0},group,{}),0);
  }
  assert.equal(ctx.aiReviewStars(photo,{...group,finished:false},{}),1);
});
