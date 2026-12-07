import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import vm from 'node:vm';
import test from 'node:test';
const source=readFileSync(new URL('../static/app.js',import.meta.url),'utf8');
const code=source.slice(source.indexOf('let archiveDestination ='),source.indexOf('function currentEngine('));
function harness(platform='MacIntel') {
  const nodes=new Map(),calls=[],toasts=[],previews=[];let previewReply=null;let engine='fast',action='rate',reply=async body=>({...body,folder:'/fixture/archive'});
  const node=id=>{if(!nodes.has(id))nodes.set(id,{value:'',dataset:{},addEventListener(){}});return nodes.get(id);};
  node('folder-input').value='/fixture/source';
  const ctx=vm.createContext({$:node,homeControl:()=>({value:action}),startInFlight:false,currentEngine:()=>engine,navigator:{platform},
    document:{querySelector:()=>({value:action}),querySelectorAll:()=>[]},
    window:platform==='MacIntel'?{webkit:{messageHandlers:{chooseFolder:{postMessage:body=>{calls.push(body);return reply(body);}}}}}:{},
    selectionValues:()=>({archive_layout:'levels_0123',star_mapping:node('star-mapping').value||'123'}),
    toast:x=>toasts.push(x),fetchJSON:async(url,opts)=>{
      assert.equal(url,'/api/archive/preview');const body=JSON.parse(opts.body);previews.push(body);
      if(previewReply)return previewReply(body);
      const names=body.engine==='tycoon'?['0星',...(body.selection_config.star_mapping==='345'?['3星','4星','5星']:['1星','2星','3星'])]:['winners','losers'];
      return {ok:true,archive_parent:body.archive_parent,archive_root:body.archive_parent,archive_layout:'selected_root_v1',root_pending:false,preview:names.map(n=>body.archive_parent+'/'+n)};
    }});
  vm.runInContext(code,ctx);
  return {ctx,node,calls,toasts,previews,preview:fn=>{previewReply=fn;},action:v=>{action=v;},engine:v=>{engine=v;},reply:fn=>{reply=fn;}};
}
const tick=()=>new Promise(resolve=>setImmediate(resolve));
for (const engine of ['fast','expert','tycoon']) for (const action of ['copy','move']) test(`${engine}/${action} selects once, preserves source and does no file action`,async()=>{
 const h=harness();h.engine(engine);h.action(action);await h.ctx.chooseArchiveDestination();
 assert.equal(h.ctx.selectedArchiveRoot(),'/fixture/archive');assert.equal(h.node('folder-input').value,'/fixture/source');
 h.ctx.archiveActionChanged();await tick();assert.equal(h.calls.length,1);assert.equal(h.node('start-btn').disabled,false);
 h.reply(async body=>({...body,cancelled:true}));await h.ctx.chooseArchiveDestination();assert.equal(h.ctx.selectedArchiveRoot(),'/fixture/archive');
});
test('first cancellation retains action, waits for root and retry is explicit',async()=>{
 const h=harness();h.action('move');h.reply(async body=>({...body,cancelled:true}));await h.ctx.chooseArchiveDestination();
 assert.equal(h.ctx.selectedArchiveRoot(),'');assert.equal(h.node('start-btn').disabled,true);assert.match(h.node('archive-root-path').textContent,/待选择/);
 h.reply(async body=>({...body,folder:'/retry'}));await h.ctx.chooseArchiveDestination();assert.equal(h.ctx.selectedArchiveRoot(),'/retry');
});
test('rate never prompts and stale callback from a different mode cannot authorize the new one',async()=>{
 const h=harness();await h.ctx.chooseArchiveDestination();assert.equal(h.calls.length,0);h.action('copy');let release;
 h.reply(body=>new Promise(resolve=>release=()=>resolve({...body,folder:'/old'})));
 const old=h.ctx.chooseArchiveDestination();await tick();h.engine('tycoon');h.ctx.resetArchiveDestination();
 h.reply(async body=>({...body,folder:'/new'}));const next=h.ctx.chooseArchiveDestination();release();await Promise.all([old,next]);
 assert.equal(h.ctx.selectedArchiveRoot(),'/new');assert.equal(h.calls.length,2);
});
test('cancel by rate, mismatched purpose and changed source never accept a root',async()=>{
 const h=harness();h.action('copy');let release;h.reply(body=>new Promise(resolve=>release=()=>resolve({...body,folder:'/late'})));
 const pending=h.ctx.chooseArchiveDestination();await tick();h.action('rate');h.ctx.archiveActionChanged();release();await pending;
 assert.equal(h.ctx.selectedArchiveRoot(),'');h.action('copy');h.reply(async()=>({folder:'/bad',purpose:'source'}));await h.ctx.chooseArchiveDestination();assert.equal(h.ctx.selectedArchiveRoot(),'');
 h.reply(async body=>({...body,folder:'/ok'}));await h.ctx.chooseArchiveDestination();h.node('folder-input').value='/other';assert.equal(h.ctx.selectedArchiveRoot(),'');
});
test('new task resets authorization; UI restore cannot restore a root',async()=>{
 const h=harness();h.action('copy');await h.ctx.chooseArchiveDestination();h.ctx.resetArchiveDestination();h.ctx.renderArchiveDestination();
 assert.equal(h.ctx.selectedArchiveRoot(),'');assert.equal(h.node('start-btn').disabled,true);assert.equal(h.calls.length,1);
});
test('mapping preview is direct, metadata independent, historical layout stays numeric',async()=>{
 const h=harness();h.engine('tycoon');h.action('copy');h.node('star-mapping').value='345';await h.ctx.chooseArchiveDestination();
 assert.match(h.node('archive-directory-preview').textContent,/0星.*3星.*4星.*5星/);assert.doesNotMatch(h.node('archive-directory-preview').textContent,/按评分归档/);
 assert.match(h.ctx.archiveDescription({archive_root:'/saved',archive_layout:'selected_root_v1',selection_config:{archive_layout:'levels_0123'}}),/\/saved.*1星／2星／3星/);
 assert.match(h.ctx.archiveDescription({work_dir:'/old',selection_config:{archive_layout:'levels_0123'}}),/\/old\/按评分归档\/0、1、2、3/);
});
test('Windows keeps existing fallback and no archive flow',async()=>{
 const h=harness('Win32');h.action('copy');await h.ctx.chooseArchiveDestination();assert.equal(h.calls.length,0);assert.equal(h.ctx.macArchiveFlow(),false);
});
test('clicking a whole engine card uses the same change entry as its radio',()=>{
 let dispatched=0,synced=0;const radio={checked:false,dispatchEvent(e){assert.equal(e.type,'change');dispatched++;}};
 const card={querySelector:()=>radio,addEventListener(type,fn){this.click=fn;}};
 const snippet=source.slice(source.indexOf('// 整个 .engine-opt 块都可点击切换'),source.indexOf('// ---------- 土豪模式模型选择'));
 vm.runInNewContext(snippet,{document:{querySelectorAll:()=>[card]},Event:class {constructor(type){this.type=type;}},syncEngineSwitch:()=>synced++});
 card.click();card.click();assert.equal(dispatched,1);assert.equal(synced,0);assert.equal(radio.checked,true);
});
for (const action of ['copy', 'move']) test(`restart clears ${action} authorization and refreshes the start guard`, async () => {
 const h=harness();h.action(action);await h.ctx.chooseArchiveDestination();
 assert.equal(h.ctx.selectedArchiveRoot(),'/fixture/archive');
 assert.equal(h.node('start-btn').disabled,false);
 const callbacks={};
 const views=[];
 const folderChanges=[];
 let focused=false;
 h.node('btn-restart').addEventListener=(type,fn)=>callbacks[type]=fn;
 h.node('folder-input').focus=()=>{focused=true;};
 h.node('folder-snapshot').classList={add(){}};
 Object.assign(h.ctx,{TaskParts:{changeFolder:folder=>folderChanges.push(folder)},showView:view=>views.push(view),setStatus(){},
   renderHomeFolderError(){},updateWorkspaceSummary(){},loadFolderSamples(){},refreshHomeEstimates(){},homeEstimateCount:0,clearTimeout,
   peekTimer:null,peekToken:0,folderPreviewAbort:null});
 vm.runInContext(source.slice(source.indexOf('function requestFolderPeek('),source.indexOf('let homeFolderRead;')),h.ctx);
 vm.runInContext(source.slice(source.indexOf('const workspaceTools ='),source.indexOf('for (const id of ["workspace-brand"')),h.ctx);
 vm.runInContext(source.slice(source.indexOf('$("btn-restart").addEventListener'),source.indexOf('$("btn-go-unfinished").addEventListener')),h.ctx);
 callbacks.click();
 assert.equal(h.node('folder-input').value,'');
 assert.equal(h.ctx.selectedArchiveRoot(),'');
 assert.equal(h.node('start-btn').disabled,true);
 assert.deepEqual(folderChanges,['']);
 assert.deepEqual(views,['landing']);
 assert.equal(focused,true);
});
for (const [before,after] of [['copy','move'],['move','copy']]) test(`${before} callback cannot authorize ${after}; ${after} gets its own picker`,async()=>{
 const h=harness();h.action(before);let releaseOld,releaseNew;
 h.reply(body=>new Promise(resolve=>releaseOld=()=>resolve({...body,folder:'/old-operation'})));
 const old=h.ctx.chooseArchiveDestination();await tick();h.action(after);h.ctx.archiveActionChanged();
 assert.equal(h.ctx.selectedArchiveRoot(),'');assert.equal(h.node('start-btn').disabled,true);
 h.reply(body=>new Promise(resolve=>releaseNew=()=>resolve({...body,folder:'/new-operation'})));
 releaseOld();await old;await tick();
 assert.equal(h.calls.length,2);assert.equal(h.calls[0].operation,before);assert.equal(h.calls[1].operation,after);
 assert.equal(h.ctx.selectedArchiveRoot(),'');assert.equal(h.node('start-btn').disabled,true);
 h.ctx.archiveActionChanged();await tick();assert.equal(h.calls.length,2);
 releaseNew();await tick();assert.equal(h.ctx.selectedArchiveRoot(),'/new-operation');assert.equal(h.node('start-btn').disabled,false);
});
test('switching from selected copy to move prompts anew; cancelling cannot reuse copy root',async()=>{
 const h=harness();h.action('copy');await h.ctx.chooseArchiveDestination();assert.equal(h.calls.length,1);
 h.reply(async body=>({...body,cancelled:true}));h.action('move');h.ctx.archiveActionChanged();await tick();
 assert.equal(h.calls.length,2);assert.equal(h.ctx.selectedArchiveRoot(),'');assert.equal(h.node('start-btn').disabled,true);
 h.ctx.archiveActionChanged();await tick();assert.equal(h.calls.length,2);
 h.reply(async body=>({...body,folder:'/move'}));await h.ctx.chooseArchiveDestination();assert.equal(h.ctx.selectedArchiveRoot(),'/move');
 h.reply(async body=>({...body,cancelled:true}));await h.ctx.chooseArchiveDestination();assert.equal(h.ctx.selectedArchiveRoot(),'/move');assert.equal(h.node('start-btn').disabled,false);
});

test('overlapping parent preview is shown as new-task placeholder but selected parent stays distinct',async()=>{
 const h=harness();h.action('copy');
 h.reply(async body=>({...body,folder:'/fixture/source/results'}));
 h.preview(async body=>({ok:true,archive_parent:body.archive_parent,archive_root:body.archive_parent+'/拾光归档-新任务',archive_layout:'task_root_v2',root_pending:true,preview:[body.archive_parent+'/拾光归档-新任务/winners',body.archive_parent+'/拾光归档-新任务/losers']}));
 await h.ctx.chooseArchiveDestination();
 assert.equal(h.ctx.selectedArchiveRoot(),'/fixture/source/results');
 assert.match(h.node('archive-directory-preview').textContent,/新任务预览.*开始后生成/);
 assert.match(h.node('archive-directory-preview').textContent,/拾光归档-新任务\/winners/);
 assert.equal(h.previews.length,1);assert.equal(h.previews[0].folder,'/fixture/source');
 assert.equal(h.previews[0].archive_parent,'/fixture/source/results');
});

test('failed validation clears previous authorization and shows the backend reason',async()=>{
 const h=harness();h.action('move');await h.ctx.chooseArchiveDestination();
 h.preview(async()=>{throw Object.assign(Error('目标目录没有写权限'),{code:'ARCHIVE_UNAVAILABLE'});});
 h.reply(async body=>({...body,folder:'/denied'}));await h.ctx.chooseArchiveDestination();
 assert.equal(h.ctx.selectedArchiveRoot(),'');assert.equal(h.node('start-btn').disabled,true);
 assert.match(h.node('start-error').textContent,/没有写权限/);
 assert.doesNotMatch(h.node('archive-directory-preview').textContent,/\/fixture\/archive/);
});

test('preview response for a previous source cannot authorize the new source',async()=>{
 const h=harness();h.action('copy');let finish;
 h.preview(body=>new Promise(resolve=>finish=()=>resolve({ok:true,archive_parent:body.archive_parent,archive_root:body.archive_parent,preview:['old']})));
 const pending=h.ctx.chooseArchiveDestination();await tick();
 h.node('folder-input').value='/new-source';finish();await pending;
 assert.equal(h.ctx.selectedArchiveRoot(),'');assert.equal(h.node('start-btn').disabled,true);
});

test('late preview cannot replace the newer selection after mode change',async()=>{
 const h=harness();h.action('copy');let finish;
 h.preview(body=>new Promise(resolve=>finish=()=>resolve({ok:true,archive_parent:body.archive_parent,archive_root:body.archive_parent,preview:['old']})));
 const old=h.ctx.chooseArchiveDestination();await tick();h.action('move');h.ctx.archiveActionChanged();
 h.preview(async body=>({ok:true,archive_parent:body.archive_parent,archive_root:body.archive_parent,preview:['new']}));
 h.reply(async body=>({...body,folder:'/new-move'}));await tick();finish();await old;await tick();
 assert.equal(h.ctx.selectedArchiveRoot(),'/new-move');assert.equal(h.node('archive-directory-preview').textContent,'new');
});

test('mapping change during validation invalidates its paths',async()=>{
 const h=harness();h.engine('tycoon');h.action('copy');let finish;
 h.preview(body=>new Promise(resolve=>finish=()=>resolve({ok:true,archive_parent:body.archive_parent,archive_root:body.archive_parent,preview:['1星']})));
 const pending=h.ctx.chooseArchiveDestination();await tick();h.node('star-mapping').value='345';finish();await pending;
 assert.equal(h.ctx.selectedArchiveRoot(),'');assert.equal(h.node('start-btn').disabled,true);
 assert.match(h.node('start-error').textContent,/设置已更改/);
});
