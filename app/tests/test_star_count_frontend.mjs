// 打星计数（规格 06 §三.7 / §三.9）：截取真实的 reviewFileOperationSummary 与 OperationMenu 运行。
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import vm from 'node:vm';
import test from 'node:test';

const app = readFileSync(new URL('../static/app.js', import.meta.url), 'utf8');
const fn = name => { const i = app.indexOf(`function ${name}(`); return app.slice(i, app.indexOf('\n}\n', i) + 3); };
const summarySrc = fn('reviewFileOperationSummary');
const helpers = fn('scoreComplete') + fn('photoIdKnown') + fn('ratingWriteCompleted');
const FOLDER = '/Volumes/照片库/2026/海边漫步';

function photo(i, extra = {}) {
  const path = `${FOLDER}/_DSF${6300 + i}.RAF`;
  return {photo_id: `p${i}`, path, can_write_rating: true, score_accepted: true,
    score: {stars: 4, level: '高'}, rating_decision: {version: `v${i}`}, ...extra};
}
// 5 张已接受、1 张已接受且保留原星级、1 张已写入、1 张未接受、1 张评级失败
function data() {
  return {job_id: 'drawer', source_location_available: true, selection_config: {},
    photo_items: [photo(1), photo(2), photo(3), photo(4), photo(5),
      photo(6, {preserve_original: true}),
      photo(7, {applied: true}),
      // 后端 rating_view：can_write_rating = 身份已知且决定有效（已接受）；未接受与评级失败的照片为 false。
      photo(8, {score_accepted: false, rating_decision: null, can_write_rating: false}),
      photo(9, {score: {}, rating_decision: null, can_supplement: true, score_accepted: false, can_write_rating: false})]};
}
function summary(mode, snapshot, d = data()) {
  const ctx = vm.createContext({lastSession: null, RatingWriteSource: {snapshot: () => snapshot}});
  vm.runInContext(helpers + summarySrc, ctx);
  return ctx.reviewFileOperationSummary(mode, d);
}
const online = {sources: [{folder: FOLDER, code: 'ok'}], blocked: []};
const offline = {sources: [{folder: FOLDER, code: 'source_offline'}],
  blocked: [1, 2, 3, 4, 5, 6].map(i => ({photo_id: `p${i}`, code: 'source_offline', reason: '原片所在磁盘未连接'}))};

test('helpers slice is the real implementation', () => {
  for (const name of ['scoreComplete', 'photoIdKnown', 'ratingWriteCompleted', 'reviewFileOperationSummary'])
    assert.ok(fn(name).startsWith(`function ${name}(`) && fn(name).length > 60, name);
});

test('online rate: 本次可处理 = 已接受(不含保留原星级) − 受阻, 保留原星级单独计数', () => {
  const s = summary('rate', online);
  assert.equal(s.writable, 5); assert.equal(s.readyToPreserve, 1); assert.equal(s.ready, 6);
  assert.equal(s.kept, 1); assert.equal(s.blocked, 0); assert.equal(s.written, 1);
  assert.equal(s.failed, 1);
});

test('offline rate: 已接受的照片全部算作受阻，本次可处理为 0，受阻不重复计入保留原星级', () => {
  for (const snap of [offline, {sources: offline.sources, blocked: []}]) { // 后端逐张 blocked 或仅目录离线
    const s = summary('rate', snap);
    assert.equal(s.writable, 0); assert.equal(s.ready, 0); assert.equal(s.blocked, 5);
    assert.equal(s.blockedPreserved, 1); assert.equal(s.kept, 1); assert.match(s.offline, /海边漫步/);
    assert.equal(s.writable, 5 - s.blocked);
  }
});

test('partial blockers: a missing primary is blocked; a blocked preserved photo only removes the confirmation', () => {
  const s = summary('rate', {sources: online.sources, blocked: [{photo_id: 'p2', code: 'primary_missing', reason: '原片缺失'}]});
  assert.deepEqual([s.writable, s.blocked, s.readyToPreserve, s.reason], [4, 1, 1, '原片缺失']);
  const t = summary('rate', {sources: online.sources, blocked: [{photo_id: 'p6', code: 'primary_missing', reason: '原片缺失'}]});
  assert.deepEqual([t.writable, t.blocked, t.readyToPreserve, t.blockedPreserved], [5, 0, 0, 1]);
});

test('copy/move scope mirrors backend _apply_scored_group: accepted (incl. preserved), not yet archived', () => {
  // 后端只归档 valid_decision 的照片（保留原星级的照片按原星级归档），已完成的跳过。
  const c = summary('copy', online);
  assert.deepEqual([c.ready, c.writable, c.blocked, c.readyToPreserve], [6, 6, 0, 0]);
  const s = summary('move', offline);
  assert.deepEqual([s.ready, s.blocked, s.blockedPreserved], [0, 6, 0]);
  assert.equal(s.ready, 6 - s.blocked); // 本次可处理 = 已接受 − 受阻
});

test('levels_0123 layout: photos without an archive level are skipped like the backend', () => {
  const d = data();
  d.selection_config = {archive_layout: 'levels_0123'};
  d.photo_items.forEach((item, i) => { if (i < 4) item.archive_level = i; });
  const c = summary('copy', online, d);
  assert.equal(c.ready, 4); assert.equal(c.blocked, 0);
});

test('unchecked source never claims processable photos', () => {
  const s = summary('rate', null);
  assert.deepEqual([s.ready, s.writable, s.blocked, s.reason], [0, 0, 0, '正在核对原片']);
});

// ---- 抽屉：三格与主按钮 N 同源 ----
const menuSrc = readFileSync(new URL('../static/operation-menu.js', import.meta.url), 'utf8');
const html = readFileSync(new URL('../static/index.html', import.meta.url), 'utf8');
const drawerIds = [...html.slice(html.indexOf('<aside id="ai-operation-menu"'), html.indexOf('<div id="toasts"')).matchAll(/\bid="([^"]+)"/g)].map(m => m[1]).slice(1);
function drawer(plan, mode = 'rate') {
  const nodes = new Map();
  const node = id => { if (!nodes.has(id)) nodes.set(id, {id, dataset: {}, textContent: '', parentNode: null, handlers: {},
    get parentElement() { return this.parentNode; }, get isConnected() { return this.id === 'layer' || (this.parentNode?.isConnected ?? false); },
    querySelector: sel => sel.startsWith('#') ? node(sel.slice(1)) : {focus() {}}, querySelectorAll: sel => sel === '[id]' ? drawerIds.map(node) : [],
    contains(item) { return !!item && (item === this || this.contains(item.parentNode)); }, remove() { this.parentNode = null; },
    before(item) { this.parentNode.insertBefore(item, this); }, after(item) { this.parentNode.append(item); },
    append(...items) { for (const item of items) item.parentNode = this; }, insertBefore(item) { this.append(item); },
    replaceChildren() {}, focus() {}, setAttribute(k, v) { this[k] = v; }, addEventListener(k, f) { this.handlers[k] = f; }}); return nodes.get(id); };
  node('layer').append(node('ai-operation-menu'), node('ai-operation-scrim'));
  node('ai-operation-menu').append(...drawerIds.map(node));
  node('op-config').append(node('op-check-field'), node('op-last'), node('op-offline'), node('op-pending'), node('ai-operation-destination'));
  node('op-check-field').append(node('op-check-mode'));
  node('op-active').append(node('op-progress-actions'));
  node('op-progress-actions').append(node('op-check'), node('op-stop'));
  const ctx = vm.createContext({document: {getElementById: node, createComment: id => node(`c-${id}`), createDocumentFragment: () => ({append() {}}),
    addEventListener() {}, querySelector: () => null}, crypto: {randomUUID: () => 'x'},
    TaskSwitch: {generation: () => 1, blocked: () => false}, ArchiveOperation: {blocked: () => false, show() {}, policyContext: () => null},
    fetchJSON: async () => ({})});
  vm.runInContext(menuSrc, ctx);
  ctx.OperationMenu.configure({getData: () => ({job_id: 'drawer', photo_items: []}), busy: () => false, toast() {}, active: () => true,
    defaultMode: () => mode, merged: () => false, output: (_, r) => r, destination: (_, r) => r, confirmMove: async () => true,
    summary: m => ({kept: 0, blocked: 0, written: 0, pending: 0, failed: 0, ...plan(m)}), render() {}, execute: async () => {}});
  ctx.OperationMenu.open();
  return {node, sync: () => ctx.OperationMenu.sync()};
}
const nOf = text => Number(text.match(/(\d+) 张/)?.[1]);

for (const [label, plan, cells, button] of [
  ['online with one preserved', () => ({ready: 6, readyToPreserve: 1, kept: 1}), ['5', '1', '0'], '开始打星 5 张 · 保留 1 张'],
  ['offline: everything accepted is blocked', () => ({ready: 0, readyToPreserve: 0, kept: 1, blocked: 5}), ['0', '1', '5'], '开始打星 0 张'],
  ['nothing preserved', () => ({ready: 8, readyToPreserve: 0, kept: 0, blocked: 1}), ['8', '0', '1'], '开始打星 8 张'],
]) test(`drawer cells and main button agree: ${label}`, () => {
  const d = drawer(plan);
  assert.deepEqual(['op-ready-count', 'op-kept-count', 'op-blocked-count'].map(id => String(d.node(id).textContent)), cells);
  const run = d.node('btn-ai-operation-run');
  assert.equal(run.textContent, button);
  assert.equal(nOf(run.textContent), Number(d.node('op-ready-count').textContent)); // N = 本次可处理
  assert.equal(run.disabled, Number(cells[0]) === 0 && !plan().readyToPreserve);
});

test('copy mode keeps preserved photos in 本次可处理 (they are copied, not merely confirmed)', () => {
  const d = drawer(() => ({ready: 6, readyToPreserve: 1, kept: 1}), 'copy');
  assert.equal(String(d.node('op-ready-count').textContent), '6');
  assert.equal(d.node('btn-ai-operation-run').textContent, '开始复制 6 张');
});

test('accepted photos without a known identity are counted as blocked, not silently dropped', () => {
  const d = data();
  // 后端 rating_view：photo_id 为 null、photo_id_known 为 false、can_write_rating 为 false，但已有接受决定。
  d.photo_items.push(photo(10, {photo_id: null, photo_id_known: false, can_write_rating: false}),
    photo(11, {photo_id: null, photo_id_known: false, can_write_rating: false, preserve_original: true}));
  const s = summary('rate', online, d);
  assert.deepEqual([s.writable, s.blocked, s.blockedPreserved, s.identityUnknown], [5, 1, 1, 2]);
  assert.match(s.reason, /无法确认原片身份/);
  const c = summary('copy', online, d);
  assert.deepEqual([c.ready, c.blocked], [6, 2]);
  // 未接受（无决定版本）的身份未知照片不算受阻
  const e = data(); e.photo_items.push(photo(12, {photo_id: null, photo_id_known: false, can_write_rating: false, rating_decision: null}));
  assert.equal(summary('rate', online, e).blocked, 0);
});
