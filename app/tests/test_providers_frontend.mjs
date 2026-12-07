import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import vm from 'node:vm';
import test from 'node:test';

const source=readFileSync(new URL('../static/providers.js',import.meta.url),'utf8');
const app=readFileSync(new URL('../static/app.js',import.meta.url),'utf8');
const tick=()=>new Promise(resolve=>setImmediate(resolve));
const deferred=()=>{let resolve;const promise=new Promise(r=>resolve=r);return {promise,resolve};};

function harness(handle=async()=>({connections:[]})) {
  const nodes=new Map(), calls=[], confirmations=[], statuses=[];
  class Node {
    constructor(tag='div'){this.tag=tag;this.children=[];this.value='';this.textContent='';this.open=false;this.events={};this.attrs={};this.replacements=0;
      this.dataset={};this.selectors=new Map();this.classList={add(){},toggle(){}};}
    set innerHTML(value){this.markup=value;this.selectors.clear();}
    get value(){return this.tag==='legacy-select'?(this.options[0]?.value || ''):this._value;}
    set value(value){this._value=String(value);}
    setAttribute(k,v){this.attrs[k]=v;}
    append(...items){for(const item of items)if(typeof item==='object')item.parentElement=this;this.children.push(...items);}
    replaceChildren(){this.children=[];this.replacements++;}
    addEventListener(name,fn){this.events[name]=fn;}
    querySelector(selector){
      if(this===panel){
        if(selector==='.pv, .empty')return get('provider-cards').children[0] || null;
        return selector.startsWith('#')?get(selector.slice(1)):null;
      }
      if(!this.selectors.has(selector))this.selectors.set(selector,new Node());
      return this.selectors.get(selector);
    }
    querySelectorAll(selector){return selector.startsWith(':scope') ? [...this.children] : [];}
    get options(){return this.children;}
    get isConnected(){return this===activeForm;}
    contains(){return false;}
    focus(){}
    closest(){return null;}
    insertAdjacentHTML(_position,html){const child=new Node();child.innerHTML=html;this.append(child);}
    remove(){this.parentElement.children=this.parentElement.children.filter(child=>child!==this);}
    reportValidity(){return true;}
  }
  const get=id=>{if(!nodes.has(id))nodes.set(id,new Node());return nodes.get(id);};
  const body=new Node(), panel=get('provider-manager'), dialog=get('dlg');
  get('llm-model-select').tag='legacy-select';
  let activeForm, closeDialog;
  dialog.close=()=>{dialog.open=false;activeForm=null;closeDialog();};
  const context=vm.createContext({document:{body,hidden:false,getElementById:get,createElement:tag=>new Node(tag)},
    window:{},setInterval(){},setTimeout(){},clearTimeout(){},
    URL, toast(){}, $:get, currentEngine:()=> 'tycoon',
    openGlobalDialog(_title,form){
      dialog.open=true;
      dialog.selectors.clear();
      activeForm=form;
      form.parentElement={replaceWith(){}};
      return new Promise(resolve=>{closeDialog=resolve;});
    },
    arkKeyConfigured:false,refreshArkKeyStatus:null,
    setStatus:(...v)=>statuses.push(v),
    confirmDialog:async(...v)=>{confirmations.push(v);return context.confirmResult;},
    fetch:async(url,options)=>{calls.push({url,options});const result=await handle(url,options);
      return {ok:true,json:async()=>result};},
  });
  context.confirmResult=true;
  vm.runInContext(app.slice(app.indexOf('function homeProviderUnavailable('),app.indexOf('function readModeControl(')),context);
  vm.runInContext(source,context);
  const open=()=>get('provider-add').onclick();
  const field=id=>activeForm.querySelector('#provider-'+id);
  const fill=(id,value)=>field(id).value=value;
  const action=marker=>get('provider-cards').children[0].querySelector('[data-ui-act="'+marker+'"]');
  return {context,get,dialog,calls,confirmations,statuses,open,fill,field,action,form:()=>activeForm};
}

test('unchanged polling keeps supplier controls and keyboard focus intact',async()=>{
  const row={id:'a',name:'A',enabled:true,configured:true,model:'vision',models:[]};
  const h=harness(async()=>({connections:[row]}));await tick();
  const cards=h.get('provider-cards'),first=cards.children[0],count=cards.replacements;
  await h.context.window.refreshProviders();
  assert.equal(cards.children[0],first);assert.equal(cards.replacements,count);
});

test('late discovery from a closed editor cannot overwrite a newly opened editor',async()=>{
  const pending=deferred();
  const h=harness(async url=>url.includes('discover')?pending.promise:{connections:[]});await tick();
  h.open();h.fill('url','https://a.invalid/v1');h.fill('key','test-only');
  const old=h.field('discover').onclick();
  h.dialog.close();h.open();
  pending.resolve({models:[{id:'old-model'}]});await old;
  assert.equal(h.field('model').children.length,0);
  assert.doesNotMatch(h.field('message').textContent,/连接成功/);
});

test('double save creates one request and an old save does not close a new editor',async()=>{
  const pending=deferred();
  const h=harness(async(url,options)=>options?.method==='POST'?pending.promise:{connections:[]});await tick();
  h.open();h.fill('name','A');h.fill('url','https://a.invalid/v1');h.fill('key','test-only');h.fill('manual','vision');
  const submit=()=>h.form().onsubmit({preventDefault(){}});
  const old=submit();await submit();
  assert.equal(h.calls.filter(c=>c.options?.method==='POST').length,1);
  h.dialog.close();h.open();
  pending.resolve({connections:[]});await old;
  assert.equal(h.dialog.open,true);assert.ok(!h.dialog.querySelector('[data-ui-act="pe-save"]').disabled);
});

test('supplier deletion waits for the application confirmation dialog',async()=>{
  const row={id:'a',name:'A',enabled:true,configured:true,model:'vision',models:[]};
  const h=harness(async()=>({connections:[row]}));await tick();
  const remove=h.action('prov-del');
  h.context.confirmResult=false;await remove.onclick({currentTarget:remove});
  assert.equal(h.calls.filter(c=>c.options?.method==='DELETE').length,0);
  h.context.confirmResult=true;await remove.onclick({currentTarget:remove});
  assert.equal(h.confirmations.length,2);
  assert.equal(h.calls.filter(c=>c.options?.method==='DELETE').length,1);
});

test('supplier health and cooldown are visible without opening settings',async()=>{
  const rows=[{id:'a',name:'A',enabled:true,configured:true,model:'vision',models:[],blocked:true},
    {id:'b',name:'B',enabled:true,configured:true,model:'vision',models:[],cooldown_seconds:12},
    {id:'c',name:'C',enabled:true,configured:true,model:'vision',models:[],probing:true}];
  const h=harness(async()=>({connections:rows}));await tick();
  const states=h.get('provider-cards').children.map(c=>c.querySelector('[data-status]').textContent);
  assert.deepEqual(states,['失败','等待限流恢复','正在检查接口恢复']);
});

test('explicit retry does not resave configuration or start extra image probes',async()=>{
  const row={id:'a',name:'A',enabled:true,configured:true,model:'vision',models:[],blocked:true};
  const h=harness(async()=>({connections:[row]}));await tick();
  const retry=h.action('prov-retry');
  await retry.onclick({currentTarget:retry});
  const updates=h.calls.filter(c=>c.options?.method==='PATCH');
  assert.equal(updates.length,1);
  assert.deepEqual(JSON.parse(updates[0].options.body),{action:'retry'});
  assert.equal(h.calls.some(c=>c.url.includes('probe')),false);
});

test('setup prompt reflects enabled configuration without triggering API probes',async()=>{
  let rows=[];
  const h=harness(async()=>({connections:rows})); await tick();
  assert.equal(h.get('home-no-api').hidden,false);
  rows=[{id:'a',name:'A',enabled:true,configured:true,model:'vision',models:[]}];
  await h.context.window.refreshProviders();
  assert.equal(h.get('home-no-api').hidden,true);
  rows=[{...rows[0],enabled:false}];
  await h.context.window.refreshProviders();
  assert.equal(h.get('home-no-api').hidden,false);
  assert.ok(h.calls.every(c=>c.url==='/api/providers' && c.options.method==='GET'));
});

test('in-dialog help and advanced sections reset independently on reopen without paid calls',async()=>{
  const h=harness(); await tick(); h.open();
  const first=h.form();
  assert.equal((first.markup.match(/<details class="disc">/g)||[]).length,2);
  assert.doesNotMatch(first.markup,/<details[^>]+\bopen\b/);
  h.dialog.close(); h.open();
  assert.notEqual(h.form(),first);
  assert.equal(h.field('key').value,'');
  assert.equal(h.dialog.open,true);
  assert.ok(h.calls.every(c=>c.url==='/api/providers' && c.options.method==='GET'));
  for (const id of ['name','url','key']) {
    assert.ok(source.includes(`aria-describedby="provider-${id}-error"`));
  }
});
