// 回归防护：用户已拍板保留的真实业务（R-01 首页真实耗时估算、R-08 续跑可换模型、R-09 保留原星级提示）。
// 后续按预览改字时若误删这些行为，本文件会失败。
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import vm from 'node:vm';
import test from 'node:test';

const app = readFileSync(new URL('../static/app.js', import.meta.url), 'utf8');
const menu = readFileSync(new URL('../static/operation-menu.js', import.meta.url), 'utf8');
const backend = readFileSync(new URL('../app.py', import.meta.url), 'utf8');

function extractFunction(source, name) {
  const start = source.indexOf(`function ${name}(`);
  assert.ok(start >= 0, `找不到 ${name}`);
  // 跳过参数表（默认参数里可能有 {}），从函数体的 { 开始配对
  let depth = 0, i = source.indexOf(') {', start) + 2;
  for (; i < source.length; i++) {
    if (source[i] === '{') depth++;
    else if (source[i] === '}' && --depth === 0) break;
  }
  return source.slice(start, i + 1);
}

function runEstimates(estimates, homeEstimateCount = 0) {
  const cards = ['fast', 'expert', 'tycoon'].map(engine => {
    const line = {textContent: '', title: ''};
    return {dataset: {engine}, querySelector: () => line, line};
  });
  const ctx = {document: {querySelectorAll: () => cards}, homeEstimateCount, Math};
  vm.createContext(ctx);
  vm.runInContext(extractFunction(app, 'renderHomeEstimates') + '\nrenderHomeEstimates(__est);', Object.assign(ctx, {__est: estimates}));
  return Object.fromEntries(cards.map(c => [c.dataset.engine, c.line.textContent]));
}

test('R-01 空路径时三种模式显示待估算，不显示预览里的示例分钟数', () => {
  const out = runEstimates({});
  assert.equal(out.fast, '耗时待估算 · 不调用 API');
  assert.equal(out.expert, '耗时待估算 · 不调用 API');
  assert.equal(out.tycoon, '耗时与 Token 待估算');
});

test('R-01 有实测估算时按真实秒数换算分钟，深度模式显示 Token 区间', () => {
  const out = runEstimates({fast: {seconds: 170}, expert: {seconds: 360}, tycoon: {seconds: 720, token_range: [30000, 40000]}});
  assert.equal(out.fast, '约 3 分钟 · 不调用 API');
  assert.equal(out.expert, '约 6 分钟 · 不调用 API');
  assert.equal(out.tycoon, '约 12 分钟 · 预计 3–4 万 Token');
});

test('R-08 续跑时可换模型：前端提交所选模型，后端有可选模型接口', () => {
  assert.match(app, /use:"model"/);
  assert.match(app, /model:choice === "use" \? models\.value : job\.llm_model/);
  assert.match(app, /已切换到所选模型继续，只补未完成的部分。/);
  assert.match(app, /\/api\/resume_models\?job_id=/);
  assert.match(backend, /@app\.route\("\/api\/resume_models"\)/);
});

test('R-09 保留原星级的提示保留：「另确认保留 M 张」「· 保留 M 张」与 writable 计数', () => {
  assert.match(app, /另确认保留 \$\{readyProtected\} 张原星级/);
  assert.match(app, /writable:ready - readyToPreserve/);
  assert.match(menu, /· 保留 \$\{preserve\} 张/);
});
