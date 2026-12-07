import assert from "node:assert/strict";
import fs from "node:fs";
import test from "node:test";
import vm from "node:vm";

const app = fs.readFileSync(new URL("../static/app.js", import.meta.url), "utf8");
const code = app.slice(app.indexOf("let backgroundStartNotice;"), app.indexOf("function taskNoticeKey("));

function harness(view = "tasks") {
  const displayed = new Set(), opened = [], messages = [];
  const context = vm.createContext({
    document: {body: {dataset: {view}}},
    processingJobId: "part-3",
    prevJobStates: new Map(),
    basename: path => path.split("/").pop(),
    workspaceTaskPartName: index => `第${index}部分`,
    openTaskPanel: id => opened.push(id),
    toast: text => messages.push(text),
    $: id => id === "banners" ? {append: notice => displayed.add(notice)}
      : {content: {firstElementChild: {cloneNode() {
        const fields = new Map();
        return {
          dataset: {},
          querySelector(selector) {
            if (!fields.has(selector)) fields.set(selector, {});
            return fields.get(selector);
          },
          remove() { displayed.delete(this); },
        };
      }}}},
  });
  vm.runInContext(code, context);
  return {
    context, displayed, opened, messages,
    update(jobs) {
      context.updateBackgroundStartNotice(jobs);
      context.prevJobStates = new Map(jobs.map(job => [job.job_id, job.status]));
    },
  };
}

const queued = {job_id: "part-3", folder: "/photos/晚霞", part_index: 3, status: "queued", worker_active: false};
const scanning = {...queued, status: "scanning", worker_active: true};

test("a queued part starting in the background opens its own task without triggering a new run", () => {
  const run = harness();
  run.update([queued]);
  assert.equal(run.displayed.size, 0);
  run.update([scanning]);
  run.update([scanning]);
  assert.equal(run.displayed.size, 1);
  const [notice] = run.displayed;
  assert.equal(notice.querySelector("[data-notice-task]").textContent, "晚霞 · 第3部分");
  notice.querySelector('[data-ui-act="notice-open"]').onclick();
  assert.deepEqual(run.opened, ["part-3"]);
  assert.equal(run.displayed.size, 0);
});

test("dismissed, removed and already-visible tasks leave no background banner", () => {
  const foreground = harness("processing");
  foreground.update([queued]);
  foreground.update([scanning]);
  assert.equal(foreground.displayed.size, 0);

  const run = harness();
  run.update([scanning]);
  assert.equal(run.displayed.size, 0, "initial refresh does not replay a background notification");
  run.update([queued]);
  run.update([scanning]);
  const [notice] = run.displayed;
  notice.querySelector('[data-ui-act="notice-later"]').onclick();
  assert.deepEqual(run.opened, []);
  assert.deepEqual(run.messages, ["稍后提醒。任务继续运行。"]);
  run.update([scanning]);
  assert.equal(run.displayed.size, 0);
  run.update([queued]);
  run.update([scanning]);
  assert.equal(run.displayed.size, 1);
  run.update([]);
  assert.equal(run.displayed.size, 0);
});
