import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import vm from 'node:vm';
import test from 'node:test';

const source = readFileSync(new URL('../static/app.js', import.meta.url), 'utf8');
const code = source.slice(source.indexOf('async function fetchJSON('), source.indexOf('function fmtElapsed('));
const response = (data, status = 200) => ({ok:status < 400, status, text:async()=>JSON.stringify(data)});
function harness(fetch, extra = {}) {
  let timer;
  const cleared = [];
  const ctx = vm.createContext({AbortController, fetch,
    setTimeout:fn=>{timer=fn;return 1;}, clearTimeout:id=>cleared.push(id), ...extra});
  vm.runInContext(code, ctx);
  return {ctx, cleared, expire:()=>timer()};
}
const abortedFetch = async (_, opts) => ({ok:true, text:()=>new Promise((resolve, reject)=>{
  const abort = () => {const error=Error('aborted');error.name='AbortError';reject(error);};
  if (opts.signal.aborted) abort();
  else opts.signal.addEventListener('abort', abort, {once:true});
})});

test('timeout covers body reading without blaming a disk or cancelling server work', async()=>{
  const h = harness(abortedFetch);
  const pending = h.ctx.fetchJSON('/api/activate', {timeoutMs:15});
  await new Promise(resolve=>setImmediate(resolve));
  h.expire();
  await assert.rejects(pending, error=>error.code==='REQUEST_TIMEOUT' && error.name==='AbortError'
    && /超时/.test(error.message) && !/磁盘|目录/.test(error.message));
  assert.deepEqual(h.cleared, [1]);
});

test('caller cancellation composes with the deadline and is not reported as timeout', async()=>{
  const caller = new AbortController();
  const h = harness(abortedFetch);
  const pending = h.ctx.fetchJSON('/api/status', {timeoutMs:15, signal:caller.signal});
  await new Promise(resolve=>setImmediate(resolve));
  caller.abort();
  await assert.rejects(pending, error=>error.code==='REQUEST_CANCELLED' && error.name==='AbortError');
  assert.deepEqual(h.cleared, [1]);
});

test('already cancelled caller never becomes an unexplained timeout', async()=>{
  const caller = new AbortController();caller.abort();
  const h = harness(abortedFetch);
  await assert.rejects(h.ctx.fetchJSON('/api/status', {timeoutMs:15, signal:caller.signal}),
    error=>error.code==='REQUEST_CANCELLED');
});

test('network failure is distinct from timeout and explicit directory errors', async()=>{
  const h = harness(async()=>{throw new TypeError('Failed to fetch');});
  await assert.rejects(h.ctx.fetchJSON('/api/activate'), error=>error.code==='SERVICE_UNAVAILABLE'
    && /本地服务/.test(error.message) && !/磁盘|目录/.test(error.message));
  h.ctx.fetch = async()=>response({error:'源目录当前不可访问',code:'DIRECTORY_UNAVAILABLE'},409);
  await assert.rejects(h.ctx.fetchJSON('/api/activate'), error=>error.code==='DIRECTORY_UNAVAILABLE'
    && error.status===409 && error.message==='源目录当前不可访问');
});

test('busy, superseded and HTTP failures keep structured diagnostics', async()=>{
  for (const [status, code] of [[409,'SWITCH_SUPERSEDED'],[503,'TASK_BUSY'],[409,'TASK_MISMATCH']]) {
    const h = harness(async()=>response({error:'backend detail',code},status));
    await assert.rejects(h.ctx.fetchJSON('/api/activate'), error=>error.code===code
      && error.status===status && error.data.code===code && error.message==='backend detail');
  }
  const h = harness(async()=>({ok:false,status:503,text:async()=>'<html>Unavailable</html>'}));
  await assert.rejects(h.ctx.fetchJSON('/api/status'), error=>error.code==='SERVICE_UNAVAILABLE'
    && /HTTP 503/.test(error.message) && !error.message.includes('<html>'));
});

test('explicit task ownership is never replaced by the current UI task', async()=>{
  const sent=[];
  const h = harness(async(_, opts)=>{sent.push(opts);return response({ok:true});},
    {TaskParts:{activeId:()=> 'new-task'}});
  await h.ctx.fetchJSON('/api/ai_review/scores/accept', {method:'POST',headers:{'X-Task-ID':'old-task'},body:'{}'});
  await h.ctx.fetchJSON('/api/ai_review/scores/accept', {method:'POST',headers:{'x-task-id':'captured-task'},body:'{}'});
  await h.ctx.fetchJSON('/api/ai_review/scores/accept', {method:'POST',body:'{}'});
  assert.equal(sent[0].headers['X-Task-ID'],'old-task');
  assert.equal(sent[1].headers['x-task-id'],'captured-task');
  assert.equal(sent[1].headers['X-Task-ID'],undefined);
  assert.equal(sent[2].headers['X-Task-ID'],'new-task');
});

test('successful requests remove forwarded abort listener and deadline', async()=>{
  const removed=[];
  const signal={aborted:false,addEventListener(){},removeEventListener:(...args)=>removed.push(args)};
  const h = harness(async()=>response({ok:true}));
  assert.equal((await h.ctx.fetchJSON('/api/status',{timeoutMs:15,signal})).ok,true);
  assert.equal(removed.length,1);
  assert.equal(removed[0][0],'abort');
  assert.deepEqual(h.cleared,[1]);
});
