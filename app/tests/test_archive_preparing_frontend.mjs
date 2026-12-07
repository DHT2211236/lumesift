import test from 'node:test';
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import vm from 'node:vm';

const source=readFileSync(new URL('../static/archive-operation.js',import.meta.url),'utf8');
const flush=async()=>{for(let i=0;i<30;i++)await Promise.resolve();};
function harness(){
  const nodes=new Map(),storage=new Map(),timers=new Map(),completed=[],calls=[];let next=0;
  const node=id=>{if(!nodes.has(id))nodes.set(id,{hidden:true,textContent:'',
    setAttribute(k,v){this[k]=v;},addEventListener(){}});return nodes.get(id);};
  let data={job_id:'project:p',operation_id:'op',status:'running',stage:'preparing',check_done:73,check_total:917,
    total:0,completed:0,current_file:'7R504613.HIF',elapsed_ms:23000,failed_count:0,skipped:0};
  const ctx=vm.createContext({AbortController,document:{getElementById:node},window:{addEventListener(){}},
    localStorage:{getItem:k=>storage.get(k),setItem:(k,v)=>storage.set(k,v),removeItem:k=>storage.delete(k)},
    navigator:{locks:{request:async(_,f)=>f()}},crypto:{randomUUID:()=> 'op'},
    TaskSwitch:{owner:()=> 'project:p',generation:()=>1,blocked:()=>false},
    setTimeout:fn=>{timers.set(++next,fn);return next;},clearTimeout:id=>timers.delete(id),
    fetchJSON:async(url,opts)=>{calls.push({url,opts});return data;}});
  vm.runInContext(source,ctx);const api=ctx.ArchiveOperation;
  api.configure({getData:()=>({job_id:'project:p'}),update(){},busy(){},toast(){},complete:async result=>completed.push(result)});
  async function tick(){await flush();const item=timers.entries().next().value;if(item){timers.delete(item[0]);item[1]();}await flush();}
  return {api,node,calls,completed,timers,tick,setData:value=>data={...data,...value}};
}

test('preparation shows real file-check counts and current file before archive total is known',async()=>{
  const h=harness(),pending=h.api.start({pipeline:true,action:'复制'});await h.tick();
  assert.equal(h.node('ai-busy-text').textContent,'检查文件 73／917 项（7%）');
  assert.match(h.node('ai-archive-stage').textContent,/准备中.*7R504613\.HIF.*23 秒/);
  assert.equal(h.node('ai-archive-progress').max,917);assert.equal(h.node('ai-archive-progress').value,73);
  assert.equal(h.completed.length,0);h.api.leave();await pending;assert.equal(h.timers.size,0);
});

test('transferring switches to the 636 actual pending photos and preserves terminal success/failure/skip counts',async()=>{
  const h=harness(),pending=h.api.start({pipeline:true,action:'移动'});await h.tick();
  h.setData({stage:'transferring',completed:12,total:636,current_file:'photo012.HIF',failed_count:1,skipped:2});await h.tick();
  assert.equal(h.node('ai-busy-text').textContent,'已完成 12／636 张（1%）');
  assert.equal(h.node('ai-archive-progress').max,636);
  assert.match(h.node('ai-archive-stage').textContent,/photo012\.HIF.*失败 1 张.*跳过 2 张/);
  const result={ok:true,failed:[{path:'failed.HIF',reason:'synthetic failure'}],skipped:['x','y'],applied_groups:633};
  h.setData({stage:'completed',status:'completed',completed:636,current_file:'',result});await h.tick();await pending;
  assert.equal(h.completed.length,1);assert.deepEqual(h.completed[0],result);
  assert.equal(h.api.blocked('project:p'),false);assert.equal(h.calls.filter(c=>c.opts.method==='POST').length,1);
});

test('unknown preparation counts stay indeterminate and do not borrow unrelated archive totals',async()=>{
  const h=harness();h.setData({check_total:null,check_done:0,total:917,completed:636});
  const pending=h.api.start({pipeline:true,action:'复制'});await h.tick();
  assert.equal(h.node('ai-busy-text').textContent,'正在准备归档清单');assert.equal(h.node('ai-archive-progress').hidden,true);
  h.api.leave();await pending;
});
