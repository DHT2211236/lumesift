// 回归：R-16（V4）选片页「尚未执行 ▸ 查看详情」——没有当前、历史或待确认的文件操作时整行隐藏；
// 进行中、待确认（重启恢复）、完成历史、撤销收据照常显示真实状态与详情入口；三种模式一致。
import test from 'node:test';
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import vm from 'node:vm';

const source = readFileSync(new URL('../static/archive-operation.js', import.meta.url), 'utf8');
const prefix = 'pic_selecter.archive_operation.v1.task';

function harness({data = {}, stored = null, acceptBlocked = false, sourceDetails = ''} = {}) {
  const storage = new Map(stored ? [[prefix, JSON.stringify(stored)]] : []);
  const nodes = new Map();
  const node = id => {
    if (!nodes.has(id)) nodes.set(id, {id, hidden: id === 'ai-archive-operation', textContent: '', dataset: id === 'ai-archive-operation' ? {empty: '1'} : {},
      disabled: false, addEventListener() {}, setAttribute() {}, removeAttribute() {}});
    return nodes.get(id);
  };
  node('ai-rating-source-details').textContent = sourceDetails;
  const ctx = vm.createContext({AbortController, document: {getElementById: node}, window: {addEventListener() {}},
    localStorage: {getItem: k => storage.get(k), setItem: (k, v) => storage.set(k, v), removeItem: k => storage.delete(k)},
    navigator: {locks: {request: async (_, fn) => fn()}}, crypto: {randomUUID: () => 'op-1'},
    TaskSwitch: {owner: () => 'task', generation: () => 1, blocked: () => false}, setTimeout, clearTimeout,
    AcceptOperation: {blocked: () => acceptBlocked},
    fetchJSON: () => new Promise(() => {})});
  ctx.globalThis = ctx;
  vm.runInContext(source, ctx);
  ctx.ArchiveOperation.configure({getData: () => ({job_id: 'task', ...data}), update() {}, busy() {}, toast() {}, complete: async () => {}});
  ctx.ArchiveOperation.sync();
  return {row: node('ai-archive-operation'), title: node('ai-archive-operation-title'), node, api: ctx.ArchiveOperation};
}

for (const mode of ['rate', 'copy', 'move']) {
  test(`${mode}：没有任何文件操作时整行隐藏`, () => {
    const h = harness({data: {mode}});
    assert.equal(h.row.hidden, true);
    assert.equal(h.row.dataset.empty, '1');
  });
  test(`${mode}：有历史收据时显示「最近一次…」与详情`, () => {
    const h = harness({data: {mode, last_operation: {kind: mode === 'rate' ? 'write' : 'archive', mode, operation_id: 'old-1', can_undo: true}}});
    assert.equal(h.row.hidden, false);
    assert.equal(h.row.dataset.empty, '');
    assert.equal(h.title.textContent, mode === 'rate' ? '最近一次打星' : mode === 'move' ? '最近一次移动' : '最近一次复制');
    assert.match(h.node('ai-archive-operation-error').textContent, /操作编号：old-1/);
  });
}

test('重启后待确认（浏览器保存的未完成操作）显示「归档状态待确认」与「查看当前进度」', () => {
  const h = harness({data: {mode: 'copy'}, stored: {job_id: 'task', operation_id: 'pending-1', pipeline: true, action: '复制'}});
  assert.equal(h.row.hidden, false);
  assert.equal(h.title.textContent, '归档状态待确认');
  assert.equal(h.node('btn-ai-archive-check').hidden, false);
});

test('接受建议待确认时显示，不当作空状态', () => {
  const h = harness({data: {mode: 'rate'}, acceptBlocked: true});
  assert.equal(h.row.hidden, false);
  assert.equal(h.title.textContent, '建议保存状态待确认');
});

test('撤销收据（完成与部分完成）显示撤销结果', () => {
  for (const [result, title] of [[{restored: ['a', 'b'], failed: []}, '撤销已完成'], [{restored: ['a'], failed: ['b']}, '撤销部分完成']]) {
    const h = harness({data: {mode: 'move'}});
    assert.equal(h.row.hidden, true);
    h.api.recordUndo('task', 'undo-1', result);
    assert.equal(h.row.hidden, false);
    assert.equal(h.title.textContent, title);
    assert.match(h.node('ai-archive-operation-text').textContent, /已还原/);
  }
});

test('空状态下原片核对有内容时保留详情入口', () => {
  const h = harness({data: {mode: 'rate'}, sourceDetails: '任务原片目录：/x'});
  assert.equal(h.row.hidden, false);
  assert.equal(h.row.dataset.empty, '1');
});

test('进行中：写入回执后显示真实状态', () => {
  const h = harness({data: {mode: 'copy'}, stored: {job_id: 'task', operation_id: 'run-1', pipeline: true, action: '复制'}});
  assert.equal(h.row.hidden, false);
  assert.notEqual(h.title.textContent, '尚未执行');
});

test('初始标记为隐藏，避免首屏闪现「尚未执行」', () => {
  const html = readFileSync(new URL('../static/index.html', import.meta.url), 'utf8');
  assert.match(html, /<div id="ai-archive-operation"[^>]*data-empty="1" hidden>/);
});
