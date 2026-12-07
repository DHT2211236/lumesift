import test from 'node:test';
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import vm from 'node:vm';

const source=readFileSync(new URL('../static/app.js',import.meta.url),'utf8');
const between=(start,end)=>source.slice(source.indexOf(start),source.indexOf(end,source.indexOf(start)));
const policy=between('const TASK_RUNNING =','let tasksPollHandle =');
const jobs=Array.from({length:10},(_,i)=>({job_id:`child-${i}`,project_id:'p',part_index:i+1,part_count:10,
  photo_count:i===9?17:100,folder:'/synthetic/photos',engine:'tycoon',mode:'copy',status:'done(ai-review)',
  session_phase:'ai-review',project_merged:true,deletable:false}));
const parent={...jobs[0],job_id:'project:p',part_index:0,photo_count:917,merged:true,
  child_job_ids:jobs.map(j=>j.job_id),active:true};

function harness(projects={p:{merged:true,task:parent}}){
  const nodes=new Map(),entered=[];
  const element=()=>({dataset:{},style:{},children:[],parts:{},className:'',textContent:'',_html:'',
    contains:()=>false,classList:{add(){},remove(){},toggle(name,on){this[name]=on;},contains(){return false;}},
    replaceChildren(...children){this.children=children;},
    set innerHTML(value){this._html=value;this.children=[];},get innerHTML(){return this._html;},
    querySelectorAll(selector){return this.children.flatMap(n=>[...(n.className===selector.replace(/^\./,'').replace('[open]','') && n.open?[n]:[]),...n.querySelectorAll(selector)]);},
    querySelector(selector){return this.parts[selector] ||= element();},
    closest(){return this.parent?.dataset.job?this.parent:this.parent?.closest();},
    setAttribute(k,v){this[k]=v;},addEventListener(name,fn){this[name]=fn;},
    appendChild(child){child.parent=this;this.children.push(child);}});
  const node=id=>{if(id==='workspace-task-tree')return null;if(!nodes.has(id))nodes.set(id,element());return nodes.get(id);};
  const ctx=vm.createContext({$:node,document:{createElement:element},TaskParts:{projectInfo:()=>projects},tasksClearPending:false,
    shortenHome:s=>s,basename:s=>s.split('/').pop(),escapeHtml:s=>String(s).replaceAll('<','&lt;'),
    autosaveLabel:()=>'',checkpointLabel:()=>'',enterTask:id=>entered.push(id),archiveDescription:()=>'/synthetic/result'});
  vm.runInContext(policy+between('function taskIsRunning(','function taskHasApiError(')+
    between('function latestResumableJob(','async function openResumeConfirmation(')+
    between('function renderTaskFab(','async function deleteTasks('),ctx);
  return {ctx,node,entered};
}

test('917 photos across ten physical tasks display as one persisted parent without mutating children',()=>{
  const {ctx}=harness();const before=JSON.stringify(jobs);
  const displayed=ctx.taskDisplayJobs(jobs);
  assert.equal(displayed.length,1);assert.equal(displayed[0].job_id,'project:p');
  assert.equal(displayed[0].photo_count,917);assert.equal(displayed[0].child_job_ids.length,10);
  assert.equal(JSON.stringify(jobs),before);assert.equal(jobs.length,10);
  assert.deepEqual(Array.from(ctx.taskDisplayJobs(displayed),j=>j.job_id),['project:p']);
});

test('unmerged and temporarily incomplete metadata never hide physical task records',()=>{
  for(const projects of [{},{p:{merged:false,task:parent}},{p:{merged:true}}]){
    const {ctx}=harness(projects);
    assert.equal(ctx.taskDisplayJobs(jobs.map(j=>({...j,project_merged:false}))).length,10);
  }
});

test('one directory entry opens the merged project, with physical IDs in the part cards',()=>{
  const {ctx,node}=harness({p:{merged:true,ready:true,task:parent}});ctx.renderTaskList(jobs);ctx.renderTaskFab(jobs);
  const directory=node('workspace-task-directory').innerHTML;
  assert.equal((directory.match(/class="titem"/g)||[]).length,1);
  assert.match(directory,/917 张/);
  const detail=node('task-list').innerHTML;
  assert.match(detail,/查看合并任务/);assert.match(detail,/917 张 · 10 个部分/);
  for(const child of jobs)assert.ok(detail.includes(`data-job="${child.job_id}"`));
  assert.equal(node('task-fab-text').textContent,'1 个任务待处理');assert.equal(node('task-fab-count').textContent,1);
});

test('completed parent needs all physical child identities before declaring the collection complete',()=>{
  const task={...parent,status:'done',session_phase:'complete'};
  const {ctx,node}=harness({p:{merged:true,task}});
  ctx.renderTaskFab(jobs);assert.equal(node('task-fab-text').textContent,'任务全部完成');
  task.child_job_ids=task.child_job_ids.slice(1);
  ctx.renderTaskFab(jobs);assert.equal(node('task-fab-text').textContent,'还有任务待处理');
});

test('landing recovery refers to the merged parent once and reads aggregate progress',()=>{
  const task={...parent,status:'interrupted',display_progress:{stage:'scoring',done:636,total:917,unit:'张'}};
  const {ctx,node}=harness({p:{merged:true,task}});
  ctx.renderLandingResume(jobs);
  assert.equal(node('landing-resume-btn').dataset.job,'project:p');
  assert.equal(node('landing-resume-summary').textContent,'已中止');
  assert.match(node('home-resume-count').textContent,/636\s*\/\s*917 张/);
});

function rerateHarness(){
  const timers=new Map(),cleared=[],calls=[],nodes=new Map();let next=0,generation=1;
  const node=id=>{if(!nodes.has(id))nodes.set(id,{textContent:''});return nodes.get(id);};
  const ctx=vm.createContext({$:node,aiReviewData:{job_id:'child'},aiReratePollTimer:7,aiRerateTask:{status:'running'},
    TaskSwitch:{generation:()=>generation},setInterval:fn=>{timers.set(++next,fn);return next;},
    clearInterval:id=>{cleared.push(id);timers.delete(id);},
    fetchJSON:async url=>{calls.push(url);return {task:{status:'running',done:1,total:4}};},updateAiReviewActions(){}});
  vm.runInContext(between('function pollAiRerate(','$("btn-ai-rerate")?.addEventListener'),ctx);
  return {ctx,cleared,calls,node,timers,switch(){generation++;ctx.aiReviewData={job_id:'project:p'};}};
}

test('merged rerate entry stops an existing timer without requesting a nonexistent rerate task',()=>{
  const {ctx,cleared,calls}=rerateHarness();ctx.pollAiRerate('project:p');
  assert.deepEqual(cleared,[7]);assert.equal(ctx.aiReratePollTimer,null);assert.equal(ctx.aiRerateTask,null);assert.equal(calls.length,0);
});

test('ordinary rerate polling still runs and late errors cannot replace a newly merged view',async()=>{
  const h=rerateHarness();h.ctx.aiReratePollTimer=null;h.ctx.pollAiRerate('child');await new Promise(setImmediate);
  assert.deepEqual(h.calls,['/api/ai_review/rerate?job_id=child']);assert.match(h.node('ai-rerate-status').textContent,/1\/4/);
  let reject;h.ctx.fetchJSON=()=>new Promise((_,r)=>reject=r);
  const pending=[...h.timers.values()][0]();h.switch();reject(Error('TASK_BUSY'));await pending;
  assert.doesNotMatch(h.node('ai-rerate-status').textContent,/TASK_BUSY/);
  h.ctx.pollAiRerate('project:p');assert.equal(h.timers.size,0);
});
