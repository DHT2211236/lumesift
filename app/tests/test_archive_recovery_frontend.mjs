import test from 'node:test';
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import vm from 'node:vm';

const source = readFileSync(new URL('../static/archive-operation.js', import.meta.url), 'utf8');
const prefix = 'pic_selecter.archive_operation.v1.task';
function harness({status='missing', conflict=false, refreshFailure=false, switchDuringRefresh=false, clean=false, legacyMessage=''}={}) {
  const storage=new Map([[prefix,JSON.stringify({job_id:'task',operation_id:'old',pipeline:true,message:legacyMessage})]]);
  const nodes=new Map(), calls=[], complete=[], notes=[];
  const node=id=>{if(!nodes.has(id))nodes.set(id,{hidden:true,textContent:'',dataset:{},addEventListener(){},setAttribute(){}});return nodes.get(id);};
  const terminal={job_id:'task',operation_id:'old',status:'completed',stage:'completed',total:3,completed:0,
    skipped:3,failed_count:0,recovery_required:false,result:{ok:true,recovered:true,failed:[],pending_paths:['a','b','c']}};
  if(clean)Object.assign(terminal,{completed:3,skipped:0,result:{ok:true,failed:[],pending_paths:[]}});
  const ctx=vm.createContext({AbortController,document:{getElementById:node},window:{addEventListener(){}},
    localStorage:{getItem:k=>storage.get(k),setItem:(k,v)=>storage.set(k,v),removeItem:k=>storage.delete(k)},
    navigator:{locks:{request:async(_,fn)=>fn()}},crypto:{randomUUID:()=> 'new'},
    TaskSwitch:{owner:()=> 'task',generation:()=>1,blocked:()=>false},setTimeout,clearTimeout,
    fetchJSON:async(url,opts={})=>{
      ctx.ArchiveOperation.guard(url,opts);calls.push({url,opts});
      if(url.endsWith('/recover'))return conflict ? {...terminal,status:'failed',stage:'failed',recovery_required:true,
        error:'目标文件冲突',result:{ok:false,failed:[{reason:'目标文件冲突'}]}} : terminal;
      if(status==='interrupted')return {...terminal,status:'failed',stage:'failed',recovery_required:true,code:'ARCHIVE_INTERRUPTED'};
      if(status==='running')return {...terminal,status:'running',stage:'archiving'};
      if(status==='completed')return terminal;
      throw Object.assign(Error('旧回执缺失'),{status:404,code:'OPERATION_NOT_FOUND'});
    }});
  vm.runInContext(source,ctx);
  ctx.ArchiveOperation.configure({getData:()=>({job_id:'task'}),update(){},busy(){},toast:s=>notes.push(s),
    complete:async result=>{
      complete.push(result);
      if(refreshFailure)throw Error('界面刷新失败');
      if(switchDuringRefresh)storage.set(prefix,JSON.stringify({job_id:'task',operation_id:'new-owner'}));
    }});
  return {api:ctx.ArchiveOperation,storage,calls,complete,notes,node};
}

for(const status of ['missing','interrupted'])test(`${status}: checks original files and clears lock only after refresh`,async()=>{
  const h=harness({status});await h.api.start({pipeline:true,action:'移动'});
  assert.equal(h.calls.filter(c=>c.url==='/api/ai_review/apply/recover').length,1);
  assert.equal(h.calls.some(c=>c.url==='/api/ai_review/apply'),false);
  assert.equal(h.api.blocked('task'),false);assert.equal(h.complete.length,1);
  assert.equal(h.complete[0].recovered,true);
});

test('conflicting files keep the old ID and do not loop or resubmit',async()=>{
  const h=harness({conflict:true});await h.api.start({pipeline:true,action:'移动'});
  assert.equal(h.api.blocked('task'),true);assert.equal(h.complete.length,0);
  assert.match(h.notes.at(-1),/目标文件冲突/);
  assert.equal(h.calls.filter(c=>c.opts.method==='POST').length,1);
});

test('explicit recheck does not report completion for a receipt that still needs recovery',async()=>{
  const h=harness({status:'interrupted',conflict:true});
  const pending=h.api.show();
  h.api.recheck();
  await pending;
  assert.equal(h.api.blocked('task'),true);
  assert.match(h.notes.at(-1),/目标文件冲突/);
  assert.equal(h.notes.some(note=>/原操作已完成/.test(note)),false);
  assert.equal(h.calls.some(call=>call.url==='/api/ai_review/apply'),false);
});

test('successful recovery followed by refresh failure keeps protection',async()=>{
  const h=harness({refreshFailure:true});await h.api.start({pipeline:true,action:'移动'});
  assert.equal(h.api.blocked('task'),true);assert.match(h.notes.at(-1),/界面刷新失败/);
});

test('a different operation created during refresh is never cleared',async()=>{
  const h=harness({status:'completed',switchDuringRefresh:true});await h.api.start({pipeline:true,action:'移动'});
  assert.equal(JSON.parse(h.storage.get(prefix)).operation_id,'new-owner');
});

test('recovery is restricted to the stored task and original operation ID',()=>{
  const h=harness();
  assert.doesNotThrow(()=>h.api.guard('/api/ai_review/apply/recover',{method:'POST',body:JSON.stringify({job_id:'task',operation_id:'old'})}));
  assert.throws(()=>h.api.guard('/api/ai_review/apply/recover',{method:'POST',body:JSON.stringify({job_id:'task',operation_id:'other'})}),e=>e.code==='ARCHIVE_UNCONFIRMED');
});

test('unknown state has a concise status and retains the full original error in details',()=>{
  const message='等待已结束，后台可能仍在处理；这不等于取消。原始错误：/synthetic/很长目录/原片.HIF 无访问权限';
  const h=harness({legacyMessage:message});h.api.sync();
  assert.equal(h.api.state('task'),'unknown');
  assert.equal(h.node('ai-archive-operation').dataset.state,'unknown');
  assert.equal(h.node('ai-archive-operation-title').textContent,'归档状态待确认');
  assert.equal(h.node('ai-archive-operation-text').textContent,'上次查看已结束，归档结果尚未确认。');
  assert.match(h.node('ai-archive-operation-error').textContent,/原始错误：\/synthetic\/很长目录\/原片.HIF 无访问权限/);
  assert.match(h.node('ai-archive-operation-error').textContent,/操作编号：old/);
});

test('confirmed receipt with remaining files shows partial and unlocks only after refresh',async()=>{
  const h=harness({status:'completed'});await h.api.start({pipeline:true,action:'移动'});
  assert.equal(h.api.state('task'),'partial');assert.equal(h.api.blocked('task'),false);
  assert.equal(h.node('ai-archive-operation-title').textContent,'归档部分完成');
  assert.equal(h.node('btn-ai-archive-check').hidden,true);
  assert.match(h.node('ai-archive-operation-error').textContent,/待完成文件：\na\nb\nc/);
  assert.equal(h.calls.some(c=>c.url==='/api/ai_review/apply'),false);
});

test('complete receipt is distinct from partial or unknown and hides the query button',async()=>{
  const h=harness({status:'completed',clean:true});await h.api.start({pipeline:true,action:'复制'});
  assert.equal(h.api.state('task'),'completed');assert.equal(h.api.blocked('task'),false);
  assert.equal(h.node('ai-archive-operation-title').textContent,'归档已完成');
  assert.equal(h.node('btn-ai-archive-check').hidden,true);
});

test('undo replaces the archive receipt with persistent restored and failed counts',async()=>{
  const h=harness({status:'completed'});await h.api.start({pipeline:true,action:'移动'});
  h.api.recordUndo('task','old',{restored:['a','b'],failed:[{path:'c',reason:'目标文件冲突'}]});
  assert.equal(h.api.state('task'),'partial');
  assert.equal(h.node('ai-archive-operation-title').textContent,'撤销部分完成');
  assert.equal(h.node('ai-archive-operation-text').textContent,'已还原 2 张 · 失败 1 项');
  assert.match(h.node('ai-archive-operation-error').textContent,/目标文件冲突/);
  h.api.sync();assert.equal(h.node('ai-archive-operation-title').textContent,'撤销部分完成');
  h.api.recordUndo('task','old',{restored:['c'],failed:[]});
  assert.equal(h.node('ai-archive-operation-title').textContent,'撤销已完成');
});

test('recording an undo result never releases an unconfirmed archive operation',()=>{
  const h=harness();h.api.recordUndo('task','old',{restored:['a'],failed:[]});
  assert.equal(h.api.blocked('task'),true);
  assert.equal(h.api.state('task'),'unknown');
});

test('zero restored and interrupted undo results never claim archive or undo completion',async()=>{
  const h=harness({status:'completed',clean:true});await h.api.start({pipeline:true,action:'移动'});
  h.api.recordUndo('task','old',{restored:[],failed:[{reason:'原路径冲突'}]});
  assert.equal(h.node('ai-archive-operation-title').textContent,'撤销未完成');
  assert.equal(h.node('ai-archive-operation-text').textContent,'已还原 0 张 · 失败 1 项');
  h.api.recordUndo('task','old',{error:'连接中断',unknown:true});
  assert.equal(h.node('ai-archive-operation-title').textContent,'撤销状态待确认');
  assert.match(h.node('ai-archive-operation-text').textContent,/结果尚未确认.*连接中断/);
});

test('a recovery conflict remains unknown but its verified stopped operation may change recovery policy',async()=>{
  const h=harness({conflict:true});await h.api.start({pipeline:true,action:'移动'});
  assert.equal(h.api.state('task'),'unknown');assert.equal(h.api.blocked('task'),true);
  assert.throws(()=>h.api.guard('/api/ai_review/operation_check_mode',{method:'POST',body:JSON.stringify({job_id:'task',operation_check_mode:'filename'})}),e=>e.code==='ARCHIVE_UNCONFIRMED');
  assert.doesNotThrow(()=>h.api.guard('/api/ai_review/operation_check_mode',{method:'POST',body:JSON.stringify({job_id:'task',operation_id:'old',operation_check_mode:'filename'})}));
  assert.match(h.node('ai-archive-operation-error').textContent,/目标文件冲突/);
});

test('read-only policy probe permits only a verified stopped original operation and never clears its archive lock',async()=>{
  const h=harness({status:'interrupted'});await h.api.checkPolicy('task');
  assert.equal(h.api.policyContext('task').change_allowed,true);assert.equal(h.api.blocked('task'),true);
  assert.equal(h.calls.length,1);assert.ok(h.calls[0].url.includes('/apply/status?'));
  assert.equal(h.calls[0].opts.method,undefined);assert.equal(h.complete.length,0);
  for(const operation_id of [undefined,'wrong'])assert.throws(()=>h.api.guard('/api/ai_review/operation_check_mode',{method:'POST',body:JSON.stringify({job_id:'task',operation_id,operation_check_mode:'filename'})}),e=>e.code==='ARCHIVE_UNCONFIRMED');
  assert.throws(()=>h.api.guard('/api/ai_review/apply',{method:'POST',body:JSON.stringify({job_id:'task',operation_id:'old'})}),e=>e.code==='ARCHIVE_UNCONFIRMED');
});

test('running and missing receipts never authorize a policy change',async()=>{
  for(const status of ['running','missing']){
    const h=harness({status});await h.api.checkPolicy('task');
    assert.notEqual(h.api.policyContext('task')?.change_allowed,true);
    assert.throws(()=>h.api.guard('/api/ai_review/operation_check_mode',{method:'POST',body:JSON.stringify({job_id:'task',operation_id:'old',operation_check_mode:'filename'})}),e=>e.code==='ARCHIVE_UNCONFIRMED');
    assert.equal(h.calls.length,1);assert.equal(h.complete.length,0);
  }
});
