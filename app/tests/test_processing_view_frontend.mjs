import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';
const context = vm.createContext({});
vm.runInContext(fs.readFileSync(new URL('../static/processing-view.js', import.meta.url), 'utf8'), context);
const view = context.ProcessingView;

function previewFixture() {
  const timers = new Map(), requests = [], classes = new Set(); let sequence = 0;
  const ctx = vm.createContext({setTimeout(fn, delay) { timers.set(++sequence, {fn, delay}); return sequence; }, clearTimeout(id) { timers.delete(id); }});
  vm.runInContext(fs.readFileSync(new URL('../static/processing-view.js', import.meta.url), 'utf8'), ctx);
  const img = {dataset:{}, hidden:true, removeAttribute() {}, set src(value) { requests.push(value); }};
  const button = {classList:{add(value) { classes.add(value); }, remove(value) { classes.delete(value); }}};
  const preview = new ctx.ProcessingView.PreviewImage(img, button);
  return {preview, img, button, classes, requests, timers, tick() { const [id, timer] = timers.entries().next().value; timers.delete(id); timer.fn(); return timer.delay; }};
}

test('same preview URL recovers after a failed cached-image response without flashing', () => {
  const f = previewFixture(); f.preview.title = 'source EXIF';
  f.preview.update('/api/image?path=a&w=384'); f.img.onerror();
  assert.equal(f.classes.has('unavailable'), false);
  assert.match(f.button.title, /正在重试/);
  f.preview.update('/api/image?path=a&w=384');
  assert.equal(f.requests.length, 1);
  assert.equal(f.tick(), 500);
  assert.equal(f.img.hidden, true);
  assert.match(f.requests[1], /preview_retry=1/);
  f.img.onload();
  assert.equal(f.img.hidden, false);
  assert.equal(f.classes.has('unavailable'), false);
  assert.equal(f.button.title, 'source EXIF');
  f.preview.update('/api/image?path=a&w=384');
  assert.equal(f.requests.length, 2);
});

test('preview retries stop at four and only a reconnect restarts failed previews', () => {
  const f = previewFixture(); f.preview.update('/thumb');
  for (const delay of [500, 1500, 4000, 10000]) { f.img.onerror(); assert.equal(f.tick(), delay); }
  f.img.onerror();
  assert.equal(f.timers.size, 0); assert.equal(f.requests.length, 5);
  assert.equal(f.classes.has('unavailable'), true);
  f.preview.update('/thumb'); assert.equal(f.requests.length, 5);
  const stale = f.img.onload;
  f.preview.reconnect(); assert.equal(f.requests.length, 6);
  stale(); assert.equal(f.img.hidden, true);
  f.img.onload(); f.preview.reconnect(); assert.equal(f.requests.length, 6);
});

test('source changes and disposal cancel pending image work and ignore stale callbacks', () => {
  const f = previewFixture(); f.preview.update('/old');
  const staleError = f.img.onerror, staleLoad = f.img.onload;
  f.img.onerror(); f.preview.update('/new');
  assert.equal(f.timers.size, 0); staleError(); staleLoad();
  assert.equal(f.img.hidden, true); assert.equal(f.classes.has('unavailable'), false);
  f.img.onerror(); const pending = f.timers.values().next().value.fn;
  f.preview.dispose(); pending();
  assert.equal(f.timers.size, 0); assert.equal(f.requests.length, 2);
  f.preview.reconnect(); f.preview.update('/third'); assert.equal(f.requests.length, 2);
});

test('failure titles distinguish storage, disconnection and manual pause', () => {
  assert.equal(view.statusTitle({}, {failed:true, paused:true, halt_reason:'storage'}), '存储空间不足，进度已保存');
  assert.equal(view.statusTitle({}, {failed:true, paused:true, halt_reason:'source'}), '文件读取中断，进度已保存');
  assert.equal(view.statusTitle({}, {failed:true, paused:true}), '处理已中断，进度已保存');
  assert.equal(view.statusTitle({}, {paused:true}), '任务已暂停，进度已保存');
  assert.equal(view.statusTitle({}, {stage:'queued', paused:true}), '排队中，等待电脑资源');
});

test('a failed final local measurement shows interruption instead of a completed task percentage', () => {
  const nodes = new Map();
  const node = id => {
    if (!nodes.has(id)) nodes.set(id, {textContent:'',style:{},children:[],classList:{toggle(){}},append(){}});
    return nodes.get(id);
  };
  const ctx = vm.createContext({document:{body:{dataset:{}},getElementById:id=>id==='proc-follow'?null:node(id),querySelectorAll:()=>[]},performance:{now:()=>0}});
  vm.runInContext(fs.readFileSync(new URL('../static/processing-view.js', import.meta.url), 'utf8'), ctx);
  ctx.ProcessingView.update({job_id:'fifth',label:'任务出错',display_progress:{stage:'grouping',
    failed:true,paused:true,label:'本地特征与技术测量',done:19,total:19,unit:'张',part_index:5,part_count:5}});
  assert.equal(node('progress-pct').textContent, '已中断');
  assert.match(node('progress-label').textContent, /处理中断.*本地特征与技术测量/);
  assert.match(node('progress-count').textContent, /19.*19/);
});

test('source EXIF has one aperture prefix and never invents original dimensions', () => {
  const info = view.metadata({aperture:'f/4.5', width:6000, height:4000, datetime:'2026-09-26T12:30:50'});
  assert.equal(info.lines[1], 'f/4.5');
  assert.ok(info.tooltip.includes('6000 × 4000'));
  assert.ok(view.metadata({}).tooltip.includes('原图尺寸：未记录'));
  assert.equal(view.metadata({aperture:4}).lines[1], 'f/4');
});

test('group recommendations keep showing actual progress while API scoring runs', () => {
  const cells = Array.from({length:5}, () => {
    const bar = {style:{}};
    return {classList:{toggle(){}}, dataset:{}, lastElementChild:{}, querySelector:()=>bar};
  });
  const nodes = new Map([['stages', {firstChild:cells[0], children:cells}]]);
  const node = id => {
    if (!nodes.has(id)) nodes.set(id, {style:{}, children:[], classList:{toggle(){}}, append(){}});
    return nodes.get(id);
  };
  const ctx = vm.createContext({document:{body:{dataset:{}}, getElementById:id=>id==='proc-follow'?null:node(id), querySelectorAll:()=>[]}, performance:{now:()=>0}});
  vm.runInContext(fs.readFileSync(new URL('../static/processing-view.js', import.meta.url), 'utf8'), ctx);
  const job = {job_id:'parallel', engine:'tycoon', ai_stage:'scoring', ai_done:1, ai_total:4,
    display_progress:{stage:'scoring', done:1, total:4}, local_grouping_progress:{phase:'picking', done:2, total:5, group_count:3}};
  for (const [stage, unit] of [['preparation', '组'], ['scan', '张']]) {
    ctx.ProcessingView.update({...job, display_progress:{stage, done:94, total:100, unit}});
    assert.equal(cells[0].lastElementChild.textContent, `94 / 100 ${stage === 'preparation' ? '个候选文件组' : unit}`);
    assert.equal(cells[0].querySelector('i').style.width, '94%');
  }
  ctx.ProcessingView.update(job);
  assert.equal(cells[3].lastElementChild.textContent, '2 / 5 组');
  assert.equal(cells[3].dataset.state, 'active');
  assert.equal(cells[4].dataset.state, 'active');
  ctx.ProcessingView.update({...job, local_grouping_progress:{phase:'completed', done:5, total:5, group_count:3}});
  assert.equal(cells[3].lastElementChild.textContent, '已完成 · 5 / 5 组');
  assert.equal(cells[3].dataset.state, 'done');
});
test('100k and million-photo windows stay bounded and can reach the last photo', () => {
  for (const count of [1, 97, 10000, 100000, 1000000]) {
    for (const width of [320, 600, 1000, 1500, 2400]) {
      const first = view.windowRange(count,width,600,0);
      assert.ok(first.end-first.start <= 7 * first.columns);
      assert.ok(first.height <= 8000000);
      const last = view.windowRange(count,width,600,Math.max(0,first.height-600));
      assert.equal(last.end,count);
      assert.ok(last.end-last.start <= 7 * last.columns);
    }
  }
});

test('variable row heights preserve offsets, resize and million-photo tail access', () => {
  const layout = new view.RowLayout(200000);
  assert.equal(layout.offset(3), 840);
  layout.measure(1, 1080);
  assert.equal(layout.offset(2), 1360);
  assert.equal(layout.rowAt(1359), 1);
  assert.equal(layout.rowAt(1360), 2);
  assert.equal(layout.measure(1, 1080), false);
  layout.measure(1, 400);
  assert.equal(layout.offset(2), 680);
  layout.measure(0, 140);
  assert.equal(layout.offset(2), 540);
  assert.equal(layout.rowAt(139), 0);
  assert.equal(layout.rowAt(140), 1);
  layout.measure(199999, 3000);
  const first=view.windowRange(1000000,1000,600,0,layout);
  const last=view.windowRange(1000000,1000,600,first.height-600,layout);
  assert.equal(last.end,1000000);
  assert.ok(last.end-last.start<=30);
  assert.ok(layout.sums.size<50);
  layout.resize(3);
  assert.equal(layout.offset(3),820);
  assert.equal(layout.heights.size,2);
  layout.resize(200000);
  assert.equal(layout.offset(3),820);
});

test('preparation labels and task mode use saved job values; cache does not claim content verification',()=>{
  const nodes=new Map();
  const node=id=>{if(!nodes.has(id))nodes.set(id,{textContent:'',style:{},children:[],classList:{toggle(){}},append(){}});return nodes.get(id);};
  const ctx=vm.createContext({document:{body:{dataset:{}},getElementById:id=>id==='proc-follow'?null:node(id),querySelectorAll:()=>[]},performance:{now:()=>0}});
  vm.runInContext(fs.readFileSync(new URL('../static/processing-view.js',import.meta.url),'utf8'),ctx);
  for(const [fields,phase,label] of [
    [{file_check_mode:'filename',selection_config:{file_check_mode:'content'}},'文件名配对','文件名检查'],
    [{file_check_mode:'content',selection_config:{file_check_mode:'filename'}},'配对内容核验','内容检查'],
    [{selection_config:{file_check_mode:'filename'}},'文件名配对','文件名检查'],
    [{},'配对内容核验','内容检查'],
  ]) {
    const job={job_id:'fixture',...fields,display_progress:{stage:'preparation',label:'照片准备',done:1,total:2}};
    ctx.ProcessingView.update(job);
    assert.equal(node('proc-title').textContent,phase);
    assert.equal(node('progress-label').textContent,phase);
    assert.match(node('proc-file-check-mode').textContent,new RegExp(label));
    ctx.ProcessingView.update({...job,display_progress:{stage:'cache',label:'照片缓存',done:2,total:2}});
    assert.equal(node('proc-title').textContent,'照片缓存');
    assert.doesNotMatch(node('progress-label').textContent,/内容.*核验|核验.*完成/);
    assert.match(node('proc-file-check-mode').textContent,new RegExp(label));
  }
});
