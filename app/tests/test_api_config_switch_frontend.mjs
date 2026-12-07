import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import vm from "node:vm";
import test from "node:test";

const source = readFileSync(new URL("../static/app.js", import.meta.url), "utf8");
const memory = source.slice(source.indexOf("function llmModelStorageKey("), source.indexOf("function llmDraft("));
const load = source.slice(source.indexOf("async function loadLlmModels("), source.indexOf('const llmSelect ='));
const handoff = source.slice(source.indexOf("async function continueWithCurrentApi("), source.indexOf("function addManualDecisionModel("));

function picker() {
  const store = new Map(), hint = {classList:{add(){},remove(){}}};
  const select = {options:[], value:"", set innerHTML(value){this.options=[];this.value="";},
    appendChild(group){this.options.push(...group.options);this.value ||= this.options[0]?.value || "";}};
  const context = vm.createContext({llmProviderState:{provider:"custom"}, llmModelLoadEpoch:0, llmModelsLoaded:false,
    $:id=>id==="llm-model-select"?select:hint,
    localStorage:{getItem:key=>store.get(key),setItem:(key,value)=>store.set(key,value)},
    document:{createElement:()=>({options:[],appendChild(item){this.options.push(item);}})},
    llmPrivacyHint:()=>"",refreshHomeEstimates(){}});
  vm.runInContext(memory + load, context);
  const catalog = (url, model, extra={}) => ({provider:"custom",base_url:url,model,
    models:[{id:"old",label:"old"},{id:"new",label:"new"}],...extra});
  return {context,store,select,catalog};
}

test("custom endpoints keep separate selections and ignore legacy shared memory", async()=>{
  const {context,store,select,catalog}=picker();
  const a=catalog("https://a.invalid/v1","old"), b=catalog("https://b.invalid/v1","new");
  store.set("pic_selecter.llm_model.custom","old");
  store.set(context.llmModelStorageKey(a),"old");
  await context.loadLlmModels(false,b);
  assert.equal(select.value,"new");
  assert.notEqual(context.llmModelStorageKey(a),context.llmModelStorageKey(b));
  assert.equal(context.llmModelStorageKey(a),context.llmModelStorageKey({...a,base_url:a.base_url+"/"}));
  await context.loadLlmModels(false,a);
  assert.equal(select.value,"old");
});

test("an explicit save synchronizes the formal picker despite an older remembered model",async()=>{
  const {context,store,select,catalog}=picker();
  const config=catalog("https://a.invalid/v1","new",{preferred_model:"new"});
  store.set(context.llmModelStorageKey(config),"old");
  await context.loadLlmModels(false,config);
  assert.equal(select.value,"new");
});

function switcher(fetcher) {
  const calls=[], waits=[];
  const context=vm.createContext({fetchJSON:async(url,options)=>{
    const data=options?.body?JSON.parse(options.body):null;
    calls.push([url,data]);return fetcher(url,data);
  },setTimeout:fn=>{fn();}});
  vm.runInContext(handoff,context);
  const job={job_id:"old-job",status:"paused"};
  const config={base_url:"https://new.invalid/v1",model:"new",revision:"revision-new"};
  return {context,calls,waits,run:(j=job)=>context.continueWithCurrentApi(j,config,10,text=>waits.push(text))};
}

test("switch waits for the old worker and sends a complete current-config reference",async()=>{
  let polls=0;
  const ui=switcher(url=>url==="/api/job_decision"?{ok:true}:
    url.startsWith("/api/resume_info")?{worker_active:++polls===1}:{job_id:"old-job"});
  const result=await ui.run();
  assert.equal(result.job_id,"old-job");
  assert.deepEqual(ui.calls.map(([url])=>url),["/api/job_decision","/api/resume_info?job_id=old-job",
    "/api/resume_info?job_id=old-job","/api/resume"]);
  assert.deepEqual(ui.calls.at(-1)[1],{job_id:"old-job",model:"new",config_source:"current",
    config_revision:"revision-new",rate_limit_retries:10});
  assert.equal(ui.waits.length,1);
  assert.ok(!JSON.stringify(ui.calls).includes("api_key"));
});

test("supplement restarts only after its saved review adopts the new configuration",async()=>{
  const ui=switcher(url=>url==="/api/job_decision"?{ok:true,supplement:true}:
    url.startsWith("/api/resume_info")?{worker_active:false}:
    url==="/api/resume"?{job_id:"old-job",restored:true}:{ok:true});
  await ui.run();
  assert.equal(ui.calls.at(-1)[0],"/api/ai_review/rerate");
  assert.deepEqual(ui.calls.at(-1)[1],{job_id:"old-job"});
});

test("historical tasks resume without trying to stop a nonexistent worker",async()=>{
  const ui=switcher(url=>url.startsWith("/api/resume_info")?{worker_active:false}:{job_id:"old-job"});
  await ui.run({job_id:"old-job",status:"interrupted"});
  assert.equal(ui.calls[0][0],"/api/resume_info?job_id=old-job");
});

test("a stale revision fails visibly and never retries with original settings",async()=>{
  const ui=switcher(url=>{
    if(url==="/api/resume") throw new Error("API 配置已变化");
    return {worker_active:false};
  });
  await assert.rejects(ui.run(),/配置已变化/);
  assert.equal(ui.calls.filter(([url])=>url==="/api/resume").length,1);
  assert.equal(ui.calls.at(-1)[1].config_source,"current");
});

test("failure to stop never starts another worker",async()=>{
  const ui=switcher(()=>{throw new Error("保存失败");});
  await assert.rejects(ui.run(),/保存失败/);
  assert.equal(ui.calls.length,1);
});

test("a still-active old request times out without duplicate resume",async()=>{
  const ui=switcher(url=>url==="/api/job_decision"?{ok:true}:{worker_active:true});
  await assert.rejects(ui.run(),/旧请求仍在收尾.*断点已保留/);
  assert.equal(ui.calls.filter(([url])=>url==="/api/resume").length,0);
});

test("model permission errors are distinguished from invalid credentials",()=>{
  const fn=source.slice(source.indexOf("function modelFailureText("),source.indexOf("function retryWaitText("));
  const context=vm.createContext({});
  vm.runInContext(fn,context);
  assert.match(context.modelFailureText({pause_reason:"401 invalid api key"}),/认证失败/);
  assert.match(context.modelFailureText({pause_reason:"403 permission denied"}),/拒绝访问/);
  assert.match(context.modelFailureText({pause_reason:"model_not_found"}),/模型不存在/);
});

