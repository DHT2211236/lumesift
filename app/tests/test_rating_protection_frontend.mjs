import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import vm from 'node:vm';
import test from 'node:test';
const source=readFileSync(new URL('../static/app.js',import.meta.url),'utf8');
const between=(a,b)=>source.slice(source.indexOf(a),source.indexOf(b));

test('original stars, accepted rating and written state have separate descriptions',()=>{
  const ctx=vm.createContext({});
  vm.runInContext(between('function originalStars(', 'function updateSupplementActions('),ctx);
  assert.equal(ctx.ratingPreviewText({original_stars:5,preserve_original:true}), '原5星 → 保留5星');
  assert.equal(ctx.ratingPreviewText({original_stars:5,preserve_original:false}), '原5星 → 尚未确认，不写星');
  assert.equal(ctx.ratingPreviewText({original_stars:0,can_write_rating:true,effective_stars:3}), '原0星 → 待写入3星');
  assert.equal(ctx.ratingPreviewText({original_stars:5,effective_stars:3,rating_decision:{version:'a'},rating_write:{version:'a',status:'written'}}),'原5星 → 已写入3星');
});

function harness(mode='rate') {
  const nodes=new Map();
  const node=id=>{if(!nodes.has(id))nodes.set(id,{classList:{toggle(){}},dataset:{},setAttribute(){}});return nodes.get(id);};
  const ctx=vm.createContext({$:node,aiAcceptBusy:false,aiReviewData:{mode,groups:[],photo_items:[]},
    document:{querySelectorAll:()=>[]},updateSupplementActions(){},ordinalValid:()=>true,scoreComplete:x=>!!x,aiResultFilter:'all'});
  vm.runInContext(between('function photoIdKnown(', 'function filteredScorePhotosV2(') + between('function updateScoreActionsV2(', 'async function scoreActionV2('),ctx);
  return {ctx,node};
}

test('no pending rating disables acceptance, and protection count never selects arena groups',()=>{
  const h=harness();
  h.ctx.aiReviewData.photo_items=[{photo_id:'kept',preserve_original:true,score:{},score_accepted:true}];
  h.ctx.updateScoreActionsV2();
  assert.equal(h.node('btn-ai-accept').disabled,true);
  assert.match(h.node('ai-photo-selection').textContent,/保留原星级 1 张/);
  assert.doesNotMatch(h.node('ai-action-summary').textContent,/已选照片/);
});

for (const mode of ['rate','copy','move']) test(`${mode} summary names its actual operation and counts only eligible photos`,()=>{
  const h=harness(mode);
  h.ctx.aiReviewData.photo_items=[{photo_id:'ready',score:{},score_accepted:false,can_write_rating:true,rating_decision:{version:'pending'},archive_level:2},
    {photo_id:'written',score:{},score_accepted:true,can_write_rating:true,archive_level:1,applied:true,rating_decision:{version:'a'},rating_write:{version:'a',status:'written'}}];
  h.ctx.updateScoreActionsV2();
  assert.equal(h.node('btn-ai-apply').textContent,'写入／归档…');
  assert.match(h.node('ai-action-summary').textContent,/待(?:写星|复制|移动) 1 张/);
  assert.equal(h.node('btn-ai-apply').disabled,false);
  assert.equal(h.node('btn-ai-accept').textContent,'接受 AI 建议 (1)');
});

test('write count excludes original-star protection while allowing confirmation of a protected-only task',()=>{
  const h=harness();
  h.ctx.aiReviewData.photo_items=[{photo_id:'kept',can_write_rating:true,preserve_original:true,rating_decision:{version:'kept'}},
    {photo_id:'write',can_write_rating:true,rating_decision:{version:'write'}}];
  h.ctx.updateScoreActionsV2();
  assert.equal(h.node('btn-ai-apply').textContent,'写入／归档…');
  assert.match(h.node('btn-ai-apply').title,/确认保留 1 张原星级/);
  assert.equal(h.node('ai-drop').textContent, 1);
  h.ctx.aiReviewData.photo_items.pop();
  h.ctx.updateScoreActionsV2();
  assert.equal(h.node('btn-ai-apply').textContent,'写入／归档…');
  assert.match(h.node('btn-ai-apply').title,/确认保留 1 张原星级/);
  assert.equal(h.node('ai-drop').textContent, 0);
  assert.equal(h.node('btn-ai-apply').disabled,false);
});

test('completed protection is counted separately from actual writes and from archiving',()=>{
  const h = harness();
  const receipt = {rating_decision:{version:'v1'}, rating_write:{version:'v1',status:'written'}};
  h.ctx.aiReviewData.photo_items = [{...receipt, preserve_original:true, applied:true}, {...receipt, applied:true}];
  h.ctx.updateScoreActionsV2();
  assert.equal(h.node('ai-xiu').textContent, 1);
  assert.match(h.node('ai-action-summary').textContent, /已写星 1 张 · 已保留原星级 1 张/);

  h.ctx.aiReviewData.mode = 'move';
  h.ctx.updateScoreActionsV2();
  assert.equal(h.node('ai-xiu').textContent, 2);
  assert.match(h.node('ai-action-summary').textContent, /已完成 2 张/);
});

test('unknown original stars never become zero, unrated, or a false retained rating',()=>{
  const ctx=vm.createContext({});
  vm.runInContext(between('function originalStars(', 'function updateSupplementActions('),ctx);
  for (const item of [{},{original_stars:null},{original_stars:0,original_stars_known:false},
    {original_stars:null,original_stars_known:false,score:{original_stars:5}},
    {rating_decision:{original_stars:null},score:{original_stars:3}},
    {original_stars:-1},{original_stars:'0'}]) {
    assert.equal(ctx.originalStars(item),null);
    const text=ctx.ratingPreviewText({...item,preserve_original:true});
    assert.equal(text,'原星级未知 → 保留原星级（待核对）');
    assert.doesNotMatch(text,/原0星|保留0星|未评级/);
  }
  for(const item of [{original_stars:0,original_stars_known:true},{rating_decision:{original_stars:0}},
    {score:{original_stars:0}}])assert.equal(ctx.ratingPreviewText(item),'原0星 → 尚未确认，不写星');
  assert.equal(ctx.ratingPreviewText({original_stars:null,applied:true}),'原星级未知 → 已归档');
  assert.equal(ctx.ratingPreviewText({score:{original_stars:4},preserve_original:true}),'原4星 → 保留4星');
});

test('unknown identities keep acceptance available and do not block known photos or archive operations',()=>{
  const h=harness();
  const unknown={photo_id:null,photo_id_known:false,score:{},score_accepted:true,can_write_rating:true,rating_decision:{version:'old'}};
  const known={photo_id:'known',score:{},score_accepted:true,can_write_rating:true,rating_decision:{version:'current'}};
  h.ctx.aiReviewData.photo_items=[unknown,known];
  h.ctx.updateScoreActionsV2();
  assert.equal(h.node('btn-ai-accept').disabled,false);
  assert.match(h.node('btn-ai-accept').textContent,/核对身份/);
  assert.equal(h.node('btn-ai-apply').textContent,'写入／归档…');
  assert.equal(h.node('btn-ai-apply').disabled,false);
  assert.match(h.node('btn-ai-apply').title,/请先接受评级/);
  h.ctx.aiReviewData.photo_items=[unknown];h.ctx.updateScoreActionsV2();
  assert.equal(h.node('btn-ai-accept').disabled,false);
  assert.equal(h.node('btn-ai-apply').disabled,false); // Menu still permits choosing a path-based archive operation.
  h.ctx.aiReviewData.photo_items=[{...unknown,photo_id:'restored',photo_id_known:true}];
  h.ctx.updateScoreActionsV2();
  assert.equal(h.node('btn-ai-apply').disabled,false);
  assert.equal(h.node('btn-ai-accept').disabled,true);
  assert.doesNotMatch(h.node('btn-ai-accept').textContent,/身份待核对/);
  // Archive operates on confirmed group/path decisions, not the photo-ID version map.
  h.ctx.aiReviewData={mode:'copy',groups:[],photo_items:[unknown]};h.ctx.updateScoreActionsV2();
  assert.equal(h.node('btn-ai-apply').disabled,false);
});

test('busy updates allow scoped legacy lookup and disable unresolved or locked controls',()=>{
  const h=harness();
  const control={dataset:{locked:'false',identityKnown:'false'},disabled:true};
  h.ctx.document.querySelectorAll=selector=>selector==='.ai-photo-checkbox'?[control]:[];
  h.ctx.updateScoreActionsV2();assert.equal(control.disabled,true);
  control.dataset.canLocate='true';h.ctx.updateScoreActionsV2();assert.equal(control.disabled,false);
  h.ctx.aiAcceptBusy=true;h.ctx.updateScoreActionsV2();assert.equal(control.disabled,true);
  h.ctx.aiAcceptBusy=false;control.dataset.canLocate='false';
  control.dataset.identityKnown='true';h.ctx.updateScoreActionsV2();assert.equal(control.disabled,false);
  control.dataset.locked='true';h.ctx.updateScoreActionsV2();assert.equal(control.disabled,true);
});
