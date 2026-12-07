import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import vm from 'node:vm';
import test from 'node:test';
const source = readFileSync(new URL('../static/app.js', import.meta.url), 'utf8');
const html = readFileSync(new URL('../static/index.html', import.meta.url), 'utf8');
const appControls = {document:{querySelectorAll(){return [];}}, collectFileTypes:()=>["jpg","raw"],
  currentEngine:()=>"tycoon", effectiveScoreImageSide:()=>512};
test('folder preview uses existing page elements', async () => {
  const elements = new Map([...html.matchAll(/id="([^"]+)"/g)].map(m => [m[1], {style:{},classList:{remove(){},add(){}},appendChild(){},replaceChildren(){}}]));
  const context = vm.createContext({...appControls,peekToken:0,AbortController,$:id=>elements.get(id)||null,setStatus(){},updateWorkspaceSummary(value){ elements.get('workspace-photo-summary').textContent=value; },
    fetchJSON:async()=>({ok:true,count:9,type_count:{raw:9},samples:[],size_text:'1GB'})});
  vm.runInContext(source.slice(source.indexOf('let folderPreviewAbort'),source.indexOf('\n$("folder-input").addEventListener')),context);
  await context.doFolderPeek('/photos');
  assert.equal(elements.get('snap-count').textContent,'9');
  assert.equal(elements.get('snap-cap').textContent,'个文件');
  assert.equal(elements.get('workspace-photo-summary').textContent,'9 张 · RAW');
});

test('failed manifest preparation remains waiting rather than reporting ready',async()=>{
  const elements=new Map([...html.matchAll(/id="([^"]+)"/g)].map(m=>[m[1],{style:{},classList:{remove(){},add(){},toggle(){}},setAttribute(){}}]));
  const states=[];
  const ctx=vm.createContext({...appControls,peekToken:0,AbortController,$:id=>elements.get(id),setStatus:(...args)=>states.push(args),updateWorkspaceSummary(){},
    TaskParts:{prepare:async()=>{throw Error('service unavailable');}},
    fetchJSON:async()=>({ok:true,count:9,type_count:{jpg:9},size_text:'1GB'})});
  vm.runInContext(source.slice(source.indexOf('let folderPreviewAbort'),source.indexOf('\n$("folder-input").addEventListener')),ctx);
  await ctx.doFolderPeek('/photos');
  assert.deepEqual(states.at(-1),['照片清单尚未完成','waiting']);
  assert.equal(elements.get('snap-preview-status').textContent,'service unavailable');
  assert.equal(elements.get('home-path-error').textContent,'service unavailable');
});

function previewHarness(fetcher) {
  const nodes=new Map(), revoked=[];
  const node=id=>{if(!nodes.has(id))nodes.set(id,{style:{},children:[],replaceChildren(){this.children=[];},appendChild(x){this.children.push(x);}});return nodes.get(id);};
  let seq=0;
  const ctx=vm.createContext({peekToken:1,AbortController,$:node,document:{createElement:()=>({})},fetch:fetcher,
    URL:{createObjectURL:()=>`blob:${++seq}`,revokeObjectURL:x=>revoked.push(x)}});
  vm.runInContext(source.slice(source.indexOf('let folderPreviewAbort'),source.indexOf('function requestFolderPeek(')),ctx);
  return {ctx,node,revoked};
}

test('home preview skips failures and displays three decodable samples',async()=>{
  const calls=[];
  const h=previewHarness(async url=>{calls.push(url);return url==='bad'?{ok:false,json:async()=>({error:'无法解码'})}:{ok:true,blob:async()=>({})};});
  await h.ctx.loadFolderSamples(['bad','a','b','c','d'].map(url=>({url,name:url})),1);
  assert.deepEqual(calls,['bad','a','b','c']);
  assert.equal(h.node('snap-samples').children.length,3);
  assert.match(h.node('snap-preview-status').textContent,/已显示 3 张预览.*1 张样图读取失败/);
});

test('late preview response cannot overwrite a newer folder and old blobs are released',async()=>{
  let finish;
  const h=previewHarness(async url=>url==='late'?new Promise(resolve=>finish=resolve):{ok:true,blob:async()=>({})});
  await h.ctx.loadFolderSamples([{url:'first'}],1);
  const old=h.ctx.loadFolderSamples([{url:'late'}],1);
  h.ctx.peekToken=2;
  await h.ctx.loadFolderSamples([{url:'new'}],2);
  finish({ok:true,blob:async()=>({})});
  await old;
  assert.equal(h.node('snap-samples').children.length,1);
  assert.equal(h.node('snap-samples').children[0].src,'blob:2');
  assert.deepEqual(h.revoked,['blob:1']);
});

test('all failed previews display the actual reason rather than broken-image placeholders',async()=>{
  const h=previewHarness(async()=>({ok:false,json:async()=>({error:'照片目录不可用，请检查磁盘连接'})}));
  await h.ctx.loadFolderSamples([{url:'offline'}],1);
  assert.equal(h.node('snap-samples').style.display,'none');
  assert.match(h.node('snap-preview-status').textContent,/磁盘连接/);
});

test('home estimates use the paired photo count and reject a stale response after clearing the folder', async () => {
  const cards = Object.fromEntries(["fast", "expert", "tycoon"].map(engine => {
    const line = {};
    return [engine, {dataset:{engine}, querySelector:()=>line, line}];
  }));
  const nodes = new Map([...html.matchAll(/id="([^"]+)"/g)].map(m => [m[1], {style:{},classList:{remove(){},add(){},toggle(){}},replaceChildren(){},setAttribute(){}}]));
  const requests = [];
  const ctx = vm.createContext({...appControls, document:{querySelectorAll:()=>Object.values(cards)},
    peekToken:0,peekTimer:null,clearTimeout,AbortController,$:id=>nodes.get(id),setStatus(){},updateWorkspaceSummary(){},macArchiveFlow:()=>false,
    fetchJSON(url, opts) {
      if (url === "/api/peek_folder") return Promise.resolve({ok:true,count:2,primary_estimate:1});
      return new Promise(resolve=>requests.push({opts, resolve}));
    }});
  vm.runInContext(source.slice(source.indexOf('let folderPreviewAbort'),source.indexOf('\n$("folder-input").addEventListener')),ctx);
  await ctx.doFolderPeek("/old");
  assert.equal(JSON.parse(requests[0].opts.body).count,1);
  await ctx.doFolderPeek("/new");
  assert.equal(requests[0].opts.signal.aborted,true);
  requests[1].resolve({estimates:{fast:{seconds:125},tycoon:{seconds:240,token_range:[12000,25000]}}});
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(cards.fast.line.textContent, "约 2 分钟 · 不调用 API");
  assert.equal(cards.expert.line.textContent, "耗时待估算 · 不调用 API");
  assert.equal(cards.tycoon.line.textContent, "约 4 分钟 · 预计 1–3 万 Token");
  ctx.requestFolderPeek("");
  requests[0].resolve({estimates:{fast:{seconds:999}}});
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(cards.fast.line.textContent, "耗时待估算 · 不调用 API");
  assert.equal(cards.tycoon.line.textContent, "耗时与 Token 待估算");
});
