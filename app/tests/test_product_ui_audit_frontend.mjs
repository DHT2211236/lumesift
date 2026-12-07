import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import test from 'node:test';
import vm from 'node:vm';

const js = readFileSync(new URL('../static/app.js', import.meta.url), 'utf8');
const html = readFileSync(new URL('../static/index.html', import.meta.url), 'utf8');
const arenaJs = readFileSync(new URL('../static/arena-page.js', import.meta.url), 'utf8');
const tick = () => new Promise(resolve => setImmediate(resolve));

function mountArena({readable = true, blocked = () => false} = {}) {
  const host = {addEventListener(){},querySelector:()=>null,querySelectorAll:()=>[],replaceChildren(){}};
  const calls = [], messages = [];
  const ctx = vm.createContext({AbortController,setTimeout,clearTimeout,
    URL:{createObjectURL:()=> 'blob:test',revokeObjectURL(){}},
    Image:class {async decode(){}},
    fetch:async()=>({ok:readable,headers:{get:()=>null},blob:async()=>({type:'image/jpeg'})})});
  vm.runInContext(arenaJs,ctx);
  const page = ctx.ArenaPage.mount(host,{
    request:async(path,options)=>{calls.push([path,JSON.parse(options.body)]);return {done:true};},
    imageUrl:path=>path, notify:message=>messages.push(message), finished(){}, current:()=>true, blocked
  });
  const update = right => page.update({group:{id:'g',index:0,left:'a.jpg',right,can_undo:true,
    remaining_in_group:right?2:1,total_images:right?2:1}}, {unfinished_groups:1}, 'review');
  return {page,host,calls,messages,update};
}

test('grouping preview explains where to adjust working group settings', () => {
  assert.match(html, /如何调整分组？[\s\S]*设置 › 相似照片 › 分组严格度/);
  assert.doesNotMatch(html, /id="prv-(near|far|secs)"|id="btn-regroup"/);
  assert.doesNotMatch(js, /fetchJSON\("\/api\/regroup"/);
});

test('arena shortcuts perform explicit actions only in the focused arena', async () => {
  let onKey, modal = false, lightbox = false, arena = true, tutorial = false;
  const h = mountArena({blocked:()=>modal || !arena});
  h.update('b.jpg'); await tick();
  const ui = [];
  const document = {addEventListener(_type, fn) { onKey = fn; }, querySelector() { return modal; }};
  const context = vm.createContext({document, Onboarding:{active:()=>tutorial},
    $: id => ({classList:{contains: () => id === 'lightbox' && !lightbox}}),
    arenaPage:h.page, closeLightbox: () => ui.push('close')});
  const start = js.indexOf('document.addEventListener("keydown", (e) =>');
  const lightboxCode = js.indexOf('function handleLightboxKey(');
  vm.runInContext(js.slice(lightboxCode, js.indexOf('\n}\n', lightboxCode) + 3), context);
  vm.runInContext(js.slice(start, js.indexOf('\n});', start) + 4), context);
  const key = (name, fields={}) => onKey({key:name, target:{}, preventDefault(){}, ...fields});
  for (const flag of ['defaultPrevented','repeat','isComposing','metaKey','ctrlKey','altKey']) key('z', {[flag]:true});
  modal = true; key('ArrowDown'); modal = false;
  tutorial = true; key('ArrowDown'); tutorial = false;
  lightbox = true; key('ArrowDown'); lightbox = false;
  arena = false; key('ArrowDown'); arena = true;
  key('ArrowDown', {target:{closest:()=>true}});
  key('z', {target:{isContentEditable:true}});
  assert.deepEqual(h.calls, []);
  for (const name of ['ArrowLeft','ArrowRight','ArrowUp','ArrowDown','s','z','[',']']) {key(name);await tick();}
  key('Z', {shiftKey:true}); await tick();
  lightbox = true; key('Escape');
  assert.deepEqual(h.calls.map(([url,data])=>[url,data.loser || data.side]), [
    ['/api/choose','right'],['/api/choose','left'],['/api/choose','neither'],['/api/choose','both'],
    ['/api/skip_group',undefined],['/api/kick','left'],['/api/kick','right'],['/api/undo',undefined]
  ]);
  assert.deepEqual(ui,['close']);
});

test('arena switches action labels when moving between single and paired photos', () => {
  const h=mountArena();
  h.update(null);
  assert.match(h.host.innerHTML,/class="panes single"/);
  assert.match(h.host.innerHTML,/保留这张/);
  assert.match(h.host.innerHTML,/淘汰这张/);
  h.update('b.jpg');
  assert.match(h.host.innerHTML,/class="panes"/);
  assert.match(h.host.innerHTML,/都留/);
  assert.match(h.host.innerHTML,/都弃/);
});

test('the single-photo keep action cannot bypass the unreadable-image guard', async () => {
  const h=mountArena({readable:false});
  h.update(null); await tick();
  assert.match(h.host.innerHTML,/预览加载失败/);
  h.page.keyboard({key:'ArrowUp',preventDefault(){}});
  assert.deepEqual(h.calls,[]);
  assert.match(h.messages[0], /预览加载失败/);
});

test('one confirmation cannot approve another request and escape cancels', async () => {
  const opener = {};
  const document = {activeElement:opener,createElement:()=>({append(){}}),createTextNode:text=>text};
  const cancel = {addEventListener(){},focus(){document.activeElement=this;}};
  const ok = {addEventListener(_type,fn){this.click=fn;}};
  const title = {};
  const footer = {lastElementChild:ok,insertAdjacentHTML(){}};
  let closed;
  const dialog = {open:false,childElementCount:0,classList:{toggle(){}},
    querySelector:selector=>({'.dlg-b':{append(){}},'.dlg-f':footer,'[data-autofocus]':cancel})[selector],
    querySelectorAll:()=>[cancel],showModal(){this.open=true;this.childElementCount=1;},
    addEventListener(type,fn){if(type==='close')closed=fn;},removeEventListener(){},
    close(value){if(value !== undefined)this.returnValue=value;this.open=false;document.activeElement=opener;closed();},
    replaceChildren(){this.childElementCount=0;}};
  let generation=1;
  const context=vm.createContext({document,$:id=>id==='dlg'?dialog:title,
    TaskSwitch:{generation:()=>generation,isCurrentGeneration:original=>original===generation}});
  vm.runInContext(js.slice(js.indexOf('function openGlobalDialog('),js.indexOf('// 任务提醒使用独立对话框')),context);
  const first=context.confirmDialog('A','first');
  assert.equal(document.activeElement,cancel);
  assert.equal(await context.confirmDialog('B','second'),false);
  assert.equal(title.textContent,'A');
  dialog.close(); // Native dialog closes without a return value on Escape.
  assert.equal(await first,false);
  assert.equal(document.activeElement,opener);
  const stale=context.confirmDialog('C','changed task');
  generation++;
  ok.click();
  assert.equal(await stale,false);
  const current=context.confirmDialog('D','current task');
  ok.click();
  assert.equal(await current,true);
});

test('the task list polls less often when idle without slowing workers or an open panel', () => {
  const ctx = vm.createContext({taskIsRunning:job=>['grouping', 'queued', 'paused'].includes(job.status)});
  const start = js.indexOf('function taskPollingDelay(');
  vm.runInContext(js.slice(start, js.indexOf('\n}\n', start) + 3), ctx);
  for (const jobs of [[], [{status:'done'}], [{status:'paused'}]]) assert.equal(ctx.taskPollingDelay(jobs, false), 5000);
  assert.equal(ctx.taskPollingDelay([], true), 1500);
  for (const job of [{status:'grouping'}, {status:'queued'}, {status:'scoring',worker_active:true}]) {
    assert.equal(ctx.taskPollingDelay([job], false), 1500);
  }
});

test('reopened watermark progress is server-owned and a closed view ignores a stale reply', async () => {
  const nodes = new Map();
  const node = id => {
    if (!nodes.has(id)) {
      nodes.set(id, {dataset:{}, firstElementChild:{style:{}}, setAttribute(){}, querySelectorAll:()=>[]});
    }
    return nodes.get(id);
  };
  let reply, fetch = async()=>reply;
  const running = {status:'running',done:2,total:5,current:'test.jpg'};
  const WM = {viewSeq:1,pollSeq:0,jobId:'task',template:{id:'classic',style:''},isExporting:false,totalWinners:5,previewIdx:0};
  const ctx = vm.createContext({WM,wmField:node,lastSession:{job_id:'task'},fetchJSON:()=>fetch(),setTimeout:()=>1,clearTimeout(){}});
  vm.runInContext(js.slice(js.indexOf('function wmCurrent('), js.indexOf('async function wmRefreshPreview(')), ctx);
  vm.runInContext(js.slice(js.indexOf('async function wmPoll('), js.indexOf('async function wmStop(')), ctx);
  reply = running;
  await ctx.wmPoll(1);
  assert.equal(node('wm-progress-bar').firstElementChild.style.width, '40%');
  assert.match(node('wm-progress-text').textContent, /正在导出 2 \/ 5/);
  assert.equal(node('wm-start').hidden, true);
  assert.equal(node('wm-cancel').textContent, '收起');
  reply = {...running,cancel_requested:true};
  await ctx.wmPoll(1);
  assert.equal(node('wm-stop').disabled, true);
  assert.match(node('wm-progress-text').textContent, /正在停止/);
  let release;
  fetch = ()=>new Promise(resolve=>{release=resolve;});
  const stale = ctx.wmPoll(1);
  WM.viewSeq = 2;
  release({status:'done',done:5,total:5,ok:5});
  await stale;
  assert.equal(node('wm-progress-bar').firstElementChild.style.width, '40%');
  fetch = async()=>({status:'done',done:5,total:5,ok:4,failed_count:1});
  await ctx.wmPoll(2);
  assert.match(node('wm-progress-text').textContent, /已导出 4 张 JPEG 副本.*1 张失败/);
  assert.equal(node('wm-open-out').hidden, false);
});
