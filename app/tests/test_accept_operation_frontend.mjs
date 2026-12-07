import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import vm from 'node:vm';
import test from 'node:test';
const source = readFileSync(new URL('../static/accept-operation.js', import.meta.url), 'utf8');
const flush = async () => { for (let i=0;i<30;i++) await Promise.resolve(); };
function harness(fetch, shared = new Map()) {
  let now=0, next=0, generation=1;
  const timers=new Map(), nodes=new Map(), notes=[], renders=[], calls=[], busy=[], events={};
  let data={job_id:'a',edition:'2.3',groups:[],photo_items:[]};
  const node=id=>{if(!nodes.has(id))nodes.set(id,{hidden:true,textContent:'',dataset:{},handlers:{},setAttribute(){},addEventListener(k,f){this.handlers[k]=f;}});return nodes.get(id);};
  const storage={getItem:k=>shared.get(k)||null,setItem:(k,v)=>shared.set(k,v),removeItem:k=>shared.delete(k)};
  const ctx=vm.createContext({AbortController,localStorage:storage,
    crypto:{randomUUID:()=> 'test-operation'},navigator:{locks:{request:async(_,f)=>f()}},
    TaskSwitch:{generation:()=>generation,owner:()=>data.job_id,blocked:()=>false},
    document:{getElementById:node},window:{addEventListener:(k,f)=>events[k]=f},
    setTimeout:(fn,ms)=>{const id=++next;timers.set(id,{fn,at:now+ms});return id;},clearTimeout:id=>timers.delete(id),
    fetchJSON:async(url,opts)=>{calls.push({url,opts});return fetch(url,opts,{data,ctx});}});
  vm.runInContext(source,ctx);
  const api=ctx.AcceptOperation;
  api.configure({getData:()=>data,render:value=>{data=value;renders.push(value);ctx.ArchiveOperation?.sync();},update(){},
    busy:(...args)=>busy.push(args),toast:(s,ms)=>{notes.push(s);notes.duration=ms;},confirm:async()=>true});
  async function advance(ms) {
    const target=now+ms;
    await flush();
    for(;;) {
      const item=[...timers].filter(([,v])=>v.at<=target).sort((a,b)=>a[1].at-b[1].at)[0];
      if(!item)break;
      now=item[1].at;timers.delete(item[0]);item[1].fn();await flush();
    }
    now=target;await flush();
  }
  return {api,ctx,node,notes,renders,calls,busy,events,storage,shared,advance,
    switch(job='b'){data={job_id:job,groups:[],photo_items:[]};generation++;api.leave();},
    get data(){return data;},get timers(){return timers;}};
}
const running=(id='a',extra={})=>({job_id:id,operation_id:'test-operation',status:'running',stage:'identity',processed:3,total:435,
  accepted:2,unchanged:0,skipped:1,elapsed_ms:1200,...extra});
const completed=(id='a')=>running(id,{status:'completed',stage:'completed',processed:435,result:{ok:true,job_id:id,accepted:['x','y'],unchanged:['z'],skipped:[]}});
const snapshot=id=>({job_id:id,groups:[],photo_items:[{photo_id:'x',photo_id_known:true,score_accepted:true}]});
const unknown=()=>Object.assign(Error('unknown'),{status:404,code:'OPERATION_NOT_FOUND',data:{job_id:'a',operation_id:'test-operation'}});
const postCalls=h=>h.calls.filter(c=>c.opts?.method==='POST');
const never=()=>new Promise(()=>{});

test('real stages, exact counts and elapsed milliseconds never imply durability while running',()=>{
  const h=harness(never);
  for (const [stage,expected] of Object.entries({validating:'校验输入',originals:'核对原星级',identity:'核对照片身份',accepting:'整理接受决定',committing:'正在保存决定'})) {
    const text=h.api.text(running('a',{stage}));
    assert.match(text,new RegExp(expected));assert.match(text,/3\/435 张/);assert.match(text,/1 秒/);
    assert.match(text,/不代表已保存/);assert.doesNotMatch(text,/%|预计|已保存 2/);
  }
});

test('synchronous completion reads nested result arrays, pins job and releases after complete snapshot',async()=>{
  const h=harness(async(url,opts)=>opts.method==='POST'?completed():snapshot('a'));
  const pending=h.api.start();await h.advance(1000);await pending;
  assert.equal(postCalls(h).length,1);assert.equal(h.api.blocked('a'),false);
  const body=JSON.parse(postCalls(h)[0].opts.body);
  assert.equal(body.operation_id,'test-operation');assert.equal(body.job_id,'a');
  assert.equal(postCalls(h)[0].opts.headers['X-Task-ID'],'a');
  assert.equal(h.renders.length,1);assert.match(h.notes[0],/已保存 2 张决定 · 1 张已接受/);
  assert.equal(h.busy.at(-1)[0],false);assert.equal(h.timers.size,0);
});

test('successful accept refreshes the footer after the retained wait is cleared',async()=>{
  const h=harness(async(url,opts)=>opts.method==='POST'?completed():{
    ...snapshot('a'),last_operation:{operation_id:'test-operation',kind:'accept',can_undo:true}
  });
  vm.runInContext(readFileSync(new URL('../static/archive-operation.js',import.meta.url),'utf8'),h.ctx);
  h.ctx.ArchiveOperation.configure({getData:()=>h.data,update(){}});
  const pending=h.api.start();await h.advance(1000);await pending;
  assert.equal(h.api.blocked('a'),false);
  assert.equal(h.node('ai-archive-operation-title').textContent,'最近一次接受建议');
  assert.equal(h.node('ai-archive-operation-text').textContent,'操作记录已保存');
});

test('a batch with no new decisions explains only the source identity failures', async () => {
  const payload = completed();
  payload.result.accepted = [];
  payload.result.skipped = [
    {code:'source_identity', reason:'照片在分析后发生变化，请新建任务'},
    {code:'source_identity', reason:'照片在分析后发生变化，请新建任务'},
    {reason:'未评分'}, {reason:'failed'}
  ];
  const h = harness(async (url, opts) => opts.method === 'POST' ? payload : snapshot('a'));
  const pending = h.api.start();
  await h.advance(1000);
  await pending;
  assert.match(h.notes[0], /已保存 0 张决定.*跳过 4 张.*2 张未接受（照片在分析后发生变化，请新建任务）/);
  assert.doesNotMatch(h.notes[0], /未评分|failed/);
  assert.equal(h.notes.duration, 12000);
  assert.equal(h.api.blocked('a'), false);
});

test('lost POST response polls original operation and never sends another mutation',async()=>{
  let checks=0;
  const h=harness(async(url,opts)=>{
    if(opts.method==='POST')throw TypeError('lost response');
    if(url.includes('/status?'))return ++checks===1?running():completed();
    return snapshot('a');
  });
  const pending=h.api.start();await h.advance(1000);
  assert.match(h.node('ai-accept-operation-text').textContent,/已处理 3\/435/);
  assert.equal(h.api.blocked('a'),true);
  await h.advance(1000);await pending;
  assert.equal(postCalls(h).length,1);assert.equal(h.api.blocked('a'),false);
  for(const call of h.calls)assert.ok(call.opts.timeoutMs>0);
});

test('duplicate click/window reuses retained ID and performs no second POST',async()=>{
  const h=harness(async(url,opts)=>opts.method==='POST'?never():running());
  const pending=h.api.start();await flush();
  await h.api.start();
  const second=harness(async()=>running(),h.shared);
  const recheck=second.api.start();await flush();
  assert.equal(postCalls(h).length,1);assert.equal(postCalls(second).length,0);
  h.api.leave();second.api.leave();await h.advance(1000);await second.advance(1000);
  await pending;await recheck;
});

test('ending the 60-second wait aborts only HTTP, retains write protection and supports GET-only recovery',async()=>{
  let done=false;
  const h=harness(async(url,opts)=>opts.method==='POST'?never():url.includes('/status?')?(done?completed():running()):snapshot('a'));
  const pending=h.api.start();await h.advance(60000);await pending;
  assert.equal(h.busy.at(-1)[0],false);assert.equal(h.api.blocked('a'),true);
  assert.match(h.node('ai-accept-operation-text').textContent,/上次「接受 AI 建议」请求超时/);
  assert.match(h.node('ai-accept-operation-text').textContent,/不等于取消/);
  assert.equal(postCalls(h)[0].opts.signal.aborted,true);
  assert.throws(()=>h.api.guard('/api/ai_review/ratings/write',{method:'POST',headers:{'X-Task-ID':'a'},body:'{}'}),e=>e.code==='ACCEPT_UNCONFIRMED');
  done=true;
  await h.api.start();
  assert.equal(postCalls(h).length,1);assert.equal(h.api.blocked('a'),false);
});

test('explicit end-wait control leaves no timers and only enables status recovery',async()=>{
  const h=harness(async(_,opts)=>opts.method==='POST'?never():running());
  const pending=h.api.start();await flush();
  h.node('btn-ai-accept-stop').handlers.click();await flush();await pending;
  assert.equal(h.timers.size,0);assert.equal(h.api.blocked('a'),true);
  assert.equal(h.node('btn-ai-accept-stop').hidden,true);
  assert.match(h.node('ai-accept-operation-text').textContent,/后台可能仍在处理/);
});

test('completed POST with failed snapshot stays protected until a later full GET refresh',async()=>{
  let fail=true;
  const h=harness(async(url,opts)=>{
    if(opts.method==='POST'||url.includes('/status?'))return completed();
    if(fail)throw Error('snapshot timeout');
    return snapshot('a');
  });
  const pending=h.api.start();await h.advance(1000);await pending;
  assert.equal(h.api.blocked('a'),true);assert.match(h.node('ai-accept-operation-text').textContent,/操作已保存.*刷新失败/);
  fail=false;await h.api.start();
  assert.equal(h.api.blocked('a'),false);assert.equal(postCalls(h).length,1);
});

test('unknown operation refreshes authoritative decisions and needs explicit release before a new accept',async()=>{
  const h=harness(async(url,opts)=>{
    if(opts.method==='POST')throw TypeError('lost');
    if(url.includes('/status?'))throw unknown();
    return snapshot('a');
  });
  const pending=h.api.start();await h.advance(1000);await pending;
  assert.equal(h.renders.length,1);assert.equal(h.api.blocked('a'),true);
  assert.equal(h.node('btn-ai-accept-release').hidden,false);
  assert.match(h.node('ai-accept-operation-text').textContent,/原操作未知/);
  await h.api.start();assert.equal(postCalls(h).length,1);
  await h.node('btn-ai-accept-release').handlers.click();
  assert.equal(h.api.blocked('a'),false);
  assert.equal(h.notes.at(-1),'已解除等待。这不代表照片已写入原片。');
});

test('unknown status with incomplete snapshot cannot enable release or write',async()=>{
  const h=harness(async(url,opts)=>{if(opts.method==='POST')throw Error('lost');if(url.includes('/status?'))throw unknown();return {job_id:'a',groups:[]};});
  const pending=h.api.start();await h.advance(1000);await pending;
  assert.equal(h.api.blocked('a'),true);assert.equal(h.node('btn-ai-accept-release').hidden,true);
  assert.equal(h.renders.length,0);
});

test('failed operation displays backend error only after authoritative full refresh',async()=>{
  const h=harness(async(url,opts)=>opts.method==='POST'?running('a',{status:'failed',stage:'failed',code:'ACCEPT_FAILED',error:'磁盘已满'}):snapshot('a'));
  const pending=h.api.start();await h.advance(1000);await pending;
  assert.equal(h.api.blocked('a'),false);assert.match(h.notes[0],/失败：磁盘已满/);
  assert.doesNotMatch(h.notes[0],/已保存|已取消/);
});

test('same-job re-entry and late POST responses never repaint another generation',async()=>{
  let resolve;
  const h=harness(async(_,opts)=>opts.method==='POST'?new Promise(r=>resolve=r):running());
  const pending=h.api.start();await flush();
  h.switch('a');resolve(completed());await h.advance(1000);await pending;
  assert.equal(h.renders.length,0);assert.equal(h.notes.length,0);assert.equal(h.api.blocked('a'),true);
});

test('switching task during final snapshot ignores late success and preserves old recovery record',async()=>{
  let resolve;
  const h=harness(async(_,opts)=>opts.method==='POST'?completed():new Promise(r=>resolve=r));
  const pending=h.api.start();await h.advance(1000);
  h.switch();resolve(snapshot('a'));await flush();await pending;
  assert.equal(h.renders.length,0);assert.equal(h.notes.length,0);
  assert.equal(h.api.blocked('a'),true);assert.equal(h.api.blocked('b'),false);
});

test('mismatched operation/task status and incomplete completion receipts never unlock',async()=>{
  for(const bad of [running('b'),{...completed(),operation_id:'other'}, {...completed(),result:{accepted:2,skipped:0,unchanged:0}}]) {
    const h=harness(async()=>bad);const pending=h.api.start();await h.advance(1000);await pending;
    assert.equal(h.api.blocked('a'),true);assert.equal(h.renders.length,0);
  }
});

test('reload restores pending operation; storage change blocks other windows without aborting same-ID progress',async()=>{
  const h=harness(never);const pending=h.api.start();await flush();
  const second=harness(async()=>running(),h.shared);second.api.sync();
  assert.equal(second.api.blocked('a'),true);assert.equal(second.node('ai-accept-operation').hidden,false);
  h.events.storage({key:[...h.shared.keys()][0]});
  assert.equal(postCalls(h)[0].opts.signal.aborted,false);
  h.api.leave();await h.advance(1000);await pending;
});

test('missing Web Locks or local operation storage fails closed before any POST',async()=>{
  const h=harness(never);h.ctx.navigator.locks=null;await h.api.start();assert.equal(h.calls.length,0);
  const h2=harness(never);h2.storage.setItem=()=>{throw Error('storage unavailable');};
  await h2.api.start();assert.equal(h2.calls.length,0);assert.match(h2.notes[0],/无法保存/);
});

// ---- CP8 · R23（V4）：手动核对查到原请求后保留等待，需「已核对保存决定，解除等待」明确解除 ----
async function lostThenFound() {
  let found=false;
  const shared=new Map();
  const h=harness(async(url,opts)=>opts.method==='POST'?never():url.includes('/status?')?(found?completed():running()):snapshot('a'),shared);
  const pending=h.api.start();await h.advance(60000);await pending;
  assert.equal(h.api.blocked('a'),true);
  found=true;
  return {h,shared};
}

test('R23 手动核对查到原请求：刷新完整快照、保留原请求 ID、显示解除按钮且继续拦截写入',async()=>{
  const {h}=await lostThenFound();
  const renders=h.renders.length;
  h.node('btn-ai-accept-check').handlers.click();await h.advance(1000);
  assert.equal(h.renders.length,renders+1,'需刷新完整权威快照');
  assert.equal(h.notes.at(-1),'已查到原请求：决定已保存（3 张）。');
  assert.equal(h.api.blocked('a'),true);
  assert.equal(h.node('btn-ai-accept-release').hidden,false);
  assert.match(h.node('ai-accept-operation-text').textContent,/已查到原请求：决定已保存（3 张）。请核对后解除等待/);
  const stored=JSON.parse([...h.shared.values()][0]);
  assert.equal(stored.operation_id,'test-operation');assert.equal(stored.snapshot_checked,true);
  assert.throws(()=>h.api.guard('/api/ai_review/scores/accept',{method:'POST',headers:{'X-Task-ID':'a'},body:'{}'}),e=>e.code==='ACCEPT_UNCONFIRMED');
  assert.equal(postCalls(h).length,1,'不重复提交接受');
});

test('R23 重复点击核对只查询原请求，不提交、不清除等待',async()=>{
  const {h}=await lostThenFound();
  h.node('btn-ai-accept-check').handlers.click();await h.advance(1000);
  h.node('btn-ai-accept-check').handlers.click();await h.advance(1000);
  assert.equal(postCalls(h).length,1);
  assert.equal(h.api.blocked('a'),true);
  assert.equal(h.node('btn-ai-accept-release').hidden,false);
});

test('R23 重启后保留已核对的等待与解除按钮；解除不发提交',async()=>{
  const {h,shared}=await lostThenFound();
  h.node('btn-ai-accept-check').handlers.click();await h.advance(1000);
  const restarted=harness(async()=>never(),shared);
  restarted.api.sync();
  assert.equal(restarted.api.blocked('a'),true);
  assert.equal(restarted.node('btn-ai-accept-release').hidden,false);
  await restarted.node('btn-ai-accept-release').handlers.click();
  assert.equal(restarted.api.blocked('a'),false);
  assert.equal(restarted.notes.at(-1),'已解除等待。这不代表照片已写入原片。');
  assert.equal(postCalls(restarted).length,0,'解除不重放历史决定');
});

test('自动轮询到完成仍直接解除（非手动核对路径不变）',async()=>{
  let done=false;
  const h=harness(async(url,opts)=>opts.method==='POST'?never():url.includes('/status?')?(done?completed():running()):snapshot('a'));
  const pending=h.api.start();await h.advance(60000);await pending;
  done=true;await h.api.start();
  assert.equal(h.api.blocked('a'),false);
  assert.equal(postCalls(h).length,1);
});
