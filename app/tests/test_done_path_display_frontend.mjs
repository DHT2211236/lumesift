// CP9：完成页长归档路径不新增样式——中段省略到与预览示例相当的长度，完整路径保留在 data-tip／title。
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import vm from 'node:vm';
import test from 'node:test';
const app = readFileSync(new URL('../static/app.js', import.meta.url), 'utf8');
const listeners = {};
const ctx = vm.createContext({document: {addEventListener: (type, fn) => { listeners[type] = fn; }, createElement: () => ({tag: 'wbr'})}});
vm.runInContext(app.slice(app.indexOf('function compactPath('), app.indexOf('async function renderDonePage(')), ctx);

test('短路径原样显示（预览示例）', () => {
  assert.equal(ctx.compactPath('/Volumes/归档盘/摄影作品/2026/城市夜景'), '/Volumes/归档盘/摄影作品/2026/城市夜景');
});
test('长路径保留开头与末段、中段省略，不超过 40 字', () => {
  for (const p of ['/tmp/lumesift-fixture/归档盘/摄影作品/拾光归档-1b9c45c522bb466fa19c89affba96a97',
                   '/Users/someone/Pictures/2026/客户/婚礼/拾光归档-51461732a206455eb3cd55e5c92c1326']) {
    const r = ctx.compactPath(p);
    assert.ok(r.length <= 40, r);
    assert.ok(r.startsWith(p.split('/').slice(0, 2).join('/') + '/…/'), r);
    assert.match(r, /拾光归档-/);
  }
  assert.equal(ctx.compactPath('/a/b/c/归档'), '/a/b/c/归档');
});
test('完整路径写入 data-tip 与 title；不再依赖新增的 #done-sub 样式', () => {
  assert.match(app, /sub\.dataset\.tip = sub\.title = where/);
  assert.doesNotMatch(readFileSync(new URL('../static/style.css', import.meta.url), 'utf8'), /#done-sub/);
});

function fakeSub() {
  const attrs = {};
  return {id: 'done-sub', dataset: {}, textContent: '', children: [],
    setAttribute(k, v) { attrs[k] = String(v); }, getAttribute: k => attrs[k] ?? null, removeAttribute(k) { delete attrs[k]; },
    replaceChildren(...nodes) { this.children = nodes; this.textContent = nodes.map(n => typeof n === 'string' ? n : '').join(''); },
    closest(sel) { return sel === '#done-sub' ? this : null; }, attrs};
}

test('CP11 缩写路径可用键盘、点按在原位切换完整路径', () => {
  const sub = fakeSub();
  const full = '/tmp/lumesift-fixture/归档盘/摄影作品/拾光归档-1b9c45c522bb466fa19c89affba96a97';
  const shown = ctx.compactPath(full);
  ctx.setupDonePathToggle(sub, '基础模式 · 21 张 · 胜出 9 张 · 已复制到 ', shown, full);
  assert.equal(sub.attrs.tabindex, '0'); assert.equal(sub.attrs.role, 'button'); assert.equal(sub.attrs['aria-expanded'], 'false');
  assert.ok(sub.textContent.endsWith(shown));
  listeners.keydown({type: 'keydown', key: 'Enter', target: sub, preventDefault() {}});
  assert.equal(sub.attrs['aria-expanded'], 'true');
  assert.ok(sub.textContent.endsWith(full), sub.textContent);
  assert.equal(sub.children.filter(n => n.tag === 'wbr').length, full.split('/').length - 1, '每个「/」后可折行');
  listeners.keydown({type: 'keydown', key: 'a', target: sub, preventDefault() {}});
  assert.equal(sub.attrs['aria-expanded'], 'true', '其他按键不切换');
  listeners.click({type: 'click', target: sub, preventDefault() {}});
  assert.equal(sub.attrs['aria-expanded'], 'false');
  assert.ok(sub.textContent.endsWith(shown));
});

test('CP11 短路径保持普通文字，不可聚焦', () => {
  const sub = fakeSub();
  ctx.setupDonePathToggle(sub, '基础模式 · 已复制到 ', 'x', '/x/y');
  ctx.setupDonePathToggle(sub, null);
  assert.equal(sub.attrs.tabindex, undefined); assert.equal(sub.attrs.role, undefined);
});
