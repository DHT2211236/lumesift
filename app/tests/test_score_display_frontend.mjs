import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import vm from "node:vm";
import test from "node:test";

const source = readFileSync(new URL("../static/app.js", import.meta.url), "utf8");
const displayHelpers = source.slice(source.indexOf("function _validStars("), source.indexOf("const SCORE_DIM_LABELS ="));

test("accepted level decisions and completed archives are never shown as pending",()=>{
  const ctx=vm.createContext({Number,ordinalValid:()=>true});
  vm.runInContext(source.slice(source.indexOf("function aiReviewPhotoState("),source.indexOf("function renderAiReview(")),ctx);
  for (const level of [0,1,2,3]) {
    const im={archive_level:level,path:"photo.jpg",score:{}};
    assert.equal(ctx.aiReviewPhotoState({},im).kind,level ? "winner" : "loser");
    assert.equal(ctx.aiReviewPhotoState({applied:true},im).label,"已归档");
  }
  assert.equal(ctx.aiReviewPhotoState({images:[],finished:true},{path:"legacy.jpg",archive_level:null,score:{}}).label,"待确认");
});

test("AI acceptance reflects saved per-photo decisions even before the group is finalized",()=>{
  const ctx=vm.createContext({Number,ordinalValid:()=>true});
  vm.runInContext(source.slice(source.indexOf("function aiReviewPhotoState("),source.indexOf("function renderAiReview(")),ctx);
  const group={ai_picked:true,finished:false,review_status:"pending"};
  const photo={path:"photo.jpg",score:{},score_accepted:true,rating_decision:{version:2}};
  assert.equal(ctx.aiReviewPhotoState(group,photo).label,"已接受评级");
  assert.equal(ctx.aiReviewPhotoState(group,{...photo,score_accepted:false}).label,"待接受评级");
  assert.equal(ctx.aiReviewPhotoState(group,{...photo,rating_write:{status:"written",version:1}}).label,"已接受评级");
  assert.equal(ctx.aiReviewPhotoState(group,{...photo,rating_write:{status:"written",version:2}}).label,"已写星");
  assert.equal(ctx.aiReviewPhotoState(group,{...photo,applied:true}).label,"已归档");
  assert.equal(ctx.aiReviewPhotoState({...group,ai_picked:false},photo).label,"待擂台裁决");
});

function domContext() {
  const nodes = new Map();
  function element() {
    const classes = new Set();
    const buttons = new Map();
    return {dataset:{},style:{},children:[],innerHTML:"",textContent:"",scrollTop:0,scrollHeight:0,clientHeight:0,
      classList:{contains:c=>classes.has(c),add:c=>classes.add(c),remove:c=>classes.delete(c),toggle(c){
        if (classes.has(c)) {classes.delete(c);return false;} classes.add(c);return true;
      }},
      appendChild(child){child.parent=this;this.children.push(child);},
      append(...children){children.forEach(child=>this.appendChild(child));},
      addEventListener(_,fn){this.handler=fn;},
      get firstElementChild(){return this.children[0];},
      replaceWith(child){const parent=this.parent;parent.children[parent.children.indexOf(this)]=child;child.parent=parent;},
      remove(){if(this.parent)this.parent.children.splice(this.parent.children.indexOf(this),1);},
      querySelector(selector){
        if (!this.innerHTML.includes(selector.slice(1))) return null;
        if (!buttons.has(selector)) buttons.set(selector,{addEventListener(_,fn){this.handler=fn;},
          click(){this.handler?.({stopPropagation(){}});},setAttribute(){},textContent:""});
        return buttons.get(selector);
      },getBoundingClientRect(){return {height:this.children.length*40,top:0,bottom:40};}};
  }
  const node = id => {if(!nodes.has(id))nodes.set(id,element());return nodes.get(id);};
  const details = [];
  const ctx = vm.createContext({Array,Map,Set,Number,JSON,$:node,
    document:{getElementById:node,createElement:element},TERMINAL_MAX:80,
    escapeHtml:s=>String(s??""),openScoreDetail:(d,n)=>details.push([d,n])});
  vm.runInContext(displayHelpers+
    source.slice(source.indexOf("function resetScoreCards("),source.indexOf("function fmtExif("))+
    source.slice(source.indexOf("function pushAiLine("),source.indexOf("function pushTerminalLine(")),ctx);
  return {ctx,node,details};
}

test("processing text logs reuse rows, keep full reasons and show actual request metadata",()=>{
  const {ctx,node,details}=domContext();ctx.ProcessingView={};
  const reason="完整理由，不应截断。".repeat(100);
  const ev={ai_stage:"scoring",path:"/a.jpg",name:"a.jpg",ai:{total_score:80,reason,model:"test-model",
    image_side:384,request_meta:[{elapsed_seconds:2.34,usage:{total_tokens:456}}]}};
  ctx.pushAiLine(ev);
  const track=node("proc-terminal-track"),row=track.children[0];
  assert.equal(row._detail.textContent,reason);
  assert.match(row._summary.textContent,/384px.*2\.3秒.*456 Token/);
  ctx.pushAiLine({...ev,ai:{...ev.ai,total_score:81}});
  assert.equal(track.children[0],row);
  row.children[2].children[2].handler();
  assert.equal(details[0][0].total_score,81);
  for(let i=0;i<100;i++)ctx.pushAiLine({...ev,path:`/${i}.jpg`});
  assert.equal(track.children.length,80);
  assert.equal(new Set(track.children.map(r=>r.dataset.scoreKey)).size,80);
  const term=node("proc-terminal");term.dataset.reviewing="true";track.scrollTop=51;
  ctx.pushAiLine({...ev,path:"/next.jpg"});
  assert.equal(track.scrollTop,51);
  assert.equal(node("proc-new-results").dataset.count,"1");
});

test("score labels show numbers without review or failure tags",()=>{
  const {ctx} = domContext();
  for (const [score,expected] of [
    [{score_status:"needs_review",provisional_score:83.2},"83.2 分"],
    [{score_status:"scored",total_score:83.2,primary:"landscape"},"83.2 分"],
    [{score_status:"scored",total_score:83.2,primary:"portrait",secondary:"architecture"},"83.2 分"],
    [{score_status:"disputed",provisional_score:83.2},"83.2 分"],
    [{score_status:"unresolved"},"未评分"],
    [{score_status:"failed"},"未评分"],
    [{score_status:"failed",error_kind:"content_rejected"},"未评分 · 审核拒绝"],
    [{score_status:"failed",grouping_pending:true},"未评分 · 分组待处理"],
    [{provisional_score:0},"0.0 分"],
    [{total_score:0},"0.0 分"],
    [{provisional_score:NaN},"识别中"],
    [{provisional_score:101},"识别中"],
    [{score_status:"analyzing",dimension_progress:{completed:9,phase:"observe"}},"分析 9/12 维"],
    [{dimension_active:true,provisional_score:66.5,dimension_progress:{completed:3,phase:"review"}},"66.5 分"],
  ]) assert.equal(ctx.scoreDisplay(score),expected);
});

test("partial dimension progress updates one row and exposes saved analysis details",()=>{
  const {ctx,node,details}=domContext();
  const send=completed=>ctx.pushAiLine({ai_stage:"scoring",path:"/partial.jpg",name:"partial.jpg",ai:{
    score_status:"analyzing",dimension_active:true,dimension_progress:{completed,phase:"observe"},
    partial_observations:{D1:{dimensions:[{id:"D1"}]}},reason:"D1分析已保存"}});
  send(1);send(9);
  const rows=node("proc-terminal-track").children;
  assert.equal(rows.length,1);assert.match(rows[0].innerHTML,/分析 9\/12 维/);
  rows[0].querySelector(".tt-ai-detail").click();
  assert.equal(details[0][0].dimension_progress.completed,9);
});

test("rejected grouping events never show a fabricated zero batch or zero groups",()=>{
  const {ctx,node}=domContext();
  ctx.pushAiLine({ai_stage:"grouping",path:"/a.jpg",ai:{grouping_pending:true,error_kind:"content_rejected"}});
  ctx.pushAiLine({ai_stage:"grouping",ai:{batch:129,total_batches:130,group_status:"content_rejected"}});
  const html=node("proc-terminal-track").children.map(row=>row.innerHTML).join("");
  assert.match(html,/分组待处理 · 未评分/);
  assert.match(html,/129 \/ 130 批.*审核拒绝，留待人工处理/);
  assert.doesNotMatch(html,/第 0 \/ 0|本批发现/);
});

test("detail renders per-check reasons, evidence, limits and avoids invented partial scores",()=>{
  const {ctx,node}=domContext();
  const body={appendChild(dialog){this.dialog=dialog;}};
  const create=ctx.document.createElement;
  ctx.document.createElement=()=>Object.assign(create(),{showModal(){},addEventListener(){}});
  ctx.document.body=body;
  vm.runInContext(source.slice(source.indexOf("const SCORE_DIM_LABELS ="),source.indexOf("// AI 三阶段")),ctx);
  ctx.openScoreDetail({score_status:"analyzing",dimension_progress:{completed:1,phase:"observe"},partial_observations:{D1:{
    observations:[{id:"O1",description:"中央红衣比灰墙明亮"}],dimensions:[{id:"D1",
      Q1:{state:"y",reason:"形成明确的观看中心",evidence_ids:["O1"],limitation:null},
      Q2:{state:"p",reason:"明暗仅部分支持层级",evidence_ids:["O1"],limitation:"右上还有亮点"},
      R:{state:"n",reason:"未形成突出的转移关系",evidence_ids:[],limitation:null}}]}}},"sample.jpg");
  assert.match(body.dialog.innerHTML,/形成明确的观看中心/);
  assert.match(body.dialog.innerHTML,/中央红衣比灰墙明亮/);
  assert.match(body.dialog.innerHTML,/限制：右上还有亮点/);
  assert.match(body.dialog.innerHTML,/已观察/);
  assert.doesNotMatch(body.dialog.innerHTML,/0\/10/);
});

test("B2 log uses Chinese and details keep English under its own disclosure",()=>{
  const {ctx,node}=domContext();
  const score={experiment_id:"bilingual_reason",scoring_protocol:"ordinal-experiment-v1:bilingual_reason",
    score_status:"scored",evaluation_id:"b2",stars:2,reason:"Original English",reason_zh:"中文理由",
    confidence:.7,ordinal_result:{prediction:1,reason:"Original English",confidence:.7,reason_zh:"中文理由"}};
  ctx.pushAiLine({ai_stage:"scoring",path:"/b2.jpg",ai:score});
  const row=node("proc-terminal-track").children[0].innerHTML;
  assert.match(row,/中文理由/);
  assert.doesNotMatch(row,/Original English/);
  const body={appendChild(dialog){this.dialog=dialog;}};
  const create=ctx.document.createElement;
  ctx.document.createElement=()=>Object.assign(create(),{showModal(){},addEventListener(){}});
  ctx.document.body=body;
  vm.runInContext(source.slice(source.indexOf("const SCORE_DIM_LABELS ="),source.indexOf("// AI 三阶段")),ctx);
  ctx.openScoreDetail(score,"b2.jpg");
  assert.match(body.dialog.innerHTML,/<p>中文理由<\/p>/);
  assert.match(body.dialog.innerHTML,/<details><summary>英文原文<\/summary><p>Original English<\/p><\/details>/);
});

test("2.1 detail shows numeric checks, weights, evidence and both comment columns",()=>{
  const {ctx}=domContext();
  const body={appendChild(dialog){this.dialog=dialog;}};
  const create=ctx.document.createElement;
  ctx.document.createElement=()=>Object.assign(create(),{showModal(){},addEventListener(){}});
  ctx.document.body=body;
  vm.runInContext(source.slice(source.indexOf("const SCORE_DIM_LABELS ="),source.indexOf("// AI 三阶段")),ctx);
  const assessment={observations:[{id:"e1",description:"右侧招牌靠近边缘"}],
    strengths:[{impact:"主体位置清楚"}],weaknesses:[{impact:"招牌分散注意"}],
    checks:Object.fromEntries(["Q1","Q2","R"].map((key,i)=>[key,{score:[8,5,7][i],evidence_ids:["e1"],reason:"实际构图依据",limitation:""}]))};
  ctx.openScoreDetail({scores:{D4:6.6},art_assessments:{D4:assessment},problem_records:[{dimension_id:"D4",severity:"moderate",evidence:"右侧招牌挤压边缘",fixable:"小幅裁切"}]},"sample.HIF");
  assert.match(body.dialog.innerHTML,/6\.6\/10/);
  for (const text of ["权重40%","权重20%","主体位置清楚","招牌分散注意","右侧招牌靠近边缘"]) assert.ok(body.dialog.innerHTML.includes(text));
  for (const text of ["中等问题","右侧招牌挤压边缘","调整方向：小幅裁切"]) assert.ok(body.dialog.innerHTML.includes(text));
});

test("scoring rows upsert per photo and detail actions use the newest record",()=>{
  const {ctx,node,details} = domContext();
  const send=ai=>ctx.pushAiLine({ai_stage:"scoring",path:"/a.jpg",name:"a.jpg",ai});
  send({provisional_score:66.5,scores:{D9:7.8},reason:"按12维检查项计分 · 未经人工校准"});
  const track=node("proc-terminal-track");
  assert.equal(track.children.length,1);
  assert.match(track.children[0].innerHTML,/66.5 分/);
  assert.doesNotMatch(track.children[0].innerHTML,/补评|未经人工校准/);
  assert.match(track.children[0].innerHTML,/score-card-reason/);
  send({score_status:"scored",total_score:67.1,primary:"general",stars:3,scores:{D9:7.5},reason:"已复核"});
  assert.equal(track.children.length,1);
  assert.match(track.children[0].innerHTML,/67.1 分/);
  assert.match(track.children[0].innerHTML,/已复核/);
  assert.doesNotMatch(track.children[0].innerHTML,/title=.*已复核/);
  track.children[0].querySelector(".tt-ai-detail").click();
  assert.equal(details[0][0].total_score,67.1);
});

test("restoring over 80 photos keeps one latest scoring row for every photo",()=>{
  const {ctx,node} = domContext();
  for(let i=0;i<120;i++)ctx.pushAiLine({ai_stage:"scoring",path:`/${i}.jpg`,ai:{provisional_score:60+i/10}});
  for(let i=0;i<120;i++)ctx.pushAiLine({ai_stage:"scoring",path:`/${i}.jpg`,ai:{score_status:"scored",total_score:60+i/10,primary:"landscape"}});
  const rows=node("proc-terminal-track").children;
  assert.equal(rows.length,120);
  assert.equal(new Set(rows.map(r=>r.dataset.scoreKey)).size,120);
  assert.ok(rows.every(row=>row.innerHTML.includes("score-card-reason")));
});

test("unchanged polling keeps the card node and reading position",()=>{
  const {ctx,node}=domContext();
  const event={ai_stage:"scoring",path:"/a.jpg",ai:{total_score:68,reason:"完整理由"}};
  ctx.pushAiLine(event);
  const track=node("proc-terminal-track"), card=track.children[0];
  track.scrollLeft=120;
  card.querySelector(".score-card-reason").scrollTop=87;
  ctx.pushAiLine({...event,ai:{...event.ai}});
  assert.equal(track.children[0],card);
  assert.equal(track.scrollLeft,120);
  assert.equal(card.querySelector(".score-card-reason").scrollTop,87);
  ctx.pushAiLine({...event,ai:{...event.ai,reason:"更新理由"}});
  assert.notEqual(track.children[0],card);
  assert.equal(track.scrollLeft,120);
  assert.equal(track.children[0].querySelector(".score-card-reason").scrollTop,87);
});

test("new cards follow the end only when the reader is already there",()=>{
  const {ctx,node}=domContext();
  const track=node("proc-terminal-track");
  Object.assign(track,{scrollWidth:1000,clientWidth:500,scrollLeft:500});
  ctx.pushAiLine({ai_stage:"scoring",path:"/a.jpg",ai:{total_score:68}});
  assert.equal(track.scrollLeft,1000);
  track.scrollLeft=100;
  ctx.pushAiLine({ai_stage:"scoring",path:"/b.jpg",ai:{total_score:72}});
  assert.equal(track.scrollLeft,100);
  assert.equal(node("proc-new-results").textContent,"新增1条 · 回到最新");
  ctx.pushAiLine({ai_stage:"scoring",path:"/b.jpg",ai:{total_score:73}});
  assert.equal(node("proc-new-results").dataset.count,"1");
});

test("thumbnail uses the same provisional score label",()=>{
  const {ctx} = domContext();
  const scoreEl={textContent:""};
  const cell={el:{dataset:{},querySelector:s=>s===".wall-score"?scoreEl:{},classList:{add(){}},className:""}};
  Object.assign(ctx,{classifyReason:()=>"other",requestAnimationFrame(){}});
  vm.runInContext(source.slice(source.indexOf("function paintWallCell("),source.indexOf("function drainWall(")),ctx);
  ctx.paintWallCell(cell,{ok:true,ai_stage:"scoring",ai:{provisional_score:66.5}},"/offline.jpg");
  assert.equal(scoreEl.textContent,"66.5 分");
});

test("photo overlay separates score and Chinese genre for every scoring state",()=>{
  const {ctx}=domContext();
  for(const [score,label,genre] of [
    [null,"识别中",""],
    [{score_status:"scored",total_score:81.5,primary:"landscape"},"81.5 分","风光"],
    [{total_score:0,primary:"general"},"0.0 分","通用题材"],
    [{score_status:"needs_review",provisional_score:78.5,primary:"street"},"78.5 分","街拍纪实"],
    [{score_status:"analyzing",primary:"portrait"},"评分中","人像"],
    [{score_status:"analyzing",dimension_progress:{completed:6,phase:"observe"},primary:"architecture"},"分析 6/12 维","建筑"],
    [{score_status:"failed",primary:"portrait"},"未评分","人像"],
    [{score_status:"failed",error_kind:"content_rejected"},"未评分 · 审核拒绝",""],
    [{score_status:"failed",grouping_pending:true,error_kind:"content_rejected"},"未评分 · 分组待处理",""],
    [{score_status:"unresolved"},"未评分",""],
    [{total_score:85,primary:"portrait",secondary:"architecture"},"85.0 分","人像／建筑"],
  ]) assert.equal(ctx.photoScoreContent(score),`<span class="photo-score-value">${label}</span>${genre ? `<span class="photo-score-genre">${genre}</span>` : ""}`);
  assert.match(ctx.photoScoreContent({total_score:90},true),/>未送评</);
});

test("photo overlay escapes genre text",()=>{
  const {ctx}=domContext();
  ctx.escapeHtml=s=>String(s).replaceAll("<","&lt;").replaceAll(">","&gt;");
  const html=ctx.photoScoreContent({total_score:70,genre:"<img onerror=evil()>"});
  assert.doesNotMatch(html,/<img/);assert.match(html,/&lt;img/);
});

test("wall overlay updates scores and keeps them when grouping events arrive later",()=>{
  const {ctx}=domContext();
  const elements=Object.fromEntries([".wall-image",".wall-score",".photo-score-overlay",".wall-name",".overlay-cat",".overlay-reason"].map(s=>[s,{textContent:"",innerHTML:""}]));
  const cell={el:{dataset:{engine:"tycoon"},querySelector:s=>elements[s],classList:{add(){}},className:""}};
  Object.assign(ctx,{classifyReason:()=>"other",requestAnimationFrame(){},basename:p=>p.split("/").at(-1)});
  vm.runInContext(source.slice(source.indexOf("function paintWallCell("),source.indexOf("function drainWall(")),ctx);
  const send=ai=>ctx.paintWallCell(cell,{ok:true,path:"/photo.jpg",ai_stage:"scoring",ai},"/thumb.jpg");
  send({score_status:"analyzing",primary:"portrait",dimension_progress:{completed:6,phase:"observe"}});
  assert.match(elements[".photo-score-overlay"].innerHTML,/>分析 6\/12 维<.*人像/);
  send({score_status:"scored",total_score:81.5,primary:"landscape"});
  assert.match(elements[".photo-score-overlay"].innerHTML,/81.5 分.*风光/);
  ctx.paintWallCell(cell,{ok:true,path:"/photo.jpg",ai_stage:"picking",ai:{batch:2}},"/thumb.jpg");
  assert.match(elements[".photo-score-overlay"].innerHTML,/81.5 分.*风光/);
  assert.equal(elements[".wall-name"].textContent,"photo.jpg");
  assert.match(cell.el.className,/is-depth/);
  send({score_status:"failed",total_score:null,primary:"landscape"});
  assert.match(elements[".photo-score-overlay"].innerHTML,/>未评分<.*风光/);
  assert.doesNotMatch(elements[".photo-score-overlay"].innerHTML,/81.5|0.0/);
});

test("unknown secondary genres and absent classification never invent a genre",()=>{
  const {ctx}=domContext();
  assert.equal(ctx.genreLabel({primary:"portrait",secondary:"uncertain"}),"人像");
  assert.equal(ctx.genreLabel({genre:"landscape／unknown"}),"风光");
  for (const score of [null,{}, {classification_status:"unresolved"}, {genre:"未分类"}]) {
    assert.equal(ctx.genreLabel(score),"");
    assert.doesNotMatch(ctx.photoScoreContent(score),/题材待确认|photo-score-genre/);
  }
});

test("first poll builds wall before hydrating and older events cannot replace restored scores",async()=>{
  const {ctx,node} = domContext();
  const seen=[];
  const newest={seq:120,kind:"ai",ai_stage:"scoring",path:"/a.jpg",ai:{total_score:83.2}};
  const job={job_id:"same",status:"paused",ai_stage:"scoring",ai_done:27,ai_total:226,
    events:[{...newest,seq:119,ai:{provisional_score:66.5}}],score_events:[newest],event_seq:120,
    photo_items:[{path:"/a.jpg"}],scan_done:246,scan_total:246,elapsed:0,skipped_count:0};
  Object.assign(ctx,{Date,fetchJSON:async()=>job,streamSeq:0,jobPollFailStreak:0,jobPollFailToasted:false,
    jobPollEpoch:0,cancellingJob:false,processingJobId:"same",wallByPath:new Map(),lastAiStage:null,
    AI_STAGE_DIVIDER:{scoring:"评分 · 未经人工校准"},pushStageDivider:()=>seen.push("divider"),
    buildPhotoWall:()=>seen.push("wall"),appendStreamEvent:ev=>seen.push(ev),stopPreviewDrain(){},bumpCounter(){},
    lastJobs:[], renderRunningJob(){},updateProcessingHeader(){},setStatus(){},refreshTasks(){},fmtElapsed:()=>"",aiProgressUnit:()=>"张",autosaveLabel:()=>"已保存"});
  ctx.document.body={dataset:{}};
  vm.runInContext(source.slice(source.indexOf("async function refreshJob("),source.indexOf('$("btn-cancel-job").addEventListener')),ctx);
  await ctx.refreshJob();
  assert.equal(seen[0],"divider");assert.equal(seen[1],"wall");
  assert.equal(seen.length,3);assert.equal(seen[2].ai.total_score,83.2);
  assert.equal(ctx.streamSeq,120);
  assert.equal(node("progress-count").textContent,"27 / 226 张");
});

test("CP21-G5: review score detail explains missing dimensions only for real three-grade records, never shows examples",()=>{
  const shown=[];
  const ctx=vm.createContext({escapeHtml:s=>String(s??""),scoreReason:s=>s?.reason||"",genreLabel:()=>"",
    openGlobalDialog:(title,detail)=>shown.push(detail.innerHTML),
    document:{getElementById:()=>null,createElement:()=>({})}});
  vm.runInContext(source.slice(source.indexOf("const SCORE_DIM_LABELS ="),source.indexOf("// AI 三阶段")),ctx);
  const review={level:"高",stars:5,method:"标准三档",threeGrade:true};
  ctx.openScoreDetail({reason:"主体清楚",experiment_id:"baseline"},"a.HIF",review);
  assert.match(shown[0],/此次评级未提供逐维观察。当前三档评级没有逐维记录不等于评价失败。/);
  assert.doesNotMatch(shown[0],/示例|旧任务格式/);
  ctx.openScoreDetail({reason:"旧任务",scores:{D4:6.6},dimension_evidence:{D4:"右侧招牌靠近边缘"}},"b.HIF",review);
  assert.match(shown[1],/右侧招牌靠近边缘/);              // 有真实逐维记录：照常展示真实记录
  assert.doesNotMatch(shown[1],/不等于评价失败|示例/);
  ctx.openScoreDetail({reason:"五档"},"c.HIF",{...review,method:"五档评级",threeGrade:false});
  assert.match(shown[2],/此次评级未提供逐维观察。<\/p>/);
  assert.doesNotMatch(shown[2],/不等于评价失败/);
});
