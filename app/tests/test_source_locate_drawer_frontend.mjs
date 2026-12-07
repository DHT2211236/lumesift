// 回归：在「写入／归档」抽屉里点「重新定位原片…」时，进度与错误必须显示在抽屉内。
// 此前只写到选片页的 #ai-source-match，被模态抽屉挡住，用户点了没有任何反馈（第 9 轮 W22 截图）。
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import vm from 'node:vm';
import test from 'node:test';

const src = readFileSync(new URL('../static/rating-write-source.js', import.meta.url), 'utf8');
const html = readFileSync(new URL('../static/index.html', import.meta.url), 'utf8');

function node() {
  return {textContent: '', title: '', hidden: true, disabled: false, listeners: {},
    addEventListener(type, fn) { this.listeners[type] = fn; }};
}

function setup({browse}) {
  const ids = ['ai-rating-source', 'ai-rating-source-text', 'btn-ai-rating-source-check', 'ai-rating-source-details',
    'ai-rating-write-result', 'btn-ai-source-locate', 'ai-source-choice', 'ai-source-candidate', 'ai-source-match',
    'btn-ai-source-use', 'btn-ai-source-cancel', 'op-source-status'];
  const els = Object.fromEntries(ids.map(id => [id, node()]));
  const data = {job_id: 'job-1', mode: 'rate', source_location_available: true,
    photo_items: [{photo_id: 'p1', rating_decision: {version: 1}, can_write_rating: true}]};
  const fetchJSON = async (url) => {
    if (url === '/api/ai_review/ratings/source') {
      return {ok: true, job_id: 'job-1', blocked: [{photo_id: 'p1', code: 'source_offline', reason: '原片未连接'}],
        summary: {pending: 1}, sources: [{code: 'source_offline', folder: '/Volumes/旧盘/海边漫步'}]};
    }
    if (url === '/api/browse_folder') return browse();
    throw new Error('意外请求 ' + url);
  };
  const ctx = {globalThis: null, fetchJSON, crypto: {randomUUID: () => 'req-1'}, JSON, Error, Map, Set, Promise, console};
  ctx.globalThis = ctx;
  vm.createContext(ctx);
  vm.runInContext(src, ctx);
  const api = ctx.RatingWriteSource;
  const ui = {element: id => els[id] || null, data: () => data, targets: d => d.photo_items, active: () => true,
    busy: () => false, update: () => api.sync(), toast: () => {}};
  api.configure(ui);
  return {api, els};
}

const settle = () => new Promise(r => setTimeout(r, 0));

test('index.html 的抽屉「原片目录无法访问」横幅里有状态行，且默认隐藏', () => {
  const banner = html.slice(html.indexOf('id="op-offline"'), html.indexOf('id="ai-operation-mode"'));
  assert.match(banner, /id="op-source-status"[^>]*role="status"[^>]*hidden/);
});

test('选择文件夹失败时，错误显示在抽屉状态行，不只在被挡住的选片页', async () => {
  const {api, els} = setup({browse: async () => { throw new Error('未找到 zenity，请安装：sudo apt install zenity'); }});
  await api.prepare(); await settle();
  await api.locate(); await settle();
  assert.equal(els['ai-source-match'].textContent, '未找到 zenity，请安装：sudo apt install zenity');
  assert.equal(els['op-source-status'].textContent, '未找到 zenity，请安装：sudo apt install zenity');
  assert.equal(els['op-source-status'].hidden, false);
});

test('用户取消选择后，抽屉状态行清空并隐藏', async () => {
  const {api, els} = setup({browse: async () => ({cancelled: true})});
  await api.prepare(); await settle();
  await api.locate(); await settle();
  assert.equal(els['op-source-status'].textContent, '');
  assert.equal(els['op-source-status'].hidden, true);
});

test('没有抽屉状态行的页面（旧模板）不报错', async () => {
  const {api, els} = setup({browse: async () => { throw new Error('x'); }});
  delete els['op-source-status'];
  await api.prepare(); await settle();
  await api.locate(); await settle();
  assert.equal(els['ai-source-match'].textContent, 'x');
});
