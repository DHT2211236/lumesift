import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import vm from 'node:vm';
import test from 'node:test';
const source=readFileSync(new URL('../static/app.js',import.meta.url),'utf8');
for (const choice of ['selected','cancelled','error','browser']) test(`folder picker ${choice} restores the button and only accepts a selected path`,async()=>{
  const nodes=new Map(), seen=[];
  const node=id=>{if(!nodes.has(id)) nodes.set(id,{value:'original',addEventListener(event,fn){this.handler=fn;}});return nodes.get(id);};
  const picker=async()=>{if(choice==='error')throw Error('denied');return choice==='cancelled'?{cancelled:true}:{folder:'/test/photos'};};
  const ctx=vm.createContext({$:node,window:choice==='browser'?{}:{webkit:{messageHandlers:{chooseFolder:{postMessage:picker}}}},
    fetchJSON:async()=>{seen.push('browser');return picker();},persistUiPreferences:()=>seen.push('saved'),requestFolderPeek:p=>seen.push(p),toast:e=>seen.push(e)});
  vm.runInContext(source.slice(source.indexOf('$("browse-btn").addEventListener'),source.indexOf('$("folder-input").addEventListener("keydown"')),ctx);
  await node('browse-btn').handler();
  assert.equal(node('browse-btn').disabled,false);
  assert.equal(node('folder-input').value,['selected','browser'].includes(choice)?'/test/photos':'original');
  assert.equal(seen.includes('saved'),['selected','browser'].includes(choice));
  assert.equal(seen.includes('browser'),choice==='browser');
});
