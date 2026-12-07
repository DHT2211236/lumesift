import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import vm from "node:vm";
import test from "node:test";

const source = readFileSync(new URL("../static/app.js", import.meta.url), "utf8");
const acceptSource = source.slice(source.indexOf("async function acceptAllAi("), source.indexOf("async function applyAiDecisions("));

function harness(fetchJSON) {
  const messages = [], rendered = [], busy = [], button = {};
  const before = { job_id: "fixture-job", groups: [
    { index: 0, finished: false, applied: false, review_status: "pending", can_accept_ai: true },
    { index: 1, finished: false, applied: false, review_status: "pending", can_accept_ai: false },
  ] };
  const context = vm.createContext({
    aiReviewData: before, aiRedoSet: new Set([1]), aiAcceptBusy: false,
    $: () => button, fetchJSON,
    aiReviewCounts: () => ({ writableGroups: 1, skippedGroups: 1, pendingArena: 0, complete: false }),
    aiGroupCanAccept: g => g.can_accept_ai,
    confirmDialog: async () => true,
    setAiBusy: value => busy.push(value), updateAiReviewActions() {}, refreshTasks() {},
    renderAiReview: data => rendered.push(data), toast: message => messages.push(message),
    sleep: async () => {}, setTimeout, clearTimeout, console,
  });
  vm.runInContext(acceptSource, context);
  return { context, messages, rendered, busy, button };
}
const review = { job_id: "fixture-job", ready: true, groups: [
  { index: 0, finished: true, applied: false, review_status: "confirmed" },
  { index: 1, finished: false, applied: false, review_status: "pending" },
] };

test("saved response renders its snapshot without a second request", async () => {
  const calls = [];
  const h = harness(async (url, opts) => {
    calls.push({ url, opts });
    if (opts?.method === "POST") return { ok: true, accepted: 1, skipped: [{}], review };
    throw new TypeError("Load failed");
  });
  await h.context.acceptAllAi();
  assert.equal(calls.length, 1);
  assert.equal(h.rendered[0], review);
  assert.match(h.messages.at(-1), /已接受 1 组/);
  assert.deepEqual(h.busy, [true, false]);
});

test("lost POST response checks saved state instead of resending the mutation", async () => {
  const calls = [];
  const h = harness(async (url, opts) => {
    calls.push({ url, opts });
    if (opts?.method === "POST") throw new TypeError("Load failed");
    return review;
  });
  await h.context.acceptAllAi();
  assert.equal(calls.filter(x => x.opts?.method === "POST").length, 1);
  assert.equal(h.rendered[0], review);
  assert.match(h.messages.at(-1), /已保存|已接受|已确认/);
  assert.doesNotMatch(h.messages.at(-1), /接受建议失败/);
});

test("unreachable service reports an unknown outcome and always unlocks", async () => {
  const calls = [];
  const h = harness(async (url, opts) => { calls.push({ url, opts }); throw new TypeError("Load failed"); });
  await h.context.acceptAllAi();
  assert.equal(calls.filter(x => x.opts?.method === "POST").length, 1);
  assert.match(h.messages.at(-1), /核实|确认.*状态|连接/);
  assert.doesNotMatch(h.messages.at(-1), /已接受|已保存/);
  assert.equal(h.busy.at(-1), false);
});

test("HTTP errors retain the backend explanation", async () => {
  const h = harness(async () => { const e = new Error("任务已切换，请刷新"); e.status = 409; throw e; });
  await h.context.acceptAllAi();
  assert.match(h.messages.at(-1), /任务已切换/);
  assert.equal(h.rendered.length, 0);
});

test("recovery never uses another task's state as proof of success", async () => {
  const h = harness(async (url, opts) => {
    if (opts?.method === "POST") throw new TypeError("Load failed");
    return { ...review, job_id: "another-job" };
  });
  await h.context.acceptAllAi();
  assert.equal(h.rendered.length, 0);
  assert.doesNotMatch(h.messages.at(-1), /已接受|已保存/);
});

test("a successful legacy response stays successful when refresh is unreachable", async () => {
  let posts = 0;
  const h = harness(async (url, opts) => {
    if (opts?.method === "POST") { posts++; return { ok: true, accepted: 1, skipped: [] }; }
    throw new TypeError("Load failed");
  });
  await h.context.acceptAllAi();
  assert.equal(posts, 1);
  assert.match(h.messages.at(-1), /已保存.*刷新/);
  assert.doesNotMatch(h.messages.at(-1), /接受建议失败/);
});

test("unchanged state after a failed POST is not reported as saved", async () => {
  const h = harness(async (url, opts) => {
    if (opts?.method === "POST") throw new TypeError("Load failed");
    return { job_id: "fixture-job", ready: true, groups: [{ index: 0, finished: false, review_status: "pending" }] };
  });
  await h.context.acceptAllAi();
  assert.match(h.messages.at(-1), /尚未核实本次保存/);
  assert.doesNotMatch(h.messages.at(-1), /已接受|已保存/);
});

test("rapid double clicks issue only one mutation", async () => {
  let posts = 0, release;
  const h = harness(async () => { posts++; return new Promise(resolve => { release = resolve; }); });
  const first = h.context.acceptAllAi();
  await Promise.resolve();
  await h.context.acceptAllAi();
  release({ ok: true, accepted: 1, skipped: [], review });
  await first;
  assert.equal(posts, 1);
  assert.equal(h.context.aiAcceptBusy, false);
});

test("recovery retries read-only network errors with a finite limit", async () => {
  let gets = 0, posts = 0;
  const h = harness(async (url, opts) => {
    if (opts?.method === "POST") { posts++; throw new TypeError("Load failed"); }
    if (++gets < 3) throw new TypeError("Load failed");
    return review;
  });
  await h.context.acceptAllAi();
  assert.equal(posts, 1);
  assert.equal(gets, 3);
  assert.equal(h.rendered[0], review);
});
