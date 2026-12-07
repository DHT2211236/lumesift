import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import vm from "node:vm";
import test from "node:test";

const source = readFileSync(new URL("../static/app.js", import.meta.url), "utf8");
function context() {
  const cells = ["a", "b", "c", "d", "solo"].map(path => {
    const classes = new Set();
    const elements = Object.fromEntries([".wall-group-label", ".photo-score-overlay", ".wall-score"].map(s => [s, {}]));
    return {item:{path}, el:{dataset:{path, engine:"tycoon"}, style:{setProperty(k,v){this[k]=v;}},
      classList:{toggle(k,v){v ? classes.add(k) : classes.delete(k); return v;}, contains:k=>classes.has(k)},
      querySelector:s=>elements[s], scrollIntoView(){this.scrolled=true;}}};
  });
  const ctx = vm.createContext({Array,Set,Map,Number,wallCells:cells,wallGroupByPath:new Map(),
    currentAiPath:"",currentAiGroupBest:"",currentAiBatchPaths:new Set(),currentAiGroupPaths:new Set(),
    document:{body:{classList:{contains:()=>false}}},escapeHtml:s=>String(s)});
  vm.runInContext(source.slice(source.indexOf("function syncPhotoGroups("),source.indexOf("function renderWallCell(")) +
    source.slice(source.indexOf('let lastScrolledPath = "";'),source.indexOf("let collectingStarted =")),ctx);
  return {ctx,cells};
}

test("group snapshot gives each group a stable color and keeps scored overlays",()=>{
  const {ctx,cells}=context();
  cells[0].aiScore={total_score:81.5};
  cells[0].el.querySelector(".photo-score-overlay").innerHTML="81.5 分";
  const groups=[{id:"ab",number:1,paths:["a","b"],best:"a"},{id:"cd",number:2,paths:["c","d"]},
    {id:"solo",number:3,paths:["solo"]}];
  ctx.syncPhotoGroups(groups);
  assert.equal(cells[0].el.style["--wall-group-color"],cells[1].el.style["--wall-group-color"]);
  assert.notEqual(cells[0].el.style["--wall-group-color"],cells[2].el.style["--wall-group-color"]);
  assert.equal(cells[0].el.querySelector(".photo-score-overlay").innerHTML,"81.5 分");
  assert.match(cells[0].el.querySelector(".wall-group-label").textContent,/组1 · 2张 · 首选/);
  assert.equal(cells[1].el.querySelector(".wall-group-label").hidden,true);
  assert.equal(cells[1].el.classList.contains("is-grouped"),true);
  assert.equal(cells[2].el.querySelector(".wall-group-label").hidden,true);
  assert.equal(cells[4].el.querySelector(".wall-group-label").hidden,true);
  assert.match(cells[4].el.querySelector(".photo-score-overlay").innerHTML,/独照 · 等待评级/);
  ctx.syncPhotoGroups(groups);
  assert.equal(ctx.wallGroupByPath.size,5);
  ctx.syncPhotoGroups([{id:"solo",number:1,paths:["solo"]}]);
  assert.equal(ctx.wallGroupByPath.size,1);
  assert.equal(cells[1].el.querySelector(".wall-group-label").hidden,true);
  assert.match(cells[1].el.querySelector(".photo-score-overlay").innerHTML,/识别中/);
  ctx.syncPhotoGroups([]);
  assert.equal(ctx.wallGroupByPath.size,0);
});

test("both recommended candidates keep labels after snapshot restoration and focus changes",()=>{
  const groups=[{id:"ab",number:11,paths:["a","b","c"],best:"a",selected:["a","b"]},
    {id:"solo",number:12,paths:["solo"],best:"solo",selected:["solo"]}];
  const {ctx,cells}=context();
  ctx.syncPhotoGroups(groups);
  ctx.syncAiWallState({ai_stage:"scoring",path:"c",ai:{batch_paths:["c"]}});
  for (const [index, cell] of cells.slice(0,2).entries()) {
    assert.equal(cell.el.querySelector(".wall-group-label").hidden,false);
    assert.equal(cell.el.querySelector(".wall-group-label").textContent,`组11 · 3张 · ${index ? "次选" : "首选"}`);
  }
  assert.equal(cells[2].el.querySelector(".wall-group-label").hidden,true);
  assert.equal(cells[2].el.classList.contains("is-grouped"),true);
  assert.equal(cells[4].el.querySelector(".wall-group-label").hidden,true);
  const restored=context();
  restored.ctx.syncPhotoGroups(JSON.parse(JSON.stringify(groups)));
  assert.equal(restored.cells[1].el.querySelector(".wall-group-label").hidden,false);
  ctx.syncPhotoGroups([{...groups[0],selected:["b"]}]);
  assert.equal(cells[0].el.querySelector(".wall-group-label").hidden,true);
  assert.equal(cells[1].el.querySelector(".wall-group-label").hidden,false);
});

test("late local events cannot change the active API photo or revive old group highlights",()=>{
  const {ctx,cells}=context();
  ctx.syncAiWallState({ai_stage:"picking",path:"a",ai:{group_paths:["a","b"],path:"a"}});
  assert.equal(ctx.currentAiGroupBest,"a");
  ctx.syncAiWallState({ai_stage:"scoring",path:"c",ai:{batch_paths:["c"]}});
  assert.equal(ctx.currentAiGroupPaths.size,0);
  assert.equal(ctx.currentAiGroupBest,"");
  ctx.syncAiWallState({ai_stage:"picking",path:"b",ai:{group_paths:["a","b"],path:"b"}},"scoring");
  assert.equal(ctx.currentAiPath,"c");
  assert.equal(cells[2].el.classList.contains("is-current-photo"),true);
  assert.equal(cells[1].el.classList.contains("is-current-best"),false);
});

test("older photo events cannot overwrite the newest card",()=>{
  const {ctx,cells}=context();
  const newest={path:"a",seq:10,kind:"ai"};
  cells[0].ev=newest;
  vm.runInContext(source.slice(source.indexOf("function renderWallCell("),source.indexOf("function preloadAndPaint(")),ctx);
  ctx.renderWallCell(cells[0],{path:"a",seq:9,kind:"ai"});
  assert.equal(cells[0].ev,newest);
});
