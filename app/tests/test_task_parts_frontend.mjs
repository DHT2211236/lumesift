import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';

function partsHarness(overrides={}){
  const elements=new Map(), entered=[], listeners={};
  function element(){return {children:[],dataset:{},style:{},listeners:{},value:'100',clientWidth:1000,scrollLeft:0,
    classList:{add(){},remove(){},toggle(name,on){this[name]=on;}},setAttribute(k,v){this[k]=v;},
    addEventListener(k,fn){this.listeners[k]=fn;},dispatchEvent(){},close(){this.open=false;},showModal(){this.open=true;},
    querySelector(){const find=node=>node.checked?node:node.children.map(find).find(Boolean);return find(this);},
    append(...nodes){for(const n of nodes){if(!n || typeof n==='string')continue;n.remove();n.parent=this;this.children.push(n);}},
    replaceChildren(...nodes){for(const n of [...this.children])n.remove();this.append(...nodes);},
    insertBefore(n,before){n.remove();n.parent=this;const i=this.children.indexOf(before);this.children.splice(i<0?this.children.length:i,0,n);},
    remove(){if(this.parent){const i=this.parent.children.indexOf(this);if(i>=0)this.parent.children.splice(i,1);this.parent=null;}},
    get firstElementChild(){return this.children[0];},
    get nextElementSibling(){return this.parent?.children[this.parent.children.indexOf(this)+1];}};}
  const el=id=>{if(!elements.has(id))elements.set(id,element());return elements.get(id);};
  const body=element();body.dataset.view='landing';
  el('folder-input').value='/qa';
  el('file-check-mode').value='content';
  let modal;
  const document={getElementById:el,createElement(tag){
    const node=element();
    if(tag==='template'){
      node.content=element();
      Object.defineProperty(node,'innerHTML',{set(value){node.content.innerHTML=value;}});
    }
    return node;
  },
    createDocumentFragment:element,body,addEventListener:(type,fn)=>listeners[type]=fn};
  const ctx=vm.createContext({window:{},document,$:el,updateWorkspaceSummary(){},
    openGlobalDialog(title,content,{actions}){return new Promise(resolve=>{
      const finish=value=>{modal=null;el('dlg').open=false;resolve(value);};
      modal={title,content,actions,finish};el('dlg').open=true;el('dlg').close=()=>finish('');
    });},
    Event:class{},collectFileTypes:()=>['jpg'],toast(){},setTimeout:fn=>setImmediate(fn),
    matchMedia:()=>({matches:false}),requestAnimationFrame:fn=>fn(),taskNeedsReview:()=>false,enterTask:async id=>entered.push(id),...overrides});
  const app=fs.readFileSync(new URL('../static/app.js',import.meta.url),'utf8');
  vm.runInContext(app.slice(app.indexOf('const TASK_RUNNING ='),app.indexOf('let tasksPollHandle =')),ctx);
  vm.runInContext(fs.readFileSync(new URL('../static/task-parts.js',import.meta.url),'utf8'),ctx);
  const api=ctx.window.TaskParts;
  return {api,el,entered,ctx,body,listeners, get modal(){return modal;}};
}

const flush=()=>new Promise(resolve=>setImmediate(resolve));
const plan=id=>({plan_id:id,count:1,part_size:100,parts:[{index:1,count:1}]});
const splitPlan=(id,count=103,size=100)=>({...plan(id),count,part_size:size,parts:Array.from({length:size?Math.ceil(count/size):1},(_,i)=>({index:i+1,count:size?Math.min(size,count-i*size):count}))});

test('split confirmation describes the currently selected option',async()=>{
  const h=partsHarness({fetchJSON:async(_url,opts)=>{
    const size=JSON.parse(opts.body).part_size;
    return splitPlan(size?'split':'single',103,size);
  }});
  await h.api.prepare('/qa');
  assert.equal(h.modal,undefined);
  const result=h.api.startPayload();await flush();
  assert.equal(h.modal.title,'确认任务分割');
  assert.match(h.modal.content.children[0].innerHTML,/每部分 100 张[\s\S]*100 \/ 3 张/);
  assert.deepEqual(Array.from(h.modal.actions,action=>action.label),['稍后','确认不分割','确认分割']);
  h.modal.finish('0');
  assert.equal(await result,null);
  assert.equal((await h.api.startPayload()).part_plan_id,'single');
});

test('lost plan reply retries the same request identifier instead of a fresh scan',async()=>{
  let attempt=0;const options=[];
  const {api}=partsHarness({fetchJSON:async(url,opts)=>{options.push(opts);if(!attempt++){const e=Error();e.name='AbortError';throw e;}return plan('fresh');}});
  const result=api.startPayload();
  assert.equal((await result).part_plan_id,'fresh');
  assert.equal(options[0].timeoutMs,15000);
  assert.equal(options[0].body,options[1].body);
  assert.match(JSON.parse(options[0].body).request_id,/^[a-f0-9]{32}$/);
  assert.equal(JSON.parse(options[0].body).background,true);
  assert.equal(JSON.parse(options[0].body).defer_preparation,true);
});

test('a draft part only selects its card and first part opens after creation', async () => {
  const ready=[];
  const manifest={...plan('split'),count:103,parts:[{index:1,count:100},{index:2,count:3}]};
  const jobs=manifest.parts.map(part=>({job_id:`part-${part.index}`,project_id:'project',part_index:part.index,
    folder:'/qa',photo_count:part.count,status:'queued'}));
  const {api,el}=partsHarness({openWorkspaceReady:(part,folder)=>ready.push([part.index,part.countLabel,folder]),
    fetchJSON:async url=>url==='/api/jobs'?{jobs}:manifest});
  const preparation=api.prepare('/qa');
  await preparation;
  const second=el('home-parts-preview').children[0].children[1].children[1];
  second.onclick();
  assert.equal(second['aria-pressed'],'true');
  assert.deepEqual(ready,[]);
  assert.equal(await api.started({project_id:'project',job_id:'part-1'}),'part-1');
});

test('clearing a restored project path returns to new task controls', async () => {
  const job = {job_id:'part-1',project_id:'project',part_index:1,folder:'/qa',photo_count:1,status:'queued'};
  const {api,el,body} = partsHarness();
  api.updateJobs([job]);
  api.restoreHome(job.job_id);
  assert.equal(el('task-part-size').disabled,true);
  assert.equal(el('start-btn').textContent,'进入所选任务');
  el('folder-input').value = '';
  api.changeFolder('');
  api.updateJobs([job]);
  assert.equal(body.dataset.homeProject,'false');
  assert.equal(el('task-part-size').disabled,false);
  assert.equal(el('start-btn').textContent,'开始选片');
  assert.equal(await api.enterSelected(),false);
});

test('poll timeout retries the known scan without resubmitting the start',async()=>{
  const calls=[];
  const {api}=partsHarness({fetchJSON:async(url)=>{
    calls.push(url);
    if(calls.length===1)return {scan_id:'known',status:'running',done:1,total:2};
    if(calls.length===2){const error=Error();error.name='AbortError';throw error;}
    return {status:'done',result:plan('saved')};
  }});
  const result=api.startPayload();
  assert.equal((await result).part_plan_id,'saved');
  assert.deepEqual(calls,['/api/task_parts/plan','/api/task_parts/plan/known','/api/task_parts/plan/known']);
});

test('permanent errors and explicit cancellations are not retried',async()=>{
  for(const error of [Object.assign(Error('cancelled'),{name:'AbortError',code:'REQUEST_CANCELLED'}),Object.assign(Error('expired'),{status:404})]){
    let calls=0;
    const {api}=partsHarness({fetchJSON:async()=>{calls++;throw error;}});
    await assert.rejects(api.startPayload(),error);
    assert.equal(calls,1);
  }
});

test('persistent transport failure is bounded and never blames disk without evidence',async()=>{
  let calls=0;
  const {api}=partsHarness({fetchJSON:async()=>{calls++;throw Object.assign(Error('timeout'),{name:'AbortError'});}});
  await assert.rejects(api.startPayload(),/本地服务/);
  assert.equal(calls,4);
});

test('changing folders during retry stops obsolete requests',async()=>{
  let wake;const calls=[];
  const h=partsHarness({setTimeout:fn=>{wake=fn;},fetchJSON:async(url,opts)=>{
    const folder=JSON.parse(opts.body).folder;calls.push(folder);
    if(folder==='/qa')throw Object.assign(Error('timeout'),{name:'AbortError'});
    return plan('new');
  }});
  const old=h.api.prepare('/qa');await flush();
  h.el('folder-input').value='/new';const next=h.api.prepare('/new');await flush();
  await next;
  wake();assert.equal(await old,false);
  assert.deepEqual(calls,['/qa','/new']);
});

test('new cover work waits for manifest recovery and resumes after it completes',async()=>{
  let release;
  const h=partsHarness({fetchJSON:()=>new Promise(resolve=>release=resolve)});
  const pending=h.api.prepare('/qa');
  const jobs=[{job_id:'j',project_id:'p',part_index:1,photo_count:100,folder:'/qa',status:'queued',
    previews:[{url:'/preview/1'},{url:'/preview/2'},{url:'/preview/3'}]}];
  h.api.updateJobs(jobs);h.api.adopt(jobs[0]);
  const images=h.el('parts-track').children[0].children[0].children.filter(img=>img._previewUrl);
  assert.equal(images.filter(img=>img.src).length,0);
  release(plan('ready'));await flush();
  assert.equal(images.filter(img=>img.src).length,2);
  await pending;
});

test('task covers have at most two requests and polls do not reload existing images',()=>{
  const h=partsHarness();
  const jobs=Array.from({length:10000},(_,i)=>({job_id:`p${i}`,project_id:'p',part_index:i+1,photo_count:100,folder:'/qa',status:'queued',
    previews:Array.from({length:3},(_,j)=>({url:`/preview/${i}/${j}`,name:`${i}-${j}`}))}));
  h.api.updateJobs(jobs);h.api.adopt(jobs[0]);
  const images=()=>h.el('parts-track').children.flatMap(card=>card.children[0]?.children || []).filter(img=>img._previewUrl);
  assert.equal(images().filter(img=>img.src).length,2);
  const first=images().find(img=>img.src),url=first.src;
  h.api.updateJobs(jobs);
  assert.equal(first.src,url);assert.equal(images().filter(img=>img.src).length,2);
  first.onload();
  assert.equal(images().filter(img=>img.src).length,3);
  assert.equal(images().filter(img=>img._coverLoading).length,2);
  images().find(img=>img._coverLoading).onerror();
  assert.equal(images().filter(img=>img._coverLoading).length,2);
  assert.ok(h.el('parts-track').children.length<=12);
});

test('slow RAW checks show progress and poll without submitting another scan',async()=>{
  const calls=[];
  const {api,el}=partsHarness({Date,setTimeout:fn=>{setImmediate(fn);},fetchJSON:async(url)=>{
    calls.push(url);
    return calls.length===1?{scan_id:'scan',status:'running',done:4,total:10}:{status:'done',result:plan('verified')};
  }});
  const messages=[];Object.defineProperty(el('snap-preview-status'),'textContent',{set:value=>messages.push(value)});
  const result=api.startPayload();await flush();await flush();
  assert.ok(messages.some(value=>/4 \/ 10/.test(value)));
  assert.equal((await result).part_plan_id,'verified');
  assert.deepEqual(calls,['/api/task_parts/plan','/api/task_parts/plan/scan']);
});

test('cancelled re-partition responses never replace the confirmed plan',async()=>{
  let release,calls=0;
  const h=partsHarness({fetchJSON:async()=>++calls===1?splitPlan('original'):calls===2?new Promise(resolve=>release=resolve):plan('replacement')});
  const first=h.api.startPayload();await flush();
  h.modal.finish('150');await flush();
  h.el('folder-input').value='/new';
  await h.api.prepare('/new');
  release(splitPlan('obsolete',103,150));
  assert.equal(await first,null);
  assert.equal((await h.api.startPayload()).part_plan_id,'replacement');
});

test('old directory scans cannot replace newer selection',async()=>{
  const replies={};const {api,el}=partsHarness({fetchJSON:(url,opts)=>new Promise(resolve=>replies[JSON.parse(opts.body).folder]=resolve)});
  el('folder-input').value='/a';const a=api.prepare('/a');
  el('folder-input').value='/b';const b=api.prepare('/b');
  replies['/b'](plan('b'));await b;
  replies['/a'](plan('a'));assert.equal(await a,false);
  assert.equal((await api.startPayload()).part_plan_id,'b');
});

test('created task list timeout never turns a successful start into failure',async()=>{
  const messages=[];const {api}=partsHarness({fetchJSON:async()=>{throw Error('timeout');},toast:message=>messages.push(message)});
  await api.started({project_id:'p',job_id:'j'});
  assert.match(messages[0],/任务已建立/);
});

test('task breadcrumb distinguishes candidate groups from verified photos',()=>{
  const {api,body,el}=partsHarness();body.dataset.view='prescreen';
  const job={job_id:'j',project_id:'p',part_index:1,part_count:2,photo_count:6,
    preparation_pending:true,status:'checking',folder:'/qa',active:true};
  api.updateJobs([job]);api.adopt(job);
  assert.equal(el('part-breadcrumb').hidden,false);
  assert.equal(el('part-location').textContent,'第 1 / 2 部分 · 6 个候选文件组');
  api.updateJobs([{...job,preparation_pending:false,photo_count:7}]);
  assert.equal(el('part-location').textContent,'第 1 / 2 部分 · 7 张照片');
  for (const view of ['processing','ai-review','stats','prefs','providers','storage','about']) {
    body.dataset.view=view;
    api.viewChanged();
    assert.equal(el('part-breadcrumb').hidden,true);
  }
});

test('task folder polls preserve visible DOM, focus and latest job data with bounded nodes', async()=>{
  const {api,el,entered}=partsHarness();
  const jobs=Array.from({length:10000},(_,i)=>({job_id:`part-${i}`,project_id:'project',part_index:i+1,part_count:10000,
    photo_count:100,status:'grouping',label:'识别连拍',folder:'/qa'}));
  api.updateJobs(jobs);api.adopt(jobs[0]);
  const track=el('parts-track'),carousel=el('parts-carousel');
  const first=track.children[0],cover=first.children[0];first.focused=true;
  api.updateJobs(jobs.map(j=>({...j,label:'更新进度'})));
  assert.equal(track.children[0],first);assert.equal(first.children[0],cover);assert.ok(first.focused);
  assert.equal(first._row.job.label,'更新进度');
  await first.listeners.click();assert.equal(entered[0],'part-0');
  for(const x of [100,1000,20000,1000000,2119000]){
    carousel.scrollLeft=x;carousel.listeners.scroll();
    assert.ok(track.children.length<=12);
  }
  assert.ok(track.children.some(n=>n.dataset.part===10000));
});

test('home restores the saved folder project without activating its results and exposes merge readiness',async()=>{
  const {api,el,entered}=partsHarness();
  el('folder-input').value='/saved';
  const jobs=[{job_id:'other',project_id:'other',part_index:1,photo_count:150,folder:'/other',status:'done'},
    {job_id:'saved',project_id:'p',part_index:1,photo_count:100,folder:'/saved',status:'done(ai-review)'}];
  const info={ready:true,completed:1,total:1,summary:{size_bytes:0,size_complete:true,earliest:'2026-08-01',latest:'2026-08-01',file_count:101,skipped_count:1}};
  api.updateJobs(jobs,{p:info});api.restoreHome('other');
  assert.equal(el('folder-input').value,'/saved');assert.deepEqual(entered,[]);
  assert.equal(el('parts-merge').hidden,false);assert.equal(el('parts-merge').disabled,false);
  assert.match(el('parts-complete').textContent,/全部分析完成.*1\/1.*跳过 1/);
  assert.match(el('snap-period').textContent,/2026-08-01/);assert.equal(el('snap-size').textContent,'0 B');
  await el('parts-merge').onclick();assert.deepEqual(entered,['project:p']);
  api.updateJobs(jobs,{p:{...info,ready:false,completed:0,problems:['第1部分未保存'],problem_parts:[1]}});
  assert.equal(el('parts-merge').hidden,false);assert.equal(el('parts-merge').disabled,true);
  assert.match(el('parts-problems').textContent,/未保存/);assert.equal(el('parts-check').hidden,false);
  await el('parts-check').onclick();assert.equal(entered.at(-1),'saved');
});

test('a different saved folder is never silently replaced by an active project',()=>{
  const {api,el}=partsHarness();el('folder-input').value='/new';
  api.updateJobs([{job_id:'active',project_id:'old',part_index:1,photo_count:100,folder:'/old',status:'grouping',active:true}]);
  api.restoreHome('active');assert.equal(api.isProject(),false);assert.equal(el('folder-input').value,'/new');
});

test('merged home restores one parent entry and keeps child cards accessible after restart',async()=>{
  const {api,el,entered}=partsHarness();
  const jobs=Array.from({length:10},(_,i)=>({job_id:`child-${i}`,project_id:'p',part_index:i+1,part_count:10,
    photo_count:i===9?17:100,folder:'/qa',mode:'copy',status:'done(ai-review)',session_phase:'ai-review',project_merged:true}));
  const task={...jobs[0],job_id:'project:p',merged:true,part_index:0,part_count:10,photo_count:917,child_job_ids:jobs.map(j=>j.job_id)};
  api.updateJobs(jobs,{p:{merged:true,ready:true,task,completed:10,total:10}});
  api.restoreHome('project:p');
  assert.equal(api.activeId(),'project:p');
  assert.equal(el('parts-merge').textContent,'查看合并任务');assert.equal(el('start-btn').textContent,'进入合并任务');
  assert.equal(await api.enterSelected(),true);assert.deepEqual(entered,['project:p']);
  await el('parts-track').children.find(n=>n.dataset.part===1).listeners.click();
  assert.equal(entered.at(-1),'child-0');assert.equal(api.projectInfo().p.task.photo_count,917);
});

test('merge stays disabled across status polls and ignores repeat clicks until results open',async()=>{
  const {api,el,ctx}=partsHarness();let release,calls=0;
  ctx.enterTask=()=>{calls++;return new Promise(resolve=>{release=resolve;});};
  const jobs=[{job_id:'j',project_id:'p',part_index:1,photo_count:100,folder:'/saved',status:'done'}];
  const projects={p:{ready:true,completed:1,total:1}};
  api.updateJobs(jobs,projects);api.adopt(jobs[0]);
  const pending=el('parts-merge').onclick();
  api.updateJobs(jobs,projects);
  assert.equal(el('parts-merge').disabled,true);assert.match(el('parts-merge').textContent,/正在加载/);
  await el('parts-merge').onclick();assert.equal(calls,1);
  release();await pending;
  assert.equal(el('parts-merge').disabled,false);assert.equal(el('parts-merge').textContent,'合并任务');
});

test('missing metadata has readable labels and readiness loading never offers unsafe merge',()=>{
  const {api,el}=partsHarness();el('folder-input').value='';
  api.updateJobs([{job_id:'active',project_id:'old',part_index:1,photo_count:100,folder:'/old',status:'grouping',active:true}]);
  api.restoreHome('active');
  assert.equal(el('parts-merge').hidden,false);assert.equal(el('parts-merge').disabled,true);
  assert.match(el('parts-complete').textContent,/正在核对/);
  assert.equal(el('snap-period').textContent,'日期未记录');assert.equal(el('snap-size').textContent,'容量未记录');
});


test('part cards only soften explicit completed writes and recover after edit, undo or failure', async()=>{
  const {api,el,entered}=partsHarness();
  const base={job_id:'write',project_id:'p',part_index:1,part_count:1,photo_count:2,folder:'/qa',mode:'rate',status:'done',session_phase:'complete'};
  api.updateJobs([base]);api.adopt(base);
  const card=el('parts-track').children[0];
  assert.equal(card._parts.state.textContent,'已写星');assert.equal(card.classList['is-complete'],true);
  assert.equal(card._parts.state.title,'已写星');
  await card.listeners.click();assert.deepEqual(entered,['write']);
  for(const patch of [{session_phase:'write'},{session_phase:'ai-review'},{session_phase:''},{status:'error'},{status:'cancelled'},{status:'part-paused'}]){
    api.updateJobs([{...base,...patch}]);
    assert.equal(card.classList['is-complete'],false);
    assert.notEqual(card._parts.state.textContent,'已写星');
  }
  api.updateJobs([{...base,mode:'copy'}]);
  assert.equal(card._parts.state.textContent,'已复制');
});

async function confirmPlan(h, pending) {
  await flush();
  assert.ok(h.modal,'a new split plan must be reviewed');
  h.modal.finish(h.el('task-part-size').value);
  assert.equal(await pending,null);
  return await h.api.startPayload();
}

test('mode is captured in plan requests, invalidates confirmed plans, and reaches re-partition requests',async()=>{
  const requests=[];
  const h=partsHarness({fetchJSON:async(url,opts)=>{
    const body=JSON.parse(opts.body);requests.push(body);
    return {...splitPlan('p'+requests.length,153,body.part_size),file_check_mode:body.selection_config.file_check_mode};
  }});
  const first=await confirmPlan(h,h.api.startPayload());
  assert.equal(requests[0].selection_config.file_check_mode,'content');
  assert.equal(h.api.matchesPlan(first),true);
  h.el('file-check-mode').value='filename';
  // Even without an event, the current scope must no longer match the old plan.
  assert.equal(h.api.matchesPlan(first),false);
  h.listeners.change({target:{matches:selector=>selector.includes('#file-check-mode')}});
  assert.equal(h.el('task-parts').hidden,true);
  const next=h.api.startPayload();await flush();
  h.modal.finish('150');
  assert.equal(await next,null);
  const second=await h.api.startPayload();
  assert.equal(requests.length,3);
  assert.equal(requests[1].selection_config.file_check_mode,'filename');
  assert.equal(requests[2].selection_config.file_check_mode,'filename');
  assert.equal(requests[2].part_size,150);
  assert.equal(h.api.matchesPlan(second),true);
  assert.notEqual(second.part_plan_id,first.part_plan_id);
});

test('unsupported filename plan is a visible error and never becomes a start payload',async()=>{
  for(const response of [plan('old-server'),{...plan('wrong'),file_check_mode:'content',selection_config:{file_check_mode:'filename'}}]) {
    const h=partsHarness({fetchJSON:async()=>response});
    h.el('file-check-mode').value='filename';
    await assert.rejects(h.api.startPayload(),/后台未按所选检查方式/);
    assert.equal(h.api.matchesPlan({part_plan_id:response.plan_id}),false);
    assert.equal(h.body.children.length,0);
  }
});

test('mode changes cancel an open plan dialog and stale scans cannot replace the new mode',async()=>{
  let release,calls=0;
  const h=partsHarness({fetchJSON:async(url,opts)=>{
    const b=JSON.parse(opts.body);calls++;
    if(calls===1)return new Promise(resolve=>release=resolve);
    return {...splitPlan('filename'),preparation_pending:true,file_check_mode:b.selection_config.file_check_mode};
  }});
  const old=h.api.startPayload();await flush();
  h.el('file-check-mode').value='filename';
  const changed=()=>h.listeners.change({target:{matches:()=>true}});
  changed();
  const fresh=h.api.startPayload();await flush();
  release(plan('content'));assert.equal(await old,null);
  assert.match(h.modal.content.children[0].innerHTML,/不能确认画面相同/);
  changed();assert.equal(await fresh,null);
  assert.equal(h.body.children.length,0);
  const accepted=await confirmPlan(h,h.api.startPayload());
  assert.equal(accepted.part_plan_id,'filename');
});

test('saved part modes control display and reopening without reading new task preferences',async()=>{
  for(const [fields,label] of [
    [{file_check_mode:'filename',selection_config:{file_check_mode:'content'}},'文件名检查'],
    [{file_check_mode:'content',selection_config:{file_check_mode:'filename'}},'内容检查'],
    [{selection_config:{file_check_mode:'filename'}},'文件名检查'],
    [{},'内容检查'],
  ]) {
    const h=partsHarness({fetchJSON:async()=>assert.fail('reopening a saved task cannot create a plan')});
    h.el('file-check-mode').value='filename';
    const job={job_id:'saved',project_id:'p',part_index:1,part_count:1,photo_count:1,folder:'/qa',status:'interrupted',preparation_pending:true,...fields};
    h.api.updateJobs([job]);h.api.adopt(job);
    assert.match(h.el('snap-active').textContent,new RegExp(label));
    h.listeners.change({target:{matches:()=>true}});
    assert.equal(h.api.isProject(),true);
    assert.equal(await h.api.enterSelected(),true);
    assert.deepEqual(h.entered,['saved']);
    assert.equal(h.el('file-check-mode').value,'filename');
  }
});

test('preparation dialogs distinguish filename pairing from content verification',async()=>{
  for(const mode of ['filename','content']) {
    const h=partsHarness({fetchJSON:async()=>({...splitPlan('p'),preparation_pending:true,file_check_mode:mode})});
    h.el('file-check-mode').value=mode;
    const pending=h.api.startPayload();await flush();
    const markup=h.modal.content.children[0].innerHTML;
    assert.match(markup,new RegExp(mode==='filename'?'文件名配对':'配对内容核验'));
    if(mode==='filename')assert.doesNotMatch(markup,/核验|画面相同后/);
    h.modal.finish('');assert.equal(await pending,null);
  }
});

for (const busy_reason of ['target_task_lock','global_commit_lock']) test(`${busy_reason} merge rejection restores the button for a deliberate retry and keeps analysis completion separate`,async()=>{
  const errors=[];
  let attempts=0;
  const h=partsHarness({toast:message=>errors.push(message),enterTask:async()=>{
    attempts++;
    throw Object.assign(Error(busy_reason==='target_task_lock'?'目标任务正在保存或处理':'任务状态正在提交'),
      {code:'TASK_BUSY',data:{state:'failed',busy_reason}});
  }});
  const job={job_id:'j',project_id:'p',part_index:1,part_count:1,photo_count:10,folder:'/qa',status:'done(ai-review)',session_phase:'ai-review'};
  const projects={p:{ready:true,completed:1,total:1}};
  h.api.updateJobs([job],projects);h.api.adopt(job);
  await h.el('parts-merge').onclick();
  assert.equal(h.el('parts-merge').disabled,false);
  assert.equal(h.el('parts-merge').textContent,'合并任务');
  assert.match(h.el('parts-complete').textContent,/全部分析完成.*1\/1/);
  assert.equal(errors.length,1);assert.equal(attempts,1);
  await h.el('parts-merge').onclick();assert.equal(attempts,2);
});
