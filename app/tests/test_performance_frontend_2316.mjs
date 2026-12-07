import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import vm from 'node:vm';
import test from 'node:test';

const source = readFileSync(new URL('../static/statistics.js', import.meta.url), 'utf8');
const functionSource = source.slice(source.indexOf('    async function loadPerformance()'), source.indexOf('    perf.addEventListener("toggle"'));
function harness(fetchJSON) {
  const fields = [{}, {}, {}], perf = {open:true};
  const context = vm.createContext({perf, performance:fields, performanceEpoch:0, active:true, fetchJSON,
    number: value => String(value), set: (nodes, values) => nodes.forEach((node, index) => {node.textContent=values[index];})});
  vm.runInContext(functionSource, context);
  return {context, perf, text:()=>fields.map(node=>node.textContent), load:()=>context.loadPerformance()};
}
test('performance panel fetches bounded process counters only while expanded', async()=>{
  let count=0;
  const h=harness(async url=>{assert.equal(url,'/api/performance');count++;return {images:{peak_rss_bytes:1048576,stages:{source_decode:{count:3,seconds:0.3}}},transfers:{copied_bytes:2097152}};});
  await h.load();
  assert.equal(count,1);
  assert.deepEqual(h.text(),['1 MB','3 次 · 平均 100 ms','2 MB']);
  h.perf.open=false;await h.load();assert.equal(count,1);
});
test('closed statistics panel never updates from a delayed response', async()=>{
  let release;const h=harness(()=>new Promise(resolve=>release=resolve));
  const work=h.load();h.context.active=false;release({images:{},transfers:{}});await work;
  assert.deepEqual(h.text(),[undefined,undefined,undefined]);
});
test('performance failure stays in its own detail rather than hiding task statistics', async()=>{
  const h=harness(async()=>{throw Error('offline');});await h.load();
  assert.deepEqual(h.text(),['未记录','未记录','未记录']);
});
