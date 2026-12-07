import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import vm from 'node:vm';
import test from 'node:test';
const app = readFileSync(new URL('../static/app.js', import.meta.url),'utf8');
const ownership = readFileSync(new URL('../static/task-switch.js', import.meta.url),'utf8');
const requestCode = app.slice(app.indexOf('async function fetchJSON('),app.indexOf('function fmtElapsed('));
const switchCode = app.slice(app.indexOf('let unconfirmedSwitch ='),app.indexOf('// ---- 事件绑定 ----',app.indexOf('let unconfirmedSwitch =')));
const tick = () => new Promise(resolve=>setImmediate(resolve));
const deferred = () => {let resolve,reject;const promise=new Promise((a,b)=>{resolve=a;reject=b;});return {promise,resolve,reject};};
const failure = (code,state='failed') => ({http:409,body:{code,state,error:code}});
function harness(server = () => null, options = {}) {
  const nodes = new Map(), records = new Map(), calls=[], painted=[], notices=[], adopted=[];
  const get = id=>{if(!nodes.has(id))nodes.set(id,{textContent:'',hidden:true,dataset:{},addEventListener(type,fn){this[type]=fn;}});return nodes.get(id);};
  let seq = options.latestSeq || 0, active='old', epoch='epoch-1', uid=0;
  const store = options.storage || new Map();
  const ctx = vm.createContext({URLSearchParams,AbortController,console,
    crypto:{randomUUID:()=>`${options.clientId || "test"}-request-${++uid}`},navigator:options.navigator || {},
    localStorage:{getItem:k=>store.get(k),setItem:(k,v)=>store.set(k,v)},
    setTimeout:()=>1,clearTimeout(){},photoViewEpoch:0,lastSession:null,currentMode:'rate',aiReratePollTimer:null,aiRerateTask:null,
    document:{getElementById:get,body:{dataset:{view:'ai-review'}}},$:get,
    TaskParts:{activeId:()=>active,adopt:j=>{active=j.job_id;adopted.push(active);}},
    stopJobPolling(){},closeTaskPanel(){},taskIsRunning:j=>['running','grouping','checking'].includes(j.status),
    shouldShowPrescreen:s=>s.prescreen_required,shouldPreviewGroups:()=>false,partialDone:()=>false,
    enterProcessing:(folder,id)=>painted.push(id),enterPrescreen:async s=>painted.push(s.job_id),
    enterAiReview:async s=>painted.push(s.job_id),enterArena:async s=>painted.push(s.job_id),
    enterDone:async s=>painted.push(s.job_id),refreshTasks(){},toast:msg=>notices.push(msg),
    showView:()=>assert.fail('No failure may send the old view home'),
    fetch:async(url,opts={})=>{
      const body=opts.body ? JSON.parse(opts.body) : undefined;
      calls.push({url,opts,body});
      const injected=await server(url,opts,body,{active,seq,epoch});
      let answer=injected;
      if (answer===null || answer===undefined) {
        const parsed=new URL(url,'http://test');
        const id=parsed.searchParams.get('job_id');
        if(url==='/api/activate' && !body) answer={switch_epoch:epoch,job_id:active,latest_seq:seq,activation_id:'previous'};
        else if(url==='/api/activate' && body) {
          seq=Math.max(seq,body.switch_seq);active=body.job_id;
          answer={ok:true,state:'committed',...body,activation_id:`activation-${seq}`};
        } else if(parsed.pathname==='/api/activate' && parsed.searchParams.has('request_id')) answer=records.get(parsed.searchParams.get('request_id')) || {state:'unknown'};
        else if(parsed.pathname==='/api/job') answer={job_id:id,status:options.status || 'done',folder:'/temporary',};
        else if(parsed.pathname==='/api/status') answer={ready:true,job_id:id,tycoon_ai:true,ai_reviewed:false,mode:'rate',...options.statusPayload};
        else if(parsed.pathname==='/api/ai_review') answer={ready:true,job_id:id,groups:[]};
        else answer={job_id:id};
      }
      if(answer instanceof Error) throw answer;
      const status=answer.http || 200,data=answer.body || answer;
      if (body?.request_id && data.state) records.set(body.request_id,data);
      return {ok:status<400,status,text:async()=>JSON.stringify(data)};
    }});
  vm.runInContext(ownership+requestCode+switchCode,ctx);
  return {ctx,calls,painted,notices,adopted,nodes,get,store};
}
const committed = body=>({ok:true,state:'committed',...body,activation_id:`a-${body.switch_seq}`});

test('six out-of-order activation responses render only the sixth target',async()=>{
  const activations=[];
  const h=harness(async(url,opts,body)=>{
    if(url==='/api/activate' && body){const d=deferred();activations.push({body,...d});return d.promise;}
  });
  const pending=[];
  for(let i=1;i<=6;i++){pending.push(h.ctx.enterTask(`task-${i}`));await tick();}
  assert.equal(activations.length,6);
  assert.deepEqual(activations.map(x=>x.body.switch_seq),[1,2,3,4,5,6]);
  assert.equal(new Set(activations.map(x=>x.body.request_id)).size,6);
  assert.equal(h.ctx.TaskSwitch.owner(),'old');assert.equal(h.ctx.TaskSwitch.blocked(),true);
  for(const n of [6,2,5,1,4,3]){activations[n-1].resolve(committed(activations[n-1].body));await tick();}
  await Promise.all(pending);
  assert.deepEqual(h.painted,['task-6']);assert.deepEqual(h.adopted,['task-6']);
  assert.equal(h.ctx.TaskSwitch.owner(),'task-6');assert.equal(h.ctx.TaskSwitch.blocked(),false);
  assert.ok(h.calls.filter(c=>['/api/job','/api/status','/api/ai_review'].some(path=>c.url.startsWith(path+'?')))
    .every(c=>new URL(c.url,'http://test').searchParams.get('job_id')==='task-6'));
});

test('late completed reads from A never replace newly selected B',async()=>{
  const a=deferred();
  const h=harness(url=>url==='/api/ai_review?job_id=A'?a.promise:null);
  const first=h.ctx.enterTask('A');await tick();
  await h.ctx.enterTask('B');a.resolve({ready:true,job_id:'A'});await first;
  assert.deepEqual(h.painted,['B']);assert.deepEqual(h.adopted,['B']);
});

test('known failed preparation keeps old view and read-only displayed ownership',async()=>{
  const h=harness((url,opts,body)=>body && url==='/api/activate'?failure('SNAPSHOT_UNAVAILABLE'):null);
  await h.ctx.enterTask('broken');
  assert.deepEqual(h.painted,[]);assert.deepEqual(h.adopted,[]);
  assert.equal(h.ctx.TaskSwitch.owner(),'old');assert.equal(h.ctx.TaskSwitch.blocked(),true);
  assert.match(h.notices[0],/SNAPSHOT_UNAVAILABLE/);
});

test('lost activation ACK resolves only with the same request record',async()=>{
  let sent;
  const h=harness((url,opts,body)=>{
    if(url==='/api/activate' && body){sent=body;return new TypeError('network lost');}
    if(url.startsWith('/api/activate?')) {
      assert.equal(new URL(url,'http://test').searchParams.get('request_id'),sent.request_id);
      return {...committed(sent),current_job_id:sent.job_id,current_activation_id:`a-${sent.switch_seq}`};
    }
  });
  await h.ctx.enterTask('target');
  assert.deepEqual(h.painted,['target']);assert.equal(h.ctx.TaskSwitch.blocked(),false);
  assert.equal(h.calls.filter(c=>c.body?.request_id).length,1);
});

test('pending request record preserves view and blocks rating writes until explicit reconciliation',async()=>{
  let sent,confirmed=false;
  const h=harness((url,opts,body)=>{
    if(url==='/api/activate' && body){sent=body;return new TypeError('network lost');}
    if(url.startsWith('/api/activate?')) return confirmed?committed(sent):{state:'pending',...sent};
  });
  await h.ctx.enterTask('target');
  assert.deepEqual(h.painted,[]);assert.equal(h.ctx.TaskSwitch.owner(),'old');
  await assert.rejects(h.ctx.fetchJSON('/api/ai_review/ratings/write',{method:'POST',body:'{}'}),e=>e.code==='SWITCH_UNCONFIRMED');
  assert.equal(h.calls.some(c=>c.url==='/api/ai_review/ratings/write'),false);
  assert.equal(h.get('task-switch-recheck').hidden,false);
  confirmed=true;await h.get('task-switch-recheck').click();
  assert.deepEqual(h.painted,['target']);assert.equal(h.ctx.TaskSwitch.blocked(),false);
});

test('unknown record is never treated as failure or current-active proof',async()=>{
  const h=harness((url,opts,body)=>{
    if(url==='/api/activate' && body)return new TypeError('network lost');
    if(url.startsWith('/api/activate?')) return {state:'unknown',current_job_id:'target'};
  });
  await h.ctx.enterTask('target');
  assert.deepEqual(h.painted,[]);assert.equal(h.ctx.TaskSwitch.blocked(),true);
  await h.ctx.enterTask('target');
  assert.equal(h.calls.filter(c=>c.url==='/api/activate'&&c.body).length,2);
});

test('a committed result with a later active generation cannot be adopted',async()=>{
  const h=harness((url,opts,body)=>body && url==='/api/activate'
    ? {...committed(body),current_activation_id:'another-commit',current_job_id:'different'}:null);
  await h.ctx.enterTask('target');assert.deepEqual(h.painted,[]);
  assert.equal(h.ctx.TaskSwitch.blocked(),true);
});

test('mismatched target reads leave previous result intact and forbid writes',async()=>{
  const h=harness(url=>url==='/api/status?job_id=target'?{ready:true,job_id:'wrong'}:null);
  await h.ctx.enterTask('target');assert.deepEqual(h.painted,[]);
  assert.equal(h.ctx.TaskSwitch.owner(),'old');assert.equal(h.ctx.TaskSwitch.blocked(),true);
});

test('server high water and persisted sequence both survive refresh without Web Locks',async()=>{
  const storage=new Map([['pic_selecter.switch_seq.epoch-1','55']]);
  const h=harness(undefined,{latestSeq:90,storage});await h.ctx.enterTask('A');
  assert.equal(h.calls.find(c=>c.body?.switch_seq).body.switch_seq,91);
  const refreshed=harness(undefined,{latestSeq:80,storage});await refreshed.ctx.enterTask('B');
  assert.equal(refreshed.calls.find(c=>c.body?.switch_seq).body.switch_seq,92);
});

test('superseded allocation never retries; only a fresh user selection allocates above current high water',async()=>{
  let posts=0, latest=5;
  const h=harness((url,opts,body)=>{
    if(url==='/api/activate'&&!body) return {switch_epoch:'epoch-1',latest_seq:latest};
    if(url==='/api/activate'&&body){posts++;if(posts===1){latest=20;return failure('SWITCH_SUPERSEDED','superseded');}}
  });
  await h.ctx.enterTask('target');
  assert.deepEqual(h.calls.filter(c=>c.body?.switch_seq).map(c=>c.body.switch_seq),[6]);
  assert.deepEqual(h.painted,[]);
  // This call represents an explicit new click, not an automatic continuation.
  await h.ctx.enterTask('target');
  assert.deepEqual(h.calls.filter(c=>c.body?.switch_seq).map(c=>c.body.switch_seq),[6,21]);
  assert.deepEqual(h.painted,['target']);
});

test('two tabs: slow seq30 superseded by committed seq31 must never post seq32',async()=>{
  const slow=deferred(), received=[];
  let latest=29, active='old';
  const sharedServer=(url,opts,body)=>{
    if(url!=='/api/activate')return null;
    if(!body)return {switch_epoch:'epoch-1',latest_seq:latest,job_id:active,activation_id:`shared-${latest}`};
    received.push(body);
    latest=Math.max(latest,body.switch_seq);
    if(body.switch_seq===30)return slow.promise;
    active=body.job_id;
    return committed(body);
  };
  // Separate page contexts, no Web Locks, no shared localStorage.
  const first=harness(sharedServer,{clientId:"first"}), second=harness(sharedServer,{clientId:"second"});
  const pendingFirst=first.ctx.enterTask('tab-one-old-intent');await tick();
  assert.equal(received[0].switch_seq,30);
  await second.ctx.enterTask('tab-two-latest');
  assert.equal(active,'tab-two-latest');assert.equal(received[1].switch_seq,31);
  slow.resolve(failure('SWITCH_SUPERSEDED','superseded'));await pendingFirst;
  assert.deepEqual(received.map(r=>r.switch_seq),[30,31]);
  assert.equal(new Set(received.map(r=>r.request_id)).size,2);
  assert.equal(active,'tab-two-latest');assert.equal(latest,31);
  assert.deepEqual(first.painted,[]);assert.deepEqual(second.painted,['tab-two-latest']);
  assert.equal(first.ctx.TaskSwitch.owner(),'old');assert.equal(first.ctx.TaskSwitch.blocked(),true);
  assert.match(first.get('task-switch-detail').textContent,/已有更新.*重新选择/);
});

test('Web Locks is optional and used when present for sequence allocation',async()=>{
  const locks=[];
  const h=harness(undefined,{navigator:{locks:{request:async(name,fn)=>{locks.push(name);return fn();}}}});
  await h.ctx.enterTask('A');assert.deepEqual(locks,['pic_selecter.switch_seq.epoch-1']);
});

test('old reads are bound to the displayed task even when backend active has changed',async()=>{
  const h=harness();await h.ctx.enterTask('A');
  const d=deferred();
  // Start a request in A, then begin B before its body is consumed.
  const original=h.ctx.fetch;
  h.ctx.fetch=async(url,opts)=>url.startsWith('/api/group?')?{ok:true,text:()=>d.promise}:original(url,opts);
  const reading=h.ctx.fetchJSON('/api/group');const switched=h.ctx.enterTask('B');
  await switched;d.resolve(JSON.stringify({job_id:'A'}));
  await assert.rejects(reading,e=>e.code==='SWITCH_SUPERSEDED');
});

test('committed activation with unreadable results has a distinct notice and keeps the old view',async()=>{
  const h=harness(url=>url==='/api/status?job_id=target'?failure('SNAPSHOT_UNAVAILABLE'):null);
  await h.ctx.enterTask('target');assert.deepEqual(h.painted,[]);
  assert.match(h.get('task-switch-detail').textContent,/曾提交激活.*尚未加载并确认完成/);
  assert.equal(h.ctx.TaskSwitch.owner(),'old');assert.equal(h.ctx.TaskSwitch.blocked(),true);
});

test('leaving while activation is pending prevents it from reopening a view',async()=>{
  const d=deferred();let body;
  const h=harness((url,opts,b)=>{if(url==='/api/activate'&&b){body=b;return d.promise;}});
  const selecting=h.ctx.enterTask('A');await tick();h.ctx.TaskSwitch.leave();
  d.resolve(committed(body));await selecting;
  assert.deepEqual(h.painted,[]);assert.equal(h.ctx.TaskSwitch.blocked(),true);
});

test('new start changes read ownership instead of retaining the previous task',async()=>{
  const h=harness();await h.ctx.enterTask('A');h.ctx.TaskSwitch.started('new-start');
  await h.ctx.fetchJSON('/api/job');
  assert.equal(h.calls.at(-1).url,'/api/job?job_id=new-start');
  assert.equal(h.ctx.TaskSwitch.blocked(),false);
});

test('a dialog opened for A cannot authorize a task action after switching to B',async()=>{
  const h=harness();
  const confirmation=deferred();
  h.ctx.document.createElement=()=>({append(){}});
  h.ctx.document.createTextNode=body=>body;
  h.ctx.openGlobalDialog=()=>confirmation.promise;
  vm.runInContext(app.slice(app.indexOf('async function confirmDialog('),app.indexOf('// 任务提醒使用独立对话框')),h.ctx);
  const dialog=h.ctx.confirmDialog('write','A');
  await h.ctx.enterTask('B');confirmation.resolve(true);
  assert.equal(await dialog,false);
});

test('latest failed target never authorizes an earlier in-flight selection to render',async()=>{
  const older=deferred();let oldBody;
  const h=harness((url,opts,body)=>{
    if(url==='/api/activate'&&body?.job_id==='A'){oldBody=body;return older.promise;}
    if(url==='/api/activate'&&body?.job_id==='missing')return failure('TASK_NOT_FOUND');
  });
  const a=h.ctx.enterTask('A');await tick();await h.ctx.enterTask('missing');
  older.resolve(committed(oldBody));await a;
  assert.deepEqual(h.painted,[]);assert.equal(h.ctx.TaskSwitch.owner(),'old');
  assert.equal(h.ctx.TaskSwitch.blocked(),true);
});

test('A-B-A preserves the final selection even for the same task id',async()=>{
  const replies=[];
  const h=harness((url,opts,body)=>{
    if(url==='/api/activate'&&body){const d=deferred();replies.push({...d,body});return d.promise;}
  });
  const tasks=[];for(const id of ['A','B','A']){tasks.push(h.ctx.enterTask(id));await tick();}
  for(const index of [2,0,1]){replies[index].resolve(committed(replies[index].body));await tick();}
  await Promise.all(tasks);assert.deepEqual(h.painted,['A']);assert.equal(h.ctx.TaskSwitch.owner(),'A');
});

test('rating response started before switching cannot continue painting after the new selection',async()=>{
  const writing=deferred();
  const h=harness((url,opts)=>url==='/api/ai_review/ratings/write' && opts.method==='POST'?writing.promise:null);
  const request=h.ctx.fetchJSON('/api/ai_review/ratings/write',{method:'POST',headers:{'X-Task-ID':'old'},body:'{}'});
  await tick();await h.ctx.enterTask('B');writing.resolve({ok:true,job_id:'old'});
  await assert.rejects(request,e=>e.code==='SWITCH_SUPERSEDED');
  assert.equal(h.calls.find(c=>c.url==='/api/ai_review/ratings/write').opts.headers['X-Task-ID'],'old');
  assert.deepEqual(h.painted,['B']);
});

test('cleared storage with no Web Locks uses high water before its first POST',async()=>{
  const h=harness(undefined,{latestSeq:31,storage:new Map(),navigator:{}});
  await h.ctx.enterTask('fresh-click');
  const posts=h.calls.filter(c=>c.url==='/api/activate'&&c.body);
  assert.equal(posts.length,1);assert.equal(posts[0].body.switch_seq,32);
  assert.equal(h.calls[0].url,'/api/activate');assert.equal(h.calls[0].body,undefined);
});

test('epoch mismatch is not allowed to resurrect an old intent by automatic POST',async()=>{
  const h=harness((url,opts,body)=>url==='/api/activate'&&body?failure('SWITCH_EPOCH_MISMATCH'):null);
  await h.ctx.enterTask('old-epoch-intent');
  assert.equal(h.calls.filter(c=>c.url==='/api/activate'&&c.body).length,1);
  assert.deepEqual(h.painted,[]);
});

test('superseded request record returned after a lost ACK also stops without resubmitting',async()=>{
  let sent;
  const h=harness((url,opts,body)=>{
    if(url==='/api/activate'&&body){sent=body;return new TypeError('lost ACK');}
    if(url.startsWith('/api/activate?'))return {...sent,state:'superseded',code:'SWITCH_SUPERSEDED'};
  });
  await h.ctx.enterTask('old-intent');
  assert.equal(h.calls.filter(c=>c.url==='/api/activate'&&c.body).length,1);
  assert.deepEqual(h.painted,[]);assert.equal(h.ctx.TaskSwitch.blocked(),true);
  assert.match(h.get('task-switch-detail').textContent,/已有更新.*重新选择/);
});

for (const busy_reason of ['target_task_lock','global_commit_lock']) test(`${busy_reason} rejects activation accurately and retries only on an explicit click`,async()=>{
  let reject=true;
  const error=busy_reason==='target_task_lock'?'目标任务正在保存或处理，请等待当前操作结束后重试':'任务状态正在提交，请稍后重试';
  const h=harness((url,opts,body)=>url==='/api/activate'&&body&&reject
    ?{http:409,body:{...body,state:'failed',code:'TASK_BUSY',busy_reason,error}}:null);
  // An earlier intent may have changed the backend; the failed retry must keep writes blocked.
  h.ctx.TaskSwitch.unknown(h.ctx.TaskSwitch.begin('earlier'));
  await h.ctx.enterTask('project:p');
  assert.equal(h.ctx.TaskSwitch.blocked(),true);
  assert.equal(h.ctx.TaskSwitch.owner(),'old');
  assert.deepEqual(h.painted,[]);
  assert.ok(h.get('task-switch-detail').textContent.includes(error));
  assert.match(h.get('task-switch-detail').textContent,/点击重试.*仅供浏览/);
  assert.equal(h.calls.filter(c=>c.body?.request_id).length,1);
  assert.equal(h.calls.some(c=>c.url.startsWith('/api/activate?')),false);
  await assert.rejects(h.ctx.fetchJSON('/api/ai_review/ratings/write',{method:'POST',body:'{}'}),e=>e.code==='SWITCH_UNCONFIRMED');
  reject=false;
  const retry=h.get('task-switch-recheck').click();
  await h.get('task-switch-recheck').click();
  await retry;
  assert.equal(h.calls.filter(c=>c.body?.request_id).length,2);
  assert.deepEqual(h.painted,['project:p']);
  assert.equal(h.ctx.TaskSwitch.blocked(),false);
  assert.equal(h.get('task-switch-banner').hidden,true);
});

test('legacy TASK_BUSY without busy_reason preserves its generic message and never invents a lock cause',async()=>{
  const h=harness((url,opts,body)=>url==='/api/activate'&&body
    ?{http:409,body:{...body,state:'failed',code:'TASK_BUSY',error:'任务正忙，请稍后重试'}}:null);
  await h.ctx.enterTask('project:p');
  assert.match(h.get('task-switch-detail').textContent,/任务正忙.*点击重试/);
  assert.doesNotMatch(h.get('task-switch-detail').textContent,/正在保存|正在提交/);
  assert.equal(h.ctx.TaskSwitch.owner(),'old');
  assert.equal(h.ctx.TaskSwitch.blocked(),true);
  assert.equal(h.calls.filter(c=>c.body?.request_id).length,1);
});

test('legacy busy with no definitive state stays unconfirmed until its request can be checked',async()=>{
  const h=harness((url,opts,body)=>{
    if(url==='/api/activate'&&body)return {http:409,body:{code:'TASK_BUSY',error:'任务正忙，请稍后重试'}};
    if(url.startsWith('/api/activate?'))return {state:'unknown'};
  });
  await h.ctx.enterTask('project:p');
  assert.equal(h.ctx.TaskSwitch.blocked(),true);assert.deepEqual(h.painted,[]);
  assert.equal(h.calls.filter(c=>c.body?.request_id).length,1);
});

for (const phase of ['complete','ai-review']) test(`${phase} merged snapshots stay read-only until review and final activation confirmation finish`,async()=>{
  const review=deferred(),confirmation=deferred();
  let sent;
  const h=harness((url,opts,body)=>{
    if(url==='/api/activate'&&body){sent=body;return committed(body);}
    if(url.startsWith('/api/ai_review?'))return review.promise;
    if(url.startsWith('/api/activate?'))return confirmation.promise;
  },{status:phase==='complete'?'done':'done(ai-review)',statusPayload:{session_phase:phase}});
  const opening=h.ctx.enterTask('project:p');await tick();
  assert.deepEqual(h.painted,[]);assert.equal(h.ctx.TaskSwitch.blocked(),true);
  review.resolve({ready:true,job_id:'project:p',groups:[],photo_items:[]});await tick();
  assert.deepEqual(h.painted,[]);assert.equal(h.ctx.TaskSwitch.owner(),'old');
  assert.equal(h.ctx.TaskSwitch.blocked(),true);
  confirmation.resolve({...committed(sent),current_activation_id:`a-${sent.switch_seq}`,current_job_id:'project:p'});
  await opening;
  assert.deepEqual(h.painted,['project:p']);assert.equal(h.ctx.TaskSwitch.blocked(),false);
  for(const c of h.calls.filter(c=>/\/api\/(job|status|ai_review)\?/.test(c.url)))assert.equal(c.opts.cache,'no-store');
});

test('another window changing activation while review loads prevents adoption after snapshots arrive',async()=>{
  const h=harness((url,opts,body)=>url.startsWith('/api/activate?')
    ?{...committed(h.calls.find(c=>c.body).body),current_activation_id:'newer',current_job_id:'other'}:null);
  await h.ctx.enterTask('project:p');
  assert.deepEqual(h.painted,[]);assert.equal(h.ctx.TaskSwitch.blocked(),true);
  assert.match(h.get('task-switch-detail').textContent,/活跃任务已再次改变/);
});

const timeoutError=()=>Object.assign(new Error('请求超时，服务尚未及时响应，请稍后重试'),{name:'AbortError',code:'REQUEST_TIMEOUT'});

test('activation timeout checks the same request and does not resubmit a POST',async()=>{
  let sent;
  const h=harness((url,opts,body)=>{
    if(url==='/api/activate'&&body){sent=body;return timeoutError();}
    if(url.startsWith('/api/activate?'))return committed(sent);
  });
  await h.ctx.enterTask('project:p');
  assert.deepEqual(h.painted,['project:p']);assert.equal(h.ctx.TaskSwitch.blocked(),false);
  assert.equal(h.calls.filter(c=>c.body?.request_id).length,1);
});

test('review timeout retains the old view and repeated recovery clicks only reload one original request',async()=>{
  let timedOut=true,reads=0;
  const later=deferred();
  const h=harness(url=>{
    if(url.startsWith('/api/ai_review?')){
      reads++;
      return timedOut?timeoutError():later.promise;
    }
  });
  await h.ctx.enterTask('project:p');
  assert.equal(h.ctx.TaskSwitch.blocked(),true);assert.deepEqual(h.painted,[]);
  assert.match(h.get('task-switch-detail').textContent,/请求超时.*点击核对原请求并重载/);
  timedOut=false;
  const retry=h.get('task-switch-recheck').click();await tick();
  await h.get('task-switch-recheck').click();
  assert.equal(reads,2);assert.deepEqual(h.painted,[]);
  later.resolve({ready:true,job_id:'project:p',groups:[]});await retry;
  assert.deepEqual(h.painted,['project:p']);assert.equal(h.ctx.TaskSwitch.blocked(),false);
  assert.equal(h.calls.filter(c=>c.body?.request_id).length,1);
});

test('a failed record discovered after a lost ACK shows its actionable cause and protects earlier uncertainty',async()=>{
  let sent;
  const h=harness((url,opts,body)=>{
    if(url==='/api/activate'&&body){sent=body;return timeoutError();}
    if(url.startsWith('/api/activate?'))return {...sent,state:'failed',code:'TASK_BUSY',busy_reason:'global_commit_lock',error:'任务状态正在提交，请稍后重试'};
  });
  h.ctx.TaskSwitch.unknown(h.ctx.TaskSwitch.begin('earlier'));
  await h.ctx.enterTask('project:p');
  assert.match(h.get('task-switch-detail').textContent,/任务状态正在提交.*点击重试.*仅供浏览/);
  assert.equal(h.ctx.TaskSwitch.blocked(),true);
  assert.equal(h.calls.filter(c=>c.body?.request_id).length,1);
});

for (const current of [{current_activation_id:''},{current_job_id:'different'}]) test(`final request confirmation rejects changed ownership ${JSON.stringify(current)}`,async()=>{
  let sent;
  const h=harness((url,opts,body)=>{
    if(url==='/api/activate'&&body){sent=body;return committed(body);}
    if(url.startsWith('/api/activate?'))return {...committed(sent),...current};
  });
  await h.ctx.enterTask('project:p');
  assert.deepEqual(h.painted,[]);assert.equal(h.ctx.TaskSwitch.blocked(),true);
});

test('completed merged results open the final view without pretending review is still pending',async()=>{
  let confirmations=0;
  const h=harness((url)=>{
    if(url.startsWith('/api/ai_review?'))assert.fail('completed result does not request a review snapshot');
    if(url.startsWith('/api/activate?'))confirmations++;
  },{status:'done',statusPayload:{session_phase:'complete',ai_reviewed:true,finished_groups:0,total_groups:0}});
  h.ctx.enterDone=async s=>h.painted.push(`done:${s.job_id}`);
  await h.ctx.enterTask('project:p');
  assert.deepEqual(h.painted,['done:project:p']);assert.equal(confirmations,1);
  assert.equal(h.ctx.TaskSwitch.blocked(),false);
});
