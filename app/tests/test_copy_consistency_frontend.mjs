import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import vm from 'node:vm';
import test from 'node:test';

const source = readFileSync(new URL('../static/app.js', import.meta.url), 'utf8');
const html = readFileSync(new URL('../static/index.html', import.meta.url), 'utf8');
const between = (a, b) => source.slice(source.indexOf(a), source.indexOf(b, source.indexOf(a)));
function harness(mode = 'move') {
  const nodes = new Map();
  const node = id => {
    if (!nodes.has(id)) nodes.set(id, {textContent:'', title:'', nextElementSibling:{}, dataset:{},
      classList:{toggle(){}}, setAttribute(){}});
    return nodes.get(id);
  };
  const statuses = [];
  const ctx = vm.createContext({$:node, aiAcceptBusy:false, aiReviewData:{mode, groups:[], photo_items:[]},
    document:{querySelectorAll:()=>[], body:{dataset:{view:'ai-review'}}}, setStatus:s=>statuses.push(s),
    updateSupplementActions(){}, scoreComplete:s=>!!s?.valid, aiResultFilter:'all'});
  vm.runInContext(between('function photoIdKnown(', 'function filteredScorePhotosV2(')
    + between('function updateScoreActionsV2(', 'async function scoreActionV2('), ctx);
  return {ctx, node, statuses};
}
const photo = (id, extra={}) => ({photo_id:String(id), score:{valid:true}, score_accepted:true,
  can_write_rating:true, archive_level:2, ...extra});

test('917-photo merged result has one photo-based count, not legacy group-write counts', () => {
  const h = harness();
  h.ctx.aiReviewData.groups = Array.from({length:435}, () => ({}));
  h.ctx.aiReviewData.photo_items = [...Array.from({length:636}, (_, i) => photo(i)),
    ...Array.from({length:281}, (_, i) => photo(i+636, {score:null, score_accepted:false, can_write_rating:false, score_status:'not_requested'}))];
  h.ctx.updateScoreActionsV2();
  assert.equal(h.node('ai-keep').textContent, 636);
  assert.equal(h.node('ai-drop').textContent, 636);
  assert.equal(h.node('ai-drop').nextElementSibling.textContent, '待移动');
  assert.equal(h.node('ai-xiu').textContent, 0);
  assert.equal(h.node('ai-xiu').nextElementSibling.textContent, '已移动');
  assert.equal(h.node('btn-ai-accept').textContent, '接受 AI 建议');
  assert.equal(h.node('btn-ai-accept').disabled, true);
  assert.equal(h.node('ai-action-summary').textContent,'已接受 636 张 · 待移动 636 张 · 已完成 0 张');
  assert.match(h.node('ai-photo-progress').textContent, /待完成 0 张 · 未送评 281 张/);
  assert.doesNotMatch(h.node('ai-group-progress').textContent, /293|390|待写入|已出分/);
});
for (const [mode, action] of [['rate','写星'], ['copy','复制'], ['move','移动']]) {
  test(`${mode} labels separate accepting from actual file processing`, () => {
    const h = harness(mode);
    h.ctx.aiReviewData.photo_items = [photo('pending'), photo('done', {applied:mode!=='rate',
      rating_write:{status:'written', version:'v'}, rating_decision:{version:'v'}})];
    h.ctx.updateScoreActionsV2();
    assert.equal(h.node('ai-xiu').textContent, 1);
    assert.equal(h.node('ai-xiu').nextElementSibling.textContent, `已${action}`);
    assert.match(h.node('ai-group-progress').textContent, new RegExp(`不等于已${action}`));
    assert.equal(h.node('btn-ai-apply').disabled, false);
  });
}
test('unconfirmed archive status stays locked with a visible explanation, not a false success', () => {
  const h = harness();
  h.ctx.ArchiveOperation = {blocked:()=>true};
  h.ctx.aiReviewData.photo_items = [photo('pending')];
  h.ctx.updateScoreActionsV2();
  assert.equal(h.node('btn-ai-apply').disabled, false);
  assert.equal(h.node('btn-ai-apply').textContent, '查看当前进度');
  assert.equal(h.node('ai-apply-hint').textContent, '');
  assert.match(h.node('btn-ai-apply').title, /查看进度/);
  assert.equal(h.node('ai-xiu').textContent, 0);
  assert.equal(h.statuses.at(-1), '归档状态待确认');
});
test('unaccepted group members have a meaningful action instead of accepting zero ratings', () => {
  const h = harness();
  h.ctx.aiReviewData.photo_items = [photo('member', {score:null, is_loser:true, can_write_rating:false, score_status:'not_requested'})];
  h.ctx.updateScoreActionsV2();
  assert.equal(h.node('btn-ai-accept').textContent, '确认组内其余结果（1 张）');
  assert.equal(h.node('btn-ai-accept').disabled, false);
});
test('partial archives retain their saved mode and uncertain operations offer progress only',()=>{
  const h=harness();h.ctx.ArchiveOperation={blocked:()=>false,state:()=> 'partial'};
  h.ctx.aiReviewData.photo_items=[photo('pending'),photo('done',{applied:true})];
  h.ctx.updateScoreActionsV2();assert.equal(h.node('btn-ai-apply').textContent,'写入／归档…');
  assert.match(h.node('btn-ai-apply').title,/将移动/);
  h.ctx.ArchiveOperation={blocked:()=>true,state:()=> 'unknown'};
  h.ctx.updateScoreActionsV2();assert.equal(h.node('btn-ai-apply').disabled,false);
  assert.equal(h.node('btn-ai-apply').textContent,'查看当前进度');
  assert.doesNotMatch(h.node('btn-ai-apply').textContent,/继续归档/);
});
for (const [experiment, name] of [['baseline','评级'], ['bilingual_reason','评级'], ['dimensions','评分'], ['five_grade','评级']]) {
  test(`${experiment} uses the right assessment term without changing scores`, () => {
    const h = harness();
    h.ctx.aiReviewData.selection_config = {experiment_id:experiment};
    const entry = photo('1');
    h.ctx.aiReviewData.photo_items = [entry];
    h.ctx.updateScoreActionsV2();
    assert.equal(h.node('ai-keep').nextElementSibling.textContent, `已${name}`);
    assert.deepEqual(entry.score, {valid:true});
  });
}
const locationContext = vm.createContext({});
vm.runInContext(between('function archiveStars(', 'function archiveDescription('), locationContext);
for (const mapping of ['123','345']) test(`saved ${mapping} mapping controls the directory explanation`, () => {
  const path = '/Volumes/照片 & <测试>/很长目录/'.repeat(5) + 'out';
  const result = locationContext.archiveLocation({archive_root:path, archive_layout:'selected_root_v1',
    selection_config:{archive_layout:'levels_0123', star_mapping:mapping}});
  assert.equal(result.path, path);
  assert.match(result.rules, mapping==='123' ? /1星／2星／3星/ : /3星／4星／5星/);
  assert.match(result.rules, /保留原星级仅保护文件星级/);
});
test('legacy numeric directory layout is described accurately, never silently migrated', () => {
  const result = locationContext.archiveLocation({work_dir:'/old/', selection_config:{archive_layout:'levels_0123'}});
  assert.equal(result.path, '/old/按评分归档');
  assert.match(result.rules, /0（人工淘汰）、1（低）、2（中）、3（高）/);
});
test('all copy, move and rating explanations remain distinct', () => {
  const ctx = vm.createContext({aiReviewMode:'move'});
  vm.runInContext(between('function originalStars(', 'function updateSupplementActions('), ctx);
  assert.equal(ctx.ratingPreviewText({original_stars:5, preserve_original:true, can_write_rating:true}), '原5星 → 保留5星 · 待移动');
  ctx.aiReviewMode='copy';
  assert.match(ctx.ratingPreviewText({original_stars:0, applied:true}), /已复制$/);
  ctx.aiReviewMode='rate';
  assert.equal(ctx.ratingPreviewText({original_stars:0, can_write_rating:true, effective_stars:3}), '原0星 → 待写入3星');
});
test('zero supplement work is disabled, while a running supplement remains available to cancel', () => {
  const nodes = new Map();
  const node = id => {
    if (!nodes.has(id)) nodes.set(id, {querySelector:()=>null,classList:{toggle(){}}});
    return nodes.get(id);
  };
  const ctx = vm.createContext({$:node, aiAcceptBusy:false, aiReviewData:{photo_items:[]}, aiRerateTask:null});
  vm.runInContext(between('function updateSupplementActions(', 'function updateScoreActionsV2('), ctx);
  ctx.updateSupplementActions(); assert.equal(node('btn-ai-rerate').disabled, true);
  ctx.aiRerateTask={status:'running', total:2};
  ctx.updateSupplementActions();
  assert.equal(node('btn-ai-rerate').hidden, true);
  assert.equal(node('review-rerate-banner').hidden, false);
  assert.equal(node('review-rerate-stop').disabled, false);
});
test('path is assigned as text and inline operations retain safety information in details', () => {
  const render = between('function renderAiReview(', 'function pollAiRerate(');
  assert.match(render, /\$\("ai-archive-destination"\)\.textContent = location\.path/);
  assert.doesNotMatch(render, /\$\("ai-archive-destination"\)\.innerHTML/);
  const menu = readFileSync(new URL('../static/operation-menu.js', import.meta.url), 'utf8');
  assert.match(menu, /path\.textContent = path\.title = draft\.root/);
  assert.equal((html.match(/id="ai-archive-operation"/g)||[]).length, 1);
  assert.ok(html.indexOf('id="ai-archive-operation"') > html.indexOf('id="btn-ai-apply"'));
  assert.ok(html.indexOf('id="btn-ai-arena"') < html.indexOf('class="aireview-actions"'));
  assert.doesNotMatch(html,/id="btn-ai-group-accept"|id="btn-ai-archive"/);
  assert.match(html, /id="ai-accept-operation"[\s\S]*id="ai-archive-legacy-details"[\s\S]*id="ai-operation-menu"[\s\S]*id="ai-archive-operation-details"/);
  assert.match(html, /id="ai-archive-copy"/);
});
