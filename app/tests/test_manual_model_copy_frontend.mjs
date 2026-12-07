// 回归：恢复评级弹窗「手动填写模型」里模型 ID 为空时点「测试并加入列表」，提示按预览为「先填写模型 ID。」（action-map P18）。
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

test('模型 ID 为空时提示「先填写模型 ID。」，不发测试请求', async () => {
  const listeners = {}, status = {textContent: ''}, input = {value: '  ', focus() { this.focused = true; }, disabled: false};
  const button = {disabled: false, addEventListener: (type, fn) => { listeners[type] = fn; }};
  const details = {className: '', innerHTML: '', querySelector: sel => sel === 'input' ? input : sel === '.decision-probe' ? button : status};
  let requested = false;
  const ctx = {document: {createElement: () => details}, fetchJSON: async () => { requested = true; return {}; }};
  vm.createContext(ctx);
  vm.runInContext(extractFunction(app, 'addManualDecisionModel'), ctx);
  const select = {closest: () => ({after() {}})};
  ctx.addManualDecisionModel({isConnected: true}, {job_id: 'j'}, select, () => {});
  await listeners.click();
  assert.equal(status.textContent, '先填写模型 ID。');
  assert.equal(requested, false);
  assert.equal(input.focused, true);
});
