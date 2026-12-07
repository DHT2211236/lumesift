import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import vm from 'node:vm';
import test from 'node:test';
const source=readFileSync(new URL('../static/statistics.js',import.meta.url),'utf8');
for (const mode of ['saved','cancelled','failed','browser']) test(`statistics export ${mode}`,async()=>{
  const button={},status={},calls=[];
  const ctx=vm.createContext({
    dialog:{querySelector:s=>s==='[data-export]'?button:status},report:{task:'test'},json:JSON.stringify,
    choices:{},exporting:false,URLSearchParams,fetchJSON:async url=>{assert.match(url,/export=1/);return {task:'test'};},
    window:mode==='browser'?{}:{webkit:{messageHandlers:{saveStatistics:{postMessage:async body=>{
      assert.equal(JSON.parse(body.content).task,'test'); calls.push('native');
      if(mode==='failed')throw Error('disk full'); return {cancelled:mode==='cancelled'};
    }}}}},
    URL:{createObjectURL:()=>{calls.push('blob');return 'blob:test';},revokeObjectURL:()=>{}},
    Blob:class{},el:()=>({click:()=>calls.push('download')}),setTimeout:fn=>fn(),
  });
  vm.runInContext(source.slice(source.indexOf('  dialog.querySelector("[data-export]").onclick'),source.lastIndexOf('})();')),ctx);
  await button.onclick();
  assert.equal(button.disabled,false);
  assert.equal(ctx.exporting,false);
  if(mode==='browser')assert.deepEqual(calls,['blob','download']);
  else {assert.deepEqual(calls,['native']);assert.match(status.textContent,mode==='saved'?/已保存/:mode==='cancelled'?/已取消/:/disk full/);}
});
