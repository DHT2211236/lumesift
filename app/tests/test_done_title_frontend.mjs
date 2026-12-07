// 回归：R-15 完成页标题按 V4 预览固定为「〈任务名〉 · 已完成」；未决组照旧由横幅、「回去处理」入口与状态栏表达（用户确认）。
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import vm from 'node:vm';
import test from 'node:test';

const app = readFileSync(new URL('../static/app.js', import.meta.url), 'utf8');
const start = app.indexOf('async function renderDonePage(');
let depth = 0, i = app.indexOf(') {', start) + 2;
for (; i < app.length; i++) { if (app[i] === '{') depth++; else if (app[i] === '}' && --depth === 0) break; }

function render(session) {
  const nodes = new Map();
  const node = id => {
    if (!nodes.has(id)) nodes.set(id, {id, textContent: '', hidden: false, disabled: false, dataset: {}, style: {},
      innerHTML: '', classList: {add() {}, remove() {}, toggle() {}}, replaceChildren() {}, append() {}, querySelector: () => null,
      querySelectorAll: () => [], addEventListener() {}, setAttribute() {}, removeAttribute() {}});
    return nodes.get(id);
  };
  const status = [];
  const ctx = {$: node, doneEpoch: 0, lastSession: null, basename: p => String(p).split('/').pop(),
    document: {body: {dataset: {view: 'done'}}, getElementById: node},
    globalThis: {TaskSwitch: {generation: () => 1}}, setStatus: (text, tone) => status.push([text, tone]),
    readTaskEntry: () => new Promise(() => {}), fetchJSON: () => new Promise(() => {}), console};
  ctx.globalThis = Object.assign(ctx.globalThis, ctx);
  vm.createContext(ctx);
  vm.runInContext('let doneEpoch = 0;' + app.slice(start, i + 1), ctx);
  ctx.renderDonePage(session);
  return {node, status};
}

test('有未决组：标题按 V4 为「已完成」，横幅、回去处理入口与状态照旧', () => {
  const {node, status} = render({folder: '/x/城市夜景', job_id: 'city', mode: 'copy', unfinished_groups: 1,
    first_unfinished_group: {index: 12, size: 3}});
  assert.equal(node('done-title').textContent, '城市夜景 · 已完成');
  assert.equal(node('unfinished-notice').hidden, false);
  assert.equal(node('unfinished-num').textContent, '还有 1 个组没有决出结果。');
  assert.equal(node('unfinished-first').textContent, '组 12（3 张）还在等你选。');
  assert.equal(node('btn-go-unfinished').dataset.uiArg, 'city');
  assert.ok(status.some(([text, tone]) => text === '部分结果可查看' && tone === 'waiting'), JSON.stringify(status));
});

test('没有未决组：标题「已完成」，横幅隐藏', () => {
  const {node, status} = render({folder: '/x/城市夜景', job_id: 'city', mode: 'copy', unfinished_groups: 0});
  assert.equal(node('done-title').textContent, '城市夜景 · 已完成');
  assert.equal(node('unfinished-notice').hidden, true);
  assert.ok(status.some(([text, tone]) => text === '已完成' && tone === 'done'), JSON.stringify(status));
});
