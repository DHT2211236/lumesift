// 回归：首页模式卡估算文案逐分支与预览一致（审计第 7 项）；无可比较记录时按 R-01 显示「待估算」。
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import vm from 'node:vm';
import test from 'node:test';

const app = readFileSync(new URL('../static/app.js', import.meta.url), 'utf8');
const start = app.indexOf('function renderHomeEstimates(');
let depth = 0, i = app.indexOf(') {', start) + 2;
for (; i < app.length; i++) { if (app[i] === '{') depth++; else if (app[i] === '}' && --depth === 0) break; }

function render(estimates) {
  const cards = ['fast', 'expert', 'tycoon'].map(engine => {
    const line = {textContent: '', title: ''};
    return {dataset: {engine}, line, querySelector: () => line};
  });
  const ctx = {homeEstimateCount: 1, document: {querySelectorAll: () => cards}};
  vm.createContext(ctx);
  vm.runInContext(app.slice(start, i + 1), ctx);
  ctx.renderHomeEstimates(estimates);
  return Object.fromEntries(cards.map(card => [card.dataset.engine, card.line.textContent]));
}

test('有估算记录时与预览逐字对应', () => {
  assert.deepEqual(render({fast: {seconds: 125}, expert: {seconds: 20}, tycoon: {seconds: 600, token_range: [12000, 38000]}}),
    {fast: '约 2 分钟 · 不调用 API', expert: '约 1 分钟 · 不调用 API', tycoon: '约 10 分钟 · 预计 1–4 万 Token'});
});

test('没有可比较记录时显示待估算（R-01）', () => {
  assert.deepEqual(render({}), {fast: '耗时待估算 · 不调用 API', expert: '耗时待估算 · 不调用 API', tycoon: '耗时与 Token 待估算'});
});

test('只有部分估算时各自标明待估算', () => {
  assert.deepEqual(render({tycoon: {seconds: 600}}).tycoon, '约 10 分钟 · Token 待估算');
  assert.deepEqual(render({tycoon: {token_range: [10000, 20000]}}).tycoon, '耗时待估算 · 预计 1–2 万 Token');
  assert.deepEqual(render({tycoon: {}}).tycoon, '耗时待估算 · Token 待估算');
});
