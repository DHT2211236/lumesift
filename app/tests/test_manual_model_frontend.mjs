import assert from "node:assert/strict";
import {readFileSync} from "node:fs";
import vm from "node:vm";
import test from "node:test";

const source = readFileSync(new URL("../static/app.js", import.meta.url), "utf8");
const helper = source.slice(source.indexOf("function addManualDecisionModel("), source.indexOf("async function showModelDecision("));

function harness(fetchJSON, initial = "old-model") {
  const input = {value: "", disabled: false, focus() {}}, button = {disabled: false};
  const status = {textContent: ""}, select = {options: [{value: initial, textContent: initial}], value: initial, after() {}};
  select.closest = () => null;
  const details = {querySelector: key => ({input, ".decision-probe": button, ".decision-probe-status": status}[key])};
  const dialog = {isConnected: true};
  button.addEventListener = (_, callback) => { button.click = callback; };
  const context = vm.createContext({document: {createElement: () => details}, fetchJSON});
  vm.runInContext(helper, context);
  context.addManualDecisionModel(dialog, {job_id: "original-job"}, select, (id, label) => {
    if (!select.options.some(o => o.value.toLowerCase() === id.toLowerCase()))
      select.options.push({value: id, textContent: label});
  });
  return {input, button, status, select, dialog};
}

const success = id => ({ok: true, model: id, model_info: {image_verified: true, label: id + " · 图片实测通过 · 评分待验证"}});

test("manual model requires explicit probe and uses the original job", async () => {
  const calls = [];
  const h = harness(async (url, opts) => { calls.push([url, JSON.parse(opts.body)]); return success("glm-4.6v-flash"); });
  h.input.value = " glm-4.6v-flash ";
  assert.equal(calls.length, 0);
  await h.button.click();
  assert.deepEqual(calls, [["/api/llm_probe", {job_id: "original-job", model: "glm-4.6v-flash"}]]);
  assert.equal(h.select.value, "glm-4.6v-flash");
  assert.match(h.status.textContent, /点击.*使用所选模型/);
});

test("a failed probe leaves the chosen model and task unchanged", async () => {
  const h = harness(async () => { throw new Error("无调用权限"); });
  h.input.value = "missing";
  await h.button.click();
  assert.equal(h.select.value, "old-model");
  assert.equal(h.select.options.length, 1);
  assert.match(h.status.textContent, /无调用权限.*进度保留/);
  assert.equal(h.button.disabled, false);
});

test("duplicate clicks share one probe and update an existing option", async () => {
  let finish, calls = 0;
  const h = harness(async () => { calls++; return new Promise(resolve => { finish = resolve; }); });
  h.input.value = "old-model";
  const pending = h.button.click();
  await h.button.click();
  assert.equal(calls, 1);
  assert.equal(h.input.disabled, true);
  finish(success("old-model"));
  await pending;
  assert.equal(h.select.options.length, 1);
  assert.match(h.select.options[0].textContent, /图片实测通过/);
});

test("late probe replies cannot modify a closed dialog", async () => {
  let finish;
  const h = harness(async () => new Promise(resolve => { finish = resolve; }));
  h.input.value = "photo";
  const pending = h.button.click();
  h.dialog.isConnected = false;
  finish(success("photo"));
  await pending;
  assert.equal(h.select.value, "old-model");
});

test("mismatched or unverified replies cannot add a model", async () => {
  for (const result of [success("another"), {ok: true, model: "photo", model_info: {image_verified: false}}]) {
    const h = harness(async () => result);
    h.input.value = "photo";
    await h.button.click();
    assert.equal(h.select.options.length, 1);
    assert.equal(h.select.value, "old-model");
    assert.match(h.status.textContent, /测试未通过/);
  }
});

test("empty manual ID never sends a probe", async () => {
  // 提示按 V4 规格 03（P18）为「先填写模型 ID。」；空值不得发出探测请求。
  const h = harness(async () => assert.fail("不应发请求"));
  await h.button.click();
  assert.equal(h.status.textContent, "先填写模型 ID。");
});

