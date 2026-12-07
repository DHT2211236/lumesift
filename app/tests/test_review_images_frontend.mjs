import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import vm from 'node:vm';
import test from 'node:test';
const source=readFileSync(new URL('../static/review-images.js',import.meta.url),'utf8');
const app=readFileSync(new URL('../static/app.js',import.meta.url),'utf8');
const flush=async()=>{for(let i=0;i<30;i++)await Promise.resolve();};
function element(tag='img') {
  const classes=new Set();
  const node={tagName:tag,dataset:{},isConnected:true,alt:'',children:[],handlers:{},
    classList:{add:c=>classes.add(c),remove:c=>classes.delete(c),contains:c=>classes.has(c)},
    rect:{top:10,bottom:110,left:10,right:110},getClientRects(){return this.hidden?[]:[this.rect];},getBoundingClientRect(){return this.rect;},
    addEventListener(k,f){this.handlers[k]=f;},removeAttribute(k){delete this[k];},
    appendChild(n){this.children.push(n);n.parentElement=this;},remove(){this.isConnected=false;this.parentElement.children=this.parentElement.children.filter(n=>n!==this);}};
  return node;
}
function harness(fetch, {intersection=true}={}) {
  let generation=1,owner='job-a',next=0,now=0,url=0,mutation;
  const timers=new Map(), observed=new Set(),calls=[],revoked=[],created=[],docEvents={},winEvents={};
  let observerCallback;
  const FakeURL=class extends URL {};
  FakeURL.createObjectURL=blob=>{const id=`blob:cache-${++url}`;created.push({id,blob});return id;};
  FakeURL.revokeObjectURL=id=>revoked.push(id);
  const ctx=vm.createContext({AbortController,URL:FakeURL,location:{href:'http://127.0.0.1:5200/',origin:'http://127.0.0.1:5200'},innerHeight:800,innerWidth:1200,
    TaskSwitch:{generation:()=>generation,owner:()=>owner},
    document:{body:{},createElement:element,addEventListener:(k,f)=>docEvents[k]=f},window:{addEventListener:(k,f)=>winEvents[k]=f},
    MutationObserver:class {constructor(fn){mutation=fn;}observe(){}},
    ...(intersection?{IntersectionObserver:class{constructor(fn){observerCallback=fn;}observe(n){observed.add(n);}unobserve(n){observed.delete(n);}}}:{}),
    setTimeout:(fn,ms)=>{const id=++next;timers.set(id,{fn,at:now+ms});return id;},clearTimeout:id=>timers.delete(id),
    fetch:async(url,opts)=>{calls.push({url,opts});return fetch(url,opts);}});
  vm.runInContext(source,ctx);
  const api=ctx.ReviewImages;
  function image(src='/api/image?path=%2Fsynthetic.jpg&w=512', visible=true) {
    const parent=element('div'),img=element();parent.appendChild(img);img.dataset.reviewSrc=src;img.hidden=!visible;return img;
  }
  function mount(images,job=owner){api.mount({querySelectorAll:()=>images},job);}
  function show(images){observerCallback(images.map(target=>({target,isIntersecting:true})));}
  async function advance(ms) {
    const end=now+ms;await flush();
    for(;;){const item=[...timers].filter(([,v])=>v.at<=end).sort((a,b)=>a[1].at-b[1].at)[0];if(!item)break;
      now=item[1].at;timers.delete(item[0]);item[1].fn();await flush();}
    now=end;await flush();
  }
  return {api,ctx,image,mount,show,calls,revoked,created,observed,docEvents,winEvents,advance,
    removed:()=>mutation(),switch(job='job-b'){generation++;owner=job;api.releaseAll();},timers};
}
const response=(status=200,code=null,placeholder=false)=>({ok:status<400,status,
  headers:{get:key=>key==='X-Image-Status'&&placeholder?'failed':null},json:async()=>({code}),blob:async()=>({type:'image/jpeg',size:99})});
const click=button=>button.handlers.click({stopPropagation(){},preventDefault(){}});

test('917 hidden cards are not prefetched; visible successes use one cache fetch and retain media DOM dimensions',async()=>{
  const h=harness(async()=>response());const images=Array.from({length:917},()=>h.image());
  h.mount(images);await flush();assert.equal(h.calls.length,0);
  h.show(images.slice(0,2));await flush();
  assert.equal(h.calls.length,2);assert.equal(h.created.length,2);
  for(const img of images.slice(0,2)) {assert.match(img.src,/^blob:/);img.onload();assert.equal(img.alt,'');assert.equal(img.classList.contains('review-image-failed'),false);}
  assert.equal(images[0].rect.bottom-images[0].rect.top,100);
  assert.equal(h.calls[0].opts.headers['X-Task-ID'],'job-a');assert.match(h.calls[0].url,/job_id=job-a/);
});

for(const mode of ['content','filename'])test(`${mode} legacy unknown-ID image URL is pinned to displayed parent job without mode fallback`,async()=>{
  const h=harness(async()=>response());const img=h.image(`/api/image?path=synthetic&file_check_mode=${mode}&job_id=stale-child`);
  img.dataset.photoId='';h.mount([img]);h.show([img]);await flush();
  const url=new URL(h.calls[0].url,'http://local');assert.equal(url.searchParams.get('job_id'),'job-a');assert.equal(url.searchParams.get('file_check_mode'),mode);
  assert.equal(h.calls.length,1);assert.doesNotMatch(h.calls[0].url,/original|fallback/);
});

test('busy response retries three times, then renders a failure DOM and manual retry recovers the same node',async()=>{
  let busy=true;
  const h=harness(async()=>response(busy?409:200,busy?'TASK_BUSY':null));const img=h.image();h.mount([img]);h.show([img]);await flush();
  await h.advance(250);await h.advance(750);await h.advance(1500);
  assert.equal(h.calls.length,4);assert.equal(h.timers.size,0);
  assert.equal(img.classList.contains('review-image-failed'),true);assert.match(img.alt,/任务忙/);
  const button=img.parentElement.children.find(n=>n.tagName==='button');
  assert.equal(button.hidden,false);assert.match(button.textContent,/加载失败.*重试/);
  await h.advance(60000);assert.equal(h.calls.length,4);
  busy=false;click(button);await flush();img.onload();
  assert.equal(h.calls.length,5);assert.equal(button.hidden,true);assert.equal(img.classList.contains('review-image-failed'),false);assert.equal(img.alt,'');
});

for(const [status,code] of [[400,null],[404,'TASK_NOT_FOUND'],[409,'TASK_MISMATCH'],[500,'TASK_BUSY']])test(`HTTP ${status}/${code} fails visibly with no automatic retry`,async()=>{
  const h=harness(async()=>response(status,code));const img=h.image();h.mount([img]);h.show([img]);await flush();await h.advance(20000);
  assert.equal(h.calls.length,1);assert.equal(img.classList.contains('review-image-failed'),true);
  assert.equal(img.parentElement.children.at(-1).hidden,false);assert.match(img.alt,/不可用/);
  h.api.recover('job-a');await flush();assert.equal(h.calls.length,1);
});

test('HTTP200 placeholder header yields explicit DOM failure and manual retry, without decoding SVG as success',async()=>{
  const h=harness(async()=>response(200,null,true));const img=h.image();h.mount([img]);h.show([img]);await flush();
  assert.equal(h.created.length,0);assert.equal(img.classList.contains('review-image-failed'),true);assert.match(img.alt,/缓存预览缺失/);
  const button=img.parentElement.children.at(-1);assert.equal(button.hidden,false);
  click(button);await flush();assert.equal(h.calls.length,2);assert.equal(button.hidden,false);
});

test('a failed V4 preview places retry next to the photo selector, with independent focus and click',async()=>{
  let fails=true;
  const h=harness(async()=>response(fails?404:200));
  const img=h.image(), media=img.parentElement, card=element('div'), select=element('button');
  card.appendChild(select);select.appendChild(media);
  img.closest=selector=>selector==='.v4-photo-select'?select:null;
  h.mount([img]);h.show([img]);await flush();
  assert.deepEqual(media.children,[img]);
  const retry=card.children[1];
  assert.equal(retry.parentElement,card);
  assert.equal(retry.tagName,'button');
  assert.equal(retry.hidden,false);
  fails=false;click(retry);await flush();img.onload();
  assert.equal(h.calls.length,2);
  assert.equal(retry.hidden,true);
});

test('a busy completion thumbnail recovers without nesting a retry button in the photo button',async()=>{
  let busy = true;
  const h = harness(async()=>response(busy ? 409 : 200, busy ? 'TASK_BUSY' : null));
  const img = h.image();
  img.closest = selector => selector === 'button.ph' ? element('button') : null;
  h.mount([img]); h.show([img]); await flush();
  assert.deepEqual(img.parentElement.children, [img]);
  assert.match(img.alt, /任务忙/);
  busy = false;
  await h.advance(250); img.onload();
  assert.equal(h.calls.length, 2);
  assert.equal(img.alt, '');
});

test('operation-end recovery has one extra visible retry budget and never touches nonbusy/nonvisible failures',async()=>{
  const h=harness(async()=>response(409,'TASK_BUSY'));const [visible,hidden]=[h.image(),h.image()];h.mount([visible,hidden]);h.show([visible,hidden]);
  await h.advance(2500);assert.equal(h.calls.length,8);
  hidden.hidden=true;h.api.recover('job-a');await flush();assert.equal(h.calls.length,9);
  h.api.recover('job-a');await flush();assert.equal(h.calls.length,9);assert.equal(h.timers.size,0);
});

test('global concurrency stays at four and queued images scrolled offscreen are not fetched',async()=>{
  const releases=[];
  const h=harness(async()=>new Promise(resolve=>releases.push(resolve)));const images=Array.from({length:20},()=>h.image());h.mount(images);h.show(images);await flush();
  assert.equal(h.calls.length,4);
  for(const img of images.slice(4))img.rect={top:1000,bottom:1100,left:0,right:100};
  releases.forEach(r=>r(response()));await flush();assert.equal(h.calls.length,4);
  images[4].rect={top:0,bottom:100,left:0,right:100};h.show([images[4]]);await flush();assert.equal(h.calls.length,5);
  h.switch();releases.at(-1)(response());await flush();
});

test('switch aborts in-flight work, late response never allocates a blob or paints a different task',async()=>{
  let release;
  const h=harness(async()=>new Promise(r=>release=r));const img=h.image();h.mount([img]);h.show([img]);await flush();
  h.switch();assert.equal(h.calls[0].opts.signal.aborted,true);
  release(response());await flush();assert.equal(img.src,undefined);assert.equal(h.created.length,0);assert.equal(h.observed.size,0);
});

test('node removal and switching revoke every object URL, and reused cards avoid refetch',async()=>{
  const h=harness(async()=>response());const img=h.image();h.mount([img]);h.show([img]);await flush();img.onload();
  const url=img.src;h.mount([img]);await flush();assert.equal(img.src,url);assert.equal(h.calls.length,1);
  img.isConnected=false;h.removed();assert.deepEqual(h.revoked,[url]);assert.equal(img.src,undefined);
  const next=h.image();h.mount([next]);h.show([next]);await flush();h.switch();assert.equal(h.revoked.length,2);
});

test('lightbox reuses a single image element and releases the previous image on each navigation/close',async()=>{
  const h=harness(async()=>response());const img=h.image();
  h.api.load(img,'/api/image?path=first&w=1200','job-a');h.show([img]);await flush();const first=img.src;
  h.api.load(img,'/api/image?path=second&w=1200','job-a');h.show([img]);await flush();
  assert.deepEqual(h.revoked,[first]);assert.match(h.calls[1].url,/second/);
  h.api.release(img);assert.equal(h.revoked.length,2);assert.equal(img.src,undefined);assert.equal(img.dataset.reviewSrc,undefined);
});

test('blob decoding failure displays manual retry and releases corrupt resource without retry storm',async()=>{
  const h=harness(async()=>response());const img=h.image();h.mount([img]);h.show([img]);await flush();img.onerror();
  assert.match(img.alt,/无法解码/);assert.equal(h.revoked.length,1);assert.equal(img.parentElement.children.at(-1).hidden,false);
  await h.advance(30000);assert.equal(h.calls.length,1);
});

test('without IntersectionObserver only visible cards are fetched; scrolling or opening details loads newly visible cards',async()=>{
  const h=harness(async()=>response(),{intersection:false});const images=Array.from({length:917},(_,i)=>h.image(undefined,i<2));h.mount(images);await flush();assert.equal(h.calls.length,2);
  images[2].hidden=false;h.docEvents.toggle();await h.advance(50);assert.equal(h.calls.length,3);
  images[3].hidden=false;h.docEvents.scroll();h.docEvents.scroll();await h.advance(50);assert.equal(h.calls.length,4);
});

test('untrusted or noncache URLs cannot trigger fetch, even via manual retry',async()=>{
  for(const url of ['https://example.invalid/api/image?path=a','/api/image_original?path=a','javascript:bad']) {
    const h=harness(async()=>response());const img=h.image(url);h.mount([img]);await flush();
    click(img.parentElement.children.at(-1));await flush();assert.equal(h.calls.length,0);assert.match(img.alt,/地址不可用/);
  }
});

test('group cards, inspector and the on-demand original-order strip defer source assignment',()=>{
  const block=app.slice(app.indexOf('function renderAiReview('),app.indexOf('function pollAiRerate('));
  assert.doesNotMatch(block,/<img\b[^>]*\s+src=/);
  assert.equal((block.match(/<img\b[^>]*data-review-src=/g)||[]).length,3);
  assert.match(block,/if \(!strip\.hidden\) \{\s*allPhotos\.forEach/);
  assert.match(block,/strip\.hidden = !strip\.hidden/);
  assert.match(block,/orderedAiReviewPhotos\(group\.images/);
  assert.match(app,/ReviewImages\.load\(img, item\.previewUrl/);
  const css=readFileSync(new URL('../static/style.css',import.meta.url),'utf8');
  const reviewCss=readFileSync(new URL('../static/lumesift-ui.css',import.meta.url),'utf8');
  assert.match(css,/\.ai-full-cell img[^}]+object-fit:cover/);
  assert.match(reviewCss,/\.ph \.img\s*\{[^}]+aspect-ratio:\s*3\/2/);
  assert.match(css,/\.lightbox img[^}]+object-fit:\s*contain/s);
});
