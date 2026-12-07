import test from 'node:test';
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import vm from 'node:vm';

const source = readFileSync(new URL('../static/operation-check.js', import.meta.url), 'utf8');
const archiveSource = readFileSync(new URL('../static/archive-operation.js', import.meta.url), 'utf8');
function harness(initial={job_id:'task',file_check_mode:'content'}) {
  const nodes = new Map(), calls = [], notes = [], saved = [];
  const node = id => {
    if (!nodes.has(id)) nodes.set(id, {value:'filename',textContent:'',listeners:{},addEventListener(type,fn){this.listeners[type]=fn;}});
    return nodes.get(id);
  };
  let data=initial, generation=1, pending=false, accepting=false, busy=false, switching=false, policy=null;
  let respond=async(_url,opts)=>({job_id:data.job_id,operation_check_mode:JSON.parse(opts.body).operation_check_mode});
  const ctx=vm.createContext({document:{getElementById:node},
    TaskSwitch:{generation:()=>generation,blocked:()=>switching},
    ArchiveOperation:{blocked:()=>pending,policyContext:()=>policy,checkPolicy(){}},AcceptOperation:{blocked:()=>accepting},
    fetchJSON:async(url,opts)=>{calls.push({url,opts});return respond(url,opts);}});
  vm.runInContext(source,ctx);
  ctx.OperationCheck.configure({getData:()=>data,busy:()=>busy,toast:text=>notes.push(text),save:()=>saved.push(node('file-check-mode').value)});
  return {api:ctx.OperationCheck,node,calls,notes,saved,getData:()=>data,
    setData(value){data=value;generation++;},setPending(value){pending=value;},setPolicy(value){policy=value;},setAccepting(value){accepting=value;},setBusy(value){busy=value;},setSwitching(value){switching=value;},
    respond(fn){respond=fn;},change(id,value){const el=node(id);el.value=value;return el.listeners.change?.({target:el});}};
}

test('opening a saved task shows its own mode without overwriting the new-task preference',()=>{
  const h=harness({job_id:'saved',file_check_mode:'filename',operation_check_mode:'content'});
  assert.equal(h.node('file-check-mode').value,'filename');
  assert.equal(h.node('operation-file-check-mode').value,'content');
  assert.equal(h.calls.length,0);
});

test('legacy empty operation mode inherits the original analysis mode',()=>{
  const h=harness({job_id:'saved',operation_check_mode:'',file_check_mode:'content'});
  assert.equal(h.node('operation-file-check-mode').value,'content');
});

test('mixed project preserves child settings until the user explicitly chooses a new mode',async()=>{
  const h=harness({job_id:'project:p',file_check_mode:'content',operation_check_mode:'mixed'});
  assert.equal(h.node('file-check-mode').value,'filename');
  assert.equal(h.node('operation-file-check-mode').value,'mixed');
  assert.match(h.node('operation-file-check-status').textContent,/各部分继续使用原检查方式/);
  assert.equal(h.calls.length,0);
  h.change('operation-file-check-mode','content');
  assert.equal(h.calls.length,1);
  assert.equal(h.api.busy(),true);
  await new Promise(setImmediate);
  assert.equal(h.api.busy(),false);
  assert.equal(h.getData().operation_check_mode,'content');
});

test('the review setting updates subsequent operations and next-choice preference without changing analysis or scores',async()=>{
  const score={value:3},data={job_id:'task',file_check_mode:'content',selection_config:{file_check_mode:'content'},photo_items:[{score}]};
  const h=harness(data);await h.api.changeTask('filename');
  assert.equal(h.calls.length,1);assert.equal(h.calls[0].url,'/api/ai_review/operation_check_mode');
  assert.deepEqual(JSON.parse(h.calls[0].opts.body),{job_id:'task',operation_check_mode:'filename'});
  assert.equal(h.calls[0].opts.headers['X-Task-ID'],'task');
  assert.equal(data.operation_check_mode,'filename');assert.equal(data.file_check_mode,'content');
  assert.equal(data.selection_config.file_check_mode,'content');assert.equal(data.photo_items[0].score,score);
  assert.deepEqual(h.saved,['filename']);
  assert.equal(h.node('file-check-mode').value,'filename');assert.equal(h.node('operation-file-check-mode').value,'filename');
});

for(const block of ['setPending','setAccepting','setBusy','setSwitching'])test(`${block} disables only the review setting and rejects a synthetic late task change`,async()=>{
  const h=harness();h[block](true);h.api.sync();
  assert.notEqual(h.node('file-check-mode').disabled,true);assert.equal(h.node('operation-file-check-mode').disabled,true);
  await h.change('operation-file-check-mode','filename');
  assert.equal(h.calls.length,0);assert.equal(h.node('operation-file-check-mode').value,'content');
  h[block](false);h.api.sync();assert.equal(h.node('operation-file-check-mode').disabled,false);
});

test('failure reverts the review setting, leaves the default untouched and reports the full error',async()=>{
  const h=harness();h.respond(async()=>{throw Error('目录 /synthetic/很长路径/不可访问');});
  await h.api.changeTask('filename');
  assert.equal(h.node('file-check-mode').value,'filename');assert.equal(h.node('operation-file-check-mode').value,'content');
  assert.match(h.notes[0],/\/synthetic\/很长路径\/不可访问/);assert.deepEqual(h.saved,[]);
});

test('a response from the previous task cannot update the new task or its preference',async()=>{
  const h=harness();let resolve;
  h.respond(()=>new Promise(done=>{resolve=done;}));
  const pending=h.api.changeTask('filename');
  h.setData({job_id:'next',file_check_mode:'content'});
  await h.change('file-check-mode','content');
  resolve({job_id:'task',operation_check_mode:'filename'});await pending;
  assert.equal(h.getData().operation_check_mode,undefined);assert.equal(h.node('file-check-mode').value,'content');
  assert.deepEqual(h.saved,[]);
});

test('a mismatched server receipt is not treated as saved',async()=>{
  const h=harness();h.respond(async()=>({job_id:'other',operation_check_mode:'filename'}));
  await h.api.changeTask('filename');assert.equal(h.getData().operation_check_mode,undefined);
  assert.match(h.notes[0],/回执不完整/);assert.equal(h.node('file-check-mode').value,'filename');
});

for (const data of [null,{job_id:'stale-review',file_check_mode:'content'}]) test(`home change never calls a task endpoint with ${data ? 'stale review owner' : 'no task'}`,async()=>{
  const h=harness(data);
  await h.change('file-check-mode','content');h.api.sync();
  await h.change('file-check-mode','filename');h.api.sync();
  assert.equal(h.calls.length,0);assert.equal(h.node('file-check-mode').value,'filename');
  assert.equal(h.node('operation-file-check-mode').disabled,!data);
});

test('a verified stopped operation may change the recovery strategy while retaining its operation ID',async()=>{
  const h=harness();h.setPending(true);h.setPolicy({operation_id:'original-op',status:'failed',recovery_required:true,change_allowed:true});h.api.sync();
  assert.equal(h.node('operation-file-check-mode').disabled,false);
  await h.api.changeTask('filename');
  assert.deepEqual(JSON.parse(h.calls[0].opts.body),{job_id:'task',operation_check_mode:'filename',operation_id:'original-op'});
  assert.equal(h.getData().operation_check_mode,'filename');
  assert.match(h.node('operation-file-check-status').textContent,/已停止/);
});

function policyHarness() {
  const nodes=new Map(), storage=new Map(), calls=[], listeners={};
  const node=id=>{if(!nodes.has(id))nodes.set(id,{value:'content',dataset:{},addEventListener(){}});return nodes.get(id);};
  let data=null, generation=1, switching=false, respond;
  const stopped={job_id:'task',operation_id:'original',status:'failed',recovery_required:true};
  storage.set('pic_selecter.archive_operation.v1.task',JSON.stringify(stopped));
  respond=async()=>stopped;
  const ctx=vm.createContext({document:{getElementById:node},
    localStorage:{getItem:key=>storage.get(key),setItem:(key,value)=>storage.set(key,value)},
    TaskSwitch:{generation:()=>generation,blocked:()=>switching},
    addEventListener:(type,fn)=>{listeners[type]=fn;},
    fetchJSON:async(url,opts)=>{calls.push({url,opts});return respond();}});
  ctx.window=ctx;vm.runInContext(archiveSource,ctx);vm.runInContext(source,ctx);
  ctx.ArchiveOperation.configure({getData:()=>data,update(){}});
  ctx.OperationCheck.configure({getData:()=>({job_id:'task'}),busy:()=>false});
  return {ctx,calls,node,stopped,ready(){data={job_id:'task'};},switching(value){switching=value;},
    nextGeneration(){generation++;},respond(fn){respond=fn;},focus(){listeners.focus();},
    sync(){ctx.OperationCheck.sync();},flush:async()=>{for(let i=0;i<20;i++)await Promise.resolve();}};
}

test('policy sync before review readiness or while switching consumes no query attempt',async()=>{
  const h=policyHarness();h.sync();assert.equal(h.calls.length,0);
  h.ready();h.switching(true);h.sync();assert.equal(h.calls.length,0);
  h.switching(false);h.sync();await h.flush();
  assert.equal(h.calls.length,1);assert.equal(h.node('operation-file-check-mode').disabled,false);
});

test('a policy receipt discarded across generations is retried once for the current generation',async()=>{
  const h=policyHarness();let resolve;h.ready();h.respond(()=>new Promise(done=>{resolve=done;}));h.sync();
  h.nextGeneration();h.sync();assert.equal(h.calls.length,1);
  h.respond(async()=>h.stopped);resolve(h.stopped);await h.flush();
  assert.equal(h.calls.length,2);assert.equal(h.node('operation-file-check-mode').disabled,false);
  h.sync();await h.flush();assert.equal(h.calls.length,2);
});

test('failed GET stays bounded and one app focus retries without any recovery or strategy POST',async()=>{
  const h=policyHarness();h.ready();h.respond(async()=>{throw Error('offline');});h.sync();await h.flush();
  for(let i=0;i<5;i++)h.sync();await h.flush();assert.equal(h.calls.length,1);
  assert.equal(h.node('operation-file-check-mode').disabled,true);
  h.respond(async()=>h.stopped);h.focus();await h.flush();
  assert.equal(h.calls.length,2);assert.equal(h.node('operation-file-check-mode').disabled,false);
  h.focus();await h.flush();assert.equal(h.calls.length,2);
  assert.ok(h.calls.every(call=>call.url.includes('/apply/status')&&!call.opts.method));
});
