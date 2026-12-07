import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';

function harness(bridge){
  const elements=new Map();
  const el=id=>{if(!elements.has(id))elements.set(id,{addEventListener(event,fn){this[event]=fn;}});return elements.get(id);};
  const requests=[];
  const context=vm.createContext({document:{getElementById:el},window:{webkit:{messageHandlers:{dataDirectory:bridge}}},
    fetchJSON:async(url,options)=>{requests.push({url,options});return {data_root:'/browser/data'};}});
  vm.runInContext(fs.readFileSync(new URL('../static/data-directory.js',import.meta.url),'utf8'),context);
  return {el,requests};
}

test('directory buttons use native operations and expose the active data path',async()=>{
  const actions=[];
  const {el,requests}=harness({postMessage:async({action})=>{actions.push(action);return {path:'/moved/var'};}});
  await el('data-directory-choose').click();await el('data-directory-reveal').click();
  assert.deepEqual(actions,['info','choose','reveal']);
  assert.equal(el('data-directory-path').textContent,'/moved/var');
  assert.equal(requests.length,0);
});

test('browser-only mode explains how to use the installed app',async()=>{
  const {el,requests}=harness();
  await new Promise(resolve=>setImmediate(resolve));
  assert.equal(el('data-directory-path').textContent,'/browser/data');
  assert.equal(requests[0].options.timeoutMs,5000);
  assert.equal(el('data-directory-reveal').disabled,true);
  await el('data-directory-choose').click();
  assert.match(el('data-directory-help').textContent,/安装版/);
});

test('native errors keep the current directory visible and offer retry',async()=>{
  const {el}=harness({postMessage:async()=>{throw Error('bridge unavailable');}});
  await el('data-directory-choose').click();
  assert.match(el('data-directory-help').textContent,/保持不变.*重试/);
});
