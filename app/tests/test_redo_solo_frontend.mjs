// 回归：选片详情「人工确认独照」（规格 05 R18）。已评分与评级失败的独照都有入口；
// 保留原星级的显示但点击不标记；已接受、已写入、已决定的不显示。
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import vm from 'node:vm';
import test from 'node:test';

const app = readFileSync(new URL('../static/app.js', import.meta.url), 'utf8');

function extractFunction(source, name) {
  const start = source.indexOf(`function ${name}(`);
  assert.ok(start >= 0, `找不到 ${name}`);
  let depth = 0, i = source.indexOf(') {', start) + 2;
  for (; i < source.length; i++) {
    if (source[i] === '{') depth++;
    else if (source[i] === '}' && --depth === 0) break;
  }
  return source.slice(start, i + 1);
}

function context(extra = {}) {
  const ctx = {toasts: [], rendered: 0, aiRedoSet: new Set(), aiReviewData: null, ...extra};
  ctx.toast = msg => ctx.toasts.push(msg);
  ctx.renderAiReview = () => { ctx.rendered++; };
  ctx.openSelectedAiArena = () => {};
  vm.createContext(ctx);
  for (const name of ['ratingWriteCompleted', 'aiSoloRedoState', 'aiGroupCanRedo', 'handleAiReviewGroupAction']) {
    vm.runInContext(extractFunction(app, name), ctx);
  }
  return ctx;
}

const scored = {path: '/p/a.jpg', score_status: 'scored', score: {stars: 3}, score_accepted: false};
const solo = (image, group = {}) => ({index: 4, is_multi: false, finished: false, applied: false, images: [image], ...group});

test('已评分与评级失败的独照都可标记', () => {
  const ctx = context();
  assert.equal(ctx.aiSoloRedoState(solo(scored)), 'ready');
  assert.equal(ctx.aiSoloRedoState(solo({...scored, score_status: 'failed', score: null})), 'ready');
  assert.equal(ctx.aiGroupCanRedo(solo(scored)), true);
});

test('保留原星级的独照显示入口但不可标记', () => {
  const ctx = context();
  const g = solo({...scored, preserve_original: true});
  assert.equal(ctx.aiSoloRedoState(g), 'protected');
  assert.equal(ctx.aiGroupCanRedo(g), false);
});

test('已接受、已写入、写入中、已决定、有文件操作记录的独照不显示', () => {
  const ctx = context();
  const written = {...scored, rating_decision: {version: 'v1'}, rating_write: {status: 'written', version: 'v1'}};
  for (const g of [solo({...scored, score_accepted: true}), solo(written), solo({...scored, rating_write: {status: 'writing'}}),
    solo(scored, {finished: true}), solo(scored, {applied: true}), solo(scored, {has_move_log: true})]) {
    assert.equal(ctx.aiSoloRedoState(g), 'hidden');
    assert.equal(ctx.aiGroupCanRedo(g), false);
  }
});

function click(ctx, index) {
  const btn = {dataset: {index: String(index)}};
  ctx.handleAiReviewGroupAction({target: {closest: sel => sel === '.ai-redo' ? btn : null}});
}

test('点击标记、再次点击取消，均不发请求', () => {
  const ctx = context();
  ctx.aiReviewData = {groups: [solo(scored)]};
  click(ctx, 4);
  assert.deepEqual([...ctx.aiRedoSet], [4]);
  click(ctx, 4);
  assert.deepEqual([...ctx.aiRedoSet], []);
  assert.equal(ctx.rendered, 2);
  assert.deepEqual(ctx.toasts, []);
});

test('保留原星级的独照点击只提示原因，不标记', () => {
  const ctx = context();
  ctx.aiReviewData = {groups: [solo({...scored, preserve_original: true})]};
  click(ctx, 4);
  assert.deepEqual([...ctx.aiRedoSet], []);
  assert.equal(ctx.rendered, 0);
  assert.deepEqual(ctx.toasts, ['请先取消保留原星级，再人工确认独照。']);
});

test('详情按钮带规格提示文字', () => {
  assert.match(app, /标记这张独照由你确认保留或淘汰；不会立即写文件/);
  assert.match(app, /取消人工确认标记/);
});
