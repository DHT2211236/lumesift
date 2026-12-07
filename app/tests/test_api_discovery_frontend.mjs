import test from "node:test";
import assert from "node:assert/strict";
import vm from "node:vm";
import {readFileSync} from "node:fs";

const source = readFileSync(new URL("../static/app.js",import.meta.url),"utf8");
const helpers = source.slice(source.indexOf("let llmModelsLoaded ="),source.indexOf("function syncLlmProviderEdit("));
const save = source.slice(source.indexOf("async function saveArkKey("),source.indexOf("async function clearArkKey("));
const model = {id:"photo",label:"photo · 支持图片",vision:"supported"};
function setup(fetcher) {
  const nodes=new Map();
  const get=id=>{
    if (!nodes.has(id)) nodes.set(id,{value:"",hidden:false,disabled:false,textContent:"",options:[],
      focus(){},replaceChildren(...items){this.options=items;},appendChild(item){this.options.push(item);}});
    return nodes.get(id);
  };
  get("llm-provider-select").value="auto";
  get("llm-base-url").value="https://example.invalid/v1";
  get("tycoon-key-input").value="test-key";
  const calls=[],timers=new Map();let seq=0;
  const ctx=vm.createContext({$:get,JSON,AbortController,Option:function(text,value){return {text,value};},
    setTimeout:fn=>{timers.set(++seq,fn);return seq;},clearTimeout:id=>timers.delete(id),
    fetch:async(url,opts)=>{calls.push({url,opts});return fetcher(url,opts);},
    localStorage:{setItem(){}},setStatus(){},loadLlmModels:async()=>{},refreshArkKeyStatus:async()=>{}});
  vm.runInContext(helpers+save,ctx);
  return {ctx,get,calls,timers,run:s=>vm.runInContext(s,ctx)};
}
const response=data=>({ok:true,json:async()=>data});
const catalog={ok:true,provider:"custom",base_url:"https://example.invalid/v1",models:[model],model:"photo",manual:false};

test("typing debounces discovery and does not save or issue image probes",async()=>{
  const ui=setup(()=>response(catalog));
  ui.ctx.scheduleLlmDiscovery();ui.ctx.scheduleLlmDiscovery();ui.ctx.scheduleLlmDiscovery();
  assert.equal(ui.timers.size,1);
  await [...ui.timers.values()][0]();
  assert.equal(ui.calls.length,1);assert.equal(ui.calls[0].url,"/api/llm_discover");
  assert.equal(ui.get("llm-discovery-preview").hidden,false);
  assert.match(ui.get("llm-discovery-status").textContent,/1 个模型/);
});

test("save shares the pending discovery rather than sending a second request",async()=>{
  let finish;const pending=new Promise(resolve=>{finish=resolve;});
  const ui=setup((url)=>url==="/api/llm_discover"?pending:response({...catalog,model_count:1}));
  const first=ui.ctx.discoverLlmModels();const saved=ui.ctx.saveArkKey();
  assert.equal(ui.calls.length,1);
  finish(response(catalog));await first;await saved;
  assert.deepEqual(ui.calls.map(c=>c.url),["/api/llm_discover","/api/llm_config"]);
  assert.equal(JSON.parse(ui.calls[1].opts.body).model,"photo");
  assert.equal(ui.get("tycoon-key-input").value,"");
  assert.equal(ui.get("tycoon-key-edit").hidden,true);
});

test("late responses cannot replace a newer endpoint's catalogue",async()=>{
  let finish;const pending=new Promise(resolve=>{finish=resolve;});let n=0;
  const ui=setup(()=>++n===1?pending:response({...catalog,model:"new",models:[{...model,id:"new"}]}));
  const first=ui.ctx.discoverLlmModels();
  ui.get("llm-base-url").value="https://second.invalid/v1";ui.ctx.clearLlmDiscovery();
  await ui.ctx.discoverLlmModels();finish(response(catalog));await first;
  assert.equal(ui.get("llm-discovered-model").value,"new");
});

test("cancelled preview ignores its outstanding response",async()=>{
  let finish;const pending=new Promise(resolve=>{finish=resolve;});
  const ui=setup(()=>pending);const request=ui.ctx.discoverLlmModels();
  ui.get("tycoon-key-edit").hidden=true;ui.ctx.clearLlmDiscovery();finish(response(catalog));await request;
  assert.equal(ui.get("llm-discovery-preview").hidden,true);
  assert.equal(ui.run("llmDiscovery"),null);
});

test("failed discovery preserves inputs, unlocks controls and does not save",async()=>{
  const ui=setup(()=>({ok:false,json:async()=>({error:"认证失败"})}));
  await ui.ctx.saveArkKey();
  assert.equal(ui.get("tycoon-key-input").value,"test-key");
  assert.equal(ui.get("tycoon-key-save").disabled,false);
  assert.match(ui.get("llm-discovery-status").textContent,/认证失败/);
  assert.equal(ui.calls.length,1);
});

test("unknown models require selection and catalog-declared text models can be tested",async()=>{
  const ui=setup(()=>response({...catalog,model:"",models:[{id:"text",vision:"unsupported"},{id:"unknown",vision:"unknown"}]}));
  await ui.ctx.saveArkKey();
  assert.equal(ui.calls.length,1);
  assert.notEqual(ui.get("llm-discovered-model").options[1].disabled,true);
  assert.match(ui.get("llm-discovery-status").textContent,/请选择/);
});

test("catalog-declared text model cannot be saved until an image test succeeds",async()=>{
  const ui=setup(url=>response(url==="/api/llm_discover"
    ?{...catalog,model:"",models:[{id:"deepseek-test",vision:"unsupported"}]}
    :url==="/api/llm_probe"?{ok:true,model:"deepseek-test",model_info:{vision:"supported",image_verified:true,vision_source:"image_json_probe"}}
    :{...catalog,model:"deepseek-test",model_count:1}));
  await ui.ctx.discoverLlmModels();
  ui.get("llm-discovered-model").value="deepseek-test";
  await ui.ctx.saveArkKey();
  assert.equal(ui.calls.length,1);
  assert.match(ui.get("llm-discovery-status").textContent,/先点击测试/);
  await ui.ctx.probeLlmModel();
  assert.equal(ui.run("llmDiscovery.models[0].vision"),"supported");
  assert.equal(ui.run("llmDiscovery.models[0].scoring_status"),"unverified");
  assert.match(ui.get("llm-discovery-status").textContent,/正式评分仍待验证/);
  await ui.ctx.saveArkKey();
  assert.deepEqual(ui.calls.map(c=>c.url),["/api/llm_discover","/api/llm_probe","/api/llm_config"]);
});

test("failed image tests do not unlock catalog-declared text models",async()=>{
  const ui=setup(url=>url==="/api/llm_discover"?response({...catalog,model:"text",models:[{id:"text",vision:"unsupported"}]}):
    {ok:false,json:async()=>({error:"限流"})});
  await ui.ctx.discoverLlmModels();await ui.ctx.probeLlmModel();
  assert.match(ui.get("llm-discovery-status").textContent,/限流/);
  assert.equal(ui.run("llmDiscovery.models[0].vision"),"unsupported");
  await ui.ctx.saveArkKey();
  assert.equal(ui.calls.filter(c=>c.url==="/api/llm_config").length,0);
  assert.equal(ui.get("llm-probe-model").disabled,false);
});

test("cancelled image tests do not restore success messages or replace a new model",async()=>{
  let finish;const pending=new Promise(resolve=>{finish=resolve;});
  const ui=setup(url=>url==="/api/llm_discover"?response(catalog):pending);
  await ui.ctx.discoverLlmModels();
  const request=ui.ctx.probeLlmModel();
  ui.ctx.clearLlmDiscovery();
  ui.get("llm-discovery-status").textContent="新配置待验证";
  finish(response({ok:true,model:"photo",model_info:{vision:"supported",image_verified:true}}));
  await request;
  assert.equal(ui.get("llm-discovery-status").textContent,"新配置待验证");
  assert.equal(ui.run("llmDiscovery"),null);
});

test("manual ID is saved only after the user supplies it",async()=>{
  const ui=setup(url=>response(url==="/api/llm_discover"?{...catalog,manual:true,models:[],model:""}:{...catalog,manual:true,models:[],model:"manual-photo",model_count:0}));
  await ui.ctx.discoverLlmModels();
  assert.equal(ui.get("llm-manual-model-row").hidden,false);
  ui.get("llm-manual-model").value="manual-photo";
  await ui.ctx.saveArkKey();
  assert.equal(JSON.parse(ui.calls[1].opts.body).model,"manual-photo");
});

test("double save clicks issue only one mutation",async()=>{
  let finish;const pending=new Promise(resolve=>{finish=resolve;});
  const ui=setup(url=>url==="/api/llm_discover"?response(catalog):pending);
  await ui.ctx.discoverLlmModels();
  const one=ui.ctx.saveArkKey();const two=ui.ctx.saveArkKey();
  finish(response({...catalog,model_count:1}));await Promise.all([one,two]);
  assert.equal(ui.calls.filter(c=>c.url==="/api/llm_config").length,1);
});
