import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import vm from 'node:vm';

const source = fs.readFileSync(new URL('../static/app.js', import.meta.url), 'utf8');
const start = source.indexOf('async function confirmPrescreenAndContinue()');
const end = source.indexOf('\n$("btn-prescreen-continue")', start + 1);
const functionSource = source.slice(start, end > start ? end : undefined);

async function run(view, switchTask=false) {
  let owner='part-1', entered=0;
  const elements=new Map();
  const element=()=>({classList:{add(){},remove(){}},style:{},innerHTML:'',textContent:''});
  const context={
    document:{body:{dataset:{view},scrollTop:0},documentElement:{scrollTop:0}},
    window:{scrollTo(){}},
    TaskParts:{activeId:()=>owner,isProject:()=>true},
    $:id=>{if(!elements.has(id))elements.set(id,element());return elements.get(id);},
    requestAnimationFrame:fn=>fn(),setStatus(){},sleep:()=>Promise.resolve(),
    fetchJSON:async url=>{
      if(url==='/api/confirm_prescreen')return {async:false};
      if(switchTask)owner='part-2';
      return {finished_groups:0,total_groups:1};
    },
    enterPreview:()=>{entered++;},enterArena:()=>{throw Error('Grouping review must open first');},
    enterDone:()=>{throw Error('Unexpected done screen');},
  };
  vm.runInNewContext(functionSource+'\nthis.execute=confirmPrescreenAndContinue;',context);
  await context.execute();
  return entered;
}

test('zero rejected photos proceeds from processing to grouping review', async()=>assert.equal(await run('processing'),1));
test('manual prescreen confirmation proceeds to grouping review', async()=>assert.equal(await run('prescreen'),1));
test('switching parts during grouping cannot open the previous part review', async()=>assert.equal(await run('processing',true),0));
