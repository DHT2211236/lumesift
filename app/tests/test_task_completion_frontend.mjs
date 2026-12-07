import test from 'node:test';
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import vm from 'node:vm';
const source=readFileSync(new URL('../static/app.js',import.meta.url),'utf8');
const policy=source.slice(source.indexOf('const TASK_RUNNING ='),source.indexOf('let tasksPollHandle ='));
const render=source.slice(source.indexOf('function renderTaskFab('),source.indexOf('async function deleteTasks('));
function harness(){
  const nodes=new Map(),entered=[];
  const element=()=>({dataset:{},children:[],className:'',innerHTML:'',contains:()=>false,classList:{add(){},remove(){},toggle(){},contains(){return false;}},
    querySelectorAll:()=>[],querySelector:()=>null,addEventListener(name,fn){this[name]=fn;},appendChild(child){this.children.push(child);}});
  const node=id=>{if(id==='workspace-task-tree')return null;if(!nodes.has(id))nodes.set(id,element());return nodes.get(id);};
  const ctx=vm.createContext({$:node,document:{createElement:element},tasksClearPending:false,
    shortenHome:s=>s,basename:s=>s.split('/').pop(),escapeHtml:s=>s,autosaveLabel:()=>'',checkpointLabel:()=>'',enterTask:id=>entered.push(id)});
  vm.runInContext(policy+source.slice(source.indexOf('function taskIsRunning('),source.indexOf('function taskHasApiError('))+render,ctx);return {ctx,node,entered};
}
const written={job_id:'written',mode:'rate',status:'done',session_phase:'complete',folder:'/mock/photos',deletable:false};
test('completion requires mode, terminal status and explicit current backend phase',()=>{
  const {ctx}=harness();assert.equal(ctx.taskIsComplete(written),true);
  for(const patch of [{mode:undefined},{session_phase:undefined},{session_phase:'write'},{session_phase:'ai-review'},
    {status:'done(ai-review)'},{status:'error'},{status:'cancelled'},{status:'part-paused'},{worker_active:true},
    {review_rerate:{status:'running'}}]) assert.equal(ctx.taskIsComplete({...written,...patch}),false,JSON.stringify(patch));
});
test('task rows preserve order, exact completion description and result access; pending/error rows stay prominent',()=>{
  const {ctx,node,entered}=harness();
  const jobs=[written,{...written,job_id:'edited',session_phase:'write'},
    {...written,job_id:'failed',status:'error',error:'写入失败'},
    {...written,job_id:'archived',mode:'copy'}, {...written,job_id:'legacy',session_phase:undefined}];
  ctx.renderTaskList(jobs);
  const directory=node('workspace-task-directory').innerHTML;
  assert.deepEqual([...directory.matchAll(/data-ui-arg="([^"]+)"/g)].map(x=>x[1]),jobs.map(j=>j.job_id));
  assert.match(node('task-list').innerHTML,/data-job="written">查看结果/);
  assert.match(node('task-list').innerHTML,/已完成/);
  assert.match(directory,/待写星/);
  assert.match(directory,/分析失败/);
  assert.match(directory,/待核查/);
});
test('compact indicator never declares a partly stopped, pending or missing project complete',()=>{
  const {ctx,node}=harness();
  const a={...written,project_id:'p',part_index:1,part_count:2};
  const b={...a,job_id:'second',part_index:2};
  ctx.renderTaskFab([a,b]);assert.equal(node('task-fab-text').textContent,'已写星');
  for(const jobs of [[a],[a,{...b,session_phase:'write'}],[a,{...b,status:'error'}],
    [a,{...b,status:'cancelled'}],[a,{...b,status:'part-paused'}],[a,{...b,status:'queued'}]]) {
    ctx.renderTaskFab(jobs);assert.doesNotMatch(node('task-fab-text').textContent,/已写星|任务全部完成/);
  }
  ctx.renderTaskFab([{...written,mode:'move'}]);assert.doesNotMatch(node('task-fab-text').textContent,/已写星/);
});
test('running task badges follow the AI stage without hiding pause or terminal states',()=>{
  const {ctx,node}=harness();
  const jobs=['grouping','picking','scoring'].map(ai_stage=>({...written,job_id:ai_stage,status:'grouping',ai_stage,ai_done:2,ai_total:10}));
  ctx.renderTaskList(jobs);
  const directory=node('workspace-task-directory');
  for(const label of ['分组中','组内选优','正在评级']) assert.ok(directory.innerHTML.includes(label));
  ctx.renderTaskList([{...jobs[2],status:'paused'},{...jobs[2],status:'error'}]);
  assert.match(directory.innerHTML,/已暂停/);
  assert.match(node('task-list').innerHTML,/继续任务/);
});
