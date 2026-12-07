// 归档受阻页（规格 11 / 预览 archive-error）：按张计数只用后端 archive_photos；缺字段时回退按组，不编数字。
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import vm from 'node:vm';
import test from 'node:test';

const app = readFileSync(new URL('../static/app.js', import.meta.url), 'utf8');
const code = app.slice(app.indexOf('let archiveActionBusy'), app.indexOf('$("archive-error-recheck")?.addEventListener'));
function render(session, error = null) {
  const nodes = new Map();
  const node = id => { if (!nodes.has(id)) nodes.set(id, {textContent: '', dataset: {}, hidden: false, disabled: false}); return nodes.get(id); };
  const ctx = vm.createContext({$: node, lastJobs: [], lastSession: null, showView() {}, setStatus() {},
    TaskSwitch: {owner: () => 'arch', blocked: () => false}});
  vm.runInContext(code, ctx);
  ctx.showArchiveIncomplete(session, error);
  return id => node(id).textContent;
}
const base = {job_id: 'arch', ready: true, engine: 'fast', mode: 'move', folder: '/photos/海边漫步', archive_root: '/Volumes/归档盘/2026',
  total_groups: 20, finished_groups: 20, applied_groups: 16};

test('move interrupted by a disconnected disk: per-photo counts, reason and guidance from real fields', () => {
  const t = render({...base, archive_photos: {total: 73, done: 61}, archive_target: 'missing'});
  assert.equal(t('archive-error-complete'), '61 / 73 张（含配对 RAW 与 XMP）');
  assert.equal(t('archive-error-incomplete'), '12 张：目标盘不可写入');
  assert.equal(t('archive-error-message'), '目标盘在移动途中断开。已完成的文件已记录，没有被覆盖或删除。');
  assert.equal(t('archive-error-guidance'), '先重新连接归档盘。不要自行重复提交移动，用下面的「重试归档」接着已有记录继续。');
  assert.equal(t('archive-error-operation'), '移动到 /Volumes/归档盘/2026');
});

test('writable target: no disk-failure claim, plain remaining count', () => {
  const t = render({...base, mode: 'copy', archive_photos: {total: 10, done: 7}, archive_target: 'writable'});
  assert.equal(t('archive-error-incomplete'), '3 张');
  assert.doesNotMatch(t('archive-error-message'), /断开/);
  assert.equal(t('archive-error-guidance'), '检查原目标目录后，用「重试归档」接着已有记录继续。');
});

test('missing or inconsistent photo counts fall back to groups instead of inventing numbers', () => {
  for (const photos of [undefined, {total: 0, done: 0}, {total: 5, done: 9}, {total: '5', done: 1}]) {
    const t = render({...base, archive_photos: photos, archive_target: 'missing'});
    assert.equal(t('archive-error-complete'), '16 / 20 组');
    assert.equal(t('archive-error-incomplete'), '4 组');
    assert.doesNotMatch(t('archive-error-message'), /断开/);
  }
});

test('backend error message still wins over derived wording', () => {
  const t = render({...base, archive_photos: {total: 73, done: 61}, archive_target: 'missing'}, new Error('归档身份无效'));
  assert.equal(t('archive-error-message'), '归档身份无效');
});
