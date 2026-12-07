import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import test from 'node:test';
import vm from 'node:vm';

const source=readFileSync(new URL('../static/preferences.js',import.meta.url),'utf8');
function harness(storage=new Map(), saved={}) {
  const listeners={}, messages=[], requests=[];
  const controls=[
    {id:'star-mapping',type:'select-one',tagName:'SELECT',value:'123',options:[{value:'123'},{value:'345'}]},
    {id:'original-rating-policy',type:'select-one',tagName:'SELECT',value:'preserve_manual',options:[{value:'preserve_manual'},{value:'use_ai'}]},
    {id:'rated-as-singles',type:'checkbox',checked:true},
    {id:'llm-api-key',type:'password',value:'must-not-save'},
    {id:'llm-base-url',type:'text',value:'must-not-save'},
    {id:'file-check-mode',type:'select-one',tagName:'SELECT',value:'content',options:[{value:'content'},{value:'filename'}]},
  ];
  const ctx=vm.createContext({Date,JSON,Object,Blob,setTimeout,clearTimeout,Event:class{},
    localStorage:{getItem:key=>storage.get(key)||null,setItem:(key,value)=>storage.set(key,value)},
    document:{querySelectorAll:selector=>selector.startsWith('#start-form')?controls:[],
      getElementById:()=>null,addEventListener:(type,fn)=>listeners[type]=fn},
    window:{addEventListener(){}},navigator:{sendBeacon(){}},toast:s=>messages.push(s),
    currentEngine:()=> 'tycoon',selectionValues:()=>Object.fromEntries(controls.slice(0,3).map(x=>[x.id,x.type==='checkbox'?x.checked:x.value])),
    setSelectionValues:values=>controls.forEach(x=>{if(x.id in values) x.type==='checkbox'?x.checked=values[x.id]:x.value=values[x.id];}),
    syncEngineSwitch(){},syncFileTypeUI(){},syncPrescreenStrength(){},selectionRatios(){},aiResultFilter:'all',
    fetchJSON:async(url,options)=>{if(!options)return saved; requests.push(JSON.parse(options.body));return {ok:true};},
  });
  ctx.homeControls = selector => ctx.document.querySelectorAll(selector);
  ctx.$ = id => controls.find(control => control.id === id);
  vm.runInContext(source,ctx);
  return {ctx,controls,listeners,messages,requests,storage};
}

test('preferences survive a new page and do not include API credentials',async()=>{
  const a=harness();
  await a.ctx.restoreUiPreferences();
  Object.assign(a.controls[0],{value:'345'});
  a.controls[1].value='use_ai'; a.controls[2].checked=false;
  a.listeners.change({target:a.controls[0]});
  await vm.runInContext('uiPreferencesSaving',a.ctx);
  const saved=a.requests.at(-1);
  assert.equal(saved.controls['star-mapping'],'345');
  assert.equal(saved.controls['rated-as-singles'],false);
  assert.ok(!JSON.stringify(saved).includes('must-not-save'));
  const b=harness(new Map(),saved);
  await b.ctx.restoreUiPreferences();
  assert.equal(b.controls[0].value,'345');
  assert.equal(b.controls[1].value,'use_ai');
  assert.equal(b.controls[2].checked,false);
});

test('newer browser snapshot wins over an older server response',async()=>{
  const storage=new Map([['pianke.2.3.ui-preferences.v1',JSON.stringify({controls:{'star-mapping':'345'},updated_at:20})]]);
  const h=harness(storage,{controls:{'star-mapping':'123'},updated_at:10});
  await h.ctx.restoreUiPreferences();
  assert.equal(h.controls[0].value,'345');
});

test('preference save failure is visible while browser recovery remains available',async()=>{
  const h=harness(); await h.ctx.restoreUiPreferences();
  h.ctx.fetchJSON=async()=>{throw Error('disk read-only');};
  h.controls[0].value='345'; h.listeners.change({target:h.controls[0]});
  await vm.runInContext('uiPreferencesSaving',h.ctx);
  assert.match(h.messages[0],/设置未保存到本机.*disk read-only/);
  assert.equal(JSON.parse(h.storage.get('pianke.2.3.ui-preferences.v1')).controls['star-mapping'],'345');
});

test('file check defaults to content and both choices round trip through saved preferences',async()=>{
  for(const mode of ['filename','content']) {
    const h=harness();await h.ctx.restoreUiPreferences();
    const control=h.controls.find(el=>el.id==='file-check-mode');
    assert.equal(control.value,'content');
    control.value=mode;h.listeners.change({target:control});
    await vm.runInContext('uiPreferencesSaving',h.ctx);
    const saved=h.requests.at(-1);
    assert.equal(saved.controls['file-check-mode'],mode);
    // A saved engine config must not replace the shared file setting.
    saved.modes.tycoon.file_check_mode=mode==='filename'?'content':'filename';
    const reopened=harness(new Map(),saved);await reopened.ctx.restoreUiPreferences();
    assert.equal(reopened.controls.find(el=>el.id==='file-check-mode').value,mode);
  }
});
