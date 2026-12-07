import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import test from 'node:test';
import vm from 'node:vm';

const source = readFileSync(new URL('../static/onboarding.js', import.meta.url), 'utf8');
const flush = () => new Promise(resolve => setImmediate(resolve));
function harness({saved = {seen: [], dismissed: false}, storage = new Map(), failRead = false, failWrite = false,
  failLocalWrite = false, waitRead} = {}) {
  const nodes = new Map(), requests = [], messages = [], tours = [], timers = new Map(), listeners = {};
  let sequence = 0, blockingDialog = false, focused, onMutation;
  const node = () => ({children: [], dataset: {}, listeners: {}, textContent: '', open: false,
    classList: {add() {}, remove() {}}, isConnected: true, getClientRects() { return this.noLayout ? [] : [1]; },
    closest() { return this.inHiddenTree ? this : null; }, matches() { return !!this.disabled; },
    focus() { focused = this; },
    setAttribute() {},
    prepend(child) { this.children.unshift(child); },
    remove() {
      if (this.parentNode) this.parentNode.children = this.parentNode.children.filter(item => item !== this);
      this.parentNode = null;
    },
    appendChild(child) {
      if (child.parentNode) child.parentNode.children = child.parentNode.children.filter(item => item !== child);
      child.parentNode = this; this.children.push(child);
    }, querySelector() { return null; }, addEventListener(type, fn) { this.listeners[type] = fn; },
    showModal() { this.open = true; }, close() { this.open = false; this.listeners.close?.(); }});
  const el = id => { if (!nodes.has(id)) nodes.set(id, node()); return nodes.get(id); };
  const body = node(); body.dataset = {view: 'landing'};
  const ctx = vm.createContext({console, document: {getElementById: el, createElement: node, body,
    querySelector: selector => selector.startsWith('dialog[open]') ? blockingDialog : el(selector)},
    setTimeout: fn => { const id = ++sequence; timers.set(id, fn); return id; }, clearTimeout: id => timers.delete(id),
    queueMicrotask, getComputedStyle: target => ({visibility: target.invisible ? 'hidden' : 'visible'}),
    MutationObserver: class {
      constructor(callback) { this.callback = callback; }
      observe() { onMutation = this.callback; }
      disconnect() { onMutation = undefined; }
    },
    window: {addEventListener: (type, fn) => { listeners[type] = fn; }},
    localStorage: {getItem: key => storage.get(key), setItem: (key, value) => {
      if (failLocalWrite) throw Error('local storage is disabled');
      storage.set(key, value);
    }},
    toast: value => messages.push(value),
    fetchJSON: async (url, options) => {
      requests.push({url, method: options?.method || 'GET', body: options?.body});
      if (!options) { if (waitRead) await waitRead; if (failRead) throw Error('read unavailable'); return saved; }
      if (failWrite) throw Error('disk full');
      return JSON.parse(options.body);
    },
    driver: {js: {driver: options => {
      const popover = {wrapper: node(), closeButton: node(), previousButton: node(), nextButton: node()};
      const instance = {options, popover, drive(index = 0) { this.index = index; options.onPopoverRender(popover); },
        getActiveIndex() { return this.index; },
        destroy(reason = 'api') { options.onDestroyed(null, null, {reason}); }};
      tours.push(instance); return instance;
    }}},
  });
  vm.runInContext(source, ctx);
  const runTimers = () => { const pending = [...timers.values()]; timers.clear(); pending.forEach(fn => fn()); };
  const activateHelp = () => el('onboarding-help').listeners.click();
  const chapters = () => el('onboarding-chapters').children;
  const clickChapter = name => { activateHelp(); chapters().find(button => button.textContent.startsWith(name)).listeners.click(); };
  const posted = () => requests.filter(item => item.method === 'POST').map(item => JSON.parse(item.body));
  return {ctx, api: ctx.Onboarding, el, tours, requests, messages, storage, runTimers, activateHelp, chapters,
    clickChapter, posted, listeners,
    block: () => { blockingDialog = true; onMutation?.(); }, focused: () => focused};
}

test('first launch starts exactly one three-step introduction; completion survives a fresh browser', async () => {
  const first = harness(); await first.api.init(); first.runTimers();
  assert.equal(first.tours.length, 1);
  assert.equal(first.tours[0].options.steps.length, 3);
  assert.equal(first.tours[0].options.steps[0].popover.title, '拾光做什么');
  assert.match(first.tours[0].options.steps[0].popover.description, /文件夹/);
  assert.equal(first.tours[0].options.disableActiveInteraction, true);
  first.tours[0].destroy('done'); await flush();
  const [saved] = first.posted();
  assert.deepEqual(saved, {seen: ['quick-start'], dismissed: false});
  const fresh = harness({saved}); await fresh.api.init(); fresh.runTimers();
  assert.equal(fresh.tours.length, 0);
  fresh.api.viewChanged('processing'); fresh.runTimers();
  fresh.api.viewChanged('landing'); fresh.runTimers();
  assert.equal(fresh.tours.length, 0);
  assert.deepEqual(fresh.posted(), []);
});

test('skip hides the introduction across restarts without falsely completing it', async () => {
  const h = harness(); await h.api.init(); h.runTimers();
  const skip = h.tours[0].popover.wrapper.children.find(button => button.textContent === "跳过入门");
  assert.equal(skip.textContent, '跳过入门');
  skip.listeners.click(); await flush();
  assert.deepEqual(h.posted(), [{seen: [], dismissed: true}]);
  const fresh = harness({saved: h.posted()[0]}); await fresh.api.init(); fresh.runTimers();
  assert.equal(fresh.tours.length, 0);
  fresh.clickChapter('一分钟入门');
  assert.equal(fresh.tours.length, 1);
});

for (const reason of ['close', 'escape']) test(`${reason} stops automatic introduction without writing a completion`, async () => {
  const h = harness(); await h.api.init(); h.runTimers();
  h.tours[0].destroy(reason); await flush();
  assert.deepEqual(h.posted(), [{seen: [], dismissed: true}]);
  assert.equal(h.focused(), h.el('onboarding-help'));
});

test('view transition interrupts a guide; no chapter automatically pops up on navigation', async () => {
  const h = harness(); await h.api.init(); h.runTimers();
  h.api.viewChanged('processing'); await flush();
  h.runTimers(); h.api.viewChanged('arena'); h.runTimers(); h.api.viewChanged('landing'); h.runTimers();
  assert.equal(h.tours.length, 1);
  assert.deepEqual(h.posted(), []);
});

test('refreshing the current page leaves the tour and help menu open', async () => {
  const h = harness(); await h.api.init(); h.runTimers();
  h.api.viewChanged('landing');
  assert.equal(h.api.active(), true);
  assert.equal(h.tours.length, 1);
  h.tours[0].destroy('close');
  h.activateHelp(); h.api.viewChanged('landing');
  assert.equal(h.el('onboarding-menu').open, true);
});

test('chapter directory closes back to the current step and unmounts when inactive', async () => {
  const h = harness(); await h.api.init(); h.runTimers();
  const original = h.tours[0];
  original.index = 1;
  const directory = original.popover.wrapper.children.find(button => button.dataset.uiAct === "tour-menu");
  assert.equal(directory.textContent, "一分钟入门 ▾");
  directory.listeners.click();
  assert.equal(h.el("onboarding-menu").open, true);
  h.el("onboarding-menu-close").listeners.click();
  assert.equal(h.el("onboarding-menu").parentNode, null);
  assert.equal(h.tours.at(-1).index, 1);
  assert.deepEqual(h.posted(), []);
});

test('leaving the home view while preferences load cancels the startup introduction', async () => {
  let resolve;
  const h = harness({waitRead: new Promise(done => { resolve = done; })});
  const ready = h.api.init();
  h.api.viewChanged('processing'); h.api.viewChanged('landing');
  resolve(); await ready; h.runTimers();
  assert.equal(h.tours.length, 0);
});

test('existing users are not forced to take the new introduction, but all chapters remain replayable', async () => {
  const h = harness({saved: {seen: ['landing'], dismissed: false}});
  await h.api.init(); h.runTimers();
  assert.equal(h.tours.length, 0);
  assert.equal(h.chapters().length, 10);
  for (const chapter of h.chapters()) {
    h.activateHelp(); assert.equal(h.api.active(), true); chapter.listeners.click();
    const current = h.tours.at(-1);
    assert.ok(current.options.steps.length >= 2);
    if (!/^(一分钟|导入|API 配置)/.test(chapter.textContent)) assert.ok(current.options.steps.every(step => !step.element));
    current.destroy('close');
  }
  assert.ok(h.tours[6].options.steps.some(step => /只保存决定/.test(step.popover.title)));
  await flush(); assert.deepEqual(h.posted(), []);
  assert.ok(h.requests.every(item => item.url === '/api/preferences/onboarding'));
});

test('current chapter, chapter list, menu close and route changes resolve predictably', async () => {
  const h = harness({saved: {seen: ['landing'], dismissed: false}}); await h.api.init();
  h.api.viewChanged('archive-error');
  assert.match(h.el('onboarding-current-chapter').textContent, /归档受阻/);
  h.activateHelp(); h.el('onboarding-current-chapter').listeners.click();
  assert.match(h.tours.at(-1).options.steps[0].popover.title, /保留/);
  h.tours.at(-1).destroy('done'); await flush();
  assert.deepEqual(h.posted().at(-1), {seen: ['landing', 'archive-error'], dismissed: false});
  h.activateHelp(); h.el('onboarding-menu-close').listeners.click(); await flush();
  assert.equal(h.api.active(), false);
  assert.equal(h.focused(), h.el('onboarding-help'));
  h.activateHelp(); h.api.viewChanged('processing');
  assert.equal(h.api.active(), false);
  assert.match(h.el('onboarding-current-chapter').textContent, /处理中/);
});

test('startup does not cover an open app dialog, or restart after the user opens help', async () => {
  const dialog = harness(); await dialog.api.init(); dialog.block(); dialog.runTimers();
  assert.equal(dialog.tours.length, 0);
  dialog.activateHelp();
  assert.equal(dialog.api.active(), false);
  const manual = harness(); const ready = manual.api.init();
  manual.activateHelp(); manual.el('onboarding-menu-close').listeners.click();
  await ready; manual.runTimers();
  assert.equal(manual.tours.length, 0);
});

test('the initial guide does not cover an open top bar help menu', async () => {
  const h = harness();
  await h.api.init();
  h.el('help-menu').open = true;
  h.runTimers();
  assert.equal(h.tours.length, 0);
});

test('a late task dialog closes the tutorial or menu without saving progress or taking focus', async () => {
  const tour = harness(); await tour.api.init(); tour.runTimers();
  tour.block(); await flush();
  assert.equal(tour.api.active(), false);
  assert.deepEqual(tour.posted(), []);
  assert.equal(tour.focused(), undefined);
  const menu = harness(); await menu.api.init(); menu.activateHelp();
  menu.block(); await flush();
  assert.equal(menu.api.active(), false);
  assert.equal(menu.focused(), undefined);
});

test('a same-profile window can dismiss already open automatic introduction', async () => {
  const h = harness(); await h.api.init(); h.runTimers();
  assert.equal(h.api.active(), true);
  h.storage.set('pianke.onboarding.v1', JSON.stringify({seen: [], dismissed: true}));
  h.listeners.storage({key: 'pianke.onboarding.v1'});
  assert.equal(h.api.active(), false);
  assert.deepEqual(h.posted(), []);
});

test('API guide has six safe steps and preserves old progress and skip-all settings', async () => {
  const saved = {seen: ['landing', 'arena'], dismissed: true};
  const h = harness({saved}); await h.api.init(); h.runTimers();
  assert.equal(h.tours.length, 0);
  h.clickChapter('API 配置');
  const tour = h.tours.at(-1);
  assert.equal(tour.options.steps.length, 6);
  assert.equal(tour.options.disableActiveInteraction, true);
  const text = tour.options.steps.map(step => step.popover.description).join(' ');
  for (const term of ['可能计费', '不保证翻倍', '共享额度分组', '隐私政策', '同一模型', '异常重试另计']) assert.ok(text.includes(term));
  assert.ok(tour.options.steps.some(step => step.element?.()));
  assert.deepEqual(tour.popover.wrapper.children.map(button => button.dataset.uiAct), ["tour-menu"]);
  tour.destroy('done'); await flush();
  assert.equal(h.focused(), h.el('onboarding-help'));
  assert.deepEqual(JSON.parse(h.requests.at(-1).body), {seen: ['landing', 'arena', 'api'], dismissed: true});
  assert.ok(h.requests.every(item => item.url === '/api/preferences/onboarding'));
  const fresh = harness({saved: JSON.parse(h.requests.at(-1).body)});
  await fresh.api.init(); fresh.runTimers();
  assert.equal(fresh.tours.length, 0);
  fresh.clickChapter('API 配置');
  assert.equal(fresh.tours.length, 1);
});

test('API chapter replay outside home does not highlight controls or change the page', async () => {
  const h = harness({saved: {seen: [], dismissed: true}});
  await h.api.init(); h.api.viewChanged('processing'); h.runTimers();
  h.clickChapter('API 配置');
  assert.ok(h.tours.at(-1).options.steps.every(step => !step.element));
  assert.ok(h.requests.every(item => item.url === '/api/preferences/onboarding'));
});

test('unavailable steps stay readable without spotlighting hidden, disabled, or disconnected anchors', async () => {
  const h = harness({saved: {seen: ['landing'], dismissed: false}}); await h.api.init();
  h.api.viewChanged('ai-review'); h.clickChapter('AI 结果');
  const write = h.tours[0].options.steps.find(step => /写入／归档/.test(step.popover.title));
  const target = h.el('#btn-ai-apply');
  assert.equal(write.element(), target);
  for (const property of ['inHiddenTree', 'disabled', 'noLayout', 'invisible']) {
    target[property] = true; assert.equal(write.element(), undefined); target[property] = false;
  }
  target.isConnected = false;
  assert.equal(write.element(), undefined);
  assert.match(write.popover.description, /继续原操作/);
  assert.deepEqual(h.posted(), []);
});

test('read and write failures are visible, and browser recovery remains available', async () => {
  const failed = harness({failRead: true}); await failed.api.init(); failed.runTimers();
  assert.equal(failed.tours.length, 0);
  assert.match(failed.messages[0], /读取失败/);
  const h = harness({failWrite: true}); await h.api.init(); h.runTimers(); h.tours[0].destroy('done'); await flush();
  assert.match(h.messages[0], /暂未保存.*disk full/);
  assert.deepEqual(JSON.parse(h.storage.get('pianke.onboarding.v1')).seen, ['quick-start']);
});

test('when both storage methods fail, progress is only held in the current window', async () => {
  const h = harness({failWrite: true, failLocalWrite: true}); await h.api.init(); h.runTimers();
  h.tours[0].destroy('done'); await flush();
  h.api.viewChanged('processing'); h.api.viewChanged('landing'); h.runTimers();
  assert.equal(h.tours.length, 1);
  assert.match(h.messages[0], /只保留到本次窗口关闭/);
  assert.equal(h.storage.size, 0);
});

test('arena hotkeys cannot execute photo choices while guide or help menu is active', () => {
  const app = readFileSync(new URL('../static/app.js', import.meta.url), 'utf8');
  const start = app.indexOf('document.addEventListener("keydown", (e) => {', app.indexOf('// 键盘'));
  const end = app.indexOf('// 完成页', start);
  let listener, active = true, helpOpen = false;
  const decisions = [];
  const context = vm.createContext({globalThis: {Onboarding: {active: () => active}},
    document: {addEventListener: (type, fn) => listener = fn,
      querySelector: selector => helpOpen && selector.includes('details.menu[open]')},
    $: id => id === 'ai-operation-menu' ? null : ({hidden: true, classList: {contains: name => id === 'lightbox' && name === 'hidden'}}),
  });
  vm.runInContext(app.slice(app.indexOf('function reviewKeyboardBlocked()'), end), context);
  context.arenaPage = {keyboard(event) { if (!context.reviewKeyboardBlocked()) decisions.push(event.key); }};
  for (const key of ['ArrowLeft', 'ArrowRight', 'ArrowUp', 'ArrowDown', 's', 'z', '[', ']']) {
    listener({key, target: {tagName: 'BUTTON'}, preventDefault() {}});
  }
  assert.deepEqual(decisions, []);
  active = false; helpOpen = true; listener({key: 'ArrowLeft', target: {tagName: 'BUTTON'}});
  assert.deepEqual(decisions, []);
  helpOpen = false; listener({key: 'ArrowLeft', target: {tagName: 'BUTTON'}});
  assert.deepEqual(decisions, ['ArrowLeft']);
});
