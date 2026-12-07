import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import vm from 'node:vm';
import test from 'node:test';

const source=readFileSync(new URL('../static/operation-menu.js',import.meta.url),'utf8');
const html=readFileSync(new URL('../static/index.html',import.meta.url),'utf8');
const drawerIds=[...html.slice(html.indexOf('<aside id="ai-operation-menu"'),html.indexOf('<div id="toasts"')).matchAll(/\bid="([^"]+)"/g)].map(match=>match[1]).slice(1);
function harness() {
  const nodes=new Map(),calls=[],notes=[],executions=[],renders=[];
  const node=id=>{if(!nodes.has(id))nodes.set(id,{id,dataset:{},value:'',hidden:true,parentNode:null,handlers:{},
    get parentElement(){return this.parentNode;},get isConnected(){return this.id==='layer' || (this.parentNode?.isConnected ?? false);},
    querySelector:selector=>selector.startsWith('#') ? node(selector.slice(1)) : {focus(){}},
    querySelectorAll:selector=>selector==='[id]' ? drawerIds.map(node) : buttons,
    contains(item){return !!item && (item===this || this.contains(item.parentNode));},
    remove(){this.parentNode=null;},before(item){this.parentNode.insertBefore(item,this);},after(item){this.parentNode.append(item);},
    append(...items){for(const item of items)item.parentNode=this;},insertBefore(item){this.append(item);},
    replaceChildren(){},focus(){},setAttribute(k,v){this[k]=v;},addEventListener(k,fn){this.handlers[k]=fn;}});return nodes.get(id);};
  node('layer').append(node('ai-operation-menu'),node('ai-operation-scrim'));
  node('ai-operation-menu').append(...drawerIds.map(node));
  node('op-config').append(node('op-check-field'),node('op-last'),node('op-offline'),node('op-pending'),node('ai-operation-destination'));
  node('op-check-field').append(node('op-check-mode'));
  node('op-active').append(node('op-progress-actions'));
  node('op-progress-actions').append(node('op-check'),node('op-stop'));
  const choices=[["op-mode","rate","move","copy"],["op-strategy","continue","restart"]];
  const buttons=choices.flatMap(([action,...options])=>options.map(value=>Object.assign(node(value),{dataset:{uiAct:action,value},closest(){return this;}})));
  let data={job_id:'saved',mode:'move',operation_check_mode:'filename',archive_parent:'/fixture/output',photo_items:[{score:{stars:3}}]},generation=1,pending=false,busy=false,shows=0,canStart=()=>true;
  let reply=async(_url,opts)=>({job_id:data.job_id,review:{...data,mode:JSON.parse(opts.body).mode}}),pick=async body=>({...body,folder:'/fixture/new'});
  const ctx=vm.createContext({document:{getElementById:node,createComment:id=>node(`comment-${id}`),createDocumentFragment:()=>({append(){}}),addEventListener(){},querySelector:()=>null},crypto:{randomUUID:()=> 'picker'},
    webkit:{messageHandlers:{chooseFolder:{postMessage:body=>pick(body)}}},
    TaskSwitch:{generation:()=>generation,blocked:()=>false},ArchiveOperation:{blocked:()=>pending,show:()=>shows++,policyContext:()=>null},
    fetchJSON:async(url,opts)=>{calls.push({url,opts});return reply(url,opts);}});
  vm.runInContext(source,ctx);
  ctx.OperationMenu.configure({getData:()=>data,busy:()=>busy,toast:text=>notes.push(text),
    active:()=>true,defaultMode:()=>'move',merged:()=>false,output:(_,root)=>root,destination:(_,root)=>root,
    confirmMove:async()=>true,summary:mode=>{
      const plan = canStart(mode);
      return {ready:Number(plan),kept:0,blocked:0,written:0,pending:0,failed:0, ...(typeof plan === 'object' ? plan : {})};
    },
    render:review=>{data=review;renders.push(review);},execute:async()=>{executions.push(data);ctx.OperationMenu.finished();}});
  return {api:ctx.OperationMenu,node,calls,notes,renders,executions,getData:()=>data,shows:()=>shows,
    setPending(value){pending=value;ctx.OperationMenu.sync();},setBusy(value){busy=value;ctx.OperationMenu.sync();},
    setData(value){data=value;generation++;ctx.OperationMenu.sync();},reply(fn){reply=fn;},pick(fn){pick=fn;},
    plan(fn){canStart=fn;ctx.OperationMenu.sync();},
    click:id=>node(id).handlers.click(),change(id,value){node('ai-operation-menu').handlers.click({target:node(value)});}};
}
test('saved task opens safely with rate instead of the default move and preserves the target',()=>{
  const h=harness();h.api.open();assert.equal(h.node('rate')['aria-pressed'],'true');
  assert.equal(h.node('ai-operation-root').textContent,'/fixture/output');assert.equal(h.node('continue')['aria-pressed'],'true');
  assert.equal(h.calls.length,0);assert.equal(h.node('btn-ai-apply')['aria-expanded'],'true');
});
test('drawer distinguishes actual star writes from preserved photos and allows protection-only confirmation',async()=>{
  const h = harness();
  h.plan(() => ({ready:5, readyToPreserve:1}));
  h.api.open();
  const run = h.node('btn-ai-operation-run');
  assert.equal(run.textContent, '开始打星 4 张 · 保留 1 张');
  h.plan(() => ({ready:1, readyToPreserve:1}));
  assert.equal(run.textContent, '确认保留 1 张');
  assert.equal(run.disabled, false);
  await h.click('btn-ai-operation-run');
  assert.equal(h.executions.length, 1);
});
for(const mode of ['rate','move','copy'])test(`${mode}: server validates settings before execution`,async()=>{
  const h=harness();h.api.open();h.change('ai-operation-mode',mode);await h.click('btn-ai-operation-run');
  assert.equal(h.calls.length,1);assert.equal(h.calls[0].url,'/api/ai_review/operation/configure');
  assert.equal(JSON.parse(h.calls[0].opts.body).mode,mode);assert.equal(h.calls[0].opts.headers['X-Task-ID'],'saved');
  assert.equal(h.executions.length,1);assert.equal(h.getData().mode,mode);assert.equal(h.node('ai-operation-menu').isConnected,false);
});
test('restart means fresh file check; it never clears decisions or submits reset/scoring',async()=>{
  const h=harness(),original=h.getData().photo_items;h.api.open();h.change('ai-operation-strategy','restart');await h.click('btn-ai-operation-run');
  assert.equal(JSON.parse(h.calls[0].opts.body).check_strategy,'restart');assert.equal(h.getData().photo_items,original);
  assert.equal(h.calls.some(c=>/reset|rerate|clear/.test(c.url)),false);
});
test('duplicate clicks while settings are being saved submit once',async()=>{
  const h=harness();let release;h.reply(()=>new Promise(resolve=>release=resolve));h.api.open();
  const first=h.click('btn-ai-operation-run');await h.click('btn-ai-operation-run');
  assert.equal(h.calls.length,1);release({job_id:'saved',review:{...h.getData(),mode:'rate'}});await first;assert.equal(h.executions.length,1);
});
test('timeout leaves existing settings and credentials intact and never runs file work',async()=>{
  const h=harness(),original=h.getData();h.reply(async()=>{throw Error('请求超时');});h.api.open();h.change('ai-operation-mode','copy');
  await h.click('btn-ai-operation-run');assert.equal(h.executions.length,0);assert.equal(h.getData(),original);
  assert.match(h.notes[0],/请求超时/);assert.equal(h.calls.length,1);assert.equal(h.api.blocked(),false);
});
test('running and uncertain operations open existing progress and cannot alter settings',async()=>{
  const h=harness();h.api.open();h.setPending(true);h.api.close();h.api.open();await h.click('btn-ai-operation-run');
  assert.equal(h.shows(),1);assert.equal(h.calls.length,0);assert.equal(h.node('ai-operation-menu').isConnected,true);
  assert.equal(h.node('op-config').isConnected,false);assert.equal(h.node('op-active').isConnected,true);
});
test('task switch during configuration never renders or executes the previous task',async()=>{
  const h=harness();let release;h.reply(()=>new Promise(resolve=>release=resolve));h.api.open();const first=h.click('btn-ai-operation-run');
  h.setData({job_id:'new',mode:'rate'});release({job_id:'saved',review:{job_id:'saved',mode:'move'}});await first;
  assert.equal(h.executions.length,0);assert.equal(h.renders.length,0);assert.equal(h.getData().job_id,'new');
});
test('mismatched server mode is not executed or painted',async()=>{
  const h=harness();h.reply(async()=>({job_id:'saved',review:{job_id:'saved',mode:'copy'}}));h.api.open();await h.click('btn-ai-operation-run');
  assert.equal(h.executions.length,0);assert.equal(h.renders.length,0);assert.match(h.notes[0],/回执不完整/);
});
test('cancelled, stale and mismatched folder replies cannot replace the target',async()=>{
  const h=harness();h.api.open();h.change('ai-operation-mode','copy');h.pick(async body=>({...body,cancelled:true}));await h.click('btn-ai-operation-folder');
  assert.equal(h.node('ai-operation-root').textContent,'/fixture/output');
  h.pick(async body=>({...body,requestId:'other',folder:'/bad'}));await h.click('btn-ai-operation-folder');assert.equal(h.node('ai-operation-root').textContent,'/fixture/output');
  let release;h.pick(()=>new Promise(resolve=>release=resolve));const first=h.click('btn-ai-operation-folder');
  h.setData({job_id:'new',mode:'copy',archive_root:'/new'});release({folder:'/old'});await first;h.api.open();assert.equal(h.node('ai-operation-root').textContent,'/new');
});
test('active operation appearing during folder selection discards the late picker reply',async()=>{
  const h=harness();let release;h.pick(()=>new Promise(resolve=>release=resolve));h.api.open();h.change('ai-operation-mode','copy');const first=h.click('btn-ai-operation-folder');
  h.setPending(true);release({folder:'/late'});await first;assert.equal(h.node('ai-operation-root').textContent,'/fixture/output');assert.equal(h.calls.length,0);
});
test('a blocked rating cannot configure or execute a write, without disabling the menu or other draft modes',async()=>{
  const h=harness();h.setData({...h.getData(),mode:'rate'});h.plan(mode=>mode!=='rate');h.api.open();
  assert.equal(h.node('btn-ai-operation-run').disabled,true);
  assert.equal(h.node('rate').disabled,false);
  await h.click('btn-ai-operation-run');assert.equal(h.calls.length,0);
  h.change('ai-operation-mode','copy');assert.equal(h.node('btn-ai-operation-run').disabled,false);
  h.change('ai-operation-mode','rate');assert.equal(h.node('btn-ai-operation-run').disabled,true);
  h.plan(()=>true);assert.equal(h.node('btn-ai-operation-run').disabled,false);
  await h.click('btn-ai-operation-run');assert.equal(h.executions.length,1);
});
