/* 拾光 — 前端逻辑 v3.2 (照片墙) */

const parkedViews = document.createDocumentFragment();
const $ = (id) => document.getElementById(id) || parkedViews.getElementById(id);
const optionalPanelSlots = new WeakMap();
function mountWhenVisible(element) {
  if (!element) return;
  let slot = optionalPanelSlots.get(element);
  if (element.hidden || element.classList.contains("hidden")) {
    if (element.parentNode === parkedViews) return;
    if (!slot) {
      slot = document.createComment(element.id);
      optionalPanelSlots.set(element, slot);
    }
    element.replaceWith(slot);
    parkedViews.append(element);
  } else if (slot?.parentNode) {
    slot.replaceWith(element);
  }
}
const homeControl = selector => $("view-landing").querySelector(selector);
const homeControls = selector => $("view-landing").querySelectorAll(selector);
const SETTINGS_VIEWS = ["prefs", "providers", "storage", "about"];
const VIEWS = ["landing", "tasks", "ready", "processing", "prescreen", "ai-review", "preview", "arena", "done", "archive-error", "stats", ...SETTINGS_VIEWS];
const PARKABLE_VIEWS = ["landing", "tasks", "ready", "processing", "prescreen", "ai-review", "preview", "arena", "done", "archive-error", "stats", "providers"];
const RECENT_KEY = "pic-arena.recent-folders";
const CONFIRM_MOVE_KEY = "pic-arena.confirmed-move";
const CONFIRM_REAL_KEY = "pic-arena.confirmed-real";
const CONFIRM_RATE_KEY = "pic-arena.confirmed-rate";
const RUNTIME_KEY = "pic_selecter.runtime";
const FILE_TYPES_KEY = "pic_selecter.file_types";
// v2：默认改成「勾选」，加版本后缀让旧的 "0"（未勾选）不再覆盖新默认值
const PREFER_PREVIEW_KEY = "pic_selecter.prefer_preview.v2";
const ALL_FILE_TYPES = ["jpg", "hif", "raw"];

let pollHandle = null;
let jobPollEpoch = 0;
let processingJobId = "";
let cancellingJob = false;
let lastSession = null;
let currentGroup = null;
let currentMode = "rate";
let arenaPage = null, statisticsPage = null;
let streamSeq = 0;       // streaming log 已渲染到的 event_seq
let photoViewsReleased = false;
let photoViewEpoch = 0;

// ---- 处理页照片墙 ----
let wallCells = [];          // [{el, ev, addedAt}]
let wallByPath = new Map();  // 完整照片清单 path -> wall entry
let wallBatchByPath = new Map();
let currentAiPath = "";
let currentAiBatch = null;
let currentAiBatchPaths = new Set();
let currentAiGroupPaths = new Set();
let currentAiGroupBest = "";
let wallGroupByPath = new Map();
// 无法读取照片的原因类别（后端 image_io.decode_failure_kind）；其余原因显示后端原文
let wallQueue = [];          // 兼容旧任务的待渲染事件
let wallDrainHandle = null;
// 大批量任务只保留有限的可见窗口；完整清单仍由后端保存，避免一次创建数千个 DOM 节点。
const WALL_FILL_MS = 80;
const WALL_REPLACE_MS = 80;
function wallCellLimit() {
  const cores = Number(navigator.hardwareConcurrency) || 4;
  const memory = Number(navigator.deviceMemory) || 0;
  if (cores <= 4 || (memory > 0 && memory <= 4)) return 80;
  if (cores <= 8 || (memory > 0 && memory <= 8)) return 160;
  return 240;
}
const WALL_CELL_COUNT = wallCellLimit();
const WALL_QUEUE_CAP = WALL_CELL_COUNT; // 大批量任务只保留有限事件窗口

// =================================================================
// 全局引擎状态徽章
// =================================================================
function setStatus(label, state = "idle") {
  // state: idle / busy / waiting / done / error
  const badge = $("status-badge");
  if (!badge) return;
  badge.hidden = state === "idle" && (label === "引擎就绪" || label === "准备就绪");
  $("status-text").textContent = label;
  badge.classList.remove("is-busy", "is-waiting", "is-done", "is-error");
  if (state !== "idle") badge.classList.add(`is-${state}`);
}

// =================================================================
// 视图切换 + title + history
// =================================================================
function showView(name, push = true) {
  const viewChanged = document.body.dataset.view !== name;
  const inSettings = SETTINGS_VIEWS.includes(name);
  if (viewChanged && SETTINGS_VIEWS.includes(document.body.dataset.view)) globalThis.SettingsPages?.leave(document.body.dataset.view);
  if (name !== "arena" && arenaPage) { arenaPage.unmount(); arenaPage = null; }
  if (viewChanged && name !== "stats") statisticsPage?.close();
  if (name !== "landing" && $("workspace-settings")?.open) $("workspace-settings").close();
  $("task-panel")?.classList.toggle("hidden", name !== "tasks");
  if (name === "tasks") renderTaskList(lastJobs);
  for (const [id, current] of [["workspace-home", name === "landing"], ["workspace-tasks", !inSettings && !["landing", "stats"].includes(name)], ["workspace-tool-statistics", name === "stats"], ["workspace-tool-settings", inSettings]]) {
    if (current) $(id)?.setAttribute("aria-current", "page");
    else $(id)?.removeAttribute("aria-current");
  }
  if (viewChanged) {
    $("help-menu").open = false;
    if ($("dlg").open) $("dlg").close();
    if ($("lightbox")?.classList.contains("hidden") === false) closeLightbox();
    globalThis.OperationMenu?.close(false);
  }
  if (name !== "done" && $("wm-modal")?.open) wmClose();
  if (name === "landing" || name === "tasks" || name === "ready") { globalThis.TaskSwitch?.leave(); releasePhotoViews(); }
  else photoViewsReleased = false;
  if (name !== "processing") releaseProcessingView();
  if (name !== "ai-review") {
    $("live-review").hidden = true;
    $("live-review-grid").replaceChildren();
    $("review-main").hidden = false;
  }
  for (const v of VIEWS) $(`view-${v}`).classList.toggle("active", v === name);
  for (const view of PARKABLE_VIEWS) {
    const section = $(`view-${view}`);
    if (view === name && !section.isConnected) $("stage").append(section);
    else if (view !== name && section.isConnected) parkedViews.append(section);
  }
  $("view-landing").hidden = name !== "landing";
  $("view-processing").hidden = name !== "processing";
  $("view-ai-review").hidden = name !== "ai-review";
  updateTitle(name);
  document.body.dataset.view = name;
  const root = document.documentElement;
  if (["processing", "prescreen", "preview", "ai-review", "arena", "done"].includes(name)) root.dataset.scope = "neutral";
  else delete root.dataset.scope;
  if (viewChanged) {
    window.scrollTo(0, 0);
    $("stage").focus({preventScroll:true});
  }
  globalThis.TaskParts?.viewChanged();
  // 每次回到 landing 都把"开始"按钮复位——之前 handleStart 把它 disabled 后没复位，
  // 走完一次任务再回主页选新文件夹时会卡死，只能刷新页面才能再点。
  if (name === "landing") {
    updateWorkspaceSummary(!$("folder-input")?.value.trim() ? "待选择" : undefined);
    if (viewChanged) void refreshHomeEstimates();
    const startBtn = document.getElementById("start-btn");
    if (startBtn) startBtn.disabled = false;
    renderArchiveDestination();
    const errEl = document.getElementById("start-error");
    if (errEl) errEl.textContent = "";
  }
  const historyJob = globalThis.TaskSwitch?.owner() || globalThis.TaskParts?.activeId() || "";
  if (push && (history.state?.view !== name || history.state?.job_id !== historyJob)) {
    history.pushState({ view: name, job_id: historyJob }, "", location.pathname + (name === "stats" || inSettings ? "#" + name : ""));
  }
  if (viewChanged && inSettings) globalThis.SettingsPages?.open(name);
  if (viewChanged && name === "stats") { statisticsPage ||= StatisticsPage.mount($("view-stats")); statisticsPage.open(); }
  globalThis.Onboarding?.viewChanged(name);
}
function updateTitle(view) {
  const map = {
    landing: "首页", tasks: "任务", ready: "准备选片", processing: "处理中",
    prescreen: "初筛复核", "ai-review": "选片", preview: "分组预览", arena: "擂台",
    done: "完成", "archive-error": "归档未完成", stats: "统计", prefs: "设置", providers: "API 供应商",
    storage: "存储与清理", about: "关于与许可",
  };
  document.title = `拾光 · ${map[view] || "首页"}`;
}
window.addEventListener("popstate", (e) => {
  const v = e.state?.view;
  if (["landing", "tasks", "ready", "stats", ...SETTINGS_VIEWS].includes(v)) { showView(v, false); return; }
  if (v === "arena" && e.state?.job_id === globalThis.TaskSwitch?.owner() && !photoViewsReleased) {
    const resume = lastSession?.tycoon_ai ? loadCurrent(true) : enterArena();
    resume.catch(error => toast(error.message));
    return;
  }
  if (v && v !== "landing" && e.state?.job_id && e.state.job_id !== globalThis.TaskSwitch?.owner()) {
    enterTask(e.state.job_id).catch(err => toast("重新加载任务失败：" + err.message));
    return;
  }
  if (v && v !== "landing" && photoViewsReleased) {
    const job = taskDisplayJobs(lastJobs).find(item => item.active);
    if (job) {
      enterTask(job.job_id).catch(err => toast("重新加载任务失败：" + err.message));
      return;
    }
    return;
  }
  if (v && VIEWS.includes(v)) showView(v, false);
});

function releaseProcessingView() {
  globalThis.ProcessingView?.release();
  stopJobPolling();
  stopWallDrain();
  for (const id of (globalThis.ProcessingView ? ["proc-terminal-track"] : ["proc-wall", "proc-terminal-track"])) $(id)?.replaceChildren();
  resetScoreCards();
  $("proc-current-img")?.removeAttribute("src");
  wallCells = [];
  wallByPath.clear();
  wallBatchByPath.clear();
  wallGroupByPath.clear();
  wallQueue = [];
  currentAiBatch = null;
  currentAiBatchPaths.clear();
  currentAiGroupPaths.clear();
  currentAiPath = currentAiGroupBest = "";
}

function releasePhotoViews() {
  globalThis.ReviewImages?.releaseAll();
  photoViewEpoch += 1;
  photoViewsReleased = true;
  if (aiReratePollTimer) clearInterval(aiReratePollTimer);
  aiReratePollTimer = null;
  const images = ".old-view:not(#view-landing) img, #view-ai-review img";
  for (const img of [...document.querySelectorAll(images), ...parkedViews.querySelectorAll(images)]) {
    img.onload = img.onerror = null;
    img.removeAttribute("src");
    img.removeAttribute("srcset");
  }
  for (const id of ["ai-review-groups", "prescreen-auto-grid", "preview-grid", "grp-strip",
    "strip", "arena-stack", "winners-grid", "auto-reject-grid", "ai-photo-inspector", "review-photo-strip"]) $(id)?.replaceChildren();
  const review = $("ai-review-groups");
  if (review?.dataset) delete review.dataset.jobId;
  const inspector = $("ai-photo-inspector");
  if (inspector?.dataset) delete inspector.dataset.path;
  $("score-detail-modal")?.remove();
  closeLightbox();
  aiReviewData = aiRerateTask = lastSession = currentGroup = null;
  aiRedoSet.clear();
  prescreenItems = [];
}

// =================================================================
// 基础工具
// =================================================================
function basename(p) { return p ? p.split("/").pop() : ""; }
function shortenHome(p) {
  if (!p) return "";
  const home = navigator.platform.startsWith("Mac") ? "/Users/" : "/home/";
  if (p.startsWith(home)) {
    const rest = p.slice(home.length);
    const slash = rest.indexOf("/");
    if (slash > 0) return "~/" + rest.slice(slash + 1);
  }
  return p;
}
function imgUrl(path, width) {
  let u = `/api/image?path=${encodeURIComponent(path)}`;
  if (width) u += `&w=${width}`;
  const taskId = globalThis.TaskSwitch?.owner();
  if (taskId) u += `&job_id=${encodeURIComponent(taskId)}`;
  return u;
}
function originalUrl(path) {
  const taskId = globalThis.TaskSwitch?.owner();
  return `/api/image_original?path=${encodeURIComponent(path)}${taskId ? `&job_id=${encodeURIComponent(taskId)}` : ""}`;
}

async function fetchJSON(url, opts = {}) {
  globalThis.AcceptOperation?.guard(url, opts);
  globalThis.ArchiveOperation?.guard(url, opts);
  const taskScope = globalThis.TaskSwitch?.scope(url, opts);
  if (taskScope) url = taskScope.url;
  const {timeoutMs, switchGeneration, acceptOperationId, handleArchiveError = true, ...requestOptions} = opts;
  opts = requestOptions;
  const callerSignal = opts.signal;
  const controller = timeoutMs ? new AbortController() : null;
  let timedOut = false;
  const cancel = () => controller?.abort();
  const timer = controller ? setTimeout(() => { timedOut = true; controller.abort(); }, timeoutMs) : null;
  if (controller) {
    opts.signal = controller.signal;
    if (callerSignal?.aborted) cancel();
    else callerSignal?.addEventListener("abort", cancel, {once:true});
  }
  opts.headers = { ...(opts.headers || {}) };
  const taskId = globalThis.TaskParts?.activeId();
  if (taskId && opts.method === "POST" && !Object.keys(opts.headers).some(key => key.toLowerCase() === "x-task-id")) {
    opts.headers["X-Task-ID"] = taskId;
  }
  if (opts.body && !opts.headers["Content-Type"]) {
    opts.headers["Content-Type"] = "application/json";
  }
  try {
    const resp = await fetch(url, opts);
    const text = await resp.text();
    let data = null;
    try { data = JSON.parse(text); } catch {}
    if (!resp.ok) {
      const msg = (data && data.error) || (/^\s*(?:<!doctype\s+html|<html)/i.test(text)
        ? `服务暂时无法完成操作（HTTP ${resp.status}），请稍后重试`
        : text || `HTTP ${resp.status}`);
      const err = new Error(msg);
      err.status = resp.status;
      err.data = data;
      err.code = data?.code || data?.error_code || (resp.status === 503 ? "SERVICE_UNAVAILABLE" : `HTTP_${resp.status}`);
      if (handleArchiveError && err.code === "ARCHIVE_INCOMPLETE" && typeof showArchiveIncomplete === "function"
          && (!globalThis.TaskSwitch || data?.job_id === globalThis.TaskSwitch.owner())) {
        taskScope?.validate(data);
        showArchiveIncomplete(null, err);
      }
      throw err;
    }
    taskScope?.validate(data);
    return data;
  } catch (error) {
    if (timedOut) {
      const timeout = new Error("请求超时，服务尚未及时响应，请稍后重试");
      timeout.name = "AbortError";
      timeout.code = "REQUEST_TIMEOUT";
      throw timeout;
    }
    if (callerSignal?.aborted) {
      const cancelled = new Error("请求已取消");
      cancelled.name = "AbortError";
      cancelled.code = "REQUEST_CANCELLED";
      throw cancelled;
    }
    if (error instanceof TypeError || error.name === "TypeError") {
      const unavailable = new Error("无法连接本地服务，请确认服务仍在运行后重试");
      unavailable.code = "SERVICE_UNAVAILABLE";
      throw unavailable;
    }
    throw error;
  } finally {
    if (timer !== null) clearTimeout(timer);
    callerSignal?.removeEventListener("abort", cancel);
  }
}

function fmtElapsed(s) {
  if (s == null || isNaN(s) || s < 0) return "";
  if (s < 60) return `${s.toFixed(1)} 秒`;
  const m = Math.floor(s / 60), r = Math.round(s - m * 60);
  return `${m} 分 ${r} 秒`;
}
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

// 把 EXIF datetime 字符串归到拍摄半天名称
function halfDayLabel(dtStr) {
  if (!dtStr) return "无拍摄时间";
  const m = dtStr.match(/T(\d{2}):/);
  if (!m) return "无拍摄时间";
  const hr = parseInt(m[1], 10);
  if (hr < 6) return "凌晨";
  if (hr < 11) return "上午";
  if (hr < 14) return "中午";
  if (hr < 17) return "下午";
  if (hr < 20) return "傍晚";
  return "夜间";
}
function dateLabel(dtStr) {
  if (!dtStr) return "";
  const m = dtStr.match(/(\d{4})-(\d{2})-(\d{2})/);
  if (!m) return "";
  return `${parseInt(m[2], 10)} 月 ${parseInt(m[3], 10)} 日`;
}

// =================================================================
// Toast
// =================================================================
function toast(msg, duration = 6000) {
  const options = typeof duration === "number" ? {ms:duration} : duration;
  const entry = document.createElement("div");
  entry.className = "toast";
  entry.dataset.ui = "toast";
  entry.setAttribute("role", "status");
  entry.innerHTML = '<span style="flex:1"></span>';
  entry.firstElementChild.textContent = msg;
  const buttons = [[options.action, options.fn], [options.action2, options.fn2], ["×", null]];
  for (const [label, action] of buttons) {
    if (!label) continue;
    const button = document.createElement("button");
    button.type = "button";
    button.className = "btn sm";
    button.textContent = label;
    if (action) button.dataset.ui = "toast-action";
    if (label === "×") button.setAttribute("aria-label", "关闭提示");
    button.addEventListener("click", () => { entry.remove(); action?.(); });
    entry.append(button);
  }
  const box = $("toasts");
  box.append(entry);
  while (box.childElementCount > 3) box.firstElementChild.remove();
  setTimeout(() => entry.remove(), options.ms ?? 6000);
}

// =================================================================
// 确认对话框（基于 Promise）
// =================================================================
function openGlobalDialog(title, body, {ok, cancel = false, danger = false, wide = false, actions = []} = {}) {
  const dialog = $("dlg");
  if (dialog.open || dialog.childElementCount) return Promise.resolve(false);
  dialog.classList.toggle("wide", wide);
  dialog.innerHTML = `<div class="dlg" data-ui="dialog"><div class="dlg-h"><h2 id="dlg-title" data-ui="dialog-title"></h2><button type="button" class="iconbtn" data-ui-act="dlg-close" aria-label="关闭" data-tip="关闭弹窗，不提交"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" aria-hidden="true"><path d="M6 6l12 12M18 6L6 18"/></svg></button></div><div class="dlg-b"></div><div class="dlg-f"></div></div>`;
  $("dlg-title").textContent = title;
  dialog.querySelector(".dlg-b").append(body);
  const footer = dialog.querySelector(".dlg-f");
  if (actions.length) {
    for (const action of actions) {
      const button = document.createElement("button");
      button.type = "button";
      button.className = action.className;
      button.textContent = action.label;
      button.dataset.uiAct = action.marker;
      button.disabled = !!action.disabled;
      if (action.arg) button.dataset.uiArg = action.arg;
      if (action.tip) button.dataset.tip = action.tip;
      if (action.focus) button.dataset.autofocus = "";
      if (action.value) button.addEventListener("click", () => dialog.close(typeof action.value === "function" ? action.value() : action.value));
      footer.append(button);
    }
  } else {
    if (cancel) footer.insertAdjacentHTML("beforeend", '<button type="button" class="btn" data-ui="dialog-cancel" data-ui-act="dlg-close" data-autofocus data-tip="不执行这个操作">取消</button>');
    footer.insertAdjacentHTML("beforeend", cancel
      ? '<button type="button" class="btn primary" data-ui="dialog-primary" data-ui-act="confirm-ok"></button>'
      : '<button type="button" class="btn primary" data-ui="dialog-primary" data-ui-act="dlg-close" data-autofocus></button>');
    footer.lastElementChild.textContent = ok;
    if (danger) footer.lastElementChild.classList.replace("primary", "danger");
  }
  return new Promise((resolve) => {
    dialog.returnValue = "";
    dialog.querySelectorAll('[data-ui-act="dlg-close"]').forEach(button => button.addEventListener("click", () => dialog.close()));
    if (cancel && !actions.length) footer.lastElementChild.addEventListener("click", () => dialog.close("confirmed"));
    const backdrop = event => { if (event.target === dialog) dialog.close(); };
    dialog.addEventListener("click", backdrop);
    dialog.addEventListener("close", () => {
      dialog.removeEventListener("click", backdrop);
      const result = dialog.returnValue;
      dialog.replaceChildren();
      resolve(actions.length ? result : result === "confirmed");
    }, {once:true});
    dialog.showModal();
    dialog.querySelector("[data-autofocus]")?.focus();
  });
}

async function confirmDialog(title, body, {ok = "确定", danger = false} = {}) {
  const taskGeneration = globalThis.TaskSwitch?.generation();
  const content = document.createElement("div");
  content.append(typeof body === "string" ? document.createTextNode(body) : body);
  const accepted = await openGlobalDialog(title, content, {ok, cancel:true, danger});
  return accepted && (taskGeneration === undefined || globalThis.TaskSwitch.isCurrentGeneration(taskGeneration));
}

// 任务提醒使用独立对话框，避免干扰初筛确认和人工评分决定。
function notifyDialog(title, body, primaryText, secondaryText) {
  return new Promise((resolve) => {
    const previousFocus = document.activeElement;
    const dialog = document.createElement("dialog");
    dialog.id = "task-notification";
    dialog.className = "modal-card task-notification";
    dialog.setAttribute("aria-labelledby", "task-notification-title");
    dialog.setAttribute("aria-describedby", "task-notification-body");
    dialog.innerHTML = '<h3 id="task-notification-title"></h3><p id="task-notification-body"></p><div class="modal-actions"><button class="btn btn-ghost" data-action="later"></button><button class="btn btn-primary small" data-action="open" autofocus></button></div>';
    dialog.querySelector("h3").textContent = title;
    dialog.querySelector("p").textContent = body;
    const okBtn = dialog.querySelector('[data-action="open"]');
    const cancelBtn = dialog.querySelector('[data-action="later"]');
    okBtn.textContent = primaryText || "确定";
    cancelBtn.textContent = secondaryText || "知道了";
    const cleanup = (ans) => {
      dialog.close();
      dialog.remove();
      if (previousFocus?.isConnected) previousFocus.focus();
      resolve(ans);
    };
    okBtn.addEventListener("click", () => cleanup(true));
    cancelBtn.addEventListener("click", () => cleanup(false));
    dialog.addEventListener("cancel", (event) => {
      event.preventDefault();
      cleanup(false);
    });
    document.body.appendChild(dialog);
    dialog.showModal();
  });
}

// =================================================================
// 全局"回主页"按钮：任意页面退出当前流程，清空已选文件夹
// =================================================================
async function goHome() {
  if (globalThis.TaskParts?.home()) return;
  // 多任务下「回主页」只离开当前任务视图；任务在后台继续跑，
  // 右下角任务胶囊可随时查看进度 / 继续 / 取消。
  stopJobPolling();
  try {
    const fi = $("folder-input");
    if (fi) fi.value = "";
    $("folder-snapshot")?.classList.add("hidden");
    // 重置全局变量（防御性）
    if (typeof currentGroup !== "undefined") currentGroup = null;
    if (typeof lastSession !== "undefined") lastSession = null;
  } catch (e) {
    console.warn("前端状态清理异常:", e);
  }
  // 切到 landing 视图
  showView("landing");
  setStatus("引擎就绪", "idle");
  if (typeof refreshTasks === "function") refreshTasks();
  fetchJSON("/api/memory/idle", {method: "POST", body: "{}"})
    .catch(err => console.debug("闲置内存稍后回收：", err.message));
}

document.querySelectorAll(".btn-go-home").forEach(el => el.addEventListener("click", goHome));

// =================================================================
// 着陆页
// =================================================================
async function openCacheInventory(entry) {
  entry.disabled = true;
  const label = entry.textContent;
  entry.textContent = "正在盘点…";
  const scan = document.createElement("dialog");
  scan.setAttribute("aria-label", "清理缓存");
  scan.innerHTML = '<div class="dlg"><div class="dlg-h"><h2>清理缓存</h2></div><div class="dlg-b"><p role="status">正在盘点可清理的项目…</p><progress aria-label="盘点进度"></progress></div><div class="dlg-f"><button class="btn" type="button" autofocus>取消</button></div></div>';
  const controller = new AbortController();
  const cancelScan = () => {
    controller.abort();
    scan.close();
    scan.remove();
  };
  scan.addEventListener("cancel", event => { event.preventDefault(); cancelScan(); });
  scan.addEventListener("click", event => { if (event.target.closest("button")) cancelScan(); });
  document.body.appendChild(scan);
  scan.showModal();
  try {
    let plan = await fetchJSON("/api/cache", {timeoutMs:10000, signal:controller.signal});
    scan.close();
    scan.remove();
    if (controller.signal.aborted) return;
    if (plan.cache_policy_version !== 3) {
      toast("缓存清理已更新，请退出并重新打开拾光后再使用。", 6000);
      return;
    }
    if (plan.blocked_reason) { toast(plan.blocked_reason, 5000); return; }
    const dialog = document.createElement("dialog");
    dialog.className = "cache-clean-dialog";
    dialog.setAttribute("aria-label", "清理缓存");
    dialog.innerHTML = `<div class="dlg" data-ui="dialog"><div class="dlg-h"><h2 data-ui="dialog-title">清理缓存</h2><button type="button" class="iconbtn" data-close data-ui-act="dlg-close" aria-label="关闭">×</button></div>
      <div class="dlg-b"><section data-plan></section>
      <label class="check" data-model-option><input type="checkbox" data-models data-ui-change="cache-opt" data-ui-arg="model"> 同时删除本版本独占的已下载模型</label>
      <p data-model-warning hidden class="note">删除模型后需要重新下载或安装；离线时无法使用相关本地分析功能。共享模型始终保留。</p>
      <label class="check" data-backup-option data-tip="删除不可恢复，旧版操作可能失去还原能力；新版记录的原星级仍随任务保留"><input type="checkbox" data-rating-backups data-ui-change="cache-opt" data-ui-arg="legacy"> 同时删除旧版写星撤销备份</label>
      <p data-backup-warning hidden class="banner danger">旧版写星撤销备份删除后无法恢复，旧版任务可能无法再撤销写星。</p>
      <p data-cleaning hidden role="status">正在清理…请等待结果，不要重复提交。<progress aria-label="清理进度"></progress></p>
      <p class="decision-error" role="status"></p></div><div class="dlg-f"><button type="button" data-close data-dismiss data-ui-act="dlg-close" class="btn" autofocus>取消</button><button type="button" data-clear data-ui-act="cache-run" class="btn primary">清理缓存</button></div></div>`;
    let pending = false, includeModels = false, includeRatingBackups = false, retryPaths = null, retryCategories = [], removedBytes = 0, finished = false;
    const clearButton = dialog.querySelector("[data-clear]");
    const modelOption = dialog.querySelector("[data-models]");
    const backupOption = dialog.querySelector("[data-rating-backups]");
    const message = dialog.querySelector(".decision-error");
    const cacheBytes = n => !n ? "0 B" : n >= 1024 ** 3 ? `${(n / 1024 ** 3).toFixed(2)} GB` : fmtBytes(n);
    const retained = (data, label) => `<details class="disc"><summary data-tip="展开查看保留原因">${label}</summary>
      <p class="note">${label === "已保留" ? "原片、导出、任务进度、评级、人工选择、API 配置。" : "原片、导出副本、任务进度、评级、人工选择、API 配置；以及正在分析或未完成任务需要的缓存。"}</p>
      ${data.preserved_categories?.length ? `<ul>${data.preserved_categories.map(item => `<li>${escapeHtml(cacheTitle(item.name))}：${cacheBytes(item.bytes)}（${escapeHtml(item.reason)}）</li>`).join("")}</ul>` : ""}
      ${(data.notices || []).map(text => `<p>${escapeHtml(text)}</p>`).join("")}</details>`;
    const renderPlan = () => {
      dialog.querySelector("[data-plan]").innerHTML = `<table class="t"><thead><tr><th>项目</th><th>大小</th></tr></thead><tbody>${plan.categories.map(item => `<tr><td>${escapeHtml(cacheTitle(item.name))}</td><td>${cacheBytes(item.bytes)}</td></tr>`).join("")}</tbody></table>
        <p class="num">预计释放 <strong>${cacheBytes(plan.bytes)}</strong>。清理后已有缓存可能需要重建。</p>
        ${plan.unfinished_tasks ? `<p>有 ${plan.unfinished_tasks} 个未完成任务，分析与离线缓存暂时保留；任务完成或删除后可清理。</p>` : ""}
        ${plan.offline_tasks ? `<p>有 ${plan.offline_tasks} 个任务的原磁盘离线，已保留本机缓存。</p>` : ""}
        ${retained(plan,"已保留的内容")}
        ${(plan.errors || []).length ? `<details><summary>部分目录暂时无法统计</summary><p>${escapeHtml(plan.errors.join("\n"))}</p></details>` : ""}`;
    };
    const readPlan = async (models, backups) => {
      const options = [models ? "include_models=1" : "", backups ? "include_rating_backups=1" : ""].filter(Boolean);
      const next = await fetchJSON("/api/cache" + (options.length ? "?" + options.join("&") : ""), {timeoutMs:10000});
      if (next.cache_policy_version !== 3) throw Error("缓存清理已更新，请退出并重新打开拾光后再使用。");
      if (next.blocked_reason) throw Error(next.blocked_reason);
      return next;
    };
    const setBusy = busy => {
      pending = busy;
      dialog.querySelectorAll("button").forEach(button => { button.disabled = busy; });
      modelOption.disabled = busy || finished;
      backupOption.disabled = busy || finished;
    };
    renderPlan();
    const refreshOptions = async () => {
      if (pending || finished) return;
      const selected = modelOption.checked;
      const backups = backupOption.checked;
      setBusy(true);
      clearButton.textContent = "统计缓存…";
      try {
        plan = await readPlan(selected, backups);
        includeModels = selected;
        includeRatingBackups = backups;
        dialog.querySelector("[data-model-warning]").hidden = !selected;
        dialog.querySelector("[data-backup-warning]").hidden = !backups;
        message.textContent = "";
        renderPlan();
      } catch (error) {
        modelOption.checked = includeModels;
        backupOption.checked = includeRatingBackups;
        message.textContent = error.message;
      } finally { setBusy(false); clearButton.textContent = "清理缓存"; }
    };
    modelOption.addEventListener("change", refreshOptions);
    backupOption.addEventListener("change", refreshOptions);
    const close = () => { if (!pending) { dialog.close(); dialog.remove(); } };
    dialog.addEventListener("cancel", event => { event.preventDefault(); close(); });
    dialog.addEventListener("click", async event => {
      if (event.target.closest("[data-close]")) { close(); return; }
      const button = event.target.closest("[data-clear]");
      if (!button || pending) return;
      setBusy(true);
      message.textContent = "";
      const footer = dialog.querySelector(".dlg-f");
      const progress = dialog.querySelector("[data-cleaning]");
      const priorContent = [...dialog.querySelector(".dlg-b").children].map(element => [element, element.hidden]);
      priorContent.forEach(([element]) => { element.hidden = true; });
      footer.hidden = true;
      progress.hidden = false;
      const closeButton = dialog.querySelector(".dlg-h button");
      closeButton.hidden = true;
      try {
        const retrying = retryPaths !== null;
        if (retrying) plan = await readPlan(includeModels, includeRatingBackups);
        const result = await fetchJSON("/api/cache", {method:"POST", timeoutMs:60000,
          body:JSON.stringify({confirm:true, revision:plan.revision, include_models:includeModels, include_rating_backups:includeRatingBackups,
            ...(retryPaths !== null ? {retry_paths:retryPaths} : {})})});
        removedBytes += result.removed_bytes || 0;
        retryPaths = result.failed_paths || [];
        const warnings = [...(result.errors || [])];
        let browserFailed = false;
        if (window.caches) {
          try {
            const keys = await window.caches.keys();
            const deleted = await Promise.all(keys.map(key => window.caches.delete(key)));
            if (deleted.some(ok => !ok)) throw Error("页面缓存未删除");
          } catch { browserFailed = true; warnings.push("页面资源缓存未能清理，可重试。"); }
        }
        finished = true;
        if (retrying) toast("失败项已重新统计。");
        // V4（C90）：按类别说明结果。失败：「部分目录暂时无法统计：〈类别〉目录被占用（大小）。」（非「设备忙」写「无法删除」）；
        // 重试后已清理的类别：「〈类别〉目录已重新统计并清理。」。原始错误保留在下方明细。
        const failedCategories = result.failed_categories || [];
        const retriedLabels = retrying ? retryCategories.filter(label => !failedCategories.some(item => item.label === label)) : [];
        retryCategories = failedCategories.map(item => item.label);
        dialog.querySelector("h2").textContent = warnings.length ? "部分清理完成" : "清理完成";
        const categorySummary = failedCategories.length
          ? `<div class="banner warn" style="margin:0"><span>部分目录暂时无法统计：${failedCategories.map(item =>
            `${escapeHtml(cacheTitle(item.label))}目录${item.busy ? "被占用" : "无法删除"}（${cacheBytes(item.bytes)}）`).join("、")}。</span></div>`
          : retriedLabels.length ? `<p class="small" style="color:var(--ok)">${retriedLabels.map(label => escapeHtml(cacheTitle(label))).join("、")}目录已重新统计并清理。</p>` : "";
        dialog.querySelector("[data-plan]").innerHTML = `<p>已释放 <strong class="num">${cacheBytes(removedBytes)}</strong>。</p>${categorySummary}${retained(result,"已保留")}`;
        dialog.querySelector("[data-model-option]").hidden = true;
        dialog.querySelector("[data-model-warning]").hidden = true;
        dialog.querySelector("[data-backup-option]").hidden = true;
        dialog.querySelector("[data-backup-warning]").hidden = true;
        const finish = dialog.querySelector("[data-dismiss]");
        finish.textContent = "完成";
        finish.className = "btn primary";
        button.textContent = "重试失败项";
        button.dataset.uiAct = "cache-retry";
        button.className = "btn";
        button.hidden = !warnings.length || (!retryPaths.length && !browserFailed);
        message.textContent = warnings.length ? `以下项目未完成：\n${warnings.join("\n")}` : "";
        buildPhotoWall([]);
        void loadFolderSamples([], ++peekToken);
        // 清理结果不等待任务列表网络请求，避免已完成却一直显示处理中。
        void refreshTasks().catch(error => console.debug("任务列表稍后刷新：", error.message));
      } catch (error) {
        if (error.name === "AbortError" || error instanceof TypeError || error.code === "SERVICE_UNAVAILABLE") {
          message.textContent = "清理结果暂未确认，后台可能仍在处理。请稍后重新打开清理窗口查看。";
          button.hidden = true;
        } else {
          message.textContent = error.message;
          button.textContent = finished ? "重试失败项" : "清理缓存";
          if (error.status === 409 && retryPaths === null) {
            try { plan = await readPlan(includeModels, includeRatingBackups); renderPlan(); } catch {}
          }
        }
      } finally {
        if (!finished) priorContent.forEach(([element, wasHidden]) => { element.hidden = wasHidden; });
        dialog.querySelector("[data-plan]").hidden = false;
        message.hidden = false;
        progress.hidden = true;
        footer.hidden = false;
        closeButton.hidden = false;
        setBusy(false);
        dialog.querySelector("[data-dismiss]").focus();
      }
    });
    document.body.appendChild(dialog);
    dialog.showModal();
  } catch (error) {
    scan.remove();
    if (!controller.signal.aborted) toast("无法读取缓存信息：" + error.message);
  }
  finally { entry.disabled = false; entry.textContent = label; }
}

// V4 缓存类别的展示标题：只在真实缓存与 V4 类别确实对应时改名，仅作用于显示。
// 后端类别、label 键、统计、清理与重试范围都不变；没有对应关系的类别照旧显示真实名称。
// 照片缩略图（work/*/_shiguang2/thumbs）→ 缩略图；
// 图片特征缓存（分组步骤逐张记录的 phash、时间、EXIF 摘要等，.pic_selecter_infos_cache.json）→ 分组特征。
function cacheTitle(label) {
  return ({"照片缩略图": "缩略图", "图片特征缓存": "分组特征"})[label] || label;
}

function loadRecent() {
  try { return JSON.parse(localStorage.getItem(RECENT_KEY) || "[]"); }
  catch { return []; }
}
function pushRecent(path) {
  let rs = loadRecent().filter((p) => p !== path);
  rs.unshift(path);
  rs = rs.slice(0, 5);
  localStorage.setItem(RECENT_KEY, JSON.stringify(rs));
  renderRecent();
}
function renderRecent() {
  const wrap = $("recent-folders");
  if (!wrap) return;  // 容器缺失时不应阻断 bootstrap
  const rs = [...new Set([...loadRecent(), ...lastJobs.map(job => job.folder).filter(Boolean)])].slice(0, 4);
  wrap.replaceChildren();
  wrap.hidden = !rs.length;
  if (!rs.length) return;
  const label = document.createElement("span");
  label.className = "small muted";
  label.textContent = "最近使用";
  wrap.append(label);
  for (const p of rs) {
    const chip = document.createElement("button");
    chip.type = "button";
    chip.className = "chipbtn recent-chip";
    chip.dataset.uiAct = "recent";
    chip.dataset.uiArg = p;
    chip.dataset.tip = "填入这个路径并刷新目录快照，不会直接启动任务";
    chip.textContent = basename(p.replace(/[\\/]+$/, "")) || p;
    chip.title = p;
    chip.addEventListener("click", () => {
      $("folder-input").value = p;
      requestFolderPeek(p);
    });
    wrap.appendChild(chip);
  }
}

function bindSlider(input, label) {
  const sync = () => label.textContent = input.value;
  input.addEventListener("input", sync);
  sync();
}
bindSlider($("thr-near"), $("thr-near-val"));
bindSlider($("thr-far"), $("thr-far-val"));
bindSlider($("thr-near-secs"), $("thr-near-secs-val"));

// 本次任务的目录授权不写入界面偏好；恢复历史任务只使用后端保存的根。
let archiveDestination = {root:"", context:"", epoch:0, pending:null, preview:null};
let archivePickerFlight = null;
let archiveLastAction = null;
function macArchiveFlow() {
  return !!window.webkit?.messageHandlers?.chooseFolder || /Mac/.test(globalThis.navigator?.platform || "");
}
function archiveAction() {
  return homeControl('input[name="mode"]:checked')?.value || "rate";
}
function archiveContext() { return currentEngine() + "\n" + archiveAction() + "\n" + $("folder-input").value.trim(); }
function selectedArchiveRoot() {
  return archiveDestination.context === archiveContext() ? archiveDestination.root : "";
}
function resetArchiveDestination() {
  archiveDestination = {root:"", context:archiveContext(), epoch:archiveDestination.epoch + 1, pending:null, preview:null};
  renderArchiveDestination();
}
function archiveStars(config) {
  const stars = config?.star_mapping === "main_alt" ? [1,2,3,4,5] : config?.star_mapping === "345" ? [3,4,5] : [1,2,3];
  return config?.rating_policy === "original_5" && !stars.includes(5) ? [...stars, 5] : stars;
}
function archiveLocation(task) {
  const levels = task.selection_config?.archive_layout === "levels_0123";
  const selected = ["selected_root_v1", "task_root_v2"].includes(task.archive_layout);
  const root = task.archive_root || task.work_dir || task.folder || "";
  const path = levels && !selected && root ? `${root.replace(/\/$/, "")}/按评分归档` : root;
  const special = task.selection_config?.star_mapping === "main_alt" || task.selection_config?.rating_policy === "original_5";
  const rules = levels ? special
    ? `按确认的归档星级保存：${archiveStars(task.selection_config).join("／")} 星；人工淘汰 → 0 星。保留原星级仅保护文件元数据。`
    : selected
    ? `低／中／高 → ${archiveStars(task.selection_config).map(n => n + "星").join("／")}；人工淘汰 → 0星。保留原星级仅保护文件星级，不改变归档分类。`
    : "归档目录：0（人工淘汰）、1（低）、2（中）、3（高）。保留原星级不改变归档分类。"
    : task.engine === "tycoon" || task.tycoon_ai
      ? "按已接受的最终星级分类；未确认的照片保留原位。"
      : "保留照片归入 winners，淘汰照片归入 losers；未确认的照片保留原位。";
  return {path, rules};
}
function archiveDescription(task) {
  const levels = task.selection_config?.archive_layout === "levels_0123";
  const selected = ["selected_root_v1", "task_root_v2"].includes(task.archive_layout);
  const root = task.archive_root || task.work_dir || task.folder || "本任务工作目录";
  if (levels && (task.selection_config?.star_mapping === "main_alt" || task.selection_config?.rating_policy === "original_5")) {
    const location = archiveLocation(task);
    return `${location.path || root} · ${location.rules}`;
  }
  if (levels && selected) {
    const stars = archiveStars(task.selection_config);
    return `${root} 下的 ${stars.map(n=>n+"星").join("／")}（低／中／高），人工淘汰归入0星。目录按本次确认评级，保留原星级仅影响元数据`;
  }
  if (levels) return `${root}/按评分归档/0、1、2、3（0人工淘汰、1低、2中、3高）`;
  if (task.engine === "tycoon" || task.tycoon_ai) return `${root} 下按已接受的最终星级归档`;
  return `${root}/winners 与 ${root}/losers`;
}
function renderArchiveDestination() {
  const box = $("archive-destination");
  if (!box || !macArchiveFlow()) return;
  const active = archiveAction() !== "rate";
  box.hidden = !active;
  const root = selectedArchiveRoot();
  const pending = !!archiveDestination.pending;
  const preferredRoot = $("pref-archive-directory")?.value || "";
  $("archive-root-path").textContent = root || (preferredRoot ? "默认归档父目录 · " + preferredRoot : "待选择归档目标根目录");
  $("archive-root-path").title = root || preferredRoot;
  $("archive-root-change").textContent = pending ? "正在选择…" : root ? "更换…" : "选择目录…";
  $("archive-root-change").disabled = pending;
  const preview = archiveDestination.preview;
  $("archive-directory-preview").textContent = preview
    ? `${preview.preview.join("；")}${preview.root_pending ? "（新任务预览，开始后生成本任务独立目录）" : ""}`
    : "选择目录后校验并显示分类路径；源目录内将使用独立任务结果目录。";
  const existing = globalThis.TaskParts?.isProject?.();
  if (!startInFlight) $("start-btn").disabled = !existing && active && (!(root || preferredRoot) || pending);
}
async function validateArchiveParent(parent, epoch = archiveDestination.epoch, context = archiveContext()) {
  const config = selectionValues();
  const signature = JSON.stringify(config);
  try {
    const result = await fetchJSON("/api/archive/preview", {method:"POST", timeoutMs:5000,
      body:JSON.stringify({folder:$("folder-input").value.trim(), archive_parent:parent, engine:currentEngine(), selection_config:config})});
    if (epoch !== archiveDestination.epoch || context !== archiveContext() || signature !== JSON.stringify(selectionValues())) {
      throw new Error("任务设置已更改，请重新校验归档目录");
    }
    if (!result?.ok || !Array.isArray(result.preview) || !result.preview.every(path=>typeof path === "string")
        || typeof result.archive_parent !== "string" || typeof result.archive_root !== "string") {
      throw new Error(result?.error || "归档目录校验未通过，请重新选择目录");
    }
    archiveDestination.root = result.archive_parent;
    archiveDestination.context = context;
    archiveDestination.preview = result;
    return result;
  } catch (error) {
    if (epoch === archiveDestination.epoch && context === archiveContext()) {
      archiveDestination.root = ""; archiveDestination.preview = null;
      $("start-error").textContent = "归档目录不可用：" + error.message;
    }
    throw error;
  } finally {
    renderArchiveDestination();
  }
}

async function chooseArchiveDestination() {
  if (!macArchiveFlow() || archiveAction() === "rate" || archiveDestination.pending) return;
  archiveLastAction = archiveAction();
  const epoch = ++archiveDestination.epoch, context = archiveContext();
  const requestId = `archive-${epoch}`;
  archiveDestination.pending = requestId;
  renderArchiveDestination();
  try {
    // 等旧面板结束后再开当前模式的面板，旧回调永远不能授权新任务。
    await archivePickerFlight?.catch(()=>{});
    if (archiveDestination.epoch !== epoch || archiveContext() !== context || archiveAction() === "rate") return;
    const picker = window.webkit?.messageHandlers?.chooseFolder;
    const flight = picker ? picker.postMessage({purpose:"archive", requestId, operation:archiveAction(), initialDirectory:selectedArchiveRoot() || $("pref-archive-directory")?.value || ""})
      : fetchJSON("/api/browse_folder", {method:"POST"});
    archivePickerFlight = flight;
    const result = await flight;
    if (archivePickerFlight === flight) archivePickerFlight = null;
    if (archiveDestination.epoch !== epoch || archiveContext() !== context || archiveAction() === "rate") return;
    if ((result.requestId && result.requestId !== requestId) || (result.purpose && result.purpose !== "archive")) return;
    if (!result.cancelled && typeof result.folder === "string" && result.folder.startsWith("/")) {
      archiveDestination.root = "";
      archiveDestination.preview = null;
      await validateArchiveParent(result.folder, epoch, context);
      if (epoch === archiveDestination.epoch && archiveContext() === context) $("start-error").textContent = "";
    }
  } catch (error) {
    if (archiveDestination.epoch === epoch) toast("无法选择归档目录：" + error.message);
  } finally {
    if (archiveDestination.epoch === epoch) { archiveDestination.pending = null; archivePickerFlight = null; }
    renderArchiveDestination();
  }
}
$("archive-root-change")?.addEventListener("click", chooseArchiveDestination);
$("star-mapping")?.addEventListener("change", async () => {
  const parent = selectedArchiveRoot();
  if (!parent || archiveAction() === "rate") return;
  const epoch = ++archiveDestination.epoch;
  archiveDestination.pending = "preview";
  archiveDestination.preview = null;
  renderArchiveDestination();
  try { await validateArchiveParent(parent, epoch); }
  catch (error) { if (archiveDestination.epoch === epoch) toast("归档预览失败：" + error.message); }
  finally {
    if (archiveDestination.epoch === epoch) archiveDestination.pending = null;
    renderArchiveDestination();
  }
});
function archiveActionChanged() {
  if (!macArchiveFlow()) return;
  const action = archiveAction();
  if (archiveLastAction === action) return;
  archiveLastAction = action;
  resetArchiveDestination();
  if (action !== "rate") chooseArchiveDestination();
}
document.querySelectorAll('input[name="mode"]').forEach(el => {
  el.addEventListener("change", archiveActionChanged);
  el.addEventListener("click", archiveActionChanged);
});

function currentEngine() {
  return homeControl('input[name="engine"]:checked')?.value || "fast";
}
function currentRuntime() {
  return homeControl('input[name="runtime"]:checked')?.value || "auto";
}
function syncPrescreenStrength() {
  const on = $("opt-prescreen").checked;
  $("prescreen-strength-row").classList.toggle("is-disabled", !on);
  homeControls('input[name="prescreen-strength"]').forEach(el => { el.disabled = !on; });
  const faceOpt = $("opt-face-aware");
  if (faceOpt?.dataset.unsupported) { faceOpt.checked = false; faceOpt.disabled = true; }
  if (faceOpt && !faceOpt.dataset.unsupported) {
    // 极速模式不走 InsightFace，人脸感知开关在该模式下没有意义
    const isFast = currentEngine() === "fast";
    const effectiveOff = !on || isFast;
    faceOpt.disabled = effectiveOff;
    faceOpt.parentElement?.classList.toggle("is-disabled", effectiveOff);
  }
}
$("opt-prescreen").addEventListener("change", syncPrescreenStrength);
syncPrescreenStrength();

function homeProviderUnavailable() {
  return !$("llm-model-select")?.value;
}

function syncHomeProviderWarning() {
  const banner = $("home-no-api");
  banner.hidden = currentEngine() !== "tycoon" || !homeProviderUnavailable();
  const button = $("home-api-settings");
  if (banner.hidden) delete button.dataset.uiAct;
  else button.dataset.uiAct = "api-settings";
}

function readModeControl(id, type = "value") {
  if (type === "radio") return homeControl(`input[name="${id}"]:checked`)?.value;
  return $(id)?.[type];
}

function renderHomeModeOptions(container = $("home-mode-options"), engine = currentEngine(), read = readModeControl) {
  if (!container) return;
  const compact = container.id === "home-mode-options";
  const mode = {fast:"基础", expert:"专家", tycoon:"深度"}[engine];
  if (compact) $("home-advanced-title").textContent = mode + "模式高级设置";
  const row = (title, description, control) => `<div class="setrow"><div class="t">${title}</div><div class="d">${description}</div><div class="c">${control}</div></div>`;
  const select = (key, target, options, tip) => `<select class="input" aria-label="${key === "preset" ? "推荐预设" : "评级对应星级"}" data-ui-change="${key === "preset" ? "pref-preset" : "pref-sel"}" ${key === "preset" ? "" : 'data-ui-arg="mapping"'} data-control="${target}" data-tip="${tip}">${options.map(([value, name]) => `<option value="${value}" ${read(target) === value ? "selected" : ""}>${name}</option>`).join("")}</select>`;
  const toggle = (key, target, tip) => `<label class="check" data-tip="${tip}"><input type="checkbox" aria-label="${key === "face" ? "人脸感知" : "智能初筛"}" data-ui-change="pref-bool" data-ui-arg="${key}" data-control="${target}" ${read(target,"checked") ? "checked" : ""} ${target === "opt-face-aware" && (!read("opt-prescreen","checked") || $(target).dataset.unsupported) ? "disabled" : ""}>开启</label>`;
  const segments = (key, target, options, tip) => {
    const radio = ["prescreen-strength", "score-image-side"].includes(target);
    const value = read(target, radio ? "radio" : "value");
    return `<div class="seg" role="group">${options.map(([id, label]) => `<button type="button" aria-pressed="${value === id}" data-ui-act="pref" data-ui-arg="${key}|${label}" data-control="${target}" data-value="${id}" data-tip="${tip}">${label}</button>`).join("")}</div>`;
  };
  let rows = "";
  if (engine === "fast") {
    rows += row("推荐预设", "滑杆影响本地组内排序；美学、人脸非零时可能加载额外模型。", select("preset", "selection-preset",
      [["light","轻量"],["balanced","均衡"],["sharp","清晰优先"],["aesthetic","美学优先"],["portrait","人像优先"],["custom","自定义"]],
      "选择预设会改写下面的四个权重"));
    rows += '<div class="grid2" style="padding:4px 0 10px">' + [["sharpness","sharp","清晰度"],["aesthetic","aes","美学"],["face","face","人脸状态"],["exposure","exp","曝光影调"]].map(([id, key, name]) =>
      `<label class="field"><span class="small">${name} <span class="num muted">${Number(read("weight-"+id))}</span></span><input type="range" min="0" max="100" value="${Number(read("weight-"+id))}" data-ui-change="pref-weight" data-ui-arg="${key}" data-control="weight-${id}" data-tip="调整「${name}」在组内排序中的权重；无人脸时人脸权重不计入"></label>`).join("") + "</div>";
  }
  if (engine !== "tycoon") {
    rows += row("智能初筛","先挑出模糊、闭眼、过曝等照片，由你复核后再放手。",toggle("prescreen","opt-prescreen","关闭后初筛力度不生效"));
    rows += row("初筛力度","进阶会挑出更多照片供你复核。",read("opt-prescreen","checked")
      ? segments("pstrength","prescreen-strength",[["standard","标准"],["advanced","进阶"]],"设置初筛的严格程度")
      : '<span class="small muted">初筛已关闭</span>');
  }
  if (engine === "expert") rows += row("人脸感知","影响初筛对人像的判断，不会禁止分组所需的人脸特征。",toggle("face","opt-face-aware","开启后初筛会考虑人脸状态"));
  if (engine === "tycoon") {
    rows += row("API 评级方法","后者保留英文评级过程，同时给出中文理由。",segments("method","ordinal-experiment",
      [["baseline","标准三档"],["bilingual_reason","英文评级＋中文说明"]],"独照直接送评；每组派送首选和次选，各自取得评级"));
    rows += row("评级对应星级",read("star-mapping") === "main_alt" ? "低 / 中 / 高档的独照或首选为 1 / 3 / 5 星，同档次选为 1 / 2 / 4 星。" : "旧任务的映射方式，仍可选用。",
      select("mapping","star-mapping",[["main_alt","主次分星"],["123","旧 1 / 2 / 3 星"],["345","旧 3 / 4 / 5 星"]],"决定 AI 档位如何换算成星级；旧任务沿用已保存设置"));
    rows += row("长连拍每段上限","只拆超过上限的连拍组，每段最多两张送评。上限越小，送评越多。",
      segments("burst","burst-segment-limit",[["3","3"],["5","5"],["12","12"]],"默认 12 张，会记住上次选择；继续旧任务不重新分组"));
    rows += row("API 图片尺寸","只影响上传评分的照片尺寸；较小可能丢细节，不一定省 Token。",
      segments("imgSize","score-image-side",[["512","512"],["384","384"],["256","256"]],"不改本地分组、缓存或预览；旧任务使用已保存尺寸"));
  }
  container.innerHTML = rows + `<div class="row" style="padding-top:10px;border-top:1px solid var(--line)"><span class="note">只重置当前模式的分组、推荐和专属参数；保留共用设置、API 与历史任务。</span><span class="spacer"></span>${compact ? '<a class="btn sm quiet" href="#prefs" data-tip="打开完整设置页">全部设置</a>' : ''}<button type="button" class="btn sm" data-ui-act="mode-reset" data-ui-arg="${mode}" data-tip="恢复${mode}模式的默认值">恢复本模式默认</button></div>`;
}

function changeHomeModeControl(event) {
  const field = event.target;
  const id = field.dataset.control;
  if (!id) return;
  const button = field.tagName === "BUTTON";
  const target = $(id) || document.querySelector(`input[name="${id}"][value="${field.dataset.value}"]`);
  if (!target) return;
  if (target.type === "checkbox") target.checked = field.checked;
  else if (target.type === "radio") target.checked = true;
  else target.value = button ? field.dataset.value : field.value;
  if (field.type === "range") {
    target.dispatchEvent(new Event("input",{bubbles:true}));
    field.parentElement.querySelector(".num").textContent = field.value;
    $("home-mode-options").querySelector('[data-control="selection-preset"]').value = "custom";
  } else {
    target.dispatchEvent(new Event("change",{bubbles:true}));
    renderHomeModeOptions();
  }
}

// 模式切换：联动 .is-active 视觉态 + 联动 face_aware 可用性 + 土豪模式模型选择
function syncEngineSwitch() {
  const engine = currentEngine();
  document.body.dataset.engine = engine;
  homeControls(".engine-opt").forEach(el => {
    el.classList.toggle("is-active", el.dataset.engine === engine);
  });
  homeControls("[data-ui-act='home-mode']").forEach(button => {
    button.setAttribute("aria-pressed", String(button.dataset.engine === engine));
  });
  syncPrescreenStrength();
  syncTycoonPicker(engine);
  syncSelectionMode(engine);
  updateAdvancedSettings();
  updateWorkspaceSummary();
  renderHomeModeOptions();
  syncHomeProviderWarning();
}
document.querySelectorAll('input[name="engine"]').forEach(el => {
  el.addEventListener("change", () => {
    syncEngineSwitch();
    void refreshHomeEstimates();
    if (macArchiveFlow()) {
      resetArchiveDestination();
      if (archiveAction() !== "rate") chooseArchiveDestination();
    }
  });
});
syncEngineSwitch();  // 初始化：按当前引擎设置 body[data-engine] 与参数区显隐
$("home-mode-options").addEventListener("input", event => {
  if (event.target.type === "range") changeHomeModeControl(event);
});
$("home-mode-options").addEventListener("change", event => {
  if (event.target.type !== "range") changeHomeModeControl(event);
});
$("home-mode-options").addEventListener("click", async event => {
  if (event.target.closest('a[href="#prefs"]')) {
    event.preventDefault();
    showView("prefs");
    return;
  }
  if (event.target.matches('button[data-control]')) changeHomeModeControl(event);
  if (event.target.dataset.uiAct === "mode-reset") {
    const mode = event.target.dataset.uiArg;
    if (await openGlobalDialog(`恢复${mode}模式默认？`, "只重置这个模式的分组、推荐和专属参数。共用设置、API 供应商和历史任务都保留。", {ok:"恢复默认", cancel:true})) {
      resetCurrentModeSettings();
      renderHomeModeOptions();
      persistUiPreferences();
      void refreshHomeEstimates();
      toast(`已恢复${mode}模式默认。`);
    }
  }
});
document.querySelectorAll("[data-ui-act='home-mode']").forEach(button => {
  button.addEventListener("click", () => {
    const radio = document.querySelector(`input[name="engine"][value="${button.dataset.engine}"]`);
    if (radio && !radio.checked) radio.click();
  });
});
// 整个 .engine-opt 块都可点击切换（不只点 radio）
document.querySelectorAll(".engine-opt").forEach(el => {
  el.addEventListener("click", () => {
    const radio = el.querySelector('input[type="radio"]');
    if (radio && !radio.checked) {
      radio.checked = true;
      radio.dispatchEvent(new Event("change", {bubbles:true}));
    }
  });
});

// ---------- 土豪模式模型选择 + API Key 管理 ----------
let llmModelsLoaded = false;
let arkKeyConfigured = false;
let llmProviderState = null;
let llmDiscovery = null;
let llmDiscoveryEpoch = 0;
let llmDiscoveryTimer = null;
let llmDiscoveryController = null;
let llmConfigBusy = false;
let llmDiscoveryPending = null;
let llmModelLoadEpoch = 0;

function llmModelStorageKey(config = llmProviderState) {
  return `pic_selecter.llm_model.${config?.provider || "custom"}.${String(config?.base_url || "").replace(/\/+$/, "")}`;
}

function llmDraft() {
  return {provider: $("llm-provider-select")?.value || "auto",
    base_url: ($("llm-base-url")?.value || "").trim(), key: ($("tycoon-key-input")?.value || "").trim()};
}

function llmDraftStamp() { return JSON.stringify(llmDraft()); }

function clearLlmDiscovery() {
  llmDiscoveryEpoch++;
  clearTimeout(llmDiscoveryTimer);
  llmDiscoveryController?.abort();
  llmDiscoveryPending = null;
  llmDiscovery = null;
  $("llm-discovery-preview").hidden = true;
  $("llm-manual-model-row").hidden = true;
  $("llm-probe-model").hidden = true;
  $("llm-discovery-search").value = "";
  $("llm-manual-model").value = "";
}

function scheduleLlmDiscovery() {
  clearLlmDiscovery();
  $("llm-discovery-status").textContent = "填写接口网址和 API 密钥后自动获取模型，保存后生效。";
  const draft = llmDraft();
  if (!draft.base_url || (!draft.key && !llmProviderState?.configured && !llmProviderState?.providers?.some(p => p.configured))) return;
  llmDiscoveryTimer = setTimeout(() => discoverLlmModels(), 700);
}

function renderDiscoveredModels() {
  const select = $("llm-discovered-model");
  const query = $("llm-discovery-search").value.trim().toLowerCase();
  select.replaceChildren(new Option("请选择默认照片模型", ""));
  for (const model of llmDiscovery?.models || []) {
    if (query && !model.id.toLowerCase().includes(query) && model.id !== llmDiscovery.model) continue;
    const option = new Option(model.label || model.id, model.id);
    // 目录声明不支持的模型仍可主动测试，后端会阻止未经实测的保存。
    select.appendChild(option);
  }
  select.value = llmDiscovery?.model || "";
}

function discoverLlmModels() {
  const stamp = llmDraftStamp();
  if (llmDiscovery?.stamp === stamp) return Promise.resolve(llmDiscovery);
  if (llmDiscoveryPending?.stamp === stamp) return llmDiscoveryPending.promise;
  const promise = performLlmDiscovery();
  llmDiscoveryPending = {stamp, promise};
  promise.finally(() => { if (llmDiscoveryPending?.promise === promise) llmDiscoveryPending = null; });
  return promise;
}

async function performLlmDiscovery() {
  const stamp = llmDraftStamp();
  if (llmDiscovery?.stamp === stamp) return llmDiscovery;
  clearTimeout(llmDiscoveryTimer);
  llmDiscoveryController?.abort();
  const epoch = ++llmDiscoveryEpoch;
  const controller = new AbortController();
  llmDiscoveryController = controller;
  const timeout = setTimeout(() => controller.abort(), 25000);
  $("llm-discovery-status").textContent = "正在识别服务商并获取模型…";
  try {
    const response = await fetch("/api/llm_discover", {method:"POST", headers:{"Content-Type":"application/json"},
      body:stamp, signal:controller.signal});
    const data = await response.json();
    if (epoch !== llmDiscoveryEpoch || stamp !== llmDraftStamp() || $("tycoon-key-edit").hidden) return null;
    if (!response.ok || !data.ok) throw new Error(data.error || "获取模型失败");
    llmDiscovery = {...data, stamp};
    $("llm-discovery-preview").hidden = !!data.manual;
    $("llm-manual-model-row").hidden = !data.manual;
    $("llm-probe-model").hidden = false;
    renderDiscoveredModels();
    const supported = data.models.filter(m => m.vision === "supported").length;
    const unknown = data.models.filter(m => !m.vision || m.vision === "unknown").length;
    $("llm-discovery-status").textContent = data.manual ? data.notice || "接口没有提供模型，请手动填写模型 ID。"
      : `已识别 ${data.provider}，发现 ${data.models.length} 个模型：${supported} 个声明支持图片或已实测，${unknown} 个图片能力待验证。目录可能不完整，可选中模型后测试。`;
    return llmDiscovery;
  } catch (error) {
    if (epoch === llmDiscoveryEpoch) $("llm-discovery-status").textContent = error.name === "AbortError"
      ? "获取模型超时，点击识别并保存可重试。旧配置保留。" : `获取失败：${error.message}。旧配置保留。`;
    return null;
  } finally { clearTimeout(timeout); }
}

function setLlmConfigBusy(busy) {
  llmConfigBusy = busy;
  for (const id of ["llm-provider-select", "llm-base-url", "tycoon-key-input", "tycoon-key-save", "tycoon-key-cancel",
    "tycoon-key-clear", "llm-discovered-model", "llm-manual-model", "llm-probe-model", "llm-discovery-search", "tycoon-key-btn"]) {
    if ($(id)) $(id).disabled = busy;
  }
}

async function probeLlmModel() {
  if (llmConfigBusy) return;
  const model = llmDiscovery?.manual ? $("llm-manual-model").value.trim() : $("llm-discovered-model").value;
  if (!model || llmDiscovery?.stamp !== llmDraftStamp()) { $("llm-discovery-status").textContent = "请先获取目录并选择模型，或填写模型 ID。"; return; }
  const stamp = llmDraftStamp();
  const epoch = llmDiscoveryEpoch;
  setLlmConfigBusy(true);
  $("llm-discovery-status").textContent = "正在发送内置测试图片，验证图片输入与 JSON 输出…";
  try {
    const response = await fetch("/api/llm_probe", {method:"POST", headers:{"Content-Type":"application/json"}, body:JSON.stringify({...llmDraft(),model})});
    const result = await response.json();
    if (epoch !== llmDiscoveryEpoch || stamp !== llmDraftStamp() || $("tycoon-key-edit").hidden ||
        model !== (llmDiscovery?.manual ? $("llm-manual-model").value.trim() : $("llm-discovered-model").value)) return;
    if (!response.ok || !result.ok) throw new Error(result.error || "测试失败");
    if (result.model !== model) throw new Error("测试结果与所选模型不一致，请重试");
    const selected = llmDiscovery.models.find(item => item.id === model);
    if (selected && result.model_info) {
      Object.assign(selected, {vision:result.model_info.vision, image_verified:result.model_info.image_verified,
        vision_source:result.model_info.vision_source, scoring_status:"unverified",
        label:`${selected.label_base || selected.id} · 图片实测通过 · 评分待验证`});
      llmDiscovery.model = model;
      renderDiscoveredModels();
    }
    $("llm-discovery-status").textContent = `${model}：图片输入和简单 JSON 测试通过，可保存。正式评分仍待验证。`;
  } catch (error) {
    if (epoch === llmDiscoveryEpoch && stamp === llmDraftStamp() && !$("tycoon-key-edit").hidden)
      $("llm-discovery-status").textContent = `测试未通过：${error.message}。未确认图片能力，不据此判定模型不支持；旧配置保留。`;
  }
  finally { setLlmConfigBusy(false); }
}

function syncLlmProviderEdit() {
  const provider = $("llm-provider-select")?.value || "ark";
  const preset = llmProviderState?.providers?.find(item => item.id === provider);
  $("llm-base-url-row").hidden = false;
  const input = $("tycoon-key-input");
  if (input) input.placeholder = preset?.key_hint || "粘贴服务商 API 密钥（仅保存在本机）";
  const consoleLink = $("llm-provider-console");
  if (consoleLink) {
    consoleLink.hidden = !preset?.console;
    consoleLink.href = preset?.console || "#";
  }
  const clear = $("tycoon-key-clear");
  if (clear) clear.hidden = !arkKeyConfigured;
  const note = $("llm-provider-key-note");
  if (note) note.textContent = preset?.configured
    ? "此服务商已保存密钥，留空可直接切换。"
    : "密钥仅在本机保存；自动识别不发送照片。保存后用于新任务；旧任务可选择“使用新配置继续”。";
}

function llmPrivacyHint(model = $("llm-model-select")?.value || "") {
  const provider = llmProviderState?.provider || "当前服务商";
  if (provider === "openrouter" && model === "thinkingmachines/inkling:free") {
    return "Inkling 免费端点仅开放给指定智能体平台，当前应用访问会被拒绝。该端点会记录输入与输出；请选择其他视觉模型处理照片。";
  }
  return `已就绪（${llmProviderState?.base_url || provider} · ${model}）。图片缩略图会上传至所选服务商；费用与数据使用按该模型规则执行。`;
}

function syncTycoonPicker(engine) {
  const picker = $("tycoon-model-picker");
  if (!picker) return;
  if (engine === "tycoon") {
    picker.hidden = false;
    refreshArkKeyStatus();  // 每次切到土豪都查一遍 key 状态
  } else {
    picker.hidden = true;
  }
}

async function refreshArkKeyStatus() {
  if ($("provider-manager")) return window.refreshProviders?.();
  const badge = $("tycoon-key-badge");
  const btn = $("tycoon-key-btn");
  const select = $("llm-model-select");
  if (!badge) return;
  try {
    const r = await fetch("/api/llm_config");
    const data = await r.json();
    if (llmProviderState && (llmModelStorageKey(data) !== llmModelStorageKey(llmProviderState) || data.model !== llmProviderState.model)) llmModelsLoaded = false;
    llmProviderState = data;
    if ($("tycoon-key-edit")?.hidden) {
      $("llm-provider-select").value = "auto";
      $("llm-base-url").value = data.base_url || "";
      syncLlmProviderEdit();
    }
    arkKeyConfigured = !!data.configured;
    if (data.configured) {
      const src = data.source === "env" ? "环境变量" : "本地存储";
      const label = data.providers?.find(item => item.id === data.provider)?.label || data.provider || "API";
      badge.textContent = `${label} · API 密钥已配置 · ${src}`;
      btn.textContent = "修改";
      // 自动加载模型
      if (!llmModelsLoaded) await loadLlmModels();
    } else {
      badge.innerHTML = `<span class="tycoon-key-warn">●</span> 未配置 API 密钥`;
      btn.textContent = "设置 API 密钥";
      llmModelsLoaded = false;
      if (select) {
        select.innerHTML = '<option value="">请先配置 API 密钥</option>';
      }
    }
  } catch (e) {
    badge.innerHTML = `<span class="tycoon-key-warn">●</span> 状态查询失败：${e.message}`;
  }
}

async function saveArkKey() {
  if (llmConfigBusy) return;
  const input = $("tycoon-key-input");
  const saveBtn = $("tycoon-key-save");
  const key = (input?.value || "").trim();
  const provider = $("llm-provider-select")?.value || "auto";
  const base_url = ($("llm-base-url")?.value || "").trim();
  if (!base_url) { setStatus("请填写接口网址", "error"); $("llm-base-url")?.focus(); return; }
  setLlmConfigBusy(true);
  if (saveBtn) saveBtn.textContent = "正在保存…";
  try {
    const discovered = await discoverLlmModels();
    if (!discovered) return;
    const model = discovered.manual ? $("llm-manual-model").value.trim() : $("llm-discovered-model").value;
    if (!model) { $("llm-discovery-status").textContent = "请选择默认照片模型，或填写准确的模型 ID。"; return; }
    if (discovered.models.some(item => item.id === model && item.vision === "unsupported")) {
      $("llm-discovery-status").textContent = "目录声明该模型不支持图片输入或文字输出。若目录有误，请先点击测试图片支持，通过后再保存。";
      return;
    }
    const r = await fetch("/api/llm_config", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ key, provider, base_url, model }),
    });
    const data = await r.json();
    if (!r.ok || !data.ok) {
      throw new Error(data.error || "验证失败");
    }
    // 成功：关闭录入面板、清空输入、刷新状态
    if (input) input.value = "";
    if (data.model) localStorage.setItem(llmModelStorageKey(data), data.model);
    $("tycoon-key-edit").hidden = true;
    llmModelsLoaded = true;
    void refreshHomeEstimates();
    llmProviderState = {...llmProviderState, ...data, configured:true};
    await loadLlmModels(false, {...data, preferred_model:data.model, models: data.manual ? [data.model_info || {id:data.model,label:`${data.model} · 手动配置，图片能力待验证`,vision:"unknown"}] : data.models.filter(m => m.vision !== "unsupported")});
    await refreshArkKeyStatus();
    clearLlmDiscovery();
    setStatus(`✓ 已保存：${data.base_url} · ${data.model}。旧任务可选择“使用新配置继续”。`, "idle");
  } catch (e) {
    setStatus(`× ${e.message}`, "error");
  } finally {
    setLlmConfigBusy(false);
    if (saveBtn) saveBtn.textContent = "识别并保存";
  }
}

async function clearArkKey() {
  if (!confirm("清除 API 密钥？\n\n将删除本机保存的密钥；重新填写后才能使用此接口。历史任务和评级结果保留。")) return;
  try {
    const response = await fetch("/api/llm_config", {
      method: "DELETE", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ provider: llmProviderState?.provider }),
    });
    const result = await response.json();
    if (!response.ok) throw new Error(result.error || "清除失败");
    llmModelsLoaded = false;
    await refreshArkKeyStatus();
  } catch (e) {
    setStatus(`清除失败：${e.message}`, "error");
  }
}

// Key 按钮：切换录入面板的展开/收起
const keyBtn = document.getElementById("tycoon-key-btn");
function openProviderSettings() {
  showView("providers");
  $("provider-manager")?.focus({preventScroll:true});
  window.refreshProviders?.().catch(() => {});
}
for (const id of ["api-config-settings", "workspace-provider-settings", "home-api-settings", "proc-api-settings"]) {
  $(id)?.addEventListener("click", openProviderSettings);
}
document.getElementById("api-config-resume")?.addEventListener("click", () => {
  const jobId = $("api-config-actions")?.dataset.job;
  if (jobId) resumeTask(jobId, true);
});
if (keyBtn) {
  keyBtn.addEventListener("click", () => {
    const edit = $("tycoon-key-edit");
    if (edit) {
      edit.hidden = !edit.hidden;
      clearLlmDiscovery();
      if (edit.hidden) return;
      $("llm-provider-select").value = "auto";
      $("llm-base-url").value = llmProviderState?.base_url || "";
      // 已配置时显示"清除"按钮
      const clearBtn = $("tycoon-key-clear");
      if (clearBtn) clearBtn.hidden = !arkKeyConfigured;
      if (!edit.hidden) $("tycoon-key-input")?.focus();
      if (!edit.hidden) syncLlmProviderEdit();
    }
  });
}
const keySaveBtn = document.getElementById("tycoon-key-save");
$("llm-provider-select")?.addEventListener("change", () => {
  $("tycoon-key-input").value = "";
  const preset = llmProviderState?.providers?.find(item => item.id === $("llm-provider-select").value);
  if (preset?.base_url) $("llm-base-url").value = preset.base_url;
  syncLlmProviderEdit();
  scheduleLlmDiscovery();
});
$("llm-base-url")?.addEventListener("input", scheduleLlmDiscovery);
$("tycoon-key-input")?.addEventListener("input", scheduleLlmDiscovery);
$("llm-discovery-search")?.addEventListener("input", renderDiscoveredModels);
$("llm-discovered-model")?.addEventListener("change", () => {
  if (llmDiscovery) {
    llmDiscovery.model = $("llm-discovered-model").value;
    const model = llmDiscovery.models.find(item => item.id === llmDiscovery.model);
    $("llm-discovery-status").textContent = model?.label || "请选择模型后测试。";
  }
});
$("llm-manual-model")?.addEventListener("input", () => {
  $("llm-discovery-status").textContent = "手动模型的图片能力待验证，测试结果仅适用于所选模型。";
});
$("llm-probe-model")?.addEventListener("click", probeLlmModel);
if (keySaveBtn) keySaveBtn.addEventListener("click", saveArkKey);
const keyCancelBtn = document.getElementById("tycoon-key-cancel");
if (keyCancelBtn) {
  keyCancelBtn.addEventListener("click", () => {
    $("tycoon-key-edit").hidden = true;
    clearLlmDiscovery();
    $("llm-provider-select").value = "auto";
    $("llm-base-url").value = llmProviderState?.base_url || "";
    syncLlmProviderEdit();
    const inp = $("tycoon-key-input");
    if (inp) inp.value = "";
  });
}
const keyClearBtn = document.getElementById("tycoon-key-clear");
if (keyClearBtn) {
  keyClearBtn.addEventListener("click", async () => {
    await clearArkKey();
    $("tycoon-key-edit").hidden = true;
  });
}
const keyInput = document.getElementById("tycoon-key-input");
if (keyInput) {
  keyInput.addEventListener("keydown", (e) => {
    if (e.key === "Enter") { e.preventDefault(); saveArkKey(); }
  });
}
async function loadLlmModels(force = false, supplied = null) {
  const epoch = ++llmModelLoadEpoch;
  const select = $("llm-model-select");
  const hint = $("tycoon-hint");
  if (!select) return;
  select.innerHTML = '<option value="">加载中...</option>';
  try {
    const r = supplied ? {ok:true} : await fetch(`/api/llm_models${force ? "?refresh=1" : ""}`);
    const data = supplied || await r.json();
    if (epoch !== llmModelLoadEpoch) return;
    if (!r.ok) {
      select.innerHTML = '<option value="">不可用</option>';
      hint.textContent = `获取模型列表失败：${data.error || "接口未返回可用列表"}。请检查供应商、接口网址和 API 密钥。`;
      hint.classList.add("tycoon-hint-error");
      return;
    }
    const rawModels = Array.isArray(data.models) ? data.models : [];
    const seenModelIds = new Set();
    const models = rawModels.filter(m => {
      const id = String(m?.id || "").trim();
      if (!id) return false;
      const key = id;
      if (seenModelIds.has(key)) return false;
      seenModelIds.add(key);
      return true;
    }).map(m => ({ ...m, id: String(m.id).trim() }));
    if (!models.length) {
      select.innerHTML = '<option value="">无可用模型</option>';
      hint.textContent = "此接口暂未返回可用的视觉模型。请核对供应商和 API 密钥；列表为空不等于账号不支持图片。";
      hint.classList.add("tycoon-hint-error");
      return;
    }
    // 按 tier 分组：pro / lite / mini / other
    const groups = { free: [], pro: [], lite: [], mini: [], other: [] };
    models.forEach(m => { (groups[m.tier] || groups.other).push(m); });
    const tierName = { free: "免费模型", pro: "Pro（高质量）", lite: "Lite（平衡）", mini: "Mini（轻量便宜）", other: "其他" };
    select.innerHTML = "";
    for (const tier of ["free", "pro", "lite", "mini", "other"]) {
      const arr = groups[tier];
      if (!arr.length) continue;
      const optgroup = document.createElement("optgroup");
      optgroup.label = tierName[tier];
      arr.forEach(m => {
        const opt = document.createElement("option");
        opt.value = m.id;
        opt.textContent = m.label;
        optgroup.appendChild(opt);
      });
      select.appendChild(optgroup);
    }
    // 默认选中：优先 localStorage；否则按候选列表取第一个存在的；
    // 都没有则降级到 mini 档最后一个。
    const provider = data.provider || llmProviderState?.provider || "ark";
    const saved = data.preferred_model || localStorage.getItem(llmModelStorageKey(data)) || data.model;
    const preferredList = [
      llmProviderState?.providers?.find(item => item.id === provider)?.default_model,
      "glm-4.6v-flash",            // 智谱免费视觉模型（自定义端点时优先）
      "doubao-seed-2-0-mini-260428" // 火山方舟默认
    ];
    const allOptions = [...select.options];
    const preferred = preferredList.find(p => allOptions.some(o => o.value === p));
    if (saved && allOptions.some(o => o.value === saved)) {
      select.value = saved;
    } else if (preferred) {
      select.value = preferred;
    } else if (groups.mini.length) {
      select.value = groups.mini[groups.mini.length - 1].id;
    }
    hint.textContent = llmPrivacyHint(select.value);
    hint.classList.remove("tycoon-hint-error");
    llmModelsLoaded = true;
  } catch (e) {
    if (epoch !== llmModelLoadEpoch) return;
    select.innerHTML = '<option value="">网络错误</option>';
    hint.textContent = `× ${e.message || "拉取失败"}`;
    hint.classList.add("tycoon-hint-error");
  }
}
const llmSelect = $("llm-model-select");
if (llmSelect) {
  llmSelect.addEventListener("change", () => {
    if (llmSelect.value) localStorage.setItem(llmModelStorageKey(), llmSelect.value);
    $("tycoon-hint").textContent = llmPrivacyHint(llmSelect.value);
  });
}
const llmRefreshBtn = $("llm-model-refresh");
if (llmRefreshBtn) {
  llmRefreshBtn.addEventListener("click", () => {
    llmModelsLoaded = false;
    loadLlmModels(true);
  });
}

syncEngineSwitch();

function restoreRuntimeChoice() {
  try {
    const mode = JSON.parse(localStorage.getItem("pianke.selection." + currentEngine()) || "null");
    if (mode?.ui_controls) { setModeSettings(mode.ui_controls); return; }
    const saved = localStorage.getItem(RUNTIME_KEY) || "auto";
    const input = document.querySelector(`input[name="runtime"][value="${saved}"]`);
    if (input) input.checked = true;
  } catch { /* 设置存储不可用时保留当前选择。 */ }
}
document.querySelectorAll('input[name="runtime"]').forEach((el) => {
  el.addEventListener("change", () => {
    localStorage.setItem(RUNTIME_KEY, currentRuntime());
  });
});
restoreRuntimeChoice();

// 后端没装 insightface → 把人脸感知开关锁死置灰
(async () => {
  try {
    const cap = await fetchJSON("/api/capabilities");
    if (!cap.face_aware) {
      const faceOpt = $("opt-face-aware");
      if (faceOpt) {
        faceOpt.checked = false;
        faceOpt.disabled = true;
        faceOpt.dataset.unsupported = "1";
        const label = faceOpt.parentElement?.querySelector("span");
        if (label) label.textContent = "人脸感知 · 当前不可用";
        const help = $("help-face-aware");
        if (help) help.textContent = "当前安装缺少可用的人脸初筛组件，此项已停用；其他可用设置不受影响。";
        faceOpt.parentElement?.classList.add("is-disabled");
      }
    }
  } catch {}
})();

// ---------- 文件夹快照（路径选好的瞬间触发） ----------
let peekTimer = null;
let peekToken = 0;
let folderPreviewAbort = null;
let folderPreviewUrls = [];

async function loadFolderSamples(previews, token) {
  folderPreviewAbort?.abort();
  folderPreviewAbort = new AbortController();
  const signal = folderPreviewAbort.signal;
  folderPreviewUrls.forEach(url => URL.revokeObjectURL(url));
  folderPreviewUrls = [];
  const wrap = $("snap-samples"), status = $("snap-preview-status");
  wrap.replaceChildren();
  wrap.style.display = previews.length ? "" : "none";
  if (status) status.textContent = previews.length ? "正在加载照片预览…" : "没有可预览的照片";
  let loaded = 0, failed = 0, lastError = "";
  for (const preview of previews) {
    if (loaded >= 3 || token !== peekToken || signal.aborted) break;
    try {
      const response = await fetch(preview.url, {signal});
      if (!response.ok) {
        const error = await response.json();
        throw new Error(error.error || "预览读取失败");
      }
      const blob = await response.blob();
      if (token !== peekToken || signal.aborted) break;
      const url = URL.createObjectURL(blob);
      folderPreviewUrls.push(url);
      const img = document.createElement("img");
      img.alt = preview.name || "照片预览"; img.title = preview.name || "照片预览";
      img.src = url;
      wrap.appendChild(img); loaded++;
    } catch (error) {
      if (signal.aborted || token !== peekToken) return;
      failed++; lastError = error.message;
    }
  }
  if (token !== peekToken || signal.aborted) return;
  wrap.style.display = loaded ? "" : "none";
  if (status) status.textContent = loaded
    ? `已显示 ${loaded} 张预览${failed ? ` · ${failed} 张样图读取失败，已跳过` : ""}`
    : lastError || "没有可预览的照片";
}
let homeEstimateCount = 0, homeEstimateRequest = null;
function renderHomeEstimates(estimates = {}) {
  for (const card of document.querySelectorAll('.modes [data-engine]')) {
    const line = card.querySelector('[data-ui="mode-estimate"]');
    const estimate = estimates[card.dataset.engine];
    // 每个分支写出完整文案（与预览「约 # 分钟 · 不调用 API」「约 # 分钟 · 预计 #–# 万 Token」逐字对应），
    // 没有可比较记录时按 R-01 显示「待估算」。行为与拆分前相同。
    const minutes = typeof estimate?.seconds === "number" ? Math.max(1, Math.round(estimate.seconds / 60)) : null;
    const range = estimate?.token_range;
    const low = range && Math.floor(range[0] / 10000), high = range && Math.ceil(range[1] / 10000);
    if (card.dataset.engine !== "tycoon") {
      line.textContent = minutes === null ? "耗时待估算 · 不调用 API" : `约 ${minutes} 分钟 · 不调用 API`;
    } else if (range) {
      line.textContent = minutes === null ? `耗时待估算 · 预计 ${low}–${high} 万 Token` : `约 ${minutes} 分钟 · 预计 ${low}–${high} 万 Token`;
    } else if (estimate) {
      line.textContent = minutes === null ? "耗时待估算 · Token 待估算" : `约 ${minutes} 分钟 · Token 待估算`;
    } else {
      line.textContent = "耗时与 Token 待估算";
    }
    line.title = estimate ? "按当前照片数和近期同类任务的实测记录估算，实际耗时和 Token 会随照片、缓存及接口状况变化。"
      : homeEstimateCount ? "没有可比较的完成记录，暂时无法估算。" : "选择照片文件夹后，结合已有任务统计估算。";
  }
}
async function refreshHomeEstimates() {
  homeEstimateRequest?.abort();
  renderHomeEstimates();
  if (!homeEstimateCount) return;
  const request = homeEstimateRequest = new AbortController();
  let deep = {};
  try { deep = JSON.parse(localStorage.getItem("pianke.selection.tycoon") || "null") || {}; }
  catch { /* Falling back to deep-mode defaults keeps local estimates available. */ }
  const scoreSide = [256, 384, 512].find(side => deep.ui_controls?.["score-image-side:" + side]) || 512;
  const isDeep = currentEngine() === "tycoon";
  const body = {
    count: homeEstimateCount, file_types: collectFileTypes(),
    file_check_mode: $("file-check-mode")?.value || "filename",
    profile: $("performance-profile")?.value || "auto",
    model: $("llm-model-select")?.value || "",
    score_side: isDeep ? effectiveScoreImageSide() : scoreSide,
    experiment: (isDeep ? $("ordinal-experiment")?.value : deep.experiment_id) || "baseline",
  };
  try {
    const result = await fetchJSON("/api/home_estimates", {
      method: "POST", body: JSON.stringify(body), signal: request.signal, timeoutMs: 5000,
    });
    if (!request.signal.aborted) renderHomeEstimates(result.estimates);
  } catch {
    // An unavailable estimate must never block folder selection or starting the task.
  }
}
function requestFolderPeek(folder, recursive = $("opt-recursive")?.checked !== false) {
  globalThis.TaskParts?.changeFolder(folder);
  homeEstimateCount = 0;
  void refreshHomeEstimates();
  renderHomeFolderError("");
  $("home-snapshot").hidden = true;
  $("home-parts-preview").hidden = true;
  updateWorkspaceSummary(folder ? "正在读取…" : "待选择");
  if (macArchiveFlow() && archiveDestination.context !== archiveContext()) resetArchiveDestination();
  clearTimeout(peekTimer);
  ++peekToken;
  folderPreviewAbort?.abort();
  if (!folder) {
    loadFolderSamples([], peekToken);
    $("folder-snapshot").classList.add("hidden");
    setStatus("引擎就绪", "idle");
    return;
  }
  peekTimer = setTimeout(() => void readHomeFolder(folder, recursive), 200);
}
let homeFolderRead;
function readHomeFolder(folder, recursive) {
  if (!homeFolderRead || homeFolderRead.folder !== folder || homeFolderRead.recursive !== recursive || homeFolderRead.token !== peekToken) {
    const value = doFolderPeek(folder, recursive);
    homeFolderRead = {folder, recursive, token:peekToken, value};
    value.then(valid => {
      if (!valid && homeFolderRead?.value === value) homeFolderRead = null;
    }).catch(error => {
      if (homeFolderRead?.value !== value) return;
      homeFolderRead = null;
      renderHomeFolderError(error.message);
    });
  }
  return homeFolderRead.value;
}
function renderHomeFolderError(message) {
  const error = $("home-path-error");
  error.textContent = message;
  error.hidden = !message;
  $("folder-input").classList.toggle("err", !!message);
  $("folder-input").setAttribute("aria-invalid", String(!!message));
}
async function doFolderPeek(folder, recursive = true) {
  const myToken = ++peekToken;
  homeEstimateCount = 0;
  void refreshHomeEstimates();
  folderPreviewAbort?.abort();
  $("folder-snapshot").classList.add("hidden");
  setStatus("正在快速读取目录…", "busy");
  let r;
  try {
    r = await fetchJSON("/api/peek_folder", {
      method: "POST",
      timeoutMs: 30000,
      body: JSON.stringify({ folder, recursive, file_types: collectFileTypes(),
        file_check_mode: $("file-check-mode")?.value || "filename" }),
    });
  } catch (error) {
    if (myToken !== peekToken) return;
    updateWorkspaceSummary("暂不可用");
    setStatus(`目录读取失败：${error.message}`, "waiting");
    renderHomeFolderError(error.message);
    return false;
  }
  if (myToken !== peekToken) return;
  if (!r.ok || !r.count) {
    updateWorkspaceSummary(r.ok ? "未找到照片" : "暂不可用");
    $("folder-snapshot").classList.add("hidden");
    setStatus(r.error || "未在该目录找到照片", "idle");
    renderHomeFolderError(r.code === "permission_denied" ? "拾光没有读取这个文件夹的权限。在系统设置里允许访问后再试。"
      : r.ok ? "这个文件夹里没有支持的照片。确认格式勾选（设置 › 照片与文件），或换一个文件夹。"
      : "找不到这个文件夹。检查路径是否完整（以 / 开头），或点「选择文件夹…」。");
    return false;
  }
  $("snap-count").textContent = r.count.toLocaleString();
  $("snap-cap").textContent = "个文件";      // 包含 RAW，所以用"文件"而非"照片"
  const period = r.latest ? `${r.earliest} – ${r.latest}` : r.earliest;
  $("snap-period").textContent = period;
  const tc = r.type_count || {};
  const typeParts = [];
  if (tc.jpg) typeParts.push(`JPG ${tc.jpg}`);
  if (tc.hif) typeParts.push(`HIF ${tc.hif}`);
  if (tc.raw) typeParts.push(`RAW ${tc.raw}`);
  if (tc.other) typeParts.push(`其它 ${tc.other}`);
  $("snap-types").textContent = typeParts.join(" · ");
  const primary = r.primary_estimate != null ? r.primary_estimate : r.count;
  homeEstimateCount = primary;
  void refreshHomeEstimates();
  $("home-photo-count").textContent = primary.toLocaleString();
  $("home-format-count").textContent = typeParts.join(" · ");
  $("home-subfolder-count").textContent = (r.subfolder_count || 0).toLocaleString();
  $("home-subfolder-label").textContent = `个子文件夹${recursive ? "（已包含）" : "（未包含）"}`;
  $("home-snapshot").hidden = false;
  updateWorkspaceSummary(`${primary.toLocaleString()} 张${typeParts.length ? ` · ${typeParts.map(type => type.split(" ")[0]).join("、")}` : ""}`);
  let activeLine = r.active_period ? `主要在 ${r.active_period} 拍摄` : "";
  if (primary != null && primary !== r.count) {
    activeLine += activeLine ? ` · 预估 ${primary} 张主图` : `预估 ${primary} 张主图`;
  }
  $("snap-active").textContent = activeLine;
  $("snap-size").textContent = r.size_text;
  $("snap-resume").textContent = r.span_days > 1 ? `跨 ${r.span_days} 天` : "";
  if (globalThis.TaskParts) {
    try { await globalThis.TaskParts.prepare(folder); }
    catch(error) {
      if(myToken!==peekToken)return;
      $("snap-preview-status").textContent=error.message;
      renderHomeFolderError(error.message);
      setStatus('照片清单尚未完成','waiting');
      return false;
    }
  } else loadFolderSamples(r.sample_previews || [], myToken);
  if(myToken!==peekToken)return;
  if (!globalThis.TaskParts || globalThis.TaskParts.isProject()) $("folder-snapshot").classList.remove("hidden");
  setStatus(`已读取 ${r.count.toLocaleString()} 个文件 · 待处理`, "idle");
  return true;
}

$("folder-input").addEventListener("input", (e) => {
  requestFolderPeek(e.target.value.trim(), $("opt-recursive")?.checked !== false);
});
$("opt-recursive")?.addEventListener("change", () => {
  const folder = $("folder-input").value.trim();
  requestFolderPeek(folder, $("opt-recursive").checked);
  if (folder) toast("扫描范围已改变，分割预览已重新计算。");
});
document.addEventListener("change", event => {
  if (event.target.matches("#ft-jpg,#ft-hif,#ft-raw,#file-check-mode")) {
    const folder = $("folder-input").value.trim();
    if (folder) requestFolderPeek(folder);
  } else if (event.target.matches('#performance-profile,#llm-model-select,#ordinal-experiment,input[name="score-image-side"]')) {
    void refreshHomeEstimates();
  }
});

const dropZone = $("dropzone");
["dragover", "dragenter"].forEach((e) =>
  dropZone.addEventListener(e, (ev) => {
    ev.preventDefault();
    dropZone.classList.add("over");
  })
);
["dragleave", "drop"].forEach((e) =>
  dropZone.addEventListener(e, (ev) => {
    ev.preventDefault();
    dropZone.classList.remove("over");
  })
);
dropZone.addEventListener("drop", (e) => {
  const f = e.dataTransfer.files?.[0];
  if (f && f.path) {
    $("folder-input").value = f.path;
    requestFolderPeek(f.path);
    return;
  }
  const item = Array.from(e.dataTransfer.items || []).find((it) => it.kind === "file");
  const entry = item?.webkitGetAsEntry?.();
  if (entry?.isDirectory) {
    toast("已识别文件夹；请使用桌面壳或粘贴绝对路径完成读取");
  } else {
    toast("浏览器无法直接获取文件夹路径，请粘贴绝对路径");
  }
});

// ---------------- 文件类型筛选（JPG / HIF / RAW 多选）----------------
const FILE_TYPE_BOXES = { jpg: "ft-jpg", hif: "ft-hif", raw: "ft-raw" };

function collectFileTypes() {
  const picked = ALL_FILE_TYPES.filter((t) => {
    const el = $(FILE_TYPE_BOXES[t]);
    return el && el.checked;
  });
  return picked.length ? picked : [...ALL_FILE_TYPES];
}

function syncFileTypeUI() {
  const picked = collectFileTypes();
  // 至少留一项：只剩最后一个勾选时禁用它，防止勾空
  const lastOne = picked.length === 1 ? picked[0] : null;
  ALL_FILE_TYPES.forEach((t) => {
    const el = $(FILE_TYPE_BOXES[t]);
    if (el) el.disabled = t === lastOne;
  });
  // "只上 JPG/HIF" 依赖 RAW 参与扫描才有意义
  const row = $("opt-prefer-preview-row");
  const box = $("opt-prefer-preview");
  const rawOn = picked.includes("raw");
  if (row) row.classList.toggle("is-disabled", !rawOn);
  if (box) box.disabled = !rawOn;
  return picked;
}

ALL_FILE_TYPES.forEach((t) => {
  const el = $(FILE_TYPE_BOXES[t]);
  if (el) el.addEventListener("change", syncFileTypeUI);
});

// 恢复上次选择（无历史 → 全选）
(function restoreFileTypePrefs() {
  try {
    const saved = JSON.parse(localStorage.getItem(FILE_TYPES_KEY) || "null");
    if (Array.isArray(saved) && saved.length) {
      ALL_FILE_TYPES.forEach((t) => {
        const el = $(FILE_TYPE_BOXES[t]);
        if (el) el.checked = saved.includes(t);
      });
    }
    const pv = localStorage.getItem(PREFER_PREVIEW_KEY);
    const box = $("opt-prefer-preview");
    if (box && pv !== null) box.checked = pv === "1";
  } catch { /* 忽略存储异常 */ }
  syncFileTypeUI();
})();

function selectionValues(validateReferences = false) {
  const weights = {};
  for (const key of ["sharpness", "aesthetic", "face", "exposure"]) weights[key] = Number($("weight-" + key)?.value || 0);
  let references = [];
  if ($("ordinal-experiment")?.value === "references") {
    try { references = JSON.parse($("ordinal-references").value || "[]"); }
    catch { if (validateReferences) throw new Error("参考样片格式无效，请填写有效的 JSON 列表。"); }
  }
  return {preset: $("selection-preset")?.value || "light", weights,
    file_check_mode:$("file-check-mode")?.value || "filename",
    strictness: homeControl('input[name="group-strictness"]:checked')?.value || "standard",
    review: $("selection-review")?.value || "format_only", scoring_protocol:"paper-giaa-single-v1",
    experiment_id:$("ordinal-experiment")?.value || "baseline", image_detail:"low",
    star_mapping:$("star-mapping")?.value || "main_alt",
    rating_policy:$("original-rating-policy")?.value || "preserve_manual",
    rated_as_singles:$("rated-as-singles")?.checked ?? false,
    ...(currentEngine() === "tycoon" ? {burst_segment_limit:Number($("burst-segment-limit")?.value || 12)} : {}),
    ...(currentEngine() === "tycoon" && !["five_grade", "four_gates", "dimensions"].includes($("ordinal-experiment")?.value) ? {archive_layout:"levels_0123"} : {}),
    ...($("ordinal-experiment")?.value === "references" ? {references} : {})};
}

function selectionRatios() {
  const value = selectionValues();
  const sum = Object.values(value.weights).reduce((a,b) => a+b, 0);
  for (const key of Object.keys(value.weights)) {
    const out = $("ratio-" + key);
    if (out) out.textContent = sum ? `${(value.weights[key] / sum * 100).toFixed(1)}%` : "0%";
  }
  const hint = $("selection-weight-hint");
  if (hint) hint.textContent = sum ? "仅调整本地推荐权重；无人脸时排除人脸项，不改变 API 评级标准。" : "至少一个权重必须大于0。";
}

function setSelectionValues(value) {
  const presets = {light:[75,0,0,25], balanced:[40,25,20,15], sharp:[70,10,10,10], aesthetic:[20,60,10,10], portrait:[25,15,50,10]};
  const keys = ["sharpness","aesthetic","face","exposure"];
  if ($("selection-preset")) $("selection-preset").value = value.preset;
  keys.forEach((key,index) => {const el = $("weight-"+key); if (el) el.value = value.weights?.[key] ?? presets[value.preset]?.[index] ?? 0;});
  const strict = homeControl(`input[name="group-strictness"][value="${value.strictness || "standard"}"]`);
  if (strict) strict.checked = true;
  if ($("selection-review")) $("selection-review").value = value.review || "format_only";
  if ($("ordinal-experiment")) $("ordinal-experiment").value = ["baseline", "bilingual_reason"].includes(value.experiment_id) ? value.experiment_id : "baseline";
  if ($("ordinal-references")) $("ordinal-references").value = JSON.stringify(value.references || []);
  if ($("star-mapping")) $("star-mapping").value = value.star_mapping || "main_alt";
  if ($("original-rating-policy")) $("original-rating-policy").value = value.rating_policy || "preserve_manual";
  if ($("rated-as-singles")) $("rated-as-singles").checked = value.rated_as_singles ?? false;
  selectionRatios();
  updateAdvancedSettings();
}

function syncSelectionMode(engine) {
  const box = $("local-selection-settings");
  if (!box || box.dataset.selectionEngine === engine) return;
  const previous = box.dataset.selectionEngine;
  try {
    if (previous) localStorage.setItem("pianke.selection." + previous, JSON.stringify(selectionPreferences()));
    const value = JSON.parse(localStorage.getItem("pianke.selection." + engine) || "null");
    setSelectionValues(value || {preset:engine === "fast" ? "light" : "balanced"});
    setModeSettings(value?.ui_controls, !!previous);
  } catch { setSelectionValues({preset:engine === "fast" ? "light" : "balanced"}); }
  box.dataset.selectionEngine = engine;
  syncPrescreenStrength();
}

$("selection-preset")?.addEventListener("change", () => setSelectionValues({...selectionValues(),preset:$("selection-preset").value,weights:undefined}));
for (const key of ["sharpness","aesthetic","face","exposure"]) $("weight-"+key)?.addEventListener("input", () => { $("selection-preset").value = "custom"; selectionRatios(); });
$("selection-reset")?.addEventListener("click", () => { resetCurrentModeSettings(); renderHomeModeOptions(); });

function historyChoiceDialog(folder, id) {
  const job = lastJobs.find(job => job.job_id === id);
  const describe = (engine, size) => `${{fast:"基础",expert:"专家",tycoon:"深度"}[engine]}模式 · ${size ? `每部分 ${size} 张` : "不分割"}`;
  const body = document.createElement("template");
  body.innerHTML = '<p></p><dl class="kv"><dt>上次参数</dt><dd></dd><dt>当前参数</dt><dd></dd></dl>';
  body.content.querySelector("p").textContent = `「${basename(folder)}」之前处理过，有可用的断点。`;
  const [previous, current] = body.content.querySelectorAll("dd");
  previous.textContent = job ? describe(job.engine, job.part_size) : "使用断点时沿用原参数";
  current.textContent = describe(currentEngine(), Number($("task-part-size").value));
  return openGlobalDialog("发现可恢复的任务",body.content,{actions:[
    {label:"取消", className:"btn quiet left", marker:"dlg-close", tip:"不开始任何任务"},
    {label:"重新开始", className:"btn", marker:"resume-new", value:"restart", tip:"用当前参数新开任务，旧任务保留"},
    {label:"使用断点", className:"btn primary", marker:"resume-use", value:"resume", arg:id, focus:true, tip:"沿用旧参数和已有结果"},
  ]});
}

function saveFileTypePrefs(file_types, prefer_preview) {
  try {
    localStorage.setItem(FILE_TYPES_KEY, JSON.stringify(file_types));
    localStorage.setItem(PREFER_PREVIEW_KEY, prefer_preview ? "1" : "0");
  } catch { /* 忽略存储异常 */ }
}

// 参数记忆是便利功能，存储权限或容量异常不能中断任务启动。
function startPreference(key, value) {
  try {
    if (value !== undefined) localStorage.setItem(key, value);
    else return localStorage.getItem(key);
  } catch {}
  return null;
}

var startInFlight = false;
let pendingStartRequest = null;

async function submitStart(options) {
  const payload = JSON.parse(options.body);
  const {history_choice, ...parameters} = payload;
  const signature = JSON.stringify(parameters);
  if (!pendingStartRequest || pendingStartRequest.signature !== signature) {
    pendingStartRequest = {signature, id: globalThis.crypto?.randomUUID?.() || `${Date.now()}-${Math.random().toString(36).slice(2)}`};
  }
  const requestId = pendingStartRequest.id;
  try {
    return await fetchJSON("/api/start", {...options, timeoutMs:15000,
      body:JSON.stringify({...payload, start_request_id:requestId})});
  } catch (error) {
    if (error.name !== "AbortError" && error.name !== "TypeError" && error.code !== "SERVICE_UNAVAILABLE") throw error;
    $("start-error").textContent = "正在确认后台是否已创建任务…";
    const result = await fetchJSON("/api/jobs", {timeoutMs:5000}).catch(() => null);
    const existing = result?.jobs?.find(job => job.start_request_id === requestId);
    if (existing) return {job_id:existing.job_id, existing:true};
    throw new Error("启动连接超时，尚未确认后台结果。可再次点击开始选片，系统会核对同一次请求，避免重复任务。");
  }
}

async function handleStart(e) {
  if (e && e.preventDefault) e.preventDefault();
  if (startInFlight) return;
  startInFlight = true;
  const button = $("start-btn");
  const readyButton = $("ready-start");
  if (readyButton) { readyButton.disabled = true; readyButton.textContent = "正在启动…"; }
  const original = button.innerHTML;
  button.disabled = true;
  button.textContent = "正在启动…";
  $("start-error").textContent = "";
  setStatus("正在启动…", "busy");
  try {
    if (globalThis.TaskSwitch?.blocked()) throw new Error("请先确认任务切换，再启动新任务");
    await startSelection();
  } catch (err) {
    $("start-error").textContent = err.message || "启动失败，请重试";
    setStatus("启动失败", "error");
  } finally {
    button.innerHTML = original;
    button.disabled = false;
    if (readyButton) {
      readyButton.disabled = false;
      readyButton.textContent = "开始选片";
      $("ready-error").textContent = $("start-error").textContent;
    }
    startInFlight = false;
    renderArchiveDestination();
    if (document.body.dataset.view === "landing" && !$("start-error").textContent) setStatus("准备就绪", "idle");
  }
}

async function startSelection() {
  if (await globalThis.TaskParts?.enterSelected()) return;
  function stage(message) {
    $("start-btn").textContent = message;
    setStatus(message, "busy");
  }
  const folder = $("folder-input").value.trim();
  const dry_run = false;  // 试运行入口已下线；后端仍兼容此参数
  // 默认保留断点；需要清理旧结果时由“重做本次”显式传 wipe_cache=true。
  const wipe_cache = false;
  const mode = archiveAction();
  const engine = currentEngine();
  if (!folder) {
    $("folder-input").focus();
    throw new Error("先选择照片文件夹。");
  }
  clearTimeout(peekTimer);
  if (!await readHomeFolder(folder, $("opt-recursive").checked)) {
    $("folder-input").focus();
    return;
  }
  if (engine !== currentEngine() || folder !== $("folder-input").value.trim()) return;
  if (engine === "tycoon" && homeProviderUnavailable()) {
    syncHomeProviderWarning();
    toast("深度模式需要可用的 API 供应商。", {action:"API 设置", fn:openProviderSettings});
    return;
  }
  const runtime = currentRuntime();
  let archive_parent = macArchiveFlow() && mode !== "rate" ? selectedArchiveRoot() || $("pref-archive-directory")?.value || "" : "";
  const archiveEpoch = archiveDestination.epoch;
  if (macArchiveFlow() && mode !== "rate" && !archive_parent) throw new Error("请先选择本次任务的归档目标根目录");
  if (macArchiveFlow() && mode !== "rate" && archiveDestination.pending) throw new Error("请先完成归档目录选择");
  let prescreen_enabled = $("opt-prescreen").checked;
  const prescreen_strength = homeControl('input[name="prescreen-strength"]:checked')?.value || "standard";
  // 极速模式后端会强制忽略 face_aware，这里也明确传 false 避免歧义
  const face_aware = engine === "expert" && !$("opt-face-aware").disabled && $("opt-face-aware").checked;
  // 文件类型多选：至少勾一项；否则退回全选（后端也会兜底，这里先提示）
  const file_types = collectFileTypes();
  const prefer_preview = $("opt-prefer-preview").checked && file_types.includes("raw");
  const threshold_near = parseInt($("thr-near").value);
  const threshold_far = parseInt($("thr-far").value);
  const near_seconds = parseInt($("thr-near-secs").value) * 60;
  // 土豪模式 AI 专属参数；经典引擎不用（后端也会忽略）
  const group_strictness = homeControl('input[name="group-strictness"]:checked')?.value || "standard";
  const score_profile = homeControl('input[name="score-profile"]:checked')?.value || "standard";
  const score_granularity = homeControl('input[name="score-granularity"]:checked')?.value || "grid_2x2";
  const score_scope = homeControl('input[name="score-scope"]:checked')?.value || "selected_only";
  const score_image_side = effectiveScoreImageSide();
  const raw_relax = $("opt-raw-relax") ? $("opt-raw-relax").checked : true;
  const genre_hint = $("genre-hint")?.value || "auto";
  const recursive = $("opt-recursive")?.checked !== false;
  const performance_profile = $("performance-profile")?.value || "auto";
  // 土豪模式分组/评分全交给 AI，不走本地初筛（避免在 AI 之前误杀）
  if (engine === "tycoon") prescreen_enabled = false;
  $("start-error").textContent = "";
  if (archive_parent) {
    stage("正在校验归档目录…");
    const verified = await validateArchiveParent(archive_parent, archiveEpoch);
    archive_parent = verified.archive_parent;
  }
  stage("正在建立照片清单…");
  const partsPayload = await globalThis.TaskParts?.startPayload();
  if (globalThis.TaskParts && !partsPayload) return;
  const selection_config = selectionValues(true);
  const fileCheckMode = selection_config.file_check_mode;
  const destination = macArchiveFlow() && mode !== "rate"
    ? archiveDestination.preview.preview.join("；") : "";
  if (!Object.values(selection_config.weights).some(v => v > 0)) throw new Error("至少一个选片权重需要大于0");
  startPreference("pianke.selection." + engine, JSON.stringify(selectionPreferences()));

  if (mode === "rate" && !startPreference(CONFIRM_RATE_KEY)) {
    stage("等待确认打星方式…");
    const ok = await confirmDialog(
      "确认打星",
      engine === "tycoon"
        ? "使用当前星级映射和原星级保留策略。接受只保存决定，点击写入才修改照片元数据，支持撤销恢复。继续？"
        : "人工擂台保留的照片写入4星，淘汰照片写入0星，原有星级可能被覆盖。文件保留原位；可通过重选恢复本次写入前的星级。继续？"
    );
    if (!ok) return;
    startPreference(CONFIRM_RATE_KEY, "1");
  } else if (mode === "move" && !dry_run && !startPreference(CONFIRM_MOVE_KEY)) {
    stage("等待确认移动方式…");
    const ok = await confirmDialog(
      "确认移动文件",
      destination ? `原文件将在原有结果确认流程中移入 ${destination}。未确认照片保留原位。继续分析？` : selection_config.archive_layout === "levels_0123"
        ? '原文件将按已确认评级移入本任务工作目录的「按评分归档/0、1、2、3」；未确认的照片保留原位。继续？'
        : '选择"移动"模式：原文件会被搬到 winners/ 与 losers/。强烈推荐"复制"模式以便反悔。继续？'
    );
    if (!ok) return;
    startPreference(CONFIRM_MOVE_KEY, "1");
  } else if (!dry_run && !startPreference(CONFIRM_REAL_KEY)) {
    stage("等待确认处理方式…");
    // 通用兜底确认：文案必须与实际 mode 一致（修复 rate 用户因已点过 CONFIRM_RATE_KEY
    // 而落入此分支后看到"复制模式"文案的 bug）
    let confirmMsg = "";
    if (mode === "copy") {
      confirmMsg = destination ? `将在原有结果确认流程中复制到 ${destination}。原文件保留。继续分析？` : selection_config.archive_layout === "levels_0123"
        ? '将按已确认评级复制到本任务工作目录的「按评分归档/0、1、2、3」，原文件保留。继续？'
        : `将在 ${folder}/winners 与 /losers 创建副本（复制模式）。继续？`;
    } else if (mode === "rate") {
      confirmMsg = "选择\"打星\"模式：不移动/复制任何文件，星级直接写入原照片元数据。继续？";
    } else if (mode === "move") {
      confirmMsg = destination ? `将在原有结果确认流程中移动到 ${destination}。未确认照片保留原位。继续分析？` : selection_config.archive_layout === "levels_0123"
        ? '将按已确认评级移动到本任务工作目录的「按评分归档/0、1、2、3」，未确认的照片保留原位。继续？'
        : `将在 ${folder}/winners 与 /losers 移动原片（移动模式）。强烈推荐复制模式以便反悔。继续？`;
    } else {
      confirmMsg = "开始处理。继续？";
    }
    const ok = await confirmDialog("开始处理", confirmMsg);
    if (!ok) return;
    startPreference(CONFIRM_REAL_KEY, "1");
  }

  saveFileTypePrefs(file_types, prefer_preview);
  $("start-btn").disabled = true;
  try {
    const llm_model = engine === "tycoon"
      ? ($("llm-model-select")?.value || "")
      : "";
    if (engine === "tycoon" && !llm_model) {
      throw new Error("请先选择一个视觉模型再开始");
    }
    if (macArchiveFlow() && (archiveEpoch !== archiveDestination.epoch || currentEngine() !== engine || archiveAction() !== mode || $("folder-input").value.trim() !== folder || (mode !== "rate" && archive_parent !== selectedArchiveRoot()))) {
      throw new Error("任务设置已更改，请确认本次归档目录后重新开始");
    }
    if ((selectionValues().file_check_mode !== fileCheckMode) || (globalThis.TaskParts && !globalThis.TaskParts.matchesPlan(partsPayload))) {
      throw new Error("检查方式或照片范围已变化，请重新点击开始选片");
    }
    const startOptions = {
      method: "POST",
      body: JSON.stringify({
        folder, dry_run, wipe_cache, mode, engine, runtime,
        threshold_near, threshold_far, near_seconds,
        prescreen_enabled, prescreen_strength, face_aware,
        llm_model, file_types, prefer_preview,
        group_strictness, score_profile, score_granularity, score_scope, score_image_side,
        raw_relax, genre_hint, recursive, performance_profile, selection_config,
        ...partsPayload,
        ...(archive_parent ? {archive_parent} : {}),
      }),
    };
    stage("正在提交任务…");
    let r = await submitStart(startOptions);
    if (r?.needs_history_choice) {
      const choice = await historyChoiceDialog(folder, r.job_id);
      if (choice === "resume") {
        const result = await fetchJSON("/api/jobs", {timeoutMs:5000});
        lastJobs = result.jobs || [];
        const existing = lastJobs.find(job => job.job_id === r.job_id);
        if (r.worker_active || existing?.status?.startsWith("done")) await enterTask(r.job_id, {throwOnError:true});
        else await resumeTask(r.job_id);
        pendingStartRequest = null;
        if (lastJobs.some(job => job.job_id === r.job_id)) toast("已找到断点，沿用旧参数和结果。");
        return;
      }
      if (choice !== "restart") { pendingStartRequest = null; return; }
      const payload = JSON.parse(startOptions.body);
      if (selectionValues().file_check_mode !== fileCheckMode || (globalThis.TaskParts && !globalThis.TaskParts.matchesPlan(partsPayload))) {
        throw new Error("检查方式或照片范围已变化，请重新点击开始选片");
      }
      payload.history_choice = "restart";
      r = await submitStart({...startOptions, body:JSON.stringify(payload)});
      if (r?.job_id) toast("已用当前参数新开任务，旧任务保留。");
    }
    if (!r?.job_id) throw new Error("启动结果不完整，请重试");
    if (macArchiveFlow()) resetArchiveDestination();
    pendingStartRequest = null;
    $("start-error").textContent = "";
    const selectedJob = await globalThis.TaskParts?.started(r);
    try { pushRecent(folder); } catch {}
    if (selectedJob && selectedJob !== r.job_id) {
      await enterTask(selectedJob, {throwOnError:true});
    } else if (r.existing) {
      await enterTask(r.job_id, {throwOnError:true});
    } else if (r && r.restored) {
      toast("已接回上次的复核进度，继续处理");
      await enterTask(r.job_id, {throwOnError:true});
    } else if (r && r.resumed) {
      await enterTask(r.job_id, {throwOnError:true});
    } else {
      currentMode = mode;
      globalThis.TaskSwitch?.started(r.job_id);
      enterProcessing(folder, r.job_id);
    }
    if (typeof refreshTasks === "function") refreshTasks();
    if (!r.existing && !r.restored && !r.resumed) {
      toast(`已开始分析「${basename(folder)}」${r.project_id ? "，按分割从第一部分开始" : ""}。`);
    }
  } catch (err) {
    $("start-error").textContent = err.message;
    $("start-btn").disabled = false;
    const msg = (err.message || "").toLowerCase();
    let badge = "启动失败";
    if (err.status === 409 || /已有任务|任务在跑|请稍候/i.test(msg)) {
      badge = "任务进行中";
    } else if (/写权限|不可写|permission|read-only|readonly|eacces/i.test(msg)) {
      badge = "目录不可写";
    } else if (/网络共享|smb|重新连接|未连接|\/volumes|共享断开/i.test(msg)) {
      badge = "网络共享未连接";
    } else if (err.status === 429 || /rate limit|too many/i.test(msg)) {
      badge = "请求过于频繁";
    } else if (/fetch|network|failed to fetch|timeout|连接超时/i.test(msg)) {
      badge = "连接后端失败";
    }
    setStatus(badge, "error");
  }
}

$("start-btn").addEventListener("click", handleStart);
$("ready-start")?.addEventListener("click", handleStart);
$("start-form").addEventListener("submit", handleStart);

$("browse-btn").addEventListener("click", async () => {
  const btn = $("browse-btn");
  const settingsBrowse = $("workspace-settings-browse");
  btn.disabled = true;
  if (settingsBrowse) settingsBrowse.disabled = true;
  try {
    const nativePicker = window.webkit?.messageHandlers?.chooseFolder;
    const r = nativePicker ? await nativePicker.postMessage({purpose:"source"})
      : await fetchJSON("/api/browse_folder", { method: "POST" });
    if (r.cancelled) return;
    if (r.purpose && r.purpose !== "source") return;
    if (r.folder) {
      $("folder-input").value = r.folder;
      persistUiPreferences();
      $("start-error").textContent = "";
      requestFolderPeek(r.folder);
    }
  } catch (e) {
    toast("无法打开选择对话框：" + e.message);
  } finally {
    btn.disabled = false;
    if (settingsBrowse) settingsBrowse.disabled = false;
  }
});
$("folder-input").addEventListener("keydown", (e) => {
  if (e.key === "Enter") { e.preventDefault(); handleStart(e); }
});

// =================================================================
// 处理进度页
// =================================================================
function enterProcessing(folder, jobId = "", snapshot = null) {
  processingJobId = jobId;
  processingSnapshot = snapshot;
  cancellingJob = false;
  $("btn-cancel-job").disabled = false;
  $("btn-cancel-job").textContent = "终止分析";
  $("btn-cancel-job").dataset.resumeJob = "";
  showView("processing");
  $("proc-folder").textContent = basename(folder);
  $("proc-title").textContent = basename(folder);
  $("proc-sub").textContent = "正在读取进度";
  $("proc-api-banner").hidden = true;
  mountWhenVisible($("proc-api-banner"));
  const checkModeStatus = document.getElementById("proc-file-check-mode");
  if (checkModeStatus) checkModeStatus.textContent = snapshot
    ? `本任务：${(snapshot.file_check_mode ?? snapshot.selection_config?.file_check_mode ?? "content") === "filename" ? "文件名检查（快速）" : "内容检查（消耗时间）"}`
    : "正在读取本任务检查方式…";
  const scoreStatus = document.getElementById("proc-score-status");
  if (scoreStatus) { scoreStatus.hidden = true; scoreStatus.textContent = ""; }
  const localStatus = document.getElementById("proc-local-status");
  if (localStatus) { localStatus.hidden = true; localStatus.textContent = ""; }
  $("proc-error").textContent = "";
  $("progress-fill").classList.add("indeterminate");
  $("progress-fill").style.width = "0%";
  $("progress-count").textContent = "识别中";
  $("progress-pct").textContent = "";
  $("progress-label").textContent = "扫描文件夹…";
  // 专家/土豪模式首次运行要先装本地依赖，进度条会停一段时间 —— 给个温和的提示
  const hint = document.getElementById("first-run-hint");
  if (hint) {
    const eng = currentEngine();
    hint.classList.toggle("hidden", !(eng === "expert" || eng === "tycoon"));
  }
  $("proc-eta").textContent = "";
  $("proc-counter-scanned").textContent = "0";
  $("proc-counter-total").textContent = "—";
  $("proc-counter-rejected").textContent = "0";
  const _resetEyebrow = $("proc-title-eyebrow");
  if (_resetEyebrow) _resetEyebrow.textContent = "分析中";
  stopPreviewDrain();
  $("proc-current-preview")?.classList.add("hidden");
  if ($("proc-current-img")) $("proc-current-img").src = "";
  streamSeq = 0;
  lastAiStage = null;
  processingScoreSnapshot = "";
  const previousPhase = document.getElementById("proc-phase-status");
  if (previousPhase) { previousPhase.textContent = ""; previousPhase.hidden = true; }
  const track = document.getElementById("proc-terminal-track");
  if (track) { track.innerHTML = ""; track.style.transform = "translateY(0)"; }
  // 新任务刚开始扫描时，日志第一行说明正在读取照片文件夹（续跑或已有进度的任务不加）。
  const freshScan = snapshot ? ["pending", "checking", "scanning", "queued"].includes(snapshot.status) && !snapshot.ai_stage
    && !["done", "scan_done", "ai_done"].some(key => Number(snapshot[key]) > 0)
    && (!snapshot.display_progress?.stage || snapshot.display_progress.stage === "scan") : !jobId;
  if (track && freshScan && folder) {
    const row = document.createElement("div"); row.className = "processing-log-line"; row.dataset.ui = "log-row";
    const time = document.createElement("time"); time.textContent = new Date().toLocaleTimeString("zh-CN", {hour12:false}); time.title = "本机收到更新的时间";
    const summary = document.createElement("span"); summary.className = "processing-log-summary"; summary.textContent = "开始读取照片文件夹";
    row.append(time, summary); appendTerminalRow(row);
  }
  resetScoreCards();
  buildPhotoWall([], snapshot?.engine || currentEngine());
  globalThis.ProcessingView?.reset(jobId);
  if (snapshot?.ai_total > 0) {
    const names = {grouping:"智能分组", picking:"挑选最佳", scoring:"照片评分"};
    if (_resetEyebrow) _resetEyebrow.textContent = names[snapshot.ai_stage] || "智能分析";
    const done = snapshot.ai_done || 0;
    const total = snapshot.ai_total;
    $("progress-fill").classList.remove("indeterminate");
    $("progress-fill").style.width = `${Math.min(100, done / total * 100)}%`;
    $("progress-count").textContent = `${done} / ${total} ${aiProgressUnit(snapshot)}`;
    $("progress-pct").textContent = `${Math.round(done / total * 100)}%`;
    $("progress-label").textContent = snapshot.label || "正在恢复已保存进度…";
    const phaseStatus = document.getElementById("proc-phase-status");
    if (phaseStatus) {
      phaseStatus.textContent = snapshot.label || "正在恢复已保存进度…";
      phaseStatus.hidden = false;
    }
  }
  setStatus("分析中", "busy");
  if (snapshot) updateProcessingHeader(snapshot);
  startJobPolling();
}

let processingSnapshot = null;
function updateProcessingHeader(job) {
  processingSnapshot = job;
  const stage = job.display_progress?.stage;
  const button = $("btn-cancel-job");
  const stopped = ["cancelled", "interrupted", "error"].includes(job.status);
  const saved = stopped && !job.worker_active && Number(job.autosave_at) > 0 && job.autosave_status !== "保存失败";
  const terminal = job.status === "done(ai-review)";
  const paused = job.status === "paused";
  const mode = ({fast:"基础模式", expert:"专家模式", tycoon:"深度选片"})[job.engine] || "";
  const taskName = basename(job.folder) + (job.part_index ? ` · 第 ${job.part_index} 部分` : "");
  const phase = ({preparation:"扫描清单", scan:"扫描清单", cache:"缓存预览", local:"相似分组", grouping:"相似分组", picking:"组内推荐"})[stage];
  const state = paused ? taskRequiresApiDecision(job) ? "API 请求失败，已暂停" : "任务已暂停"
    : terminal ? "评级完成，等你确认" : stopped
    ? saved ? "已中止，断点已保存" : job.worker_active ? "正在停止并保存断点…" : "处理已中断"
    : job.status === "queued" ? "排队中" : stage === "scoring" ? "正在评级" : phase ? phase + "中" : job.label;
  $("proc-title").textContent = $("proc-folder").textContent = taskName;
  $("proc-sub").textContent = [mode, state, `已用 ${fmtElapsed(job.elapsed || 0)}`, !stopped && !paused && !terminal ? $("proc-eta").textContent : ""].filter(Boolean).join(" · ");
  button.hidden = terminal;
  button.disabled = Boolean(cancellingJob || stopped && job.worker_active);
  button.dataset.resumeJob = stopped && !job.worker_active ? job.job_id : "";
  button.dataset.uiAct = button.dataset.resumeJob ? "proc-resume" : "proc-stop";
  button.classList.toggle("danger", !button.dataset.resumeJob);
  button.textContent = button.dataset.resumeJob ? "继续任务" : "终止分析";
  button.dataset.tip = button.dataset.resumeJob ? "断点保存完成后，从当前进度继续" : "申请停止当前分析并保存断点；不是删除任务或回滚文件";
  const review = $("workspace-processed-toggle");
  review.hidden = job.engine !== "tycoon";
  review.textContent = terminal ? "进入选片" : "查看已评级照片";
  const banner = $("proc-api-banner");
  banner.hidden = !paused;
  if (paused) {
    const reason = job.pause_reason || job.error || "";
    $("proc-api-error").textContent = /\b401\b/.test(reason) ? "API 返回 401：密钥无效，已暂停。" : modelFailureText(job);
    const scored = job.scoring_progress?.scored ?? (job.ai_stage === "scoring" ? job.ai_done || 0 : 0);
    $("proc-api-count").textContent = job.autosave_status === "保存失败"
      ? "断点保存失败，请检查存储。"
      : `任务已暂停，已保存 ${scored} 张评级，未处理的照片不会被当成低评级。`;
  }
  mountWhenVisible(banner);
}

// ---------- 照片墙 ----------
const CAT_LABEL = {
  blur: "BLUR",
  eyes: "EYES",
  exposure: "EXPOSURE",
  comp: "FRAMING",
  format: "FORMAT",
  other: "OTHER",
};

function buildPhotoWall(photoItems = [], engine = "fast") {
  if (globalThis.ProcessingView) { stopWallDrain(); return; }
  const wall = $("proc-wall");
  if (!wall) return;
  wall.innerHTML = "";
  wall.dataset.engine = engine;
  wall.classList.remove("collecting");
  collectingStarted = false;
  wallCells = [];
  wallByPath = new Map();
  wallBatchByPath = new Map();
  wallQueue = [];
  const items = Array.isArray(photoItems) ? photoItems.slice(0, WALL_CELL_COUNT) : [];
  // 大批量任务只建立有限窗口，避免一次创建数千个节点；后端仍保留完整清单。
  // 全新任务（空清单）才清空 AI 高亮；重建真实清单时保留并重刷标记，
  // 避免先到的 AI 事件状态被清掉导致"正在处理"标记丢失。
  if (!items.length) {
    currentAiPath = "";
    currentAiBatch = null;
    currentAiBatchPaths = new Set();
    currentAiGroupPaths = new Set();
    currentAiGroupBest = "";
    wallGroupByPath.clear();
  }
  items.forEach((item) => {
    const cell = document.createElement("div");
    cell.className = `wall-cell wall-cell-pending${engine === "tycoon" ? " is-depth" : ""}`;
    cell.dataset.engine = engine;
    cell.dataset.path = item.path || "";
    cell.dataset.index = item.index ?? "";
    cell.innerHTML = `
      <img class="wall-image" alt="">
      <div class="wall-overlay"><div class="overlay-text"><span class="overlay-cat"></span><span class="overlay-reason"></span></div></div>
      <div class="photo-score-overlay">${photoScoreContent(null)}</div>
      <span class="wall-group-label" hidden></span>
      <div class="wall-caption"><span class="wall-name"></span><span class="wall-score">识别中</span></div>`;
    const img = cell.querySelector(".wall-image");
    const name = cell.querySelector(".wall-name");
    name.textContent = item.name || basename(item.path);
    name.title = item.path || "";
    if (item.thumb_url) {
      img.src = item.thumb_url;
      cell.classList.add("loaded");
    }
    cell.addEventListener("click", (event) => {
      if (event.target.closest("button, a, input, select, textarea")) return;
      openLightbox({
        path: item.path, name: item.name || basename(item.path), index: Number(item.index) || 0,
        gridSelector: "#proc-wall"
      });
    });
    wall.appendChild(cell);
    const entry = { el: cell, ev: null, item, addedAt: performance.now() };
    wallCells.push(entry);
    if (item.path) wallByPath.set(item.path, entry);
    if (item.batch_index != null) wallBatchByPath.set(item.path, item.batch_index);
  });
  if (items.length) {
    refreshWallHighlights();
    return;
  }
  startWallDrain();
}

function startWallDrain() {
  stopWallDrain();
  scheduleNextDrain();
}
function stopWallDrain() {
  if (wallDrainHandle) { clearTimeout(wallDrainHandle); wallDrainHandle = null; }
}
function scheduleNextDrain() {
  // 自适应间隔：还有空格走快节奏（填充感），全填满后走慢节奏（停留感）
  const hasEmpty = wallCells.some(c => c.ev === null);
  const delay = hasEmpty ? WALL_FILL_MS : WALL_REPLACE_MS;
  wallDrainHandle = setTimeout(() => {
    drainWall();
    scheduleNextDrain();
  }, delay);
}

function classifyReason(reason) {
  if (!reason) return "other";
  if (/失焦|焦点|模糊|未跟上/.test(reason)) return "blur";
  if (/闭眼|眨眼/.test(reason)) return "eyes";
  if (/曝光|高光|过暗|过亮|溢出/.test(reason)) return "exposure";
  if (/被切|反差|信息|缺少/.test(reason)) return "comp";
  if (/截图|尺寸|文件异常|非拍摄/.test(reason)) return "format";
  return "other";
}

function pickWallCell() {
  const wall = $("proc-wall");
  if (!wall || (WALL_QUEUE_CAP > 0 && wallCells.length >= WALL_QUEUE_CAP)) return null;
  const cell = document.createElement("div");
  cell.className = `wall-cell${wall.dataset.engine === "tycoon" ? " is-depth" : ""}`;
  cell.dataset.engine = wall.dataset.engine || "fast";
  cell.innerHTML = `
    <img class="wall-image" alt="">
    <div class="wall-overlay">
      <div class="overlay-text">
        <span class="overlay-cat"></span>
        <span class="overlay-reason"></span>
      </div>
    </div>
    <div class="photo-score-overlay">${photoScoreContent(null)}</div>
    <span class="wall-group-label" hidden></span>
    <div class="wall-caption"><span class="wall-name"></span><span class="wall-score">识别中</span></div>`;
  cell.addEventListener("click", () => {
    if (cell.dataset.path) openLightbox({path:cell.dataset.path, name:cell.querySelector(".wall-name").textContent,
      index:Number(cell.dataset.index) || 0, gridSelector:"#proc-wall"});
  });
  wall.appendChild(cell);
  const entry = { el: cell, ev: null, addedAt: 0 };
  wallCells.push(entry);
  return entry;
}

function syncPhotoGroups(groups) {
  const colors = ["#70a5df", "#d79870", "#9a8ad9", "#62aa92", "#cc82ab", "#aaa260"];
  wallGroupByPath.clear();
  for (const group of groups) {
    if (!Array.isArray(group.paths)) continue;
    const color = colors[((group.number || 1) - 1) % colors.length];
    for (const path of group.paths) wallGroupByPath.set(path, {...group, color});
  }
  refreshWallHighlights();
}

function wallPendingLabel(entry) {
  if (entry.ev?.ok === false) return "无法读取";
  const group = wallGroupByPath.get(entry.item?.path || entry.el.dataset.path);
  if (group) return group.paths.length > 1 ? "已分组" : "独照 · 等待评级";
  return "识别中";
}

function syncAiWallState(ev, activeStage = ev.ai_stage) {
  if (activeStage === "scoring" && ["grouping", "picking"].includes(ev.ai_stage)) return;
  const detail = ev.ai || {};
  if (detail.batch_paths) currentAiBatchPaths = new Set(detail.batch_paths);
  if (Array.isArray(detail.groups)) {
    currentAiGroupPaths = new Set(detail.groups.flat());
    currentAiGroupBest = "";
  }
  if (Array.isArray(detail.group_paths)) {
    currentAiGroupPaths = new Set(detail.group_paths);
    currentAiGroupBest = detail.best || (ev.ai_stage === "picking" ? detail.path : "") || "";
  }
  if (ev.ai_stage === "scoring") {
    currentAiGroupPaths.clear();
    currentAiGroupBest = "";
  }
  if (ev.path) currentAiPath = ev.path;
  refreshWallHighlights();
}

function renderWallCell(cell, ev) {
  if (Number.isFinite(ev.seq) && Number.isFinite(cell.ev?.seq) && ev.seq < cell.ev.seq) return;
  // 立刻占位（避免下个 tick 重复挑同一格），但视觉上仍保持上一态直到图加载完
  cell.ev = ev;
  cell.addedAt = performance.now();
  if (ev.path) {
    if (ev.ai?.batch != null) wallBatchByPath.set(ev.path, ev.ai.batch);
  }
  if (ev.kind !== "ai") currentAiPath = ev.path || currentAiPath;
  currentAiBatch = ev.ai?.batch ?? currentAiBatch;
  const wasLoaded = cell.el.classList.contains("loaded");
  if (wasLoaded) cell.el.classList.add("leaving");
  const startDelay = wasLoaded ? 220 : 0;
  setTimeout(() => preloadAndPaint(cell, ev), startDelay);
}

function preloadAndPaint(cell, ev) {
  // 还是这个事件吗？（drain 太快可能已经被替换）
  if (cell.ev !== ev) return;
  const url = imgUrl(ev.path, 260);
  const probe = new Image();
  const done = () => {
    if (cell.ev !== ev) return;
    paintWallCell(cell, ev, url);
  };
  probe.onload = done;
  probe.onerror = done;  // 加载失败也走 paint：至少蒙层 + 原因显示
  probe.src = url;
}

function paintWallCell(cell, ev, url) {
  const img = cell.el.querySelector(".wall-image");
  const scoreEl = cell.el.querySelector(".wall-score");
  const catEl = cell.el.querySelector(".overlay-cat");
  const reasonEl = cell.el.querySelector(".overlay-reason");
  const overlay = cell.el.querySelector(".photo-score-overlay");
  const isDepth = cell.el.dataset.engine === "tycoon" || ev.engine === "tycoon" || !!ev.ai_stage;

  // 清掉旧分类 / 状态 class
  cell.el.className = `wall-cell${isDepth ? " is-depth" : ""}`;
  if (isDepth) cell.el.dataset.engine = "tycoon";
  if (ev.path) {
    cell.el.dataset.path = ev.path;
    const name = cell.el.querySelector(".wall-name");
    if (name) { name.textContent = ev.name || basename(ev.path); name.title = ev.path; }
  }
  if (isDepth && overlay) {
    if (ev.ai_stage === "scoring" || ev.ai?.score_status) {
      if (!scoreComplete(cell.aiScore) || ev.ai?.score_status || Number.isFinite(ev.ai?.total_score)) {
        cell.aiScore = {score_status:"analyzing", ...ev.ai};
      }
    }
    overlay.innerHTML = cell.aiScore ? photoScoreContent(cell.aiScore)
      : `<span class="photo-score-value">${escapeHtml(wallPendingLabel(cell))}</span>`;
  }

  if (scoreEl) {
    scoreEl.textContent = isDepth ? cell.aiScore ? scoreDisplay(cell.aiScore) : wallPendingLabel(cell)
      : ev.score == null ? "识别中" : `${scoreLabel(ev.score)} · ${starMini(ev.stars)}`;
  }
  if (ev.reject) {
    const cat = classifyReason(ev.reason);
    cell.el.classList.add("rejected", "cat-" + cat);
    catEl.textContent = CAT_LABEL[cat] || "";
    reasonEl.textContent = ev.reason || "失败";
  } else if (!ev.ok) {
    cell.el.classList.add("error");
    catEl.textContent = "UNREAD";
    reasonEl.textContent = ev.reason || "未能读取";
  } else {
    cell.el.classList.add("ok");
    catEl.textContent = "";
    reasonEl.textContent = "";
  }

  // 设 src（probe 已预加载，浏览器命中缓存秒出）
  img.src = url;
  // 下一帧加 loaded，让 CSS transition 平滑接管
  requestAnimationFrame(() => {
    if (cell.ev !== ev) return;
    cell.el.classList.add("loaded");
    refreshWallHighlights();
  });
}

function drainWall() {
  // 队列过长：保留尾部，丢老的——避免显示远落后于实际进度
  if (wallQueue.length > WALL_QUEUE_CAP) {
    wallQueue = wallQueue.slice(-WALL_QUEUE_CAP);
  }
  if (!wallQueue.length) return;
  const cell = pickWallCell();
  const ev = wallQueue.shift();
  if (cell) renderWallCell(cell, ev);
}

function appendStreamEvent(ev) {
  if (globalThis.ProcessingView) { globalThis.ProcessingView.event(ev); pushTerminalLine(ev); return; }
  const existing = ev.path ? wallByPath.get(ev.path) : null;
  if (existing) {
    renderWallCell(existing, ev);
  } else if (WALL_QUEUE_CAP === 0 || wallCells.length < WALL_QUEUE_CAP) {
    wallQueue.push(ev);
  }
  pushTerminalLine(ev);
}

let lastScrolledPath = "";
function refreshWallHighlights() {
  let currentCell = null;
  wallCells.forEach((entry) => {
    const path = entry.item?.path || entry.el.dataset.path;
    const ph = entry.el.classList.toggle("is-current-photo", !!path && path === currentAiPath);
    entry.el.classList.toggle("is-current-batch", currentAiBatchPaths.has(path));
    entry.el.classList.toggle("is-current-group", currentAiGroupPaths.has(path));
    entry.el.classList.toggle("is-current-best", !!path && path === currentAiGroupBest);
    const group = wallGroupByPath.get(path);
    const grouped = !!group && group.paths.length > 1;
    entry.el.classList.toggle("is-grouped", grouped);
    const label = entry.el.querySelector(".wall-group-label");
    if (label) {
      const recommended = grouped && (Array.isArray(group.selected) ? group.selected.includes(path) : group.best === path);
      label.hidden = !recommended;
      label.textContent = recommended ? `组${group.number} · ${group.paths.length}张 · ${path === group.best ? "首选" : "次选"}` : "";
      entry.el.style.setProperty("--wall-group-color", group?.color || "transparent");
    }
    if (!entry.aiScore) {
      const value = wallPendingLabel(entry);
      const overlay = entry.el.querySelector(".photo-score-overlay");
      if (overlay && entry.el.dataset.engine === "tycoon") overlay.innerHTML = `<span class="photo-score-value">${escapeHtml(value)}</span>`;
      const caption = entry.el.querySelector(".wall-score");
      if (caption && entry.el.dataset.engine === "tycoon") caption.textContent = value;
    }
    if (ph) currentCell = entry.el;
  });
  if (document.body.classList.contains("lightbox-open")) return;
  if (currentCell && currentAiPath !== lastScrolledPath) {
    lastScrolledPath = currentAiPath;
    try { currentCell.scrollIntoView({ block: "nearest", behavior: "smooth" }); } catch {}
  } else if (!currentCell) {
    lastScrolledPath = "";
  }
}

let collectingStarted = false;
function stopCollectingAnimation() {
  collectingStarted = false;
  const wall = $("proc-wall");
  if (!wall) return;
  wall.classList.remove("collecting");
  wall.querySelectorAll(".wall-cell").forEach((cell) => {
    cell.style.transitionDelay = "";
    cell.style.transform = "";
    cell.style.opacity = "";
  });
  wall.querySelector(".proc-wall-deck-overlay")?.remove();
}
function startCollectingAnimation() {
  // 全照片网格模式不再执行收牌动画；函数保留以兼容旧调用。
  stopCollectingAnimation();
}

// ---------- 终端式滚动条 ----------
const TERMINAL_MAX = 80;
const TERMINAL_VISIBLE = 11;
const TERMINAL_EXPANDED = 20;
let lastAiStage = null;   // 记录黑框当前所处 AI 阶段，阶段切换时清空并插分隔标题
let processingScoreSnapshot = "";
$("proc-new-results")?.addEventListener("click", () => {
  if ($("proc-terminal")) delete $("proc-terminal").dataset.reviewing;
  const track = $("proc-terminal-track");
  if (track) { if (globalThis.ProcessingView) track.scrollTop = track.scrollHeight; else track.scrollLeft = track.scrollWidth; }
  const button = $("proc-new-results");
  if (button) { button.dataset.count = "0"; button.classList.add("hidden"); }
});
$("proc-terminal-track")?.addEventListener("scroll", () => {
  const track = $("proc-terminal-track");
  const remaining = globalThis.ProcessingView ? track.scrollHeight - track.clientHeight - track.scrollTop : track.scrollWidth - track.clientWidth - track.scrollLeft;
  if (remaining < 40) {
    if ($("proc-terminal")) delete $("proc-terminal").dataset.reviewing;
    const button = $("proc-new-results");
    if (button) { button.dataset.count = "0"; button.classList.add("hidden"); }
  } else if (globalThis.ProcessingView && $("proc-terminal")?.classList.contains("expanded")) $("proc-terminal").dataset.reviewing = "true";
}, {passive:true});
$("proc-terminal-track")?.addEventListener("wheel", event => {
  if (globalThis.ProcessingView) return;
  if ((!globalThis.ProcessingView && !$("proc-terminal")?.classList.contains("is-score-cards")) || Math.abs(event.deltaX) > Math.abs(event.deltaY)) return;
  const reason = event.target.closest(".score-card-reason");
  if (reason && reason.scrollHeight > reason.clientHeight && !event.shiftKey) return;
  const track = $("proc-terminal-track");
  track.scrollLeft += event.deltaY;
  event.preventDefault();
}, {passive:false});

// 黑框插入一条居中的阶段分隔标题
function pushStageDivider(text) {
  const track = document.getElementById("proc-terminal-track");
  if (!track) return;
  const row = document.createElement("div");
  row.className = "proc-terminal-stage";
  row.textContent = text;
  appendTerminalRow(row);
}
const AI_STAGE_DIVIDER = {
  grouping: "开始识别相似照片与连拍",
  picking: "正在挑选每组最佳照片",
  scoring: "正在评估照片",
};

// ---------- 当前照片逐张过目轮播 ----------
// 一批事件可能一次返回多张，全部入队后按固定节奏逐张切换，保证"过目"看得到
let previewQueue = [];
let previewTimer = null;
const PREVIEW_INTERVAL_MS = 110;   // 每张停留节奏
const PREVIEW_QUEUE_CAP = 24;      // 扫描快于播放时，最多缓冲这么多张，超出跳帧追赶
function enqueuePreview(path, name) {
  if (globalThis.ProcessingView) return;
  if (!path) return;
  previewQueue.push({ path, name: name || basename(path) });
  if (previewQueue.length > PREVIEW_QUEUE_CAP) {
    previewQueue.splice(0, previewQueue.length - PREVIEW_QUEUE_CAP);
  }
  if (!previewTimer) startPreviewDrain();
}
function renderCurrentPreview(path, name) {
  const box = $("proc-current-preview");
  if (!box) return;
  box.classList.remove("hidden");
  const img = $("proc-current-img");
  img.classList.remove("swap");
  void img.offsetWidth; // 重启动画
  img.src = imgUrl(path, 1280);
  $("proc-current-name").textContent = name || basename(path);
  img.classList.add("swap");
}
function startPreviewDrain() {
  stopPreviewDrain();
  previewTimer = setInterval(() => {
    const item = previewQueue.shift();
    if (!item) return;
    renderCurrentPreview(item.path, item.name);
  }, PREVIEW_INTERVAL_MS);
}
function stopPreviewDrain() {
  if (previewTimer) { clearInterval(previewTimer); previewTimer = null; }
  previewQueue = [];
}
// Bug A 修复：AI 阶段（分组/选最佳/评分）大图必须严格跟随黑框当前明细行，
// 否则残留的扫描"过目"队列会把大图停在某张旧照片，与黑框滚动条目错位。
// 这里停掉扫描队列并立即渲染当前 AI 事件的照片，使"大图 == 黑框最近一行"。
function syncAiPreview(path, name) {
  // 土豪模式 AI 阶段以全照片网格为唯一主视觉；不再显示单张大图，
  // 当前照片、当前批次和当前组统一通过网格高亮表达。
  stopPreviewDrain();
  const box = $("proc-current-preview");
  if (box) box.classList.add("hidden");
  const img = $("proc-current-img");
  if (img) img.src = "";
}

(function initTerminalToggle() {
  document.addEventListener("click", (e) => {
    const header = e.target.closest("#proc-terminal-header");
    if (!header) return;
    const term = header.parentElement;
    const following = term.scrollHeight - term.clientHeight - term.scrollTop < 32;
    term.classList.toggle("expanded");
    header.setAttribute("aria-expanded", String(term.classList.contains("expanded")));
    $("proc-terminal-track").hidden = !term.classList.contains("expanded");
    if (globalThis.ProcessingView && term.classList.contains("expanded") && !term.dataset.reviewing) {
      const track = $("proc-terminal-track");
      if (track) track.scrollTop = track.scrollHeight;
    }
    if (following) term.scrollTop = term.scrollHeight;
  });
})();
function resetScoreCards() {
  $("proc-terminal")?.classList.remove("is-score-cards");
  if (!globalThis.ProcessingView) $("proc-terminal")?.classList.remove("expanded");
  const button = $("proc-new-results");
  if (button) { button.dataset.count = "0"; button.classList.add("hidden"); }
}
function appendTerminalRow(row) {
  const term = $("proc-terminal"), track = $("proc-terminal-track");
  if (!term || !track) return;
  if (globalThis.ProcessingView) {
    const following = !term.classList.contains("expanded") ? !term.dataset.reviewing : track.scrollHeight - track.clientHeight - track.scrollTop < 40;
    let top = track.scrollTop;
    track.appendChild(row);
    const heightAfterAppend = track.scrollHeight;
    while (track.children.length > TERMINAL_MAX) {
      track.firstElementChild.remove();
    }
    top -= heightAfterAppend - track.scrollHeight;
    const summary = $("proc-detail-summary");
    if (summary) summary.textContent = `${track.children.length} 条`;
    track.scrollTop = following ? track.scrollHeight : Math.max(0, top);
    if (following) delete term.dataset.reviewing;
    else term.dataset.reviewing = "true";
    if (!following) {
      const button = $("proc-new-results");
      if (button) { button.dataset.count = String(Number(button.dataset.count || 0) + 1); button.classList.remove("hidden"); }
    }
    return;
  }
  if (row.dataset.scoreKey && term.classList.contains("is-score-cards")) {
    const following = track.scrollWidth - track.clientWidth - track.scrollLeft < 40;
    track.appendChild(row);
    if (following) track.scrollLeft = track.scrollWidth;
    else {
      const button = $("proc-new-results");
      if (button) { button.dataset.count = String(Number(button.dataset.count || 0) + 1); button.textContent = `新增${button.dataset.count}条 · 回到最新`; button.classList.remove("hidden"); }
    }
    return;
  }
  const following = term.scrollHeight - term.clientHeight - term.scrollTop < 32;
  let position = term.scrollTop;
  track.appendChild(row);
  if (track.children.length > TERMINAL_MAX) {
    const heightBeforeTrim = track.getBoundingClientRect().height;
    while (track.children.length > TERMINAL_MAX) {
      const old = Array.from(track.children).find(child => !child.dataset.scoreKey);
      if (!old) break;
      old.remove();
    }
    // 包括阶段标题的外边距，保持回看时仍可见的内容位置。
    position -= heightBeforeTrim - track.getBoundingClientRect().height;
  }
  track.style.transform = "none";
  term.scrollTop = following ? term.scrollHeight : Math.max(0, position);
}
function fmtExif(ev) {
  const parts = [];
  if (ev.shutter) parts.push(ev.shutter);
  if (ev.aperture) parts.push("f/" + String(ev.aperture).replace(/^(?:f\s*\/\s*)+/i, ""));
  if (ev.iso) parts.push("ISO" + ev.iso);
  return parts.length ? parts.join(" ") : "—";
}
function escapeHtml(s) {
  return String(s == null ? "" : s)
    .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
}
function _validStars(n) {
  if (typeof n !== "number") return null;
  const value = n;
  return Number.isFinite(value) && Number.isInteger(value) && value >= 0 && value <= 4
    ? value : null;
}
function scoreLabel(n) {
  return typeof n === "number" && Number.isFinite(n) && n >= 0 && n <= 100
    ? `${n.toFixed(1)} 分` : "—";
}
function genreLabel(score) {
  if (String(score?.scoring_protocol || "").startsWith("paper-giaa-") || String(score?.scoring_protocol || "").startsWith("ordinal-experiment-")) {
    if (!["genre", "grid_2x2", "grid_3x3", "multi_image"].includes(score?.experiment_id)) return "整体美学评级";
  }
  const names = {general:"通用题材",portrait:"人像",landscape:"风光",street:"街拍纪实",wildlife:"野生动物",architecture:"建筑",
    sports:"运动",abstract:"抽象",commercial:"商业",travel:"旅行",wedding_family:"婚礼家庭",food:"美食"};
  if (["unresolved", "needs_review"].includes(score?.classification_status)) return "";
  const primary = score?.primary || score?.profile?.primary;
  if (primary && names[primary]) return [primary, score?.secondary || score?.profile?.secondary].filter(g => names[g]).map(g => names[g]).join("／");
  const raw = String(score?.genre || "").trim();
  return raw.split(/[／/]/).map(g => g.trim()).filter(g => g && !["未分类", "未知", "unknown", "uncertain", "题材待确认"].includes(g)).map(g => names[g] || g).join("／");
}
function ordinalValid(score) {
  if (score?.rating_origin === "original_5") return score.score_status === "scored" && !score.review_required && score.stars === 5 && !!score.evaluation_id;
  const e = score?.experiment_id || "baseline";
  const protocol = e === "baseline" ? "paper-giaa-single-v1" : "ordinal-experiment-v1:" + e;
  const p = score?.ordinal_result?.prediction;
  const five = ["five_grade", "four_gates"].includes(e);
  return score?.scoring_protocol === protocol && score?.score_status === "scored" && !score.review_required
    && Number.isInteger(p) && p >= 0 && p <= (five ? 4 : 2)
    && ["123", "345", "main_alt"].includes(score.star_mapping || "123")
    && score.stars === (five ? p : score.star_mapping === "main_alt"
      ? (score.same_tier_alternate ? [1,2,4] : [1,3,5])[p] : p + (score.star_mapping === "345" ? 3 : 1)) && !!score.evaluation_id;
}
function scoreComplete(score) {
  if (score?.rating_origin === "original_5") return ordinalValid(score);
  if (String(score?.scoring_protocol || "").startsWith("paper-giaa-") || String(score?.scoring_protocol || "").startsWith("ordinal-experiment-")) return ordinalValid(score);
  return score?.score_status === "scored" && Number.isFinite(score?.total_score) && score.total_score >= 0 && score.total_score <= 100;
}
function ordinalLabel(score) {
  if (score.rating_origin === "original_5") return "5星 · 原星级规则";
  const five = ["five_grade", "four_gates"].includes(score.experiment_id);
  return `${score.stars}星 · ${(five ? ["差", "普通记录", "合格好看", "优秀", "精品"] : ["低", "中", "高"])[score.ordinal_result.prediction]}`;
}
function scoreReason(score) {
  const reason = typeof score?.reason === "string" ? score.reason.trim() : "";
  const original = reason || score?.ordinal_result?.reason || "";
  if (score?.experiment_id === "bilingual_reason" && score?.ordinal_result) {
    const translated = score.reason_zh || score.ordinal_result.reason_zh;
    if (typeof translated === "string" && translated.trim()) return translated;
  }
  return original;
}
function scoreDisplay(score) {
  if (ordinalValid(score)) return ordinalLabel(score);
  if (score?.grouping_pending) return "未评分 · 分组待处理";
  if (score?.error_kind === "content_rejected") return "未评分 · 审核拒绝";
  if (String(score?.scoring_protocol || "").startsWith("paper-giaa-") || String(score?.scoring_protocol || "").startsWith("ordinal-experiment-")) {
    return score?.score_status === "analyzing" ? "评级中" : "未评级";
  }
  const valid = n => typeof n === "number" && Number.isFinite(n) && n >= 0 && n <= 100;
  if (valid(score?.total_score)) return scoreLabel(score.total_score);
  if (valid(score?.provisional_score)) return scoreLabel(score.provisional_score);
  const progress = score?.dimension_progress;
  if (progress && (score?.dimension_active || score?.score_status === "analyzing")) {
    const action = progress.phase === "review" ? "复核" : "分析";
    return `${action} ${progress.completed}/12 维`;
  }
  if (score?.score_status === "analyzing") return "评分中";
  if (score?.score_status === "failed" || score?.score_status === "unresolved") return "未评分";
  return "识别中";
}
function photoScoreContent(score, unscored = false, noScoreLabel = "") {
  if (unscored) return '<span class="photo-score-value">未送评</span>';
  if (!score && noScoreLabel) return `<span class="photo-score-value">${escapeHtml(noScoreLabel)}</span>`;
  if (ordinalValid(score)) return `<span class="photo-score-value">${escapeHtml(ordinalLabel(score))}</span>`;
  if (String(score?.scoring_protocol || "").startsWith("paper-giaa-") || String(score?.scoring_protocol || "").startsWith("ordinal-experiment-")) {
    return `<span class="photo-score-value">${score?.score_status === "analyzing" ? "评级中" : "未评级"}</span>`;
  }
  const genre = genreLabel(score);
  return `<span class="photo-score-value">${escapeHtml(scoreDisplay(score))}</span>${genre ? `<span class="photo-score-genre">${escapeHtml(genre)}</span>` : ""}`;
}
function starMini(n, score = null) {
  if (n === 5) return "★★★★★";
  const s = _validStars(n);
  const limit = ordinalValid(score) && !["five_grade", "four_gates"].includes(score.experiment_id) ? ["345", "main_alt"].includes(score.star_mapping) ? 5 : 3 : 4;
  return s == null ? "—" : "★".repeat(s) + "☆".repeat(Math.max(s, limit) - s);
}

const SCORE_DIM_LABELS = {
  D1: "视觉重心与层级", D2: "内容价值与关系", D3: "表达、瞬间与情绪", D4: "构图与边界",
  D5: "空间与图底关系", D6: "视觉引导与节奏", D7: "光线表现", D8: "影调与氛围",
  D9: "对焦、运动与曝光执行", D10: "色彩/灰阶与成像干扰", D11: "视角与视觉发现", D12: "整体处理一致性",
  subject_clarity_visual_hierarchy: "主体清晰度与视觉层级",
  subject_appeal_nonmonotony: "主体吸引力与不单调",
  narrative_moment: "叙事瞬间",
  emotion_finish_value: "情绪与完成度",
  composition_balance_edges: "构图平衡与边缘",
  visual_order_clutter: "视觉秩序与杂乱",
  angle_perspective: "角度与透视",
  leading_lines_eye_flow: "引导线与视线流动",
  spatial_layers: "空间层次",
  lighting_depth_separation: "光线、纵深与分离",
  color_harmony_atmosphere: "色彩和谐与氛围",
  subject_background_color_contrast: "主体背景色彩对比",
  focus_quality: "对焦质量",
  motion_stability: "运动稳定性",
  detail_noise_file_quality: "细节、噪声与文件质量",
  recoverable_exposure: "可修复曝光",
  recoverable_color_white_balance: "可修复色彩与白平衡",
};
function openScoreDetail(score, name, review) {
  document.getElementById("score-detail-modal")?.remove();
  const scores = score?.scores && typeof score.scores === "object" ? score.scores : {};
  const evidence = score?.dimension_evidence && typeof score.dimension_evidence === "object" ? score.dimension_evidence : {};
  const partial = score?.partial_observations || {};
  const latest = score?.rounds?.at(-1);
  const dimensions = new Map((latest?.dimensions || []).map(d => [d.id, d]));
  for (const [key, value] of Object.entries(partial)) {
    if (value?.dimensions?.[0]) dimensions.set(key, value.dimensions[0]);
  }
  const states = {y:"成立",p:"部分成立",n:"未达亮点",u:"看不清"};
  const keys = [...new Set([...Object.keys(scores), ...dimensions.keys()])].sort((a,b)=>Number(a.slice(1))-Number(b.slice(1)));
  const rows = keys.map((key) => {
    const dimension = dimensions.get(key);
    if (score?.dimension_sources?.[key] === "local") {
      const technical = score.local_technical || {};
      const label = key === "D9" ? "本地技术执行" : "本地成像干扰";
      return `<div class="score-dimension"><strong>${label} · ${Number(scores[key]).toFixed(1)}/10</strong><p>${escapeHtml(technical.note || "本地测量")}</p></div>`;
    }
    const observations = partial[key]?.observations || latest?.observations || [];
    const refs = new Map(observations.map(e => [e.id, e]));
    const assessment = dimension?.assessment || score?.art_assessments?.[key];
    if (assessment) {
      const weights = {D1:[45,35,20],D2:[35,40,25],D3:[35,40,25],D4:[40,40,20],D5:[40,35,25],D6:[40,35,25],D7:[35,45,20],D8:[40,35,25],D11:[40,35,25],D12:[40,35,25]}[key] || [];
      const comments = ["strengths", "weaknesses"].map(field => {
        const label = field === "strengths" ? "优点" : "缺点";
        return `<p><b>${label}</b> ${(assessment[field] || []).map(item => escapeHtml(item.impact)).join("；") || escapeHtml(assessment.absence_reason || "未发现明确表现")}</p>`;
      }).join("");
      const detail = ["Q1","Q2","R"].map((check,index) => {
        const item = assessment.checks[check];
        const visible = (item.evidence_ids || []).map(id => assessment.observations.find(e => e.id === id)?.description).filter(Boolean).join("；");
        return `<p><b>${check} · ${item.score == null ? "看不清" : `${escapeHtml(item.score)}/10`} · 权重${weights[index]}%</b> ${escapeHtml(item.reason)}<br>${escapeHtml(visible)}${item.limitation ? `<br>限制：${escapeHtml(item.limitation)}` : ""}</p>`;
      }).join("");
      const partialValue = ["Q1","Q2","R"].every(k => Number.isFinite(assessment.checks[k].score)) ? ["Q1","Q2","R"].reduce((sum,k,index) => sum + assessment.checks[k].score * weights[index] / 100, 0).toFixed(1) : null;
      const value = scores[key] ?? partialValue;
      const problems = (assessment.problem_records || score?.problem_records?.filter(p => p.dimension_id === key) || []).map(p => `<p><b>${escapeHtml(({minor:"轻微",moderate:"中等",severe:"严重"})[p.severity] || p.severity)}问题</b> ${escapeHtml(p.evidence)}${p.fixable ? `<br>调整方向：${escapeHtml(p.fixable)}` : ""}</p>`).join("");
      return `<div class="score-detail-row"><strong>${escapeHtml(SCORE_DIM_LABELS[key] || key)}</strong><b>${value == null ? "观察不足" : `${escapeHtml(value)}/10`}</b><div class="score-detail-checks">${comments}${detail}${problems}</div></div>`;
    }
    const checks = dimension ? ["Q1", "Q2", "R"].map(check => {
      const item = dimension[check];
      const visible = (item.evidence_ids || []).map(id=>refs.get(id)?.description).filter(Boolean).join("；");
      return `<p><b>${check} · ${escapeHtml(states[item.state] || item.state)}</b> ${escapeHtml(item.reason || "")}<br>${escapeHtml(visible)}${item.limitation ? `<br>限制：${escapeHtml(item.limitation)}` : ""}</p>`;
    }).join("") : `<p>${escapeHtml(evidence[key] || "暂无证据")}</p>`;
    return `<div class="score-detail-row"><strong>${escapeHtml(SCORE_DIM_LABELS[key] || key)}</strong><b>${scores[key] == null ? "已观察" : `${escapeHtml(scores[key])}/10`}</b><div class="score-detail-checks">${checks}</div></div>`;
  }).join("");
  if (review) {
    const detail = document.createElement("div");
    const english = score.experiment_id === "bilingual_reason" && score.ordinal_result
      ? score.reason || score.ordinal_result.reason : "";
    detail.innerHTML = `<dl class="kv"><dt>AI 档位</dt><dd>${escapeHtml(review.level || "未记录")}</dd><dt>映射星级</dt><dd>${review.stars == null ? "未记录" : escapeHtml(review.stars + " 星" + (review.mapping ? "（" + review.mapping + "）" : ""))}</dd><dt>评级方法</dt><dd>${escapeHtml(review.method)}</dd></dl>
      <div><div class="sec-t">理由</div><p class="reason">${escapeHtml(scoreReason(score) || "未记录")}</p></div>
      ${english ? `<details class="disc"><summary data-tip="双语评级才提供">英文原文</summary><p class="small muted">${escapeHtml(english)}</p></details>` : ""}
      <details class="disc"><summary data-tip="供核查的结构化记录">原始观察、证据及计分记录</summary>${rows || `<p class="note">此次评级未提供逐维观察。${review.threeGrade ? "当前三档评级没有逐维记录不等于评价失败。" : ""}</p>`}<pre class="score-audit">${escapeHtml(JSON.stringify(score, null, 2))}</pre></details>`;
    return openGlobalDialog("评分明细 · " + name, detail, {ok:"关闭"});
  }
  const dialog = document.createElement("dialog");
  dialog.id = "score-detail-modal";
  dialog.className = "score-detail-modal";
  const ordinal = String(score?.scoring_protocol || "").startsWith("paper-giaa-") || String(score?.scoring_protocol || "").startsWith("ordinal-experiment-");
  const genre = genreLabel(score);
  const english = score?.experiment_id === "bilingual_reason" && score?.ordinal_result
    ? `<details><summary>英文原文</summary><p>${escapeHtml(score.reason)}</p></details>` : "";
  dialog.innerHTML = `<header><h3>评分明细 · ${escapeHtml(name || "当前照片")}</h3><button type="button" class="score-detail-close" aria-label="关闭">×</button></header><p class="score-detail-name">${escapeHtml(name || "当前照片")}</p><div class="score-detail-summary"><span>${escapeHtml(scoreDisplay(score))}</span><span>星级：${!scoreComplete(score) ? "尚未确认" : escapeHtml(starMini(score?.stars, score))}</span>${genre ? `<span>${ordinal ? "评判方式" : "题材"}：${escapeHtml(genre)}</span>` : ""}</div><p>${escapeHtml(score?.model || "模型未记录")} · ${escapeHtml(score?.review_status || "")}</p><div class="score-detail-list">${rows || (score?.ordinal_result ? `<p>${escapeHtml(scoreReason(score))}</p>${english}<p>模型自报置信度：${escapeHtml(score.confidence)}（不用于计分或排序）</p>` : ordinal ? `<p>${escapeHtml(scoreReason(score) || "当前尚无有效评级，可补评或人工选片。")}</p>` : "<p>当前没有完整的12维评分数据。</p>")}</div><details><summary>原始观察、证据及计分记录</summary><pre class="score-audit">${escapeHtml(JSON.stringify(score, null, 2))}</pre></details>`;
  dialog.querySelector(".score-detail-close").addEventListener("click", () => { dialog.close(); dialog.remove(); });
  dialog.addEventListener("click", (event) => { if (event.target === dialog) { dialog.close(); dialog.remove(); } });
  dialog.addEventListener("cancel", () => dialog.remove());
  document.body.appendChild(dialog);
  dialog.showModal();
}

// AI 三阶段（分组/选最佳/评分）的明细行——与扫描阶段的信号表不同，只讲"当前动作"
function pushAiLine(ev) {
  if (globalThis.ProcessingView) return pushProcessingLog(ev);
  const track = document.getElementById("proc-terminal-track");
  if (!track) return;
  const d = ev.ai || {};
  const stage = ev.ai_stage || "";
  const name = ev.name || "—";
  if (stage === "scoring") {
    const term = $("proc-terminal");
    term?.classList.add("is-score-cards");
    const key = ev.path || d.photo_id;
    const previous = Array.from(track.children).find(child=>child.dataset.scoreKey === key);
    const payload = JSON.stringify([name, d]);
    if (previous?.scorePayload === payload) return;
    const row = document.createElement("div");
    row.scorePayload = payload;
    row.className = "score-info-card"; row.dataset.scoreKey = key;
    const reason = scoreReason(d).replace(/\s*[·；]?\s*(试运行[·\s]*)?未经人[工为]校准/g, "").trim() || (d.score_status === "analyzing" ? "正在评价这张照片，请稍候…" : d.score_status === "not_requested" ? "普通组员不单独送评，没有评分记录。" : "当前没有有效评价，可补评后查看。");
    row.innerHTML = `<header><button class="score-card-file" type="button">${escapeHtml(name)}</button><button class="tt-ai-detail" type="button">详情</button></header><strong>${escapeHtml(scoreDisplay(d))}</strong>${d.original_stars ? `<small>原有：${d.original_stars}星</small>` : ""}<div class="score-card-reason">${escapeHtml(reason)}</div>`;
    row.querySelector(".tt-ai-detail")?.addEventListener("click",()=>openScoreDetail(d,name));
    row.querySelector(".score-card-file")?.addEventListener("click",()=>{
      if (globalThis.ProcessingView) { globalThis.ProcessingView.locate(ev.path); return; }
      const photo = [...document.querySelectorAll("#proc-wall .wall-cell")].find(el=>el.dataset.path === ev.path);
      if(photo) { photo.scrollIntoView({behavior:"smooth",block:"center"}); photo.classList.add("score-located"); setTimeout(()=>photo.classList.remove("score-located"),2000); }
    });
    if (previous) { const left=track.scrollLeft, top = previous.querySelector(".score-card-reason")?.scrollTop || 0; previous.replaceWith(row); track.scrollLeft=left; const body=row.querySelector(".score-card-reason"); if(body) body.scrollTop=top; }
    else appendTerminalRow(row);
    return;
  }
  let badge, badgeCls, main = "", sub = "";
  if (stage === "scoring") {
    badge = scoreDisplay(d);
    badgeCls = "ai-badge-score";
    const tags = [];
    // 「修」仅标记 RAW 且开启后期宽容、确有可后期项的照片（与文案一致）
    if (d.raw_available && Array.isArray(d.adjustable) && d.adjustable.length) tags.push("修");
    if (Array.isArray(d.skeleton_hits) && d.skeleton_hits.length) tags.push("硬伤");
    const tagHtml = tags.length
      ? ` <span class="tt-ai-tag">${tags.map(escapeHtml).join("·")}</span>` : "";
    const metaHtml = (!scoreComplete(d) ? "" : `<span class="tt-ai-stars">${starMini(d.stars, d)}</span>`) +
      `${genreLabel(d) ? `<span class="tt-ai-genre">${escapeHtml(genreLabel(d))}</span>` : ""}${tagHtml}`;
    main = `<span class="tt-ai-meta">${metaHtml}</span>` +
      ` <span class="tt-name" title="${escapeHtml(name)}">${escapeHtml(name)}</span>`;
    sub = scoreReason(d).replace(/\s*[·；]?\s*(试运行[·\s]*)?未经人[工为]校准/g, "").trim();
  } else if (stage === "picking") {
    badge = "选最佳";
    badgeCls = "ai-badge-pick";
    main = `<span class="tt-ai-grp">${d.group_size === 1 ? "独照" : d.group_size > 1 ? `${d.group_size} 张连拍组` : "识别中"}</span> → 选中 ` +
      `<span class="tt-name" title="${escapeHtml(name)}">${escapeHtml(name)}</span>`;
    sub = d.pick_reason || "";
  } else {
    badge = "分组";
    badgeCls = "ai-badge-group";
    const result = d.group_status === "content_rejected" ? "审核拒绝，留待人工处理"
      : d.group_status === "pending_retry" ? "待重试，成功结果已保留"
      : Number.isInteger(d.found_groups) ? `本批发现 <strong>${d.found_groups}</strong> 组相似`
      : "识别中";
    main = d.grouping_pending ? "分组待处理 · 未评分"
      : d.local_phase === "grouped" ? `本地分组完成 · ${d.groups?.length || 0} 组 · ${d.found_groups || 0} 组连拍`
      : d.batch && d.total_batches ? `第 ${d.batch} / ${d.total_batches} 批 · ${result}` : result;
    sub = name || "";
  }
  const row = document.createElement("div");
  row.className = "proc-terminal-line is-ai";
  const scoreKey = stage === "scoring" ? (ev.path || d.photo_id) : "";
  const previous = scoreKey ? Array.from(track.children).find(child => child.dataset.scoreKey === scoreKey) : null;
  if (scoreKey) row.dataset.scoreKey = scoreKey;
  row.innerHTML =
    `<span class="tt-ai-badge ${badgeCls}">${badge}</span>` +
    `<span class="tt-ai-main">${main}</span>` +
    (sub ? `<span class="tt-ai-sub-wrap"><span class="tt-ai-sub" title="${escapeHtml(sub)}">${escapeHtml(sub)}</span><span class="tt-ai-actions"><button type="button" class="tt-ai-expand" aria-expanded="false">展开</button>${stage === "scoring" && ((d.scores && typeof d.scores === "object") || d.partial_observations) ? `<button type="button" class="tt-ai-detail">详细</button>` : ""}</span></span>` : "");
  if (sub) {
    const expand = row.querySelector(".tt-ai-expand");
    expand?.addEventListener("click", (event) => {
      event.stopPropagation();
      const expanded = row.classList.toggle("is-expanded");
      expand.textContent = expanded ? "收起" : "展开";
      expand.setAttribute("aria-expanded", expanded ? "true" : "false");
    });
    const detail = row.querySelector(".tt-ai-detail");
    detail?.addEventListener("click", (event) => {
      event.stopPropagation();
      openScoreDetail(d, name);
    });
  }
  if (previous) {
    const expanded = previous.classList.contains("is-expanded");
    previous.replaceWith(row);
    if (expanded) row.querySelector(".tt-ai-expand")?.click();
  } else appendTerminalRow(row);
}

function pushProcessingLog(ev) {
  const track = $("proc-terminal-track");
  if (!track) return;
  const d = ev.ai || {}, stage = ev.ai_stage || "local";
  const key = stage === "scoring" ? ev.path || d.photo_id : "";
  let row = key ? Array.from(track.children).find(child => child.dataset.scoreKey === key) : null;
  const payload = JSON.stringify(ev);
  if (row?.scorePayload === payload) return;
  const previous = Boolean(row), oldHeight = track.scrollHeight, top = track.scrollTop;
  const above = previous && row.getBoundingClientRect().bottom < track.getBoundingClientRect().top;
  const following = !$("proc-terminal")?.dataset.reviewing;
  if (!row) {
    row = document.createElement("div"); row.className = "processing-log-line"; row.dataset.ui = "log-row";
    if (key) row.dataset.scoreKey = key;
    const time = document.createElement("time");
    time.textContent = new Date().toLocaleTimeString("zh-CN", {hour12:false}); time.title = "本机收到更新的时间";
    const summary = document.createElement("span"); summary.className = "processing-log-summary";
    row.append(time, summary); row._summary = summary;
  }
  row.scorePayload = payload; row._event = ev;
  const name = ev.name || (ev.path ? basename(ev.path) : "");
  let parts;
  if (stage === "scoring" && d.score_status === "not_requested") {
    parts = [name, Number.isInteger(d.group_number) ? `组 ${d.group_number} 组员，不单独送评` : "组员，不单独送评"];
  } else if (stage === "scoring") {
    parts = [name, scoreDisplay(d), d.connection_name, d.model, d.image_side ? `图片 ${d.image_side}px` : ""];
    const records = Array.isArray(d.request_meta) ? d.request_meta : [];
    const last = records.at(-1) || {};
    if (Number.isFinite(last.elapsed_seconds)) parts.push(`请求 ${last.elapsed_seconds.toFixed(1)}秒`);
    if (Number.isFinite(last.usage?.total_tokens)) parts.push(`本次请求 ${last.usage.total_tokens} Token`);
    if (!row._detail) {
      const details = document.createElement("details"); details.className = "processing-log-details";
      const title = document.createElement("summary"); title.textContent = "完整理由与详情";
      const reason = document.createElement("p"), button = document.createElement("button");
      button.type = "button"; button.textContent = "评分详情";
      button.addEventListener("click", () => openScoreDetail(row._event.ai, row._event.name));
      details.append(title, reason, button); row.append(details); row._detail = reason;
    }
    row._detail.textContent = scoreReason(d) || "正在等待评级结果";
  } else if (stage === "picking") {
    parts = ["组内推荐", d.group_size > 1 ? `${d.group_size}张` : d.group_size === 1 ? "独照" : "", name,
      d.best ? `首选 ${basename(d.best)}` : "", d.runner_up ? `次选 ${basename(d.runner_up)}` : "", d.pick_reason];
  } else if (stage === "grouping") {
    parts = ["识别连拍", d.batch && d.total_batches ? `第${d.batch}/${d.total_batches}批` : "", name,
      Number.isInteger(d.found_groups) ? `发现${d.found_groups}组连拍` : "", d.local_phase === "grouped" ? "本地分组完成" : "", ev.label];
  } else {
    const signals = (Array.isArray(ev.signals) ? ev.signals : []).filter(s => s.value != null && String(s.value).trim());
    parts = ["本地分析", name, fmtExif(ev), ...signals.map(s => `${s.label || ""} ${s.value}`), ev.verdict];
  }
  row._summary.textContent = parts.filter(v => v != null && v !== "").join(" · ");
  row._summary.classList.toggle("e", ev.ok === false || d.score_status === "needs_review");
  if (!previous) appendTerminalRow(row);
  else {
    track.scrollTop = following ? track.scrollHeight : Math.max(0, top + (above ? track.scrollHeight - oldHeight : 0));
    const summary = $("proc-detail-summary"); if (summary) summary.textContent = `${track.children.length} 条`;
  }
}

function pushTerminalLine(ev) {
  if (globalThis.ProcessingView) return pushProcessingLog(ev);
  const track = document.getElementById("proc-terminal-track");
  if (!track) return;
  if (ev.kind === "ai") return pushAiLine(ev);
  const row = document.createElement("div");
  row.className = "proc-terminal-line " +
    (ev.ok ? "is-pass" : (ev.reject ? "is-reject" : "is-fail"));
  // 后端按 engine 给 signals=[{kind,label,value}, ...]；前端只负责按 kind 着色渲染
  const signals = (Array.isArray(ev.signals) ? ev.signals : []).filter(s => {
    const value = String(s?.value || "").trim();
    const label = String(s?.label || "").trim();
    const invalid = /^(缺失|无|未检测到|不可用|未知|none|null|n\/a|—|-)?$/i.test(value);
    const noFace = /脸|人脸|face/i.test(label) && /无|未检测|缺失|none|null|n\/a|—|-/i.test(value);
    return !invalid && !noFace;
  });
  const signalHtml = signals.map(s =>
    `<span class="tt-sig tt-${escapeHtml(s.kind || "sig")}">` +
    `${escapeHtml(s.label || "")} ${escapeHtml(s.value || "—")}` +
    `</span>`
  ).join("");
  const detailParts = signals.map(s => `${s.label || ""}：${s.value || "—"}`).filter(Boolean);
  const detailText = detailParts.join(" · ");
  const scoreDetail = ev.ai && ev.ai.scores && typeof ev.ai.scores === "object";
  row.innerHTML =
    `<span class="tt-name" title="${escapeHtml(ev.name || "")}">${escapeHtml(ev.name || "—")}</span>` +
    `<span class="tt-exif">${escapeHtml(fmtExif(ev))}</span>` +
    signalHtml +
    `<span class="tt-verdict">${escapeHtml(ev.verdict || "—")}${detailText || scoreDetail ? `<span class="tt-scan-actions"><button type="button" class="tt-scan-expand" aria-expanded="false">展开</button>${scoreDetail ? `<button type="button" class="tt-scan-detail">详细</button>` : ""}</span>` : ""}</span>` +
    (detailText || scoreDetail ? `<span class="tt-scan-detail-text">${escapeHtml(detailText || "")}</span>` : "");
  const expand = row.querySelector(".tt-scan-expand");
  expand?.addEventListener("click", (event) => {
    event.stopPropagation();
    const expanded = row.classList.toggle("is-expanded");
    expand.textContent = expanded ? "收起" : "展开";
    expand.setAttribute("aria-expanded", expanded ? "true" : "false");
  });
  row.querySelector(".tt-scan-detail")?.addEventListener("click", (event) => {
    event.stopPropagation();
    openScoreDetail(ev.ai, ev.name || "当前照片");
  });
  appendTerminalRow(row);
}

function startJobPolling() {
  stopJobPolling();
  jobPollFailStreak = 0;
  // C1 修复：250ms 太密——每秒 4 次 / 200 张图 800 次轮询，每次都拿 LOCK
  // 和分组线程抢；放宽到 600ms，体感不变但后台吞吐更稳。
  pollHandle = setInterval(refreshJob, 600);
  refreshJob();
}
function stopJobPolling() {
  jobPollEpoch += 1;
  if (pollHandle) { clearInterval(pollHandle); pollHandle = null; }
  jobPollFailStreak = 0;
  stopPreviewDrain();
}

// B1 修复：连续 N 次 /api/job 失败就弹 toast 让用户知道（服务端崩 / 网断）
// 避免 UI 永远卡在 processing 状态。
let jobPollFailStreak = 0;
let jobPollFailToasted = false;
const JOB_POLL_FAIL_THRESHOLD = 8;  // ≈ 5 秒（8 × 600ms）

function bumpCounter(elId, value) {
  const el = $(elId);
  if (!el) return;
  const old = el.textContent;
  const newStr = (typeof value === "number") ? value.toLocaleString() : value;
  if (old !== newStr) {
    el.textContent = newStr;
    el.classList.add("pop");
    setTimeout(() => el.classList.remove("pop"), 240);
  }
}

function aiProgressUnit(job) {
  if (job.ai_stage === "grouping" && job.local_grouping_progress?.unit) return job.local_grouping_progress.unit;
  return {grouping: "批", picking: "组", scoring: "张"}[job.ai_stage] || "项";
}

function autosaveLabel(job) {
  const status = {running: "已保存", paused: "已保存，任务已暂停", failed: "已保存，任务已中断", completed: "已保存",
    "失败": "已保存，任务已中断"}[job.autosave_status] || job.autosave_status || "未开始";
  return job.status === "paused" && status === "已保存" ? "已保存，任务已暂停" : status;
}

function checkpointLabel(job) {
  if (["v42_stages", "scoring"].includes(job.checkpoint_stage) && job.scoring_progress) {
    const p = job.scoring_progress;
    if (p.classification_required === false) return ` · 已处理 ${p.processed || 0} 张 · 已评级 ${p.scored || 0} 张`;
    return ` · 已处理 ${p.processed || 0} 张 · 已分类 ${p.classified || 0} 张 · 已出分 ${(p.provisional || 0) + (p.scored || 0)} 张 · 自动补评 ${p.retrying || 0} 张`;
  }
  if (job.checkpoint_stage === "v42_stages") {
    return job.checkpoint_completed > 0 ? ` · 已保存 ${job.checkpoint_completed} 条中间记录` : "";
  }
  // 旧后端计数包含每条记录的字段；兼容时改用明确的阶段进度。
  const count = job.checkpoint_unit ? job.checkpoint_completed : job.ai_done;
  const unit = job.checkpoint_unit || aiProgressUnit(job);
  return count > 0 ? ` · 已保存 ${count} ${unit}进度` : "";
}

function modelFailureText(job) {
  const reason = String(job.pause_reason || job.error || "");
  if (job.error_kind === "content_rejected" || /content.?filter|不安全或敏感内容|内容审核|['"]?code['"]?\s*[:=]\s*['"]?1301\b/i.test(reason)) return "部分请求被服务商内容审核拒绝。成功进度已保存，可以继续其余任务，受影响照片留待人工处理；也可以选择其他模型重试。";
  if (/响应连续|输出额度耗尽|合同.*校验|响应截断/.test(reason)) return "模型连续未返回完整有效的评分，任务已暂停并保存进度。可以重试或切换模型。";
  if (/余额|额度不足|insufficient.quota|无可用资源包/i.test(reason)) return "API 余额或额度不足，请补充额度或选择可用模型。";
  if (/model.?not.?found|model.*(?:permission|access|not.available)|模型.*(?:不存在|无权限|不可用)|调用来源|指定.*平台/i.test(reason)) return "当前接口的模型不存在、无权限或受调用限制，请更换可用模型或使用新配置继续。";
  if (/认证|密钥|authentication|invalid.api.key|401/i.test(reason)) return "API 认证失败，请检查本任务使用的密钥，或使用新配置继续。";
  if (/403|permission.denied|forbidden/i.test(reason)) return "当前接口拒绝访问，请检查模型权限或使用新配置继续。";
  if (/429|限流|访问量过大|rate.limit/i.test(reason)) return "当前模型访问量过大，自动重试仍未完成。可以继续重试或切换模型。";
  return "当前模型请求未完成。可以重试未完成项，或选择其他模型。";
}

function retryWaitText(job, now = Date.now() / 1000) {
  if (job.status === "paused" || !job.retry_status?.reason) return "";
  const seconds = Math.max(0, Math.ceil((job.retry_status.retry_at || 0) - now));
  return `${job.retry_status.reason} · ${seconds ? `${seconds} 秒后自动重试` : "正在重试或等待请求名额"}`;
}

function taskRequiresApiDecision(job) {
  return ["paused", "error", "interrupted"].includes(job.status) && job.api_popup === true
    && ["api_balance", "api_authentication"].includes(job.error_kind);
}

function renderApiConfigurationNotice(jobs) {
  const actions = document.getElementById("api-config-actions");
  if (!actions) return;
  const job = jobs.find(j => j.active && ["error", "interrupted"].includes(j.status) && j.error_kind === "api_configuration");
  actions.hidden = !job;
  actions.dataset.job = job?.job_id || "";
  if (job) setStatus("API 配置需要检查，断点已保存", "waiting");
}

let modelDecisionJob = "";
let modelDecisionPromise = null;
async function continueWithCurrentApi(job, config, retries, onWait = () => {}) {
  let supplement = false;
  if (job.status === "paused") {
    const stopped = await fetchJSON("/api/job_decision", {method:"POST", body:JSON.stringify({job_id:job.job_id, action:"stop"})});
    supplement = !!stopped.supplement;
  }
  // 等旧线程保存并退出，再通过现有断点入口切换整套配置。
  let ready = false;
  for (let attempt = 0; attempt < 240; attempt++) {
    const info = await fetchJSON(`/api/resume_info?job_id=${encodeURIComponent(job.job_id)}`);
    if (!info.worker_active) { ready = true; break; }
    onWait("正在保存断点并等待旧请求退出…");
    await new Promise(resolve => setTimeout(resolve, 500));
  }
  if (!ready) throw new Error("旧请求仍在收尾，断点已保留。请稍后从任务列表继续，选择当前配置。");
  const result = await fetchJSON("/api/resume", {method:"POST", body:JSON.stringify({
    job_id:job.job_id, model:config.model, config_source:"current", config_revision:config.revision,
    rate_limit_retries:retries,
  })});
  if (supplement && result.restored) {
    await fetchJSON("/api/ai_review/rerate", {method:"POST", body:JSON.stringify({job_id:result.job_id})});
  }
  return result;
}

function addManualDecisionModel(dialog, job, select, add) {
  const details = document.createElement("details");
  details.className = "decision-manual";
  details.innerHTML = '<summary>手动填写模型</summary><label>模型 ID<input class="decision-manual-id" aria-label="手动模型 ID" maxlength="256" placeholder="例如 glm-4.6v-flash" autocomplete="off" spellcheck="false"></label><button type="button" class="btn btn-secondary decision-probe">测试并加入列表</button><p class="decision-probe-status" role="status">使用原任务接口测试图片输入，可能产生 API 费用；测试不会继续任务。</p>';
  (select.closest("label") || select).after(details);
  const input = details.querySelector("input");
  const button = details.querySelector(".decision-probe");
  const status = details.querySelector(".decision-probe-status");
  let busy = false;
  button.addEventListener("click", async () => {
    if (busy) return;
    const model = input.value.trim();
    if (!model) { status.textContent = "先填写模型 ID。"; input.focus(); return; }  // 按预览（action-map P18）
    busy = true;
    input.disabled = button.disabled = true;
    status.textContent = "正在测试图片输入…";
    try {
      const result = await fetchJSON("/api/llm_probe", {method: "POST",
        body: JSON.stringify({job_id: job.job_id, model})});
      if (!result.ok || result.model !== model || !result.model_info?.image_verified)
        throw new Error(result.error || "测试结果与模型不一致");
      if (!dialog.isConnected) return;
      add(model, result.model_info.label);
      const option = [...select.options].find(item => item.value.toLowerCase() === model.toLowerCase());
      option.textContent = result.model_info.label;
      select.value = option.value;
      status.textContent = "图片测试通过，已选中；点击“使用所选模型”继续未完成任务。正式评分仍待验证。";
    } catch (error) {
      if (dialog.isConnected) status.textContent = "测试未通过：" + error.message + "；当前模型和任务进度保留。";
    } finally {
      busy = false;
      input.disabled = button.disabled = false;
    }
  });
}

async function showModelDecision(job) {
  if (!taskRequiresApiDecision(job)) {
    toast(job.status === "paused" ? "此任务无需账户弹窗，请重新打开软件后从断点继续。" : "进度已保存，可从任务列表继续。");
    return;
  }
  if (job.status === "paused" && job.job_id === processingJobId && document.body.dataset.view === "processing") {
    return openProcessingRecovery(job);
  }
  if (modelDecisionPromise) return modelDecisionPromise;
  modelDecisionJob = job.job_id;
  let finish;
  modelDecisionPromise = new Promise(resolve => { finish = resolve; });
  const completed = modelDecisionPromise;
  const historical = job.status !== "paused";
  const dialog = document.createElement("dialog");
  dialog.id = "model-decision";
  dialog.className = "model-decision";
  dialog.setAttribute("aria-labelledby", "model-decision-title");
  dialog.innerHTML = `<h3 id="model-decision-title">任务已暂停</h3><p class="decision-model"></p><p class="decision-reason"></p><p class="decision-progress"></p><details class="decision-details"><summary>查看错误详情</summary><pre></pre></details><label class="retry-count-label">自动重试次数<select class="retry-count" aria-label="限流重试次数"><option value="5">5 次</option><option value="10">10 次</option><option value="25">25 次</option></select></label><label class="decision-model-label">模型<select aria-label="选择模型"></select></label><p class="decision-cost">切换模型由你确认；付费模型可能产生费用。</p><div class="model-decision-actions"><button class="btn btn-primary" data-action="retry">重试当前模型</button><button class="btn btn-secondary" data-action="model">使用所选模型</button><button class="btn btn-secondary" data-action="stop">停止任务</button></div><p class="decision-error" role="alert"></p>`;
  const failedCount = Object.keys(job.failure_summary || {}).length;
  dialog.querySelector(".retry-count").add(new Option("此后不再提醒，持续重试", "0"));
  const retryHint = document.createElement("p");
  retryHint.className = "retry-hint";
  dialog.querySelector(".retry-count-label").after(retryHint);
  dialog.querySelector("h3").textContent = historical ? "API 请求失败，可从断点恢复" : "任务已暂停";
  if (historical) job = { ...job, pause_reason: job.error || job.pause_reason };
  dialog.querySelector(".decision-model").textContent = `本任务使用：${job.llm_base_url || "原任务接口"} · ${job.llm_model || "当前模型"}`;
  dialog.querySelector(".decision-reason").textContent = modelFailureText(job);
  if (job.can_skip_content) {
    dialog.querySelector("h3").textContent = "部分请求被审核拒绝";
    const proceed = document.createElement("button");
    proceed.type = "button"; proceed.className = "btn btn-primary";
    proceed.dataset.action = "continue_remaining"; proceed.textContent = "继续其余任务";
    proceed.style.gridColumn = "1 / -1";
    dialog.querySelector(".model-decision-actions").prepend(proceed);
    dialog.querySelector('[data-action="retry"]').className = "btn btn-secondary";
    dialog.querySelector(".retry-count-label").style.display = "none";
  }
  dialog.querySelector(".decision-progress").textContent = `${job.ai_total ? `已处理 ${job.ai_done || 0}/${job.ai_total} ${aiProgressUnit(job)} · ` : ""}${failedCount ? `${failedCount} 项${job.can_skip_content ? "待处理" : "待重试"} · ` : ""}已保存的成功项不会重跑。`;
  dialog.querySelector(".decision-details pre").textContent = job.pause_reason || "请求未完成";
  const select = dialog.querySelector('select[aria-label="选择模型"]');
  const retrySelect = dialog.querySelector(".retry-count");
  retrySelect.value = String(job.rate_limit_retries ?? 5);
  const updateRetryHint = () => {
    retryHint.textContent = job.can_skip_content ? "审核拒绝不适用持续重试；选择继续后，同类异常会汇总保存，不再反复弹窗。" : retrySelect.value === "0"
      ? "普通请求失败自动退避补试，可随时取消；仅密钥、认证或余额异常弹窗。"
      : "普通错误达到本轮次数后仍会在后台补试，不再弹窗；仅处理未完成项。";
  };
  retrySelect.addEventListener("change", updateRetryHint);
  updateRetryHint();
  const modelKeys = new Set();
  const add = (id, label) => {
    const value = String(id || "").trim();
    const key = value.toLowerCase();
    if (!value || modelKeys.has(key)) return;
    modelKeys.add(key);
    select.add(new Option(String(label || value).trim(), value));
  };
  add(job.llm_model || "glm-4.6v-flash");
  addManualDecisionModel(dialog, job, select, add);
  const currentButton = document.createElement("button");
  currentButton.type = "button";
  currentButton.className = "btn btn-primary";
  currentButton.dataset.action = "current_config";
  currentButton.textContent = "使用新配置继续";
  currentButton.disabled = true;
  currentButton.style.gridColumn = "1 / -1";
  dialog.querySelector(".model-decision-actions").prepend(currentButton);
  const currentHint = document.createElement("p");
  currentHint.className = "decision-current-config";
  currentHint.textContent = "正在读取已保存的当前 API 配置…";
  dialog.querySelector(".decision-model-label").after(currentHint);
  let currentConfig = null;
  let deciding = false;
  dialog.addEventListener("cancel", e => e.preventDefault());
  dialog.addEventListener("click", async e => {
    const button = e.target.closest("button[data-action]");
    if (!button || button.disabled || deciding) return;
    deciding = true;
    const buttons = [...dialog.querySelectorAll("button")];
    buttons.forEach(b => b.disabled = true);
    try {
      if (button.dataset.action === "close") {
        dialog.close(); dialog.remove(); modelDecisionJob = ""; modelDecisionPromise = null; finish();
        await refreshTasks();
        return;
      }
      if (button.dataset.action === "current_config") {
        if (!currentConfig) throw new Error("请先保存并选择可用的新 API 配置");
        button.textContent = "正在切换配置…";
        const result = await continueWithCurrentApi(job, currentConfig, Number(retrySelect.value), text => currentHint.textContent = text);
        dialog.close(); dialog.remove(); modelDecisionJob = ""; modelDecisionPromise = null; finish();
        await enterTask(result.job_id);
        await refreshTasks();
        return;
      }
      const stoppingHistory = historical && button.dataset.action === "stop";
      const result = stoppingHistory ? null : await fetchJSON(historical ? "/api/resume" : "/api/job_decision", { method: "POST", body: JSON.stringify({
        job_id: job.job_id,
        action: button.dataset.action,
        model: button.dataset.action === "model" ? select.value : job.llm_model,
        rate_limit_retries: Number(retrySelect.value),
      }) });
      dialog.close(); dialog.remove(); modelDecisionJob = ""; modelDecisionPromise = null; finish();
      if (historical && result) await enterTask(result.job_id);
      await refreshTasks();
    } catch (err) {
      dialog.querySelector(".decision-error").textContent = err.message;
      if (button.dataset.action === "current_config") {
        currentHint.textContent = "切换尚未完成，断点保留。请关闭窗口后从任务列表继续，选择当前配置。";
        currentConfig = null;
        const close = dialog.querySelector('[data-action="stop"]');
        close.dataset.action = "close";
        close.textContent = "关闭窗口";
      }
      buttons.forEach(b => b.disabled = false);
      if (button.dataset.action === "current_config") buttons.forEach(b => b.disabled = b.dataset.action !== "close");
      currentButton.disabled = !currentConfig;
    } finally { deciding = false; }
  });
  document.body.appendChild(dialog);
  dialog.showModal();
  fetchJSON(`/api/resume_models?job_id=${encodeURIComponent(job.job_id)}&source=current&current_model=${encodeURIComponent($("llm-model-select")?.value || "")}`).then(data => {
    if (!dialog.isConnected) return;
    const config = data.sources?.find(item => item.source === "current");
    if (!config || config.error || !config.model) throw new Error(config?.error || "当前配置没有可用模型，请先在首页保存配置");
    currentHint.textContent = `已保存的当前配置：${config.base_url} · ${config.model}`;
    currentConfig = config;
    currentButton.hidden = config.matches_job === true;
    currentButton.disabled = deciding;
  }).catch(err => {
    if (dialog.isConnected) currentHint.textContent = `新配置暂不可用：${err.message}。请先在首页保存配置。`;
  });
  if (historical) dialog.querySelector('[data-action="stop"]').textContent = "暂不恢复";
  fetchJSON(`/api/llm_models?job_id=${encodeURIComponent(job.job_id || "")}`).then(data => {
    if (dialog.isConnected) (Array.isArray(data) ? data : data.models || []).forEach(m => add(m.id, m.label));
  }).catch(err => {
    if (dialog.isConnected) dialog.querySelector(".decision-probe-status").textContent =
      `目录加载失败：${err.message}。可展开“手动填写模型”测试，当前选择保留。`;
  });
  return completed;
}

async function openProcessingRecovery(job) {
  const content = document.createElement("div");
  content.innerHTML = `<details class="disc"><summary data-ui-act="api-errdetail">查看错误详情</summary><pre></pre></details>
    <label>选择模型 <select aria-label="选择模型"></select></label>
    <label>重试次数 <select aria-label="重试次数"><option>5</option><option>10</option><option>25</option><option value="0">持续重试（不再提醒）</option></select></label>
    <p class="note">恢复只补未完成的照片，不会重评已保存成功的部分。模型请求可能计费。</p>`;
  content.querySelector("pre").textContent = job.pause_reason || job.error || "请求未完成";
  const [models, retries] = content.querySelectorAll("select");
  retries.value = String(job.rate_limit_retries ?? 5);
  const add = (id, label) => {
    if (id && !Array.from(models.options).some(option => option.value.toLowerCase() === id.toLowerCase())) {
      models.add(new Option(label || id, id));
    }
  };
  add(job.llm_model);
  const dialog = $("dlg");
  if (dialog.open) return;
  addManualDecisionModel(dialog, job, models, add);
  const probe = content.querySelector(".decision-probe");
  probe.dataset.uiAct = "api-probe";
  probe.className = "btn sm decision-probe";
  const actions = [
    {label:"暂不恢复", arg:"later", className:"btn quiet", focus:true, tip:"保持暂停，不启动恢复"},
    {label:"停止任务", arg:"stop", className:"btn", tip:"停止任务；已保存结果保留"},
    {label:"继续其余任务", arg:"skip", className:"btn", tip:"跳过审核失败项，继续其余请求"},
    {label:"重试当前模型", arg:"retry", className:"btn", tip:"用原来的模型重试"},
    {label:"使用所选模型", arg:"use", className:"btn primary", tip:"切换到所选模型，只补未完成部分"},
  ].map(action => ({...action, marker:"api-do", value:action.arg}));
  actions.push({label:"使用新配置继续", arg:"current", className:"btn", marker:"api-do", value:"current",
    tip:"使用已保存的新 API 配置，从断点继续"});
  const result = openGlobalDialog("恢复评级", content, {wide:true, actions});
  const skip = dialog.querySelector('[data-ui-arg="skip"]');
  if (skip) skip.disabled = !job.can_skip_content;
  const currentButton = dialog.querySelector('[data-ui-arg="current"]');
  currentButton.hidden = currentButton.disabled = true;
  let currentConfig;
  fetchJSON(`/api/resume_models?job_id=${encodeURIComponent(job.job_id)}&source=current&current_model=${encodeURIComponent($("llm-model-select")?.value || "")}`).then(data => {
    if (!content.isConnected || !dialog.open) return;
    const config = data.sources?.find(item => item.source === "current");
    if (!config || config.error || !config.model || config.matches_job) return;
    currentConfig = config;
    currentButton.hidden = currentButton.disabled = false;
  }).catch(() => {});
  fetchJSON(`/api/llm_models?job_id=${encodeURIComponent(job.job_id)}`).then(data => {
    if (content.isConnected && dialog.open) for (const model of Array.isArray(data) ? data : data.models || []) add(model.id, model.label);
  }).catch(() => {});
  const choice = await result;
  if (!choice) return;
  if (choice === "later") { toast("暂不恢复。任务保持暂停。"); return; }
  if (job.job_id !== processingJobId || document.body.dataset.view !== "processing") return;
  if (choice === "current" && currentConfig) {
    try {
      const resumed = await continueWithCurrentApi(job, currentConfig, Number(retries.value));
      if (job.job_id === processingJobId && document.body.dataset.view === "processing") {
        await enterTask(resumed.job_id);
      }
      refreshTasks();
    } catch (error) {
      toast("恢复评级未完成：" + error.message);
    }
    return;
  }
  const action = ({stop:"stop", skip:"continue_remaining", retry:"retry", use:"model"})[choice];
  if (!action) return;
  try {
    await fetchJSON("/api/job_decision", {method:"POST", body:JSON.stringify({
      job_id:job.job_id, action, model:choice === "use" ? models.value : job.llm_model, rate_limit_retries:Number(retries.value),
    })});
    toast(({stop:"已停止任务，已保存的结果保留。", skip:"已跳过审核失败项，继续其余请求。",
      retry:"正在用当前模型重试。", use:"已切换到所选模型继续，只补未完成的部分。"})[choice]);
    if (job.job_id === processingJobId && document.body.dataset.view === "processing") startJobPolling();
    refreshTasks();
  } catch (error) {
    toast("恢复评级未完成：" + error.message);
  }
}

async function refreshJob() {
  const epoch = jobPollEpoch;
  let j;
  try {
    j = await fetchJSON(`/api/job?since=${streamSeq}${globalThis.ProcessingView ? "&compact=1" : ""}`);
    if (jobPollFailStreak > 0 && jobPollFailToasted) {
      toast("连接已恢复");
    }
    jobPollFailStreak = 0;
    jobPollFailToasted = false;
  } catch {
    jobPollFailStreak += 1;
    if (jobPollFailStreak === JOB_POLL_FAIL_THRESHOLD && !jobPollFailToasted) {
      jobPollFailToasted = true;
      toast("和后台失联了——检查服务是否还在运行，或刷新页面");
    }
    return;
  }
  if (epoch !== jobPollEpoch || cancellingJob || j.status === "idle") return;
  if (globalThis.TaskSwitch?.blocked()) return;
  if (processingJobId && j.job_id && j.job_id !== processingJobId) return;
  processingJobId = j.job_id || processingJobId;
  renderRunningJob([j, ...lastJobs.filter(job => job.job_id !== j.job_id)]);
  const scoreStatus = document.getElementById("proc-score-status");
  if (scoreStatus) {
    const retrying = Number(j.scoring_progress?.retrying) || 0;
    scoreStatus.hidden = j.ai_stage !== "scoring" || retrying === 0 || ["done", "error", "cancelled", "paused"].includes(j.status);
    scoreStatus.textContent = scoreStatus.hidden ? "" : `正在评分 ${j.ai_done || 0}/${j.ai_total || 0} · 自动补评 ${retrying} 张 · 进度已保存`;
  }

  if (j.ai_stage && (j.ai_total || 0) > 0 && j.ai_stage !== lastAiStage) {
    resetScoreCards();
    lastAiStage = j.ai_stage;
    const track = document.getElementById("proc-terminal-track");
    if (track && !globalThis.ProcessingView) { track.innerHTML = ""; track.style.transform = "translateY(0)"; }
    pushStageDivider(AI_STAGE_DIVIDER[j.ai_stage] || "正在智能分析");
  }
  // 先建网格再恢复评分，避免先到的分数在重建网格时丢失。
  if (Array.isArray(j.photo_items) && j.photo_items.length && wallByPath.size === 0) {
    buildPhotoWall(j.photo_items, j.engine);
  }
  if (Array.isArray(j.wall_groups)) syncPhotoGroups(j.wall_groups);
  const localStatus = document.getElementById("proc-local-status");
  if (localStatus) {
    const local = j.local_grouping_progress;
    localStatus.hidden = !local || !local.phase;
    localStatus.textContent = localStatus.hidden ? "" : `${local.label} · ${local.done}/${local.total} ${local.unit || "项"}${local.group_count != null ? ` · ${local.group_count} 组连拍` : ""}`;
    if (j.ai_stage === "grouping" && local?.path) syncAiWallState({ai_stage:"grouping", path:local.path, ai:{batch_paths:[local.path]}}, j.ai_stage);
  }
  const restoredSeq = new Map();
  if (j.scoring_snapshot_id && processingScoreSnapshot !== j.scoring_snapshot_id) {
    processingScoreSnapshot = j.scoring_snapshot_id;
    const track = document.getElementById("proc-terminal-track");
    if (track) { track.innerHTML = ""; track.style.transform = "translateY(0)"; }
    for (const cell of wallByPath.values()) {
      cell.aiScore = null;
      const overlay = cell.el.querySelector(".photo-score-overlay");
      if (overlay) overlay.innerHTML = photoScoreContent(null);
    }
  }
  for (const ev of j.score_events || []) {
    restoredSeq.set(ev.path, ev.seq);
    appendStreamEvent(ev);
  }
  // 增量送入照片墙队列；带路径的事件全部入"过目"轮播队列，逐张切换
  if (Array.isArray(j.events) && j.events.length) {
    for (const ev of j.events) {
      if (ev.seq <= streamSeq) continue;
      if (ev.ai_stage === "scoring" && ev.seq <= (j.scoring_snapshot_seq || 0)) continue;
      if (ev.ai_stage === "scoring" && ev.seq <= (restoredSeq.get(ev.path) ?? -1)) continue;
      appendStreamEvent(ev);
      streamSeq = ev.seq;
      // AI 阶段（分组/选最佳/评分）只更新完整照片网格高亮，不逐张切换大图
      if (ev.path && ev.kind !== "ai") enqueuePreview(ev.path, ev.name);
      // AI 阶段（分组/选最佳/评分/补评）同步当前照片、批次和分组高亮
      else if (ev.kind === "ai") {
        if (ev.ai?.batch != null) currentAiBatch = ev.ai.batch;
        syncAiWallState(ev, j.ai_stage);
        if (ev.path) syncAiPreview(ev.path, ev.name);
      }
    }
  }
  streamSeq = Math.max(streamSeq, j.event_seq || 0);
  // 任务结束：停止轮播并隐藏当前预览
  const previewBox = $("proc-current-preview");
  if (j.status.startsWith("done") || j.status === "error" || j.status === "cancelled") {
    stopPreviewDrain();
    if (previewBox) {
      previewBox.classList.add("hidden");
      $("proc-current-img").src = "";
    }
  }
  // 实时检出失败计数
  if (typeof j.rejected_running === "number") {
    bumpCounter("proc-counter-rejected", j.rejected_running);
  }

  const autosave = $("proc-autosave");
  if (autosave) {
    const when = j.autosave_at ? new Date(j.autosave_at * 1000).toLocaleTimeString() : "";
    autosave.textContent = `断点保存：${autosaveLabel(j)}${when ? ` · ${when}` : ""}`;
  }

  if (!cancellingJob) {
    const action = $("btn-cancel-job");
    const resumable = !j.worker_active && ["error", "part-paused", "cancelled", "interrupted"].includes(j.status);
    action.dataset.resumeJob = resumable ? j.job_id : "";
    action.textContent = resumable ? "继续任务" : "终止分析";
  }
  if (["error", "interrupted", "cancelled"].includes(j.status)) {
    globalThis.ProcessingView?.update(j);
    updateProcessingHeader(j);
  }

  if (j.status === "error" || j.status === "interrupted") {
    if (!j.worker_active) stopJobPolling();
    $("proc-error").textContent = j.status === "error" ? "处理失败：" + (j.error || "未知错误") : (j.error || "任务已中断，可检查进度后继续");
    $("progress-fill").classList.remove("indeterminate");
    $("start-btn").disabled = false;
    setStatus(j.status === "error" ? "处理失败" : "任务已中断", j.status === "error" ? "error" : "waiting");
    if (typeof refreshTasks === "function") refreshTasks();
    return;
  }
  if (j.status === "part-paused") {
    stopJobPolling();
    globalThis.TaskParts?.home();
    toast("各部分进度已保存，可在任务文件夹继续全部");
    return;
  }
  if (j.status === "cancelled") {
    if (!j.worker_active) {
      stopJobPolling();
      stopWallDrain();
      setStatus("已中止", "idle");
      refreshTasks();
    }
    return;
  }

  $("proc-elapsed").textContent = j.elapsed > 0 ? `已用 ${fmtElapsed(j.elapsed)}` : "";

  // 照片扫描计数（真实张数，进入 AI 阶段后锁定）；AI 分组/评分用独立子进度
  const isAI = ["pending", "checking", "hashing", "grouping", "paused"].includes(j.status) && (j.ai_total || 0) > 0;
  const aiStarting = j.status === "grouping" && (j.ai_total || 0) === 0;
  const scanDone = (j.scan_total || 0) > 0 ? j.scan_done : j.done;
  const scanTotal = (j.scan_total || 0) > 0 ? j.scan_total : j.total;
  const AI_STAGE_TEXT = {
    grouping: "智能分组（识别相似照片与连拍）",
    picking: "智能挑选组内最佳",
    scoring: "智能计算照片评分",
  };
  const AI_STAGE_SHORT = { grouping: "智能分组", picking: "挑选最佳", scoring: "照片评分" };
  const procTitle = $("proc-title");

  if (!globalThis.ProcessingView) {
  // 处理页阶段标记：AI 阶段保留完整照片网格，扫描阶段保留墙流
  document.body.dataset.procStage = isAI ? "ai" : (aiStarting ? "ai-start" : "scan");

  if (isAI) {
    // 进入 AI 阶段：停掉扫描阶段的"过目"轮播，避免残留队列在 AI 阶段
    // 把大图切回某张旧照片（Bug A 的另一个来源）。之后由 syncAiPreview
    // 逐条跟随黑框明细。
    stopPreviewDrain();
    // AI 阶段：进度条反映 AI 子任务；照片"已过目/总张数"保持真实张数
    const ad = j.ai_done || 0;
    const at = j.ai_total || 1;
    const pct = Math.min(100, Math.round((ad / at) * 100));
    $("progress-fill").classList.remove("indeterminate");
    $("progress-fill").style.width = pct + "%";
    $("progress-count").textContent = `${ad} / ${at}`;
    $("progress-pct").textContent = pct + "%";
    const stageText = AI_STAGE_TEXT[j.ai_stage] || "智能分析";
    const unit = aiProgressUnit(j);
    $("progress-count").textContent = `${ad} / ${at} ${unit}`;
    $("progress-label").textContent = j.ai_stage === "scoring"
      ? `评分目标 ${at} / 全部 ${scanTotal} 张 · 已处理 ${ad} 张 · ${j.label || "正在评分"}`
      : `${stageText} · ${ad}/${at} ${unit}`;
    setStatus(`${stageText} · ${ad} / ${at}`, "busy");
    // 按当前阶段实际速率估算该阶段剩余时间。
    // 并发批量返回，阶段开头（完成<2 项或<3 秒）速率不稳，先不显示数字。
    const eta = $("proc-eta");
    if (at <= ad) {
      eta.textContent = "";
    } else if ((j.ai_run_done ?? ad) >= 2 && (j.ai_elapsed || 0) >= 3) {
      const speed = (j.ai_run_done ?? ad) / j.ai_elapsed;
      const remain = (at - ad) / speed;
      eta.textContent = `${AI_STAGE_SHORT[j.ai_stage] || "AI"}预计还剩约 ${fmtElapsed(remain)}`;
    } else {
      eta.textContent = "正在估算剩余时间…";
    }
    const phaseStatus = document.getElementById("proc-phase-status");
    if (phaseStatus) {
      const batchPart = j.ai_stage === "grouping" && j.ai_batch_total
        ? ` · 当前批次 ${j.ai_batch_done}/${j.ai_batch_total}` : "";
      phaseStatus.textContent = `${stageText} · ${ad}/${at}${batchPart}`;
      phaseStatus.hidden = false;
    }
  } else if (aiStarting) {
    // 扫描已完成、AI 第一批请求还没返回；保留完整照片网格，不收拢成牌堆。
    stopCollectingAnimation();
    $("progress-fill").classList.add("indeterminate");
    $("progress-count").textContent = "识别中";
    $("progress-pct").textContent = "";
    $("progress-label").textContent = "扫描完成，智能分析启动中…";
    setStatus("智能分析启动中…", "busy");
    startCollectingAnimation();
  } else if (scanTotal > 0) {
    const pct = Math.min(100, Math.round((scanDone / scanTotal) * 100));
    $("progress-fill").classList.remove("indeterminate");
    $("progress-fill").style.width = pct + "%";
    $("progress-count").textContent = `${scanDone} / ${scanTotal}`;
    $("progress-pct").textContent = pct + "%";
    $("progress-label").textContent = j.label || "";
    setStatus(`分析中 · ${scanDone.toLocaleString()} / ${scanTotal.toLocaleString()}`, "busy");
    if (scanDone >= 5 && j.status !== "done" && j.elapsed > 1) {
      const speed = scanDone / j.elapsed;
      const remain = (scanTotal - scanDone) / speed;
      $("proc-eta").textContent = `预计还剩 ${fmtElapsed(remain)}`;
    } else if (j.status === "done") {
      $("proc-eta").textContent = "";
    }
  } else {
    $("progress-fill").classList.add("indeterminate");
    $("progress-count").textContent = "识别中";
    $("progress-pct").textContent = "";
    $("progress-label").textContent = j.label || "";
  }

  // 照片计数器：始终显示真实照片张数（不被 AI 批次覆盖）
  bumpCounter("proc-counter-scanned", scanDone);
  bumpCounter("proc-counter-total", scanTotal);
  if (scanTotal > 0) {
    document.getElementById("first-run-hint")?.classList.add("hidden");
  }
  // 阶段小标签（eyebrow）+ 主标题，文字必须与当前阶段动作一致
  const AI_STAGE_TITLE = {
    grouping: "正在识别相似照片与连拍",
    picking: "正在挑选每组最佳照片",
    scoring: "正在计算照片评分",
  };
  const eyebrow = $("proc-title-eyebrow");
  if (eyebrow) {
    eyebrow.textContent = isAI
      ? (AI_STAGE_SHORT[j.ai_stage] || "智能分析")
      : (aiStarting ? "智能分析启动" : "分析中");
  }
  if (procTitle) {
    if (isAI) {
      procTitle.textContent = AI_STAGE_TITLE[j.ai_stage] || "正在处理照片";
    } else if (aiStarting) {
      procTitle.textContent = "扫描完成，等待 AI 开始";
    } else {
      procTitle.textContent = "正在过目每张照片";
    }
  }
  }

  globalThis.ProcessingView?.update(j);
  updateProcessingHeader(j);

  if (j.status === "paused") {
    if (!globalThis.ProcessingView) $("progress-label").textContent = `任务已暂停，等待选择${isAI ? ` · 已处理 ${j.ai_done}/${j.ai_total} ${aiProgressUnit(j)}` : ""}`;
    $("proc-eta").textContent = "";
    const phaseStatus = $("proc-phase-status");
    if (phaseStatus) phaseStatus.textContent = "任务已暂停，等待重试或选择模型";
    setStatus("任务已暂停，等待选择", "waiting");
    refreshTasks();
    return;
  }
  const retryText = retryWaitText(j);
  if (retryText) {
    $("proc-eta").textContent = retryText;
    setStatus(j.retry_status.reason + "，等待重试", "waiting");
  }

  if (j.skipped_count > 0) {
    $("skip-notice").classList.remove("hidden");
    $("skip-num").textContent = j.skipped_count;
    const list = $("skip-list");
    list.innerHTML = "";
    (j.skipped_sample || []).forEach((s) => {
      const li = document.createElement("li");
      li.textContent = `${basename(s.path)} — ${s.reason}`;  // G6：显示后端实际原因，不按类别换成固定短句
      li.title = s.path;
      list.appendChild(li);
    });
    if (j.skipped_count > (j.skipped_sample || []).length) {
      const li = document.createElement("li");
      li.textContent = `… 还有 ${j.skipped_count - (j.skipped_sample || []).length} 张`;
      list.appendChild(li);
    }
  } else {
    $("skip-notice").classList.add("hidden");
  }

  if (j.status === "done(ai-review)") {
    stopJobPolling();
    stopWallDrain();
    refreshTasks();
    return;
  }

  if (j.status === "done" || j.status === "done(prescreen)") {
    stopJobPolling();
    const finishedEpoch = jobPollEpoch;
    const stillProcessing = () => finishedEpoch === jobPollEpoch
      && document.body.dataset.view === "processing" && processingJobId === j.job_id;
    if (typeof refreshTasks === "function") refreshTasks();
    if (j.mode) currentMode = j.mode;
    try {
      const s = await fetchJSON("/api/status");
      bumpCounter("proc-counter-rejected", s.prescreen_auto_rejected_count || 0);
    } catch {}
    // 等照片墙队列消化得差不多再切（最多 4s；用户也可以看到一张满墙）
    const tEnd = performance.now() + 4000;
    while (stillProcessing() && wallQueue.length > 0 && performance.now() < tEnd) {
      await sleep(120);
    }
    if (!stillProcessing()) return;
    stopWallDrain();
    setTimeout(() => {
      if (stillProcessing()) enterPrescreenOrArena().catch(error => toast("无法读取分组结果：" + error.message));
    }, 800);
  }
}

async function cancelProcessingJob() {
  if (cancellingJob) return;
  if ($("btn-cancel-job").dataset.resumeJob) return resumeTask($("btn-cancel-job").dataset.resumeJob);
  const jobIdAtClick = processingJobId;
  const accepted = await confirmDialog("终止分析？", "会保存断点后停止。已完成的评级保留，之后可以从当前进度继续。",
    {ok:"终止分析", danger:true});
  if (!accepted || jobIdAtClick !== processingJobId || cancellingJob) return;
  cancellingJob = true;
  const btn = $("btn-cancel-job");
  btn.disabled = true;
  btn.textContent = "正在停止并保存断点…";
  setStatus("正在停止并保存断点…", "waiting");
  try {
    if (!processingJobId) processingJobId = (await fetchJSON("/api/job")).job_id;
    if (!processingJobId) throw new Error("未找到当前任务，请刷新任务列表");
    await fetchJSON("/api/cancel_job", {method:"POST", body:JSON.stringify({job_id:processingJobId})});
    if (processingJobId === jobIdAtClick && document.body.dataset.view === "processing") {
      toast("已申请终止，正在保存断点。");
      startJobPolling();
    }
  } catch (e) {
    btn.disabled = false;
    btn.textContent = "终止分析";
    toast("中止失败：" + e.message);
    setStatus("中止失败，可重试", "error");
  } finally {
    cancellingJob = false;
  }
}
$("btn-cancel-job").addEventListener("click", cancelProcessingJob);
$("proc-api-resume").addEventListener("click", () => { if (processingSnapshot?.status === "paused") openProcessingRecovery(processingSnapshot); });
$("live-review-tasks").addEventListener("click", event => { event.preventDefault(); openTaskPanel(); });
$("live-review-back").addEventListener("click", () => {
  if (processingSnapshot) enterProcessing(processingSnapshot.folder, processingSnapshot.job_id, processingSnapshot);
});
$("workspace-processed-toggle").addEventListener("click", async () => {
  const job = processingSnapshot;
  if (!job) return;
  const generation = globalThis.TaskSwitch?.generation();
  const stillHere = () => generation === globalThis.TaskSwitch?.generation()
    && document.body.dataset.view === "processing" && processingJobId === job.job_id;
  try {
    const data = await fetchJSON(`/api/job?job_id=${encodeURIComponent(job.job_id)}&ratings_only=1`);
    if (!stillHere() || data.job_id !== job.job_id) return;
    if (data.status === "done(ai-review)") {
      await enterAiReview();
      return;
    }
    const cards = document.createDocumentFragment();
    const images = data.ratings.map(item => ({...item, name:item.name || basename(item.path)}));
    for (const item of images) {
      const card = reviewPathCard(item.path, item.name);
      const details = document.createElement("button");
      details.type = "button";
      details.className = "btn sm";
      details.textContent = `★ ${item.score.stars} · 详情`;
      details.addEventListener("click", () => openScoreDetail(item.score, item.name));
      card.querySelector(".meta").append(details);
      cards.append(card);
    }
    $("live-review-name").textContent = basename(job.folder);
    $("live-review-summary").textContent = `已保存 ${images.length} 张评级。请在评级完成后确认结果并执行文件操作。`;
    $("live-review-grid").replaceChildren(cards);
    $("review-main").hidden = true;
    $("live-review").hidden = false;
    showView("ai-review");
  } catch (error) {
    if (stillHere()) toast("无法读取已评级照片：" + error.message);
  }
});
for (const link of document.querySelectorAll('#view-prescreen .crumbs a, #view-preview .crumbs a')) {
  link.addEventListener("click", event => { event.preventDefault(); openTaskPanel(); });
}

// =================================================================
// 智能初筛复核页
// =================================================================
let prescreenItems = [];
let prescreenFilter = "__all__";

function shouldShowPrescreen(status) {
  return !!(
    status &&
    status.prescreen_enabled &&
    !status.prescreen_reviewed &&
    !status.selection_started
  );
}

async function enterPrescreenOrArena() {
  const generation = globalThis.TaskSwitch?.generation();
  const status = await fetchJSON("/api/status");
  if (generation !== globalThis.TaskSwitch?.generation()) return;
  if (!status.ready) { showView("tasks"); return; }
  if (status.tycoon_ai && !status.ai_reviewed) return enterAiReview(status);
  if (shouldShowPrescreen(status)) {
    if (status.prescreen_auto_rejected_count > 0) return enterPrescreen(status);
    return confirmPrescreenAndContinue();
  }
  if (shouldPreviewGroups(status)) return enterPreview(status);
  if (status.finished_groups >= status.total_groups) return enterDone(status);
  return enterArena(status);
}

let prescreenBusy = false;
let prescreenSaving = 0;

function prescreenCounts() {
  const kept = prescreenItems.filter(item => item.restored).length;
  return {kept, pending: prescreenItems.length - kept};
}

function updatePrescreenStats() {
  const {kept, pending} = prescreenCounts();
  $("ps-entering").textContent = `已保留 ${kept} 张`;
  $("btn-prescreen-continue").textContent = pending ? `确认其余 ${pending} 张放手，进入选片` : "进入选片";
  $("btn-prescreen-skip").disabled = prescreenBusy || prescreenSaving > 0;
  $("btn-prescreen-continue").disabled = prescreenBusy || prescreenSaving > 0;
  $("btn-prescreen-all").disabled = prescreenBusy || prescreenSaving > 0;
  setStatus(`初筛复核 · 待复核 ${pending} 张`, "waiting");
}

function renderPrescreenChips() {
  const wrap = $("prescreen-chips");
  const buckets = new Map([["__all__", prescreenItems.length]]);
  for (const item of prescreenItems) {
    const reason = item.reason || "其他";
    buckets.set(reason, (buckets.get(reason) || 0) + 1);
  }
  wrap.replaceChildren();
  for (const [key, count] of buckets) {
    const chip = document.createElement("button");
    const label = key === "__all__" ? "全部" : key;
    chip.type = "button";
    chip.setAttribute("role", "tab");
    chip.setAttribute("aria-selected", String(key === prescreenFilter));
    chip.dataset.uiAct = "pre-filter";
    chip.dataset.uiArg = label;
    chip.dataset.tip = "按原因筛选显示；筛选不改变选择";
    const number = document.createElement("span");
    number.className = "count";
    number.textContent = count;
    chip.append(label, number);
    chip.addEventListener("click", () => {
      prescreenFilter = key;
      for (const tab of wrap.children) tab.setAttribute("aria-selected", String(tab === chip));
      renderPrescreenGrid();
    });
    wrap.append(chip);
  }
}

function reviewPathCard(path, name, card = document.createElement("div")) {
  card.className = "ph";
  const picture = document.createElement("div");
  picture.className = "img";
  const image = document.createElement("img");
  image.className = "art";
  image.loading = "lazy";
  image.decoding = "async";
  image.src = imgUrl(path, 420);
  image.alt = "";
  picture.append(image);
  const meta = document.createElement("div");
  meta.className = "meta";
  const filename = document.createElement("span");
  filename.className = "fn";
  filename.textContent = filename.title = name;
  meta.append(filename);
  card.append(picture, meta);
  return card;
}

async function keepPrescreenItem(item) {
  await fetchJSON("/api/restore_rejected", {
    method: "POST",
    body: JSON.stringify({group_id: item.group_id, path: item.path}),
  });
  item.restored = true;
}

function renderPrescreenGrid() {
  const grid = $("prescreen-auto-grid");
  const items = prescreenFilter === "__all__"
    ? prescreenItems
    : prescreenItems.filter(item => (item.reason || "其他") === prescreenFilter);
  const cards = document.createDocumentFragment();
  for (const item of items) {
    const card = reviewPathCard(item.path, item.name, document.createElement("button"));
    card.type = "button";
    card.dataset.uiAct = "pre-keep";
    card.dataset.uiArg = item.name.replace(/\.[^.]+$/, "");
    card.insertAdjacentHTML("beforeend", '<span class="tl"><span class="badge"></span></span>');
    card.querySelector(".badge").textContent = item.reason;
    const state = document.createElement("span");
    card.querySelector(".meta").append(state);
    function renderKeepState() {
      card.disabled = Boolean(item.restored || item.saving || prescreenBusy);
      card.dataset.tip = item.restored
        ? "已保留；保留后不能在这里反向淘汰" : "保留这张照片，不放手";
      state.className = item.restored ? "st written" : "st";
      state.textContent = item.restored ? "保留" : "建议放手";
      if (item.restored && !card.querySelector(".tr")) {
        card.insertAdjacentHTML("beforeend", '<span class="tr"><span class="badge" style="background:#2d6f4c">已保留</span></span>');
      }
    }
    renderKeepState();
    card.addEventListener("click", async () => {
      if (prescreenBusy || item.saving || item.restored) return;
      const taskGeneration = globalThis.TaskSwitch?.generation();
      const itemsAtStart = prescreenItems;
      const current = () => itemsAtStart === prescreenItems && globalThis.TaskSwitch?.generation() === taskGeneration;
      item.saving = true;
      prescreenSaving += 1;
      renderKeepState();
      updatePrescreenStats();
      try {
        await keepPrescreenItem(item);
        if (current()) toast(`已保留 ${item.name}。`);
      } catch (error) {
        if (current()) toast("保留失败：" + error.message);
      } finally {
        if (current()) {
          item.saving = false;
          prescreenSaving -= 1;
          if (card.isConnected) renderKeepState();
          else renderPrescreenGrid();
          updatePrescreenStats();
        }
      }
    });
    cards.append(card);
  }
  grid.replaceChildren(cards);
}

async function enterPrescreen(status, prepared) {
  const generation = globalThis.TaskSwitch?.generation();
  const data = prepared || await fetchJSON("/api/auto_rejected");
  if (generation !== globalThis.TaskSwitch?.generation()) return;
  lastSession = status;
  prescreenFilter = "__all__";
  prescreenItems = data.items || [];
  prescreenBusy = false;
  prescreenSaving = 0;
  const mode = status.engine === "expert" ? "专家模式" : "基础模式";
  $("prescreen-task-name").textContent = basename(status.folder);
  $("prescreen-sub").textContent = `${mode} · ${status.image_count} 张中有 ${prescreenItems.length} 张建议放手。点一张即可保留它，其余照片在你确认后才放手。`;
  showView("prescreen");
  renderPrescreenChips();
  renderPrescreenGrid();
  updatePrescreenStats();
}

async function confirmPrescreenAndContinue() {
  const partJob = globalThis.TaskParts?.activeId();
  const jobId = partJob || globalThis.TaskSwitch?.owner();
  const generation = globalThis.TaskSwitch?.generation();
  const originView = document.body.dataset.view;
  const stillVisible = ()=>generation === globalThis.TaskSwitch?.generation()
    && (!globalThis.TaskSwitch || globalThis.TaskSwitch.owner() === jobId)
    && (!partJob || (globalThis.TaskParts?.activeId()===partJob && document.body.dataset.view===originView));
  if ($("grp-parts-back")) $("grp-parts-back").hidden = !globalThis.TaskParts?.isProject();
  setStatus("整理分组中…", "busy");
  const overlay = $("grouping-overlay");
  const slotsEl = $("grp-slots");
  const stripEl = $("grp-strip");
  if (!overlay) return;

  // -- Phase 0: 全屏开场动画（intro-phase 标志位让 CSS 把 header 居中、放大、显示 spinner）--
  // 防御性 scroll-to-top：用户可能滚到 prescreen 底部点的按钮
  try { window.scrollTo({ top: 0, left: 0, behavior: "instant" }); }
  catch { window.scrollTo(0, 0); }
  document.body.scrollTop = 0;
  document.documentElement.scrollTop = 0;

  overlay.classList.remove("hidden");
  overlay.classList.add("intro-phase");
  slotsEl.innerHTML = "";
  stripEl.innerHTML = "";
  $("grp-title").textContent = "正在整理分组";
  $("grp-sub").textContent = "分析照片相似度，按主体智能合并";
  // 留一帧让 display 生效再开始 opacity transition
  requestAnimationFrame(() => overlay.classList.add("visible"));

  // 给开场动画 1.2 秒展示，再退回顶部模式
  const introPromise = sleep(1200);

  // -- Phase 1: 发起异步分组（后端立即返回） --
  let resp;
  try {
    resp = await fetchJSON("/api/confirm_prescreen", { method: "POST" });
  } catch (error) {
    overlay.classList.remove("intro-phase", "visible");
    overlay.classList.add("hidden");
    throw error;
  }

  if (!resp.async) {
    // 已有 groups（resume 等场景），走快路径
    const s = await fetchJSON("/api/status");
    await introPromise;  // 保证开场动画至少展示完
    if (!stillVisible()) return;
    overlay.classList.remove("intro-phase");
    overlay.classList.remove("visible");
    await sleep(400);
    overlay.classList.add("hidden");
    return enterPreview(s);
  }

  // 等开场动画完整跑完再收顶 → 让用户清楚感知"分组开始了"
  await introPromise;
  if (!stillVisible()) return;
  overlay.classList.remove("intro-phase");
  // 收顶后副标题换成更准确的进度文案
  $("grp-title").textContent = "正在分析相似度…";
  $("grp-sub").textContent = "";

  // -- Phase 3: 立即构建底部照片流（不等分组完成）--
  const allPaths = resp.all_paths || [];
  const stripImgEls = {};
  const stripPaths = [...allPaths, ...allPaths];
  stripPaths.forEach(p => {
    const img = document.createElement("img");
    img.className = "grp-strip-img";
    img.src = imgUrl(p, 120);
    img.dataset.path = p;
    stripEl.appendChild(img);
    if (!stripImgEls[p]) stripImgEls[p] = [];
    stripImgEls[p].push(img);
  });
  stripEl.style.animationDuration = Math.max(10, allPaths.length * 0.8) + "s";

  // -- Phase 4: 轮询分组进度，实时发牌 --
  let since = 0;
  let slotCount = 0;
  let groupingDone = false;
  let groupingError = false;
  let groupingErrorMessage = "";
  const maxSlots = 12;

  async function animateGroup(g) {
    if (slotCount >= maxSlots) return;
    const slot = document.createElement("div");
    slot.className = "grp-slot";
    const label = document.createElement("span");
    label.className = "grp-slot-label";
    label.textContent = `${g.size} 张`;
    slot.appendChild(label);
    slotsEl.appendChild(slot);
    slotCount++;
    await sleep(50);
    slot.classList.add("active");
    await sleep(100);

    const photos = g.samples.slice(0, 4);
    const slotRect = slot.getBoundingClientRect();

    for (let pi = 0; pi < photos.length; pi++) {
      const p = photos[pi];
      (stripImgEls[p] || []).forEach(el => el.classList.add("highlight"));

      const stripImg = (stripImgEls[p] || [])[0];
      const fromRect = stripImg
        ? stripImg.getBoundingClientRect()
        : { left: window.innerWidth / 2, top: window.innerHeight - 45, width: 56, height: 74 };

      const fly = document.createElement("div");
      fly.className = "grp-flying";
      const flyImg = document.createElement("img");
      flyImg.src = imgUrl(p, 260);
      fly.appendChild(flyImg);
      fly.style.left = fromRect.left + "px";
      fly.style.top = fromRect.top + "px";
      fly.style.width = fromRect.width + "px";
      fly.style.height = fromRect.height + "px";
      fly.style.transform = "rotate(0deg)";
      document.body.appendChild(fly);

      await sleep(20);
      const stackOff = pi * 3;
      fly.style.left = (slotRect.left + stackOff) + "px";
      fly.style.top = (slotRect.top + stackOff) + "px";
      fly.style.width = slotRect.width + "px";
      fly.style.height = slotRect.height + "px";
      fly.style.transform = `rotate(${(Math.random() - 0.5) * 6}deg)`;

      await sleep(350);

      const card = document.createElement("div");
      card.className = "grp-slot-card";
      card.style.transform = `rotate(${(Math.random() - 0.5) * 4}deg)`;
      card.style.zIndex = pi;
      const cImg = document.createElement("img");
      cImg.src = imgUrl(p, 260);
      cImg.alt = basename(p);
      cImg.loading = "lazy";
      cImg.addEventListener("click", () => openLightbox({ path: p, items: photos.map(path => ({path})) }));
      card.classList.add("is-clickable");
      card.title = "点击放大预览";
      card.appendChild(cImg);
      slot.appendChild(card);
      slot.classList.add("has-cards");

      fly.style.opacity = "0";
      setTimeout(() => fly.remove(), 300);

      (stripImgEls[p] || []).forEach(el => {
        el.classList.remove("highlight");
        el.classList.add("used");
      });

      await sleep(50);
    }
  }

  // 动画队列：收到的组排队等待动画
  const animQueue = [];
  

  async function drainAnimQueue() {
    while (animQueue.length > 0) {
      const g = animQueue.shift();
      await animateGroup(g);
      await sleep(80);
    }
  }

  // 轮询循环
  while (!groupingDone) {
    await sleep(150);
    try {
      if (!stillVisible()) return;
      const prog = await fetchJSON(`/api/grouping_progress?since=${since}&job_id=${encodeURIComponent(jobId || '')}`);
      if (!stillVisible()) return;
      if (prog.groups && prog.groups.length > 0) {
        $("grp-title").textContent = "正在整理分组…";
        for (const g of prog.groups) {
          animQueue.push(g);
          since++;
        }
        // 必须 await：分批返回的组若不处理完就继续轮询，
        // 下一批会堆积在 animQueue，动画永不完成（已修复竞态）
        await drainAnimQueue();
      }
      if (prog.status === "done") {
        groupingDone = true;
        $("grp-sub").textContent =
          `${prog.multi} 组连拍 · ${allPaths.length} 张照片`;
      } else if (prog.status === "error") {
        groupingDone = true;
        groupingError = true;
        groupingErrorMessage = prog.error || "未知错误";
        $("grp-title").textContent = "分组失败";
        $("grp-sub").textContent = prog.error || "未知错误";
      }
    } catch { /* retry */ }
  }

  // 等待剩余动画完成
  // 等待剩余动画完成（drainAnimQueue 已改为串行 await，队列最终必空）
  while (animQueue.length > 0) {
    await sleep(100);
  }

  if (groupingError) {
    await sleep(2000);
    overlay.classList.remove("visible");
    await sleep(450);
    overlay.classList.add("hidden");
    document.querySelectorAll(".grp-flying").forEach(el => el.remove());
    if (!stillVisible()) return;
    let archiveError = null;
    if (jobId) {
      try {
        // Probe the saved execution result; public error text may have been redacted.
        await fetchJSON(`/api/group?job_id=${encodeURIComponent(jobId)}`, {timeoutMs:5000, handleArchiveError:false});
      } catch (error) {
        if (error.status === 409 && error.code === "ARCHIVE_INCOMPLETE" && error.data?.job_id === jobId
            && error.data.done === false && Array.isArray(error.data.pending_groups) && error.data.pending_groups.length > 0) {
          archiveError = error;
        }
      }
    }
    if (!stillVisible()) return;
    if (archiveError) {
      let s = null;
      try { s = await fetchJSON(`/api/status?job_id=${encodeURIComponent(jobId)}`, {timeoutMs:5000}); } catch {}
      if (stillVisible()) showArchiveIncomplete(s?.job_id === jobId ? s : null, archiveError);
    }
    else { setStatus("分组未完成，可重试", "error"); toast("分组失败：" + groupingErrorMessage); }
    return;
  }

  $("grp-title").textContent = "分组完成";
  await sleep(800);
  overlay.classList.remove("visible");
  await sleep(450);
  overlay.classList.add("hidden");
  document.querySelectorAll(".grp-flying").forEach(el => el.remove());

  const s = await fetchJSON("/api/status");
  if (!stillVisible()) return;
  return enterPreview(s);
}

async function submitPrescreen(skip) {
  if (prescreenBusy || prescreenSaving) return;
  const generation = globalThis.TaskSwitch?.generation();
  const current = () => generation === globalThis.TaskSwitch?.generation();
  const {kept, pending} = prescreenCounts();
  if (skip && !await confirmDialog("跳过复核？",
    `按当前状态提交：已保留 ${kept} 张，其余 ${pending} 张放手。之后仍能在完成页召回。`,
    {ok:"跳过并进入"})) return;
  if (!current() || prescreenBusy || prescreenSaving) return;
  prescreenBusy = true;
  updatePrescreenStats();
  renderPrescreenGrid();
  try {
    await confirmPrescreenAndContinue();
    if (current() && document.body.dataset.view === "preview" && !skip) {
      toast(`已提交初筛：保留 ${kept} 张，放手 ${pending} 张。`);
    }
  } catch (error) {
    if (current()) toast("继续失败：" + error.message);
  } finally {
    if (current()) {
      prescreenBusy = false;
      if (document.body.dataset.view === "prescreen") {
        renderPrescreenGrid();
        updatePrescreenStats();
      }
    }
  }
}

$("btn-prescreen-continue").addEventListener("click", () => submitPrescreen(false));
$("btn-prescreen-skip").addEventListener("click", () => submitPrescreen(true));
$("btn-prescreen-all").addEventListener("click", async () => {
  if (prescreenBusy || prescreenSaving) return;
  const items = prescreenItems;
  const generation = globalThis.TaskSwitch?.generation();
  const current = () => prescreenItems === items && generation === globalThis.TaskSwitch?.generation();
  prescreenBusy = true;
  updatePrescreenStats();
  renderPrescreenGrid();
  try {
    for (const item of items) {
      if (!current()) return;
      if (!item.restored) await keepPrescreenItem(item);
    }
    if (current()) toast("已逐张保留全部建议放手的照片。确认后点「进入选片」。");
  } catch (error) {
    if (current()) toast("全部保留未完成：" + error.message);
  } finally {
    if (current()) {
      prescreenBusy = false;
      renderPrescreenGrid();
      updatePrescreenStats();
    }
  }
});

function shouldPreviewGroups(status) {
  return ["fast", "expert"].includes(status.engine) && !status.selection_started;
}

async function enterPreview(status, prepared) {
  const generation = globalThis.TaskSwitch?.generation();
  const data = prepared || await fetchJSON("/api/preview_groups?full=1");
  if (generation !== globalThis.TaskSwitch?.generation()) return;
  $("preview-task-name").textContent = basename(status.folder);
  $("preview-sub").textContent = `相似照片已分成 ${data.groups.length} 组，同一组共享金色边框。这里只看分组，不做选择。`;
  $("btn-preview-continue").dataset.uiArg = status.job_id || globalThis.TaskSwitch?.owner() || "";
  $("preview-controls").open = false;
  const sections = document.createDocumentFragment();
  function addSection(title, paths, multigroup) {
    const section = document.createElement("section");
    section.className = "grp";
    if (multigroup) section.setAttribute("style", "box-shadow:inset 0 0 0 2px #c9a14a");
    section.innerHTML = '<div class="grp-h"><b></b><span class="muted"></span></div><div class="grid"></div>';
    section.querySelector("b").textContent = title;
    section.querySelector(".muted").textContent = `${paths.length} 张`;
    const photos = section.querySelector(".grid");
    for (const path of paths) photos.append(reviewPathCard(path, basename(path)));
    sections.append(section);
  }
  for (const group of data.groups) addSection(`组 ${group.number}`, group.paths, true);
  addSection("独照", data.singles, false);
  $("preview-grid").replaceChildren(sections);
  showView("preview");
  setStatus(`分组就绪 · ${data.groups.length} 组待决`, "waiting");
}

$("btn-preview-continue").addEventListener("click", () => enterArena(undefined, undefined, "preview").catch(error => toast("无法进入选片：" + error.message)));
$("btn-preview-back").addEventListener("click", () => showView("landing"));
$("preview-open-settings").addEventListener("click", event => {
  event.preventDefault();
  openWorkspaceSettings();
});

// =================================================================
// 选片页
// =================================================================
// =================================================================
// 土豪模式 v2：智能分组/评分复核页（0-4 星，可推翻）
// =================================================================
function starHtml(n, score) {
  if (ordinalValid(score)) return `<span class="ai-stars s${n}">${starMini(n, score)}</span>`;
  if (n === 5) return '<span class="ai-stars s5">★★★★★</span>';
  const stars = _validStars(n);
  if (stars == null) return '<span class="ai-stars is-review">—</span>';
  const full = "★".repeat(stars);
  const empty = "☆".repeat(4 - stars);
  return `<span class="ai-stars s${stars}">${full}${empty}</span>`;
}

let aiReviewData = null;
let aiResultFilter = "all";
let aiRedoSet = new Set();   // 复核页勾选「重选」的组 index（纯前端标记，确认时才批量转擂台）
let aiReviewMode = "rate";
let aiRerateTask = null;
let aiReratePollTimer = null;
let aiArenaOpening = false;
let aiAcceptBusy = false;

function photoIdKnown(im) {
  return im.photo_id_known !== false && typeof im.photo_id === "string" && im.photo_id.length > 0;
}

function ratingWriteCompleted(im) {
  return !!im.rating_decision?.version && im.rating_write?.status === "written"
    && im.rating_write.version === im.rating_decision.version;
}

function ratingWriteChanged(im) {
  return !im.preserve_original && ratingWriteCompleted(im);
}

function pendingRatingWrites(items) {
  return items.filter(im => im.can_write_rating && photoIdKnown(im) && im.rating_decision?.version && !ratingWriteCompleted(im));
}

function filteredScorePhotosV2(data) {
  const all = Array.isArray(data.photo_items) ? data.photo_items : [];
  return all.filter(im => matchesReviewFilter(im, aiResultFilter));
}

function matchesReviewFilter(photo, filter) {
  if (filter === "all") return true;
  if (filter === "disputed") return photo.can_supplement || photo.needs_review || photo.score?.candidate_memberships?.includes("disputed");
  const stars = photo.preserve_original ? originalStars(photo) : photo.effective_stars ?? photo.stars ?? photo.score?.stars;
  if (photo.can_supplement || photo.score_status === "failed") return false;
  return filter === "best" ? stars === 5 : stars >= 4;
}

function originalStars(im) {
  for (const source of [im, im.rating_decision, im.score]) {
    if (!source) continue;
    if (source.original_stars_known === false) return null;
    if (Object.prototype.hasOwnProperty.call(source, "original_stars")) {
      const value = source.original_stars;
      return Number.isInteger(value) && value >= 0 && value <= 5 ? value : null;
    }
  }
  return null;
}

function ratingPreviewText(im) {
  const original = originalStars(im);
  const archive = typeof aiReviewMode !== "undefined" && aiReviewMode !== "rate";
  const written = im.rating_write?.status === "written" && im.rating_write?.version === im.rating_decision?.version;
  const target = im.preserve_original ? original === null ? "保留原星级（待核对）" : `保留${original}星`
    : im.applied ? im.effective_stars == null ? "已归档" : `已归档${im.effective_stars}星`
    : written ? `已写入${im.effective_stars}星`
    : im.can_write_rating ? archive ? `${im.effective_stars}星` : `待写入${im.effective_stars}星` : archive ? "尚未确认，不归档" : "尚未确认，不写星";
  const fileState = archive && (im.applied || im.can_write_rating)
    ? im.archive_status === "conflict" ? " · 归档文件有冲突，请核对"
      : im.archive_status === "partial" ? " · 主片已归档，配对文件或写星待完成"
      : ` · ${im.applied ? "已" : "待"}${aiReviewMode === "move" ? "移动" : "复制"}` : "";
  return `${original === null ? "原星级未知" : `原${original}星`} → ${target}${fileState}`;
}

// V4 review actions are inline, so the review shell needs no dynamic footer padding.

function updateSupplementActions() {
  const running = ["pending", "running", "paused"].includes(aiRerateTask?.status);
  const count = (aiReviewData?.photo_items || []).filter(im => im.can_supplement).length;
  const button = $("btn-ai-rerate");
  if (button) {
    const label = button.querySelector("span");
    if (label) label.textContent = `${count} 张`;
    button.hidden = running;
    button.disabled = running || !count || aiAcceptBusy || !!aiReviewData?.merged;
    button.title = aiReviewData?.merged ? "需要补评时，请返回任务文件夹，进入所属部分操作" : "补齐可补评的分析结果，不受照片勾选影响；保留有效结果和人工决定";
  }
  const cancel = $("btn-ai-rerate-cancel");
  cancel?.classList.toggle("hidden", !running);
  if (cancel) {
    cancel.disabled = !!aiRerateTask?.cancel_requested;
    cancel.textContent = aiRerateTask?.cancel_requested ? "正在停止并保存…" : "取消补评";
  }
  const banner = $("review-rerate-banner");
  if (banner) banner.hidden = !running;
  const status = $("ai-rerate-status");
  if (running && status && !status.textContent) status.textContent = `正在补评 ${aiRerateTask.total || count} 张照片…`;
  const stop = $("review-rerate-stop");
  if (stop) stop.disabled = !!aiRerateTask?.cancel_requested;
}

function updateScoreActionsV2() {
  if (!aiReviewData) return;
  const acceptPending = !!globalThis.AcceptOperation?.blocked(aiReviewData.job_id);
  const actionBusy = aiAcceptBusy || acceptPending || !!globalThis.ArchiveOperation?.blocked(aiReviewData.job_id);
  const all = aiReviewData.photo_items || [];
  const accepted = all.filter(im => im.score_accepted).length;
  const archive = aiReviewData.mode !== "rate";
  const levels = aiReviewData.selection_config?.archive_layout === "levels_0123";
  const ready = archive ? all.filter(im => im.can_write_rating && !im.applied && (!levels || Number.isInteger(im.archive_level)))
    : pendingRatingWrites(all);
  const scored = all.filter(im => scoreComplete(im.score));
  const unaccepted = scored.filter(im => !im.score_accepted).length;
  const identityPending = all.filter(im => !photoIdKnown(im) && (scoreComplete(im.score) || im.can_write_rating)).length;
  const protectedCount = all.filter(im => im.preserve_original).length;
  const notRequested = all.filter(im => im.score_status === "not_requested").length;
  const pending = Math.max(0, all.length - scored.length - notRequested);
  const completed = all.filter(im => archive ? im.applied : ratingWriteChanged(im)).length;
  const kept = archive ? 0 : all.filter(im => im.preserve_original && ratingWriteCompleted(im)).length;
  const action = archive ? aiReviewData.mode === "move" ? "移动" : "复制" : "写星";
  const numeric = ["dimensions", "five_grade", "four_gates"].includes(aiReviewData.selection_config?.experiment_id);
  const assessment = numeric && aiReviewData.selection_config?.experiment_id === "dimensions" ? "评分" : "评级";
  const readyProtected = archive ? 0 : ready.filter(im => im.preserve_original).length;
  const writeCount = ready.length - readyProtected;
  const source = !archive && globalThis.RatingWriteSource?.availability(aiReviewData);
  const missingRoot = archive && ["selected_root_v1", "task_root_v2"].includes(aiReviewData.archive_layout) && !aiReviewData.archive_root;
  const selection = $("ai-photo-selection");
  if (selection) {
    selection.textContent = `保留原星级 ${protectedCount} 张。勾选仅保护原星级，不用于选择擂台照片；接受${assessment}只保存决定，不修改照片文件。`;
  }
  const undecidedMembers = all.filter(im => im.is_loser && !im.can_write_rating).length;
  const acceptCount = all.filter(im => !im.score_accepted && !im.preserve_original && !im.applied &&
    !ratingWriteCompleted(im) && !im.needs_review && im.score_status !== "not_requested" && scoreComplete(im.score)).length;
  $("btn-ai-accept").textContent = acceptCount ? `接受 AI 建议 (${acceptCount})`
    : identityPending ? "接受 AI 建议 · 核对身份"
    : undecidedMembers ? `确认组内其余结果（${undecidedMembers} 张）` : "接受 AI 建议";
  $("btn-ai-accept").title = identityPending ? "部分照片身份未记录或有冲突，请先接受评级核对身份；已知身份的照片可继续操作"
    : "接受本任务全部有效评级，不受筛选影响；保留每张照片的原星级保护设置";
  $("btn-ai-accept").disabled = actionBusy || (!acceptCount && !identityPending && !undecidedMembers);
  const archiveState = globalThis.ArchiveOperation?.state?.(aiReviewData.job_id);
  const archivePending = !!globalThis.ArchiveOperation?.blocked(aiReviewData.job_id);
  $("btn-ai-apply").textContent = archivePending ? "查看当前进度" : "写入／归档…";
  $("btn-ai-apply").disabled = !archivePending && (aiAcceptBusy || acceptPending || !!globalThis.OperationMenu?.blocked());
  const applyHint = archivePending ? "归档结果待确认，请查看进度。"
    : acceptPending ? "评级保存状态尚未核对，请先点击“核对评级保存状态”。"
    : aiAcceptBusy ? "正在保存评级决定，请稍候。"
    : missingRoot ? "本任务缺少归档目标目录，请先核对任务的归档配置。"
    : !ready.length ? `当前没有待${action}的已确认结果。`
    : archive ? `将${action} ${ready.length} 张已确认照片及其配对文件；未确认照片保留原位。`
    : source?.error ? "无法核对原片，请点击「重查原片」。评级决定会保留。"
    : source?.unknown ? "正在核对原片，评级决定会保留。"
    : source?.blocked ? `本次可处理 ${source.ready.length} 张，${source.blocked} 张受阻；请查看详情。`
    : `将写入 ${writeCount} 张照片的星级${readyProtected ? `，另确认保留 ${readyProtected} 张原星级` : ""}；接受评级本身不会写星。${identityPending ? "部分照片身份待核对，请先接受评级；已知身份的照片可继续写星。" : ""}`;
  $("btn-ai-apply").title = applyHint;
  const hint = $("ai-apply-hint");
  if (hint) hint.textContent = archivePending ? "" : applyHint;
  $("ai-action-summary").textContent = `已接受 ${accepted} 张 · 待${action} ${archive ? ready.length : writeCount} 张${readyProtected ? ` · 待确认保留 ${readyProtected} 张` : ""} · ${archive ? "已完成" : "已写星"} ${completed} 张${kept ? ` · 已保留原星级 ${kept} 张` : ""}`;
  for (const [id, value, caption] of [["ai-groups", aiReviewData.groups?.length || 0, "照片组数"],
    ["ai-total", all.length, "照片总数"], ["ai-keep", scored.length, `已${assessment}`],
    ["ai-drop", writeCount, `待${action}`], ["ai-xiu", completed, `已${action}`]]) {
    const node = $(id);
    if (node) { node.textContent = value; node.title = ""; if (node.nextElementSibling) node.nextElementSibling.textContent = caption; }
  }
  document.querySelectorAll(".ai-photo-checkbox").forEach(control => {
    control.disabled = actionBusy || control.dataset.locked === "true"
      || (control.dataset.identityKnown === "false" && control.dataset.canLocate !== "true");
  });
  const undo = $("btn-ai-rating-undo");
  if (undo) {
    const last = aiReviewData.last_operation;
    undo.hidden = !last?.can_undo;
    undo.textContent = last?.kind === "accept" ? "撤销接受" : last?.kind === "write" ? "撤销打星"
      : last ? last.mode === "move" ? "撤销移动" : "撤销复制" : "撤销";
    undo.disabled = actionBusy || !last?.can_undo;
    undo.title = last && !last.can_undo ? last.reason || "最近一次操作暂不可撤销"
      : last ? `撤销最近一次${last.kind === "accept" ? "接受建议" : last.kind === "write" ? "打星" : last.mode === "move" ? "移动" : "复制"}，操作编号：${last.operation_id}`
      : "当前没有可撤销的操作记录";
  }
  updateSupplementActions();
  globalThis.RatingWriteSource?.sync();
  globalThis.OperationCheck?.sync();
  globalThis.OperationMenu?.sync();
  if (acceptPending) {
    $("btn-ai-accept").disabled = true;
    for (const id of ["btn-ai-rating-undo", "btn-ai-arena", "btn-ai-group-accept", "btn-ai-archive", "btn-ai-rerate"]) {
      const button = $(id); if (button) button.disabled = true;
    }
  }
  $("ai-photo-progress").textContent = `${assessment}进度：已${assessment} ${scored.length} 张 · 待完成 ${pending} 张 · 未送评 ${notRequested} 张 · 全部 ${all.length} 张`;
  const progress = $("ai-group-progress");
  if (progress) progress.textContent = `确认进度：已接受 ${accepted} 张 · 待接受 ${unaccepted} 张${identityPending ? ` · 身份待核对 ${identityPending} 张` : ""}。接受结果不等于已${action}。`;
  if (document.body?.dataset?.view === "ai-review") setStatus(archivePending ? archiveState === "running" ? "正在归档" : "归档状态待确认"
    : acceptPending ? "评级保存状态待核对"
    : `已${assessment} ${scored.length} 张 · 待${action} ${ready.length} 张 · 已${action} ${completed} 张`, "waiting");
  document.querySelectorAll("#ai-result-filters [data-filter]").forEach(btn => {
    btn.setAttribute("aria-selected", String(btn.dataset.filter === aiResultFilter));
  });
}

async function scoreActionV2(url, body, label) {
  if (aiAcceptBusy) return;
  const jobId = aiReviewData?.job_id || "";
  const generation = globalThis.TaskSwitch?.generation();
  const current = () => aiReviewData?.job_id === jobId && globalThis.TaskSwitch?.generation() === generation;
  aiAcceptBusy = true; setAiBusy(true, label); updateScoreActionsV2();
  let saved = false;
  try {
    const result = await fetchJSON(url, {method: "POST", headers: {"X-Task-ID": jobId}, body: JSON.stringify({...body, job_id: jobId})});
    saved = true;
    if (url.endsWith("/operation/undo")) globalThis.ArchiveOperation?.recordUndo(jobId, body.operation_id, result);
    if (typeof refreshTasks === "function") void refreshTasks();
    if (!current()) return;
    const latest = await fetchJSON(`/api/ai_review?job_id=${encodeURIComponent(jobId)}`, {cache: "no-store"});
    if (!current() || latest.job_id !== jobId) return;
    renderAiReview(latest, {reusePhotos: url.endsWith("/scores/accept") || url.endsWith("/ratings/protection")});
    return result;
  } catch (err) {
    if (!saved && url.endsWith("/operation/undo")) globalThis.ArchiveOperation?.recordUndo(jobId, body.operation_id, {error:err.message,unknown:true});
    if (current()) toast(saved
      ? `操作已保存，界面刷新失败：${err.message}。请重新打开结果核对。`
      : `${label}：${err.message}。请刷新核对保存状态。`, 6000);
  } finally {
    aiAcceptBusy = false; setAiBusy(false); updateAiReviewActions();
    globalThis.ReviewImages?.recover(jobId);
  }
}

function acceptReviewVersion(review) {
  return JSON.stringify([
    review.job_id, review.selection_config?.rating_policy, review.selection_config?.star_mapping,
    (review.groups || []).map(group => [
      group.index, group.is_multi, group.ai_picked, group.finished, group.review_status, group.decision_source,
      group.winner, group.extra_winners, group.losers
    ]),
    (review.photo_items || []).map(photo => [
      photo.path, photo.photo_id, photo.photo_id_known, photo.group_index, photo.score?.evaluation_id,
      photo.score?.stars, photo.score_status, photo.score_accepted, photo.preserve_original, photo.applied,
      photo.needs_review, photo.rating_decision?.version, ratingWriteCompleted(photo)
    ]),
  ]);
}

async function acceptScoresV2() {
  const review = aiReviewData;
  if (!review || aiAcceptBusy || globalThis.TaskSwitch?.blocked()) return;
  if (globalThis.AcceptOperation?.blocked(review.job_id)) return globalThis.AcceptOperation.start();

  const photos = review.photo_items || [];
  const groups = new Map((review.groups || []).map(group => [group.index, group]));
  const written = photos.filter(photo => !photo.preserve_original && (photo.applied || ratingWriteCompleted(photo)));
  const protectedPhotos = photos.filter(photo => photo.preserve_original);
  const unscoredMembers = photos.filter(photo => photo.score_status === "not_requested" && groups.get(photo.group_index)?.is_multi);
  const failures = photos.filter(photo => photo.can_supplement && !scoreComplete(photo.score));
  const candidates = photos.filter(photo => !photo.score_accepted && !photo.preserve_original && !photo.applied &&
    !ratingWriteCompleted(photo) && !photo.needs_review && photo.score_status !== "not_requested" && scoreComplete(photo.score));
  const roles = candidates.filter(photo => aiReviewRole(groups.get(photo.group_index), photo.path)).length;
  const count = candidates.length;
  const body = document.createElement("div");
  body.innerHTML = `<dl class="kv"><dt>首选 / 次选</dt><dd>${roles} 张</dd><dt>独照</dt><dd>${count - roles} 张</dd><dt>不受影响</dt><dd>保留原星级 ${protectedPhotos.length} 张 · 未送评组员 ${unscoredMembers.length} 张 · 已写入 ${written.length} 张</dd>${failures.length ? `<dt>需先补评</dt><dd>${failures.length} 张</dd>` : ""}</dl><p class="note" style="margin-top:10px">这一步只保存决定，<b>不写入原片</b>。写星、复制或移动在「写入／归档」里单独执行。</p>`;
  const generation = globalThis.TaskSwitch?.generation();
  const version = acceptReviewVersion(review);
  const confirmed = await openGlobalDialog(count ? `接受 ${count} 张的 AI 评级？` : "确认当前评级决定？", body,
    {ok: count ? `接受 ${count} 张` : "确认", cancel: true});
  if (!confirmed || aiAcceptBusy || document.body.dataset.view !== "ai-review" || review.job_id !== aiReviewData?.job_id ||
      generation !== globalThis.TaskSwitch?.generation() || globalThis.TaskSwitch?.blocked()) return;
  if (acceptReviewVersion(aiReviewData) !== version) {
    toast("评级结果已更新，请重新确认。");
    return;
  }
  if (globalThis.AcceptOperation) return globalThis.AcceptOperation.start();
  const policy = review.selection_config?.rating_policy || "preserve_manual";
  const result = await scoreActionV2("/api/ai_review/scores/accept", {policy, selected_photo_ids: []}, "正在接受评级…");
  if (result) toast(`已保存 ${result.accepted.length} 张决定 · ${result.unchanged.length} 张已接受 · 跳过 ${result.skipped.length} 张。照片文件尚未修改。`, 5000);
}

function showAcceptedRatings(result, operationId, job, generation, checked = false) {
  const current = () => document.body.dataset.view === "ai-review" && aiReviewData?.job_id === job &&
    generation === globalThis.TaskSwitch?.generation() && !globalThis.TaskSwitch?.blocked();
  const canUndo = () => aiReviewData?.job_id === job && aiReviewData.last_operation?.kind === "accept" &&
    aiReviewData.last_operation.operation_id === operationId && aiReviewData.last_operation.can_undo;
  const onTask = async (buttonId) => {
    if (!current()) {
      if (document.body.dataset.view !== "landing") return;
      await enterTask(job);
    }
    if (document.body.dataset.view !== "ai-review" || aiReviewData?.job_id !== job || globalThis.TaskSwitch?.blocked()) return;
    if (buttonId === "btn-ai-rating-undo" && !canUndo()) return;
    $(buttonId).click();
  };
  globalThis.OperationMenu?.finished();
  const warning = globalThis.AcceptOperation?.sourceWarning?.(result) || "";
  toast(`${checked ? `已查到原请求：决定已保存（${result.accepted.length} 张）。尚未写入原片。` : `已接受 ${result.accepted.length} 张评级，尚未写入原片。`}${warning}`, {
    ...(warning && {ms:12000}),
    ...(canUndo() && {action: "撤销", fn: () => void onTask("btn-ai-rating-undo")}),
    action2: "写入／归档…", fn2: () => void onTask("btn-ai-apply")
  });
}

async function writeRatingsV2() {
  const data = aiReviewData, generation = globalThis.TaskSwitch?.generation();
  if (globalThis.RatingWriteSource) await globalThis.RatingWriteSource.prepare();
  if (data !== aiReviewData || generation !== globalThis.TaskSwitch?.generation()) return;
  const targets = globalThis.RatingWriteSource?.availability(data).ready || pendingRatingWrites(data?.photo_items || []);
  if (!targets.length) { toast("没有可写星的已确认照片，请重查原片或核对评级"); return; }
  const protectedIds = new Set(targets.filter(im => im.preserve_original).map(im => im.photo_id));
  const versions = Object.fromEntries(targets.map(im => [im.photo_id, im.rating_decision.version]));
  const result = await scoreActionV2("/api/ai_review/ratings/write", {versions,operation_id:crypto.randomUUID()}, "正在写入星级…");
  if (result) {
    const summary = result.summary;
    const preserved = summary?.preserved ?? result.written.filter(id => protectedIds.has(id)).length;
    const written = summary?.written ?? result.written.length - preserved;
    const blocked = summary?.blocked ?? result.skipped.length;
    const failed = summary?.failed ?? result.failed.length;
    const text = [`本次写入 ${written} 张`, preserved && `保留原星级 ${preserved} 张`, blocked && `受阻 ${blocked} 张`,
      failed && `失败 ${failed} 张`, !written && !preserved && !blocked && !failed && "没有文件被修改，请核对当前结果"]
      .filter(Boolean).join(" · ");
    globalThis.RatingWriteSource?.record(result, text);
    globalThis.OperationMenu?.finished();
    if (written && !blocked && !failed) {
      toast(`打星完成：${written} 张已写入星级。`, photoOperationUndoAction(result.operation_id || aiReviewData?.last_operation?.operation_id));
    } else toast(`${text}${blocked || failed ? " · 查看详情了解原因" : ""}`, 6000);
  }
}

document.querySelectorAll("#ai-result-filters [data-filter]").forEach(btn => btn.addEventListener("click", () => {
  aiResultFilter = btn.dataset.filter; if (aiReviewData) renderAiReview(aiReviewData);
}));
async function undoLatestPhotoOperation() {
  const last = aiReviewData?.last_operation;
  const job = aiReviewData?.job_id, generation = globalThis.TaskSwitch?.generation();
  if (!last?.can_undo || undoLatestPhotoOperation.pending || aiAcceptBusy || globalThis.ArchiveOperation?.blocked(job) || globalThis.AcceptOperation?.blocked(job)) return;
  undoLatestPhotoOperation.pending = true;
  try {
  const label = last.kind === "accept" ? "接受建议" : last.kind === "write" ? "打星" : last.mode === "move" ? "移动" : "复制";
  if (!await confirmDialog(`撤销最近一次${label}`, last.kind === "accept"
    ? "还原本次接受建议之前的决定，不修改照片文件。继续？"
    : last.kind === "archive" ? last.mode === "move"
    ? "把本次移动的照片搬回原位置并恢复写入前星级，保留已接受建议。遇到文件冲突或修改时停止对应照片的还原。继续？"
    : "删除本次操作创建且未修改的归档副本，原片保留，已接受评级保留。原片缺失时保留副本。继续？"
    : "恢复本次打星之前的星级，保留已接受建议。继续？")) return;
  if (aiReviewData?.job_id !== job || globalThis.TaskSwitch?.generation() !== generation || aiReviewData.last_operation?.operation_id !== last.operation_id) return;
  const result = await scoreActionV2("/api/ai_review/operation/undo", {operation_id:last.operation_id}, `正在撤销${label}…`);
  if (result) {
    const success = last.kind === "accept" ? "已还原接受前的决定。没有改动文件。"
      : last.kind === "write" ? "已恢复写入前的星级。"
      : last.mode === "move" ? "已把文件搬回原位并恢复原星级。"
      : "已移除本次生成且未被修改的副本，原片未动。";
    toast(result.failed.length
      ? `已撤销 ${result.restored.length} 张 · ${result.failed.length} 项未完成：${result.failed[0].reason}`
      : success, 5000);
  }
  } finally { undoLatestPhotoOperation.pending = false; }
}
$("btn-ai-rating-undo")?.addEventListener("click", undoLatestPhotoOperation);

// 复核页底部按钮随「重选」勾选状态切换；并给出写入等待遮罩
function setAiBusy(on, text) {
  const ov = $("ai-busy");
  if (!ov) return;
  if (on && globalThis.OperationMenu?.managesWrite()) return;
  if (on) {
    if (text) { const t = $("ai-busy-text"); if (t) t.textContent = text; }
    ov.classList.remove("hidden");
  } else {
    ov.classList.add("hidden");
  }
}

function aiScoreNeedsReview(im) {
  if (im?.score_status === "not_requested") return false;
  const sc = im?.score;
  if (ordinalValid(sc)) return false;
  return !!(im?.score_status === "needs_review" || !sc ||
    sc.review_required || sc.score_status === "needs_review" || sc.verdict === "review" ||
    !Number.isFinite(sc.total_score) || sc.total_score < 0 || sc.total_score > 100 ||
    _validStars(sc.stars) == null);
}

function aiGroupCanAccept(g) {
  if (!g || g.finished || g.applied || g.ai_picked === false || g.has_move_log) return false;
  if (!g.is_multi) {
    const solo = g.images?.[0];
    return !!solo && !aiScoreNeedsReview(solo);
  }
  if (typeof g.can_accept_ai === "boolean") return g.can_accept_ai;
  if (g.recommendation_status !== "recommended") return false;
  const winner = g.images?.find((im) => im.path === g.ai_suggested_winner);
  if (!winner || aiScoreNeedsReview(winner) || winner.score?.verdict === "reject") return false;
  return g.images.every((im) => im.path === winner.path || im.score_status === "not_requested" || !aiScoreNeedsReview(im));
}

// 独照「人工确认独照」入口（规格 05 R18）：已评分与评级失败的独照都可标记；
// 已决定、已接受（先撤销接受）、已写入或有文件操作记录的不显示；
// 保留原星级的显示但不可标记（"protected"），保护优先，点击只说明原因。
function aiSoloRedoState(g) {
  const im = g?.images?.[0];
  if (!im || g.is_multi || g.applied || g.has_move_log || g.finished) return "hidden";
  if (im.applied || im.score_accepted || ratingWriteCompleted(im)) return "hidden";
  if (im.rating_write?.status === "writing") return "hidden";
  if (im.score_status === "not_requested") return "hidden";
  if (im.preserve_original) return "protected";
  return "ready";
}

function aiGroupCanRedo(g) {
  if (!g?.images?.length || g.applied || g.has_move_log) return false;
  if (!g.is_multi) return aiSoloRedoState(g) === "ready";
  return g.can_redo !== false && !(g.ai_picked === false && !g.finished);
}

// score_review_pending 仅列部分候选；照片计数必须覆盖组内所有照片并按路径去重。
function aiReviewCounts(data = aiReviewData) {
  const groups = data?.groups || [];
  const redoable = new Set(groups.filter(aiGroupCanRedo).map((g) => g.index));
  for (const index of aiRedoSet) {
    if (!redoable.has(index)) aiRedoSet.delete(index);
  }
  let pendingConfirm = 0, pendingApply = 0, pendingArena = 0, applied = 0;
  let pendingApplyPhotos = 0, appliedPhotos = 0, writableGroups = 0, skippedGroups = 0;
  const photos = new Map();
  const groupByPath = new Map();
  groups.forEach((g) => {
    g.images.forEach((im) => { photos.set(im.path, im); groupByPath.set(im.path, g); });
    if (g.applied) {
      applied++;
      appliedPhotos += g.images.length;
    } else if (g.finished && g.review_status === "confirmed") {
      if (g.can_apply !== false && !aiRedoSet.has(g.index)) {
        pendingApply++;
        pendingApplyPhotos += g.images.length;
      } else {
        skippedGroups++;
      }
    } else {
      pendingConfirm++;
      if (!g.finished && g.ai_picked === false && g.is_multi) pendingArena++;
      if (aiGroupCanAccept(g) && !aiRedoSet.has(g.index)) writableGroups++;
      else skippedGroups++;
    }
  });
  (data?.photo_items || []).forEach((im) => photos.set(im.path, { ...photos.get(im.path), ...im }));
  const pendingPaths = new Set((data?.score_review_pending || []).map((item) => item.path));
  let reviewPending = 0, soloPending = 0, scored = 0, notRequested = 0;
  const pendingMulti = new Set();
  for (const im of photos.values()) {
    const g = groupByPath.get(im.path);
    const excluded = im.score_status === "not_requested";
    if (excluded) notRequested++;
    else if (!aiScoreNeedsReview(im)) scored++;
    const resolved = g?.review_status === "confirmed" && !!g.review_resolutions?.[im.path];
    const needsReview = im.needs_review || (!excluded && aiScoreNeedsReview(im)) || pendingPaths.has(im.path);
    if (!g?.applied && !im.applied && !resolved && needsReview) {
      reviewPending++;
      if (g && !g.is_multi) soloPending++;
      if (g?.is_multi && pendingPaths.has(im.path)) pendingMulti.add(g.index);
    }
  }
  const flagged = aiRedoSet.size;
  const complete = groups.length > 0 && applied === groups.length;
  return { pendingConfirm, pendingApply, pendingArena, applied, flagged,
    pendingApplyPhotos, appliedPhotos, reviewPending, soloPending, pendingMulti: pendingMulti.size,
    writableGroups, skippedGroups, scored, notRequested, totalPhotos: photos.size, complete };
}

function renderAiReviewProgress(data) {
  const counts = aiReviewCounts(data);
  const { scored, reviewPending, notRequested, totalPhotos } = counts;
  const requested = totalPhotos - notRequested;
  const photoEl = $("ai-photo-progress");
  if (photoEl) {
    photoEl.textContent = `评分进度：目标 ${requested} 张 · 已完成评分 ${scored} 张 · 待人工复核 ${reviewPending} 张 · 未送评 ${notRequested} 张（全部 ${totalPhotos} 张）`;
  }
  const groupEl = $("ai-group-progress");
  if (groupEl) {
    const action = data.mode === "rate" ? "写星" : data.mode === "move" ? "移动" : "复制";
    groupEl.textContent = `组内确认：待确认 ${counts.pendingConfirm} 组 · 已选重选 ${counts.flagged} 组 · 待擂台处理 ${counts.pendingArena} 组 · 待${action} ${counts.pendingApply} 组（${counts.pendingApplyPhotos} 张） · 已${action} ${counts.applied} 组（${counts.appliedPhotos} 张）`;
  }
  if (document.body?.dataset?.view === "ai-review") {
    setStatus(counts.complete ? "任务完成 · 已执行全部决定"
      : counts.pendingConfirm === 0 ? `评级已确认 · 待${data.mode === "rate" ? "写星" : "归档"}`
      : "分析结果已保存 · 等待你确认", counts.complete ? "done" : "waiting");
  }
}

function updateAiReviewActions() {
  globalThis.OperationCheck?.sync();
  const main = $("btn-ai-accept");
  const apply = $("btn-ai-apply");
  updateSupplementActions();
  const isRate = aiReviewMode === "rate";
  const counts = aiReviewCounts();
  const { pendingArena: p, flagged: n, pendingApply: a,
    reviewPending, soloPending, writableGroups, skippedGroups, complete } = counts;
  if (main) {
    main.textContent = complete ? "已接受可用建议" : "接受 AI 建议";
    // 保持可点击：无可接受建议时给出明确反馈，而不是按钮死掉。
    main.disabled = false;
    main.title = complete
      ? "查看已完成结果"
      : writableGroups > 0
        ? "只保存有效 AI 建议的人工确认，不写星级、不搬动或复制原片；失败或不明确项保持待复核"
        : "当前没有可批量接受的有效 AI 建议；评分失败或不明确项目需人工处理";
  }
  if (apply) {
    apply.textContent = "写入／归档…";
    apply.disabled = !a || counts.pendingConfirm > 0 || n > 0 || skippedGroups > 0;
    const applyHint = counts.pendingConfirm > 0 || n > 0
      ? "全部照片确认后可写入；请先接受 AI 建议或完成所选组的人工裁决"
      : a > 0 && !skippedGroups
        ? "全部照片已确认，可执行写入"
        : skippedGroups > 0
          ? "当前已确认组均被安全预检拦截；请查看待复核照片和风险原因"
          : "当前没有待写入结果";
    apply.title = applyHint;
    const applyHintEl = $("ai-accept-hint");
    if (applyHintEl) applyHintEl.dataset.applyHint = applyHint;
    const visibleHint = $("ai-apply-hint");
    if (visibleHint) visibleHint.textContent = applyHint;
  }
  const arena = $("btn-ai-arena");
  if (arena) {
    arena.hidden = n === 0;
    arena.textContent = n > 0 ? `所选进入擂台 (${n})` : "所选进入擂台";
    arena.disabled = aiArenaOpening || (n === 0 && p === 0);
    arena.title = "所选重复组进入擂台；评分异常独照逐张确认保留或淘汰";
    arena.setAttribute("aria-label", arena.textContent);
  }
  const resume = $("review-arena-continue");
  if (resume) {
    resume.hidden = !p;
    resume.disabled = aiArenaOpening || aiAcceptBusy || !!globalThis.ArchiveOperation?.blocked(aiReviewData?.job_id);
  }
  const arenaAll = $("btn-ai-arena-all");
  if (arenaAll) {
    const count = (aiReviewData?.groups || []).filter(group => group.is_multi && aiGroupCanRedo(group)).length;
    arenaAll.textContent = "全部进入擂台…";
    arenaAll.disabled = aiArenaOpening || aiAcceptBusy || !aiReviewData?.groups?.length || !!globalThis.ArchiveOperation?.blocked(aiReviewData?.job_id);
    arenaAll.title = count ? "当前任务所有可重选相似组，不受照片筛选影响" : "查看没有可重选组的原因";
  }
  const summary = $("ai-action-summary");
  if (summary) {
    summary.textContent = `已接受 ${Math.max(0, counts.totalPhotos - counts.reviewPending - counts.pendingConfirm)} 张 · 待${isRate ? "打星" : aiReviewMode === "move" ? "移动" : "复制"} ${counts.pendingApplyPhotos} 张 · 已完成 ${counts.appliedPhotos} 张`;
  }
  $("btn-ai-accept-all")?.classList.add("hidden");
  if (aiAcceptBusy || globalThis.ArchiveOperation?.blocked(aiReviewData?.job_id)) {
    if (main) main.disabled = true;
    if (apply) apply.disabled = true;
    if (arena) arena.disabled = true;
  }
  if (["2.0","2.1","2.2","2.3"].includes(aiReviewData?.edition)) updateScoreActionsV2();
  else {
    const action = isRate ? "写星" : aiReviewMode === "move" ? "移动" : "复制";
    for (const [id, value, caption] of [
      ["ai-groups", aiReviewData?.groups?.length || 0, "照片组数"], ["ai-total", counts.totalPhotos, "照片总数"],
      ["ai-keep", counts.scored, "已评级"], ["ai-drop", counts.pendingApplyPhotos, `待${action}`],
      ["ai-xiu", counts.appliedPhotos, `已${action}`],
    ]) {
      const node = $(id);
      if (node) {
        node.textContent = value ?? 0;
        if (node.nextElementSibling) node.nextElementSibling.textContent = caption;
      }
    }
  }
  if (typeof mountWhenVisible === "function") {
    for (const id of ["btn-ai-rating-undo", "btn-ai-arena", "review-arena-continue",
      "btn-ai-rerate-cancel", "review-rerate-banner", "ai-accept-operation"]) {
      mountWhenVisible($(id));
    }
  }
}

async function enterAiReview(s, prepared) {
  const viewEpoch = photoViewEpoch;
  const generation = globalThis.TaskSwitch?.generation();
  const taskId = s?.job_id || globalThis.TaskSwitch?.owner();
  const suffix = taskId ? `?job_id=${encodeURIComponent(taskId)}` : "";
  const session = s || (await fetchJSON(`/api/status${suffix}`).catch(() => null));
  if (viewEpoch !== photoViewEpoch || generation !== globalThis.TaskSwitch?.generation()) return;
  lastSession = session;
  currentMode = lastSession ? (lastSession.mode || "copy") : "copy";
  let data;
  try {
    data = prepared || await fetchJSON(`/api/ai_review${suffix}`);
  } catch (e) {
    toast("加载 AI 复核失败：" + e.message);
    return;
  }
  if (viewEpoch !== photoViewEpoch || generation !== globalThis.TaskSwitch?.generation()) return;
  if (!data || !data.ready) { if (s?.tycoon_ai) { showView("tasks"); toast("评级结果暂不可用，请重新打开任务。"); } else await enterArena(s); return; }
  if (aiReviewData?.job_id !== data.job_id) {
    if ($("ai-rating-policy")) $("ai-rating-policy").value = data.selection_config?.rating_policy || "preserve_manual";
    aiRedoSet.clear();
  }
  aiReviewData = data;
  aiReviewMode = data.mode || "copy";
  aiRerateTask = null;
  if (aiReratePollTimer) { clearInterval(aiReratePollTimer); aiReratePollTimer = null; }
  if (data.job_id && !data.job_id.startsWith("project:") && !prepared) {
    try {
      const task = await fetchJSON(`/api/ai_review/rerate?job_id=${encodeURIComponent(data.job_id)}`);
      if (viewEpoch !== photoViewEpoch || generation !== globalThis.TaskSwitch?.generation()) return;
      aiRerateTask = task.task;
      if (["pending", "running", "paused"].includes(aiRerateTask.status)) pollAiRerate(data.job_id);
    } catch { /* 旧任务没有重评分状态时按空闲处理 */ }
  }
  if (viewEpoch !== photoViewEpoch || generation !== globalThis.TaskSwitch?.generation()) return;
  $("live-review").hidden = true;
  $("live-review-grid").replaceChildren();
  $("review-main").hidden = false;
  renderAiReview(data);   // renderAiReview 末尾会调用 updateAiReviewActions
  $("ai-accept-hint").textContent = aiReviewMode === "rate"
    ? "接受有效 AI 建议。需要人工裁决时，先选择要处理的相似组或独照。全部确认后再写入星级。"
    : "接受有效 AI 建议。需要人工裁决时，先选择要处理的相似组或独照。全部确认后再归档。";
  if (["2.0","2.1","2.2","2.3"].includes(data.edition)) $("ai-accept-hint").textContent = "勾选仅保护原星级，不用于选择擂台照片。接受结果只保存决定；执行写星或归档后才处理文件。";
  showView("ai-review");
  globalThis.RatingWriteSource?.sync();
  const { pendingArena: pCnt, pendingConfirm, complete } = aiReviewCounts();
  setStatus(complete ? "任务完成 · 已执行全部决定" : pCnt > 0 ? `擂台进行中 · 还剩 ${pCnt} 组待你裁决` : pendingConfirm === 0 ? `评级已确认 · 待${data.mode === "rate" ? "写星" : "归档"}` : data.content_pending
    ? `有 ${data.content_pending} 张因内容审核需要人工处理` : "分析结果已保存 · 等待你确认", complete ? "done" : "waiting");
  if (["2.0","2.1","2.2","2.3"].includes(data.edition) && typeof updateScoreActionsV2 === "function") updateScoreActionsV2();
  try { window.scrollTo({ top: 0, left: 0, behavior: "instant" }); }
  catch { window.scrollTo(0, 0); }
  document.body.scrollTop = 0;
  document.documentElement.scrollTop = 0;
}

// 仅解释展示状态；建议不写入 winner/losers，也不改变确认或归档决定。
function aiReviewPhotoState(g, im) {
  const pending = { kind: "pending", label: "待确认" };
  if (Number.isInteger(im.archive_level) && im.archive_level >= 0 && im.archive_level <= 5) {
    return {kind: im.archive_level > 0 ? "winner" : "loser",
      label: g?.applied ? (im.rating_write?.status === "written" && !im.applied
        ? im.preserve_original ? "已保留原星级" : "已写星" : "已归档") : im.archive_level > 0 ? "已确认保留" : "已确认淘汰"};
  }
  if (g && g.ai_picked === false && !g.finished) {
    return { kind: "pending", label: "待擂台裁决" };
  }
  const decided = g && (g.finished || g.review_status === "confirmed" || g.applied);
  const winner = im.is_winner || !!(g && g.winner === im.path);
  const loser = !!im.is_loser;
  const resolved = decided && (g.ai_picked === false || !!g.review_resolutions?.[im.path]);
  if (resolved && (winner || loser)) {
    return { kind: winner ? "winner" : "loser", label: winner ? "人工保留" : "人工淘汰" };
  }
  if (im.score_accepted) {
    if (im.applied) return { kind: "accepted", label: "已归档" };
    const written = im.rating_write?.status === "written" && im.rating_write.version === im.rating_decision?.version;
    return { kind: "accepted", label: written ? im.preserve_original ? "已保留原星级" : "已写星" : "已接受评级" };
  }
  if (g?.recommendation_status === "grouping_pending" || im.score?.grouping_pending) return {kind:"review", label:"分组待处理"};
  if (im.score?.error_kind === "content_rejected") return {kind:"review", label:"审核拒绝 · 待人工处理"};
  if (im.needs_review || im.score?.review_required || im.score_status === "needs_review") {
    return { kind: "review", label: "待人工复核" };
  }
  if (decided && (winner || loser)) {
    return { kind: winner ? "winner" : "loser", label: winner ? "已确认保留" : "已确认淘汰" };
  }
  if (im.score_status === "not_requested") {
    return { kind: "pending", label: "未送评" };
  }
  if (ordinalValid(im.score)) return decided ? pending : { kind: "pending", label: "待接受评级" };
  if (im.score?.rubric_version && im.score?.score_status === "scored" &&
      Number.isFinite(im.score.total_score) && im.score.total_score < (im.score.pass_line || 65)) {
    return { kind: "pending", label: "推荐进入擂台" };
  }
  const validScore = (item) => {
    const sc = item?.score;
    if (ordinalValid(sc)) return !item.needs_review;
    return sc && !item.needs_review && !sc.review_required &&
      item.score_status !== "needs_review" && sc.score_status !== "needs_review" &&
      sc.verdict !== "review" && Number.isFinite(sc.total_score) &&
      sc.total_score >= 0 && sc.total_score <= 100 &&
      Number.isInteger(sc.stars) && sc.stars >= 0 && sc.stars <= 4;
  };
  if (!validScore(im)) return { kind: "review", label: "待人工复核" };
  if (!g || decided || g.ai_picked === false) return pending;
  const candidate = g.images.find((item) => item.path === g.ai_suggested_winner);
  if (!validScore(candidate)) return pending;
  if (im.path === candidate.path) return { kind: "suggested-winner", label: "AI 建议保留" };
  if (im.path === g.ai_suggested_runner_up) return { kind: "suggested-winner", label: "AI 建议保留" };
  return pending;
}

function renderAiReview(data, {reusePhotos = false} = {}) {
  const owner = globalThis.TaskSwitch?.owner();
  if (owner && data?.job_id !== owner) return;
  const wrap = $("ai-review-groups");
  const inspector = $("ai-photo-inspector");
  const jobId = String(data.job_id || "");
  const sameJob = wrap.dataset.jobId === jobId;
  const previousPath = sameJob ? inspector.dataset.path : "";
  const strip = $("review-photo-strip");
  const stripOffset = sameJob ? strip.scrollLeft : 0;
  const focus = document.activeElement;
  const focusedCard = focus?.closest(".ai-full-cell");
  const focusedProtection = focus?.matches(".ai-photo-checkbox");
  const previousCells = new Map(reusePhotos && sameJob ? Array.from(wrap.querySelectorAll(".ai-full-cell"), cell => [cell.dataset.path, cell]) : []);
  aiReviewData = data;
  aiReviewMode = data.mode || "copy";
  if (!sameJob) {
    aiResultFilter = "all";
    strip.hidden = true;
    $("detail").hidden = false;
  }
  wrap.dataset.jobId = jobId;
  const task = lastJobs.find(job => job.job_id === data.job_id);
  const first = data.photo_items?.[0] || data.groups[0]?.images[0];
  const taskName = (task?.folder && basename(task.folder)) || (first?.path && basename(first.path.replace(/[/\\][^/\\]+$/, ""))) || "当前任务";
  const partLabels = ["", "第一部分", "第二部分", "第三部分", "第四部分", "第五部分", "第六部分", "第七部分", "第八部分", "第九部分", "第十部分"];
  const partName = data.merged ? "合并任务" : task?.part_index ? partLabels[task.part_index] || "第 " + task.part_index + " 部分" : "";
  $("ai-review-task-name").textContent = taskName;
  $("ai-review-part-name").textContent = partName;
  $("ai-review-part-separator").hidden = !partName;
  $("ai-review-title").textContent = partName ? taskName + " · " + partName : taskName;

  const location = archiveLocation(data);
  $("ai-archive-location").hidden = data.mode === "rate";
  $("ai-archive-destination").textContent = location.path || "本任务尚未记录归档目标目录";
  $("ai-archive-destination").title = location.path;
  $("ai-archive-rules").textContent = location.rules;
  $("ai-archive-path-copy").disabled = !location.path;

  aiReviewCounts(data);
  const groupByPath = new Map(data.groups.flatMap(group => group.images.map(photo => [photo.path, group])));
  const allPhotos = orderedAiReviewPhotos(data.photo_items?.length ? data.photo_items : data.groups.flatMap(group => group.images));
  const visible = aiResultFilter === "all" ? allPhotos : orderedAiReviewPhotos(filteredScorePhotosV2(data));
  const photoByPath = new Map(visible.map(photo => [photo.path, photo]));
  const renderedCards = new Map();
  let visibleInGridOrder;
  let selectedPath;
  function select(path) {
    const photo = photoByPath.get(path);
    if (!photo) return;
    renderedCards.get(selectedPath)?.querySelector(".v4-photo-select")?.setAttribute("aria-current", "false");
    renderedCards.get(path)?.querySelector(".v4-photo-select")?.setAttribute("aria-current", "true");
    selectedPath = path;
    for (const mini of strip.children) mini.setAttribute("aria-current", String(mini.dataset.path === path));
    const menuItem = $("review-score-menu");
    menuItem.disabled = false;
    menuItem.dataset.uiArg = reviewPhotoArg(photo);
    renderAiPhotoInspector(photo, groupByPath.get(path), visibleInGridOrder);
  }
  function groupSection(group, photos) {
    const section = document.createElement("section");
    const name = group ? "组 " + (Number(group.index) + 1) : "独照";
    section.className = "grp";
    section.dataset.ui = "group-box";
    section.setAttribute("aria-label", name);
    let summary = photos.length + " 张 · 独照直接送评";
    let extra = "", actions = "";
    if (group) {
      section.dataset.groupIndex = String(group.index);
      const count = group.images.length;
      summary = count + " 张" + (photos.length < count ? " · 当前筛选显示 " + photos.length + " 张" : "");
      const marked = aiRedoSet.has(group.index);
      section.classList.toggle("marked", marked);
      if (group.finished && group.ai_picked === false) extra += '<span class="pill ok">擂台已决出</span>';
      if (marked) extra += '<span class="pill warn">已标记人工重选</span>';
      const written = group.applied || group.has_move_log || group.images.some(photo => photo.applied || ratingWriteCompleted(photo));
      if (written) actions = '<span class="small muted">含已写入照片，不能重选</span>';
      else if (group.images.some(photo => photo.rating_decision?.preserve_original_override === true)) {
        actions = '<span class="small muted">组内有照片明确保留原星级</span>';
      }
      else if (aiGroupCanRedo(group)) actions = '<button type="button" class="btn sm ai-redo" data-ui-act="redo-group" data-ui-arg="' +
        (Number(group.index) + 1) + '" data-index="' + group.index + '">' + (marked ? "取消人工重选" : "加入擂台重选") + '</button>';
    }
    section.innerHTML = '<div class="grp-h"><b data-ui="group-title">' + name + '</b><span class="muted">' + summary + '</span>' + extra + '<div class="row">' + actions + '</div></div><div class="grid"></div>';
    const grid = section.lastElementChild;
    for (const photo of photos) {
      appendReviewCard(grid, photo, group || groupByPath.get(photo.path), previousCells, renderedCards, select,
        () => visibleInGridOrder);
    }
    return section;
  }

  wrap.replaceChildren();
  for (const group of data.groups.filter(item => item.is_multi)) {
    const photos = orderedAiReviewPhotos(group.images.map(photo => photoByPath.get(photo.path)).filter(Boolean));
    if (photos.length) wrap.appendChild(groupSection(group, photos));
  }
  const singles = visible.filter(photo => !renderedCards.has(photo.path));
  if (singles.length) wrap.appendChild(groupSection(null, singles));
  visibleInGridOrder = Array.from(renderedCards.values(), card => card._reviewPhoto);
  if (!visible.length) {
    wrap.innerHTML = '<div class="empty"><h2>这个筛选下没有照片</h2><p>换个筛选，或回到「全部」。</p><button type="button" class="btn" data-ui-act="rv-filter" data-ui-arg="all">显示全部</button></div>';
    wrap.querySelector("button").onclick = () => $("ai-result-filters").querySelector('[data-filter="all"]').click();
  }

  $("review-fold-summary").setAttribute("aria-pressed", String(!strip.hidden));
  strip.replaceChildren();
  if (!strip.hidden) {
    allPhotos.forEach((photo, index) => {
      const name = photo.name || basename(photo.path);
      const mini = document.createElement("button");
      mini.type = "button";
      mini.dataset.path = photo.path;
      mini.dataset.uiAct = "rv-sel";
      mini.dataset.uiArg = reviewPhotoArg(photo);
      mini.dataset.tip = "定位到这张照片";
      mini.setAttribute("aria-label", "第 " + (index + 1) + " 张 " + name);
      mini.innerHTML = '<span class="review-strip-picture"><img class="art" data-ui="photo-img" alt="" loading="lazy" data-review-src="' +
        escapeHtml(imgUrl(photo.path, 160)) + '"></span><span class="ix num">' + (index + 1) + '</span>';
      mini.onclick = () => {
        if (!photoByPath.has(photo.path)) {
          aiResultFilter = "all";
          inspector.dataset.path = photo.path;
          renderAiReview(data, {reusePhotos:true});
          const target = Array.from(strip.children).find(node => node.dataset.path === photo.path);
          target?.focus({preventScroll:true});
        } else select(photo.path);
        Array.from(wrap.querySelectorAll(".ai-full-cell")).find(node => node.dataset.path === photo.path)?.scrollIntoView({block:"nearest"});
      };
      strip.appendChild(mini);
    });
    strip.scrollLeft = stripOffset;
  }

  const firstPath = photoByPath.has(previousPath) ? previousPath : renderedCards.keys().next().value;
  if (firstPath) select(firstPath);
  else {
    $("review-score-menu").disabled = true;
    delete $("review-score-menu").dataset.uiArg;
    renderAiPhotoInspector(null);
  }

  for (const tab of $("ai-result-filters").querySelectorAll("[data-filter]")) {
    const active = tab.dataset.filter === aiResultFilter;
    tab.setAttribute("aria-selected", String(active));
    tab.tabIndex = active ? 0 : -1;
    tab.querySelector(".count").textContent = allPhotos.filter(photo => matchesReviewFilter(photo, tab.dataset.filter)).length;
  }
  updateAiPhotoInspectorVisibility();
  updateReviewSegments(allPhotos, groupByPath);
  if (focusedCard && sameJob && document.activeElement === document.body) {
    renderedCards.get(focusedCard.dataset.path)?.querySelector(focusedProtection ? ".ai-photo-checkbox" : ".v4-photo-select")?.focus({preventScroll:true});
  }
  renderAiReviewProgress(data);
  globalThis.ReviewImages?.mount(wrap, jobId);
  if (!strip.hidden) globalThis.ReviewImages?.mount(strip, jobId);
  globalThis.AcceptOperation?.sync();
  globalThis.ArchiveOperation?.sync();
  updateAiReviewActions();
}

function updateReviewSegments(photos, groupByPath) {
  const counts = [0, 0, 0, 0];
  for (const photo of photos) {
    const status = reviewPhotoDisplay(photo, groupByPath.get(photo.path));
    if (["fail", "member", "locked"].includes(status.kind) || status.label === "待人工复核") counts[3]++;
    else if (status.kind === "written") counts[0]++;
    else if (status.kind === "accepted") counts[1]++;
    else counts[2]++;
  }
  const labels = ["已写入", "已接受", "待接受", "未送评 / 保护 / 失败"];
  const colors = ["--ok", "--info", "--line-strong", "--surface-2"];
  $("review-progress").innerHTML = '<div class="split-bar" data-ui="split-bar" role="img" aria-label="' +
    labels.map((label, i) => label + " " + counts[i]).join("，") + '">' +
    counts.map((n, i) => '<i style="flex:' + n + (i < 3 ? ';background:var(' + colors[i] + ')' : '') + '"></i>').join("") +
    '</div><div class="legend num" data-ui="legend">' + labels.map((label, i) => '<span><i style="background:var(' +
    colors[i] + ')' + (i === 3 ? ";outline:1px solid var(--line-strong)" : "") + '"></i>' + label + " " + counts[i] + "</span>").join("") + "</div>";
}

function reviewPhotoArg(photo) {
  return String(photo.name || basename(photo.path)).match(/(\d+)(?=\.[^./]+$)/)?.[1] || String(photo.index ?? "");
}
function orderedAiReviewPhotos(items) {
  const hasIndex = item => Number.isInteger(item.index) && item.index >= 0;
  return items.filter(item => item.path).sort((a, b) =>
    (hasIndex(a) ? a.index : Infinity) - (hasIndex(b) ? b.index : Infinity));
}

function aiReviewRole(group, path) {
  if (!group?.is_multi) return "";
  return group.ai_suggested_winner === path ? "首选" : group.ai_suggested_runner_up === path ? "次选" : "";
}

function aiReviewStars(im, group, config = aiReviewData?.selection_config) {
  const manualWinner = group?.finished && group.ai_picked === false && im.path === group.winner;
  const manualStars = manualWinner
    ? group.winner_stars ?? (["345", "main_alt"].includes(config?.star_mapping) ? 5 : 3)
    : null;
  const proposed = im.score_status === "not_requested" ? null : im.stars ?? im.score?.stars;
  const stars = im.archive_level === 0 ? 0 : im.effective_stars ?? manualStars ?? proposed;
  return Number.isInteger(stars) && stars >= 0 && stars <= 5 ? stars : null;
}

function updateAiPhotoInspectorVisibility() {
  const detail = $("detail");
  const toggle = $("btn-ai-detail-toggle");
  if (!detail || !toggle) return;
  $("review-layout").classList.toggle("nodetail", detail.hidden);
  toggle.setAttribute("aria-pressed", String(!detail.hidden));
  toggle.setAttribute("aria-label", detail.hidden ? "展开详情" : "收起详情");
}

$("btn-ai-detail-toggle")?.addEventListener("click", () => {
  const detail = $("detail");
  detail.hidden = !detail.hidden;
  updateAiPhotoInspectorVisibility();
});
$("review-fold-summary")?.addEventListener("click", () => {
  if (!aiReviewData) return;
  const strip = $("review-photo-strip");
  strip.hidden = !strip.hidden;
  renderAiReview(aiReviewData, {reusePhotos:true});
});
$("review-thumbnail-size")?.addEventListener("input", event => {
  $("rv-grid").style.setProperty("--thumb", event.currentTarget.valueAsNumber + "px");
});
for (const id of ["btn-ai-back-tasks", "ai-review-task-name"]) {
  $(id)?.addEventListener("click", event => { event.preventDefault(); openTaskPanel(); });
}
$("review-score-menu")?.addEventListener("click", () => openReviewScoreDetail());

function reviewOrdinalLevel(score) {
  const prediction = score?.ordinal_result?.prediction;
  if (!Number.isInteger(prediction)) return "";
  const levels = ["five_grade", "four_gates"].includes(score.experiment_id)
    ? ["差", "普通记录", "合格好看", "优秀", "精品"] : ["低", "中", "高"];
  return levels[prediction] ? levels[prediction] + "档" : "";
}

function renderAiPhotoInspector(photo, group, allPhotos) {
  const inspector = $("ai-photo-inspector");
  const previous = inspector.dataset.path === photo?.path;
  const open = previous ? [...inspector.querySelectorAll("details")].filter(item => item.open).map(item => item.dataset.section) : [];
  const detail = $("detail");
  const scroll = previous ? detail.scrollTop : 0;
  if (!photo) {
    inspector.innerHTML = '<p class="muted">选中一张照片查看详情。</p>';
    delete inspector.dataset.path;
    return;
  }
  inspector.dataset.path = photo.path;
  const {kind, label} = reviewPhotoDisplay(photo, group);
  const name = photo.name || basename(photo.path);
  const role = aiReviewRole(group, photo.path);
  const stars = reviewPhotoStars(photo, group);
  const score = photo.score;
  const m = photo.metadata || {};
  const parameter = [m.focal_length, m.aperture, m.shutter, m.iso && (/^ISO/i.test(String(m.iso)) ? m.iso : "ISO " + m.iso)].filter(Boolean).join(" · ");
  const fileRows = [["尺寸", m.width && m.height ? m.width + " × " + m.height : null],
    ["大小", Number.isFinite(m.file_size) ? fmtBytes(m.file_size) : null],
    ["拍摄时间", m.datetime?.replace("T", " ")], ["配对", m.pairing || m.paired_with]];
  const mappedStars = Number.isInteger(score?.stars) ? score.stars : stars;
  const level = reviewOrdinalLevel(score);
  const starLine = stars !== null && kind !== "fail" ? '<div><div class="sec-t" data-ui="section-title">AI 建议</div><div class="row"><span class="stars" data-ui="stars" aria-label="' +
    stars + ' 星">' + "★".repeat(stars) + '<span class="off">' + "★".repeat(5 - stars) + '</span></span><span class="small muted">' +
    escapeHtml([level, role || (!group?.is_multi ? "独照" : "")].filter(Boolean).join(" · ") +
      (mappedStars === null ? "" : " → " + mappedStars + " 星")) + '</span></div>' +
    (photo.preserve_original && originalStars(photo) !== null ? '<p class="note">原片已有 ' + originalStars(photo) + ' 星，写入时不会覆盖。</p>' : "") + '</div>' : "";
  const locked = photo.rating_protection_locked || photo.applied || ratingWriteCompleted(photo);
  const canProtect = stars !== null || originalStars(photo) !== null || photo.preserve_original;
  const controls = (canProtect ? '<label class="check" data-tip="勾选后不打星、不设为备用、不送入擂台"><input type="checkbox" class="ai-photo-checkbox" data-ui-change="keep-orig" data-ui-arg="' +
    escapeHtml(reviewPhotoArg(photo)) + '">保留原星级</label>' : "") +
    (group?.is_multi ? '<button type="button" class="btn sm" data-inspector-action="group" data-ui-act="rv-group" data-ui-arg="' +
      (Number(group.index) + 1) + '" data-tip="定位到同组照片">查看同组</button>' :
      aiSoloRedoState(group) !== "hidden" ? '<button type="button" class="btn sm ai-redo" data-index="' + group.index + '" data-ui-act="redo-solo" data-ui-arg="' + escapeHtml(reviewPhotoArg(photo)) +
      '" data-tip="' + (aiRedoSet.has(group.index) ? "取消人工确认标记" : "标记这张独照由你确认保留或淘汰；不会立即写文件") + '">' +
      (aiRedoSet.has(group.index) ? "取消人工重选" : "人工确认独照") + '</button>' : "");
  const reason = scoreReason(score) || photo.loser_reason;
  const english = score?.experiment_id === "bilingual_reason" && score.ordinal_result && (score.reason || score.ordinal_result.reason);
  inspector.innerHTML = '<div class="review-hero"><button type="button" class="hero" data-ui-act="lb-open" data-ui-arg="' +
    escapeHtml(reviewPhotoArg(photo)) + '" aria-label="查看大图" data-tip="查看大图；←/→ 切换，Esc 关闭"><img class="art" data-ui="photo-img" alt="" data-review-src="' + escapeHtml(imgUrl(photo.path, 768)) + '"></button></div>' +
    '<div><h2 data-ui="detail-title" title="' + escapeHtml(photo.path) + '">' + escapeHtml(name) + '</h2><div class="row small muted review-detail-state">' +
    (group?.is_multi ? '组 ' + (Number(group.index) + 1) + ' · ' + (role || "组员") : "独照") + '<span class="st ' + kind + '">' + escapeHtml(label) + '</span></div></div>' +
    (kind === "fail" ? '<div class="banner danger"><span>' +
      (score?.error_kind === "timeout" ? "评级请求失败（超时）。这张没有得到评分，不代表评级低。" : "评级请求失败。这张没有得到评分，不代表评级低。") + '</span><div class="row"><button type="button" class="btn sm" data-ui-act="rerate" data-inspector-action="rerate" data-tip="补发这张的评分请求，可能计费">补评</button></div></div>' : "") +
    (kind === "member" && photo.score_status === "not_requested" ? '<p class="note">普通组员不单独送评。组内的首选和次选代表这一组参与评级。</p>' : "") +
    starLine + '<div class="row">' + controls + '</div>' +
    '<div><div class="sec-t" data-ui="section-title">AI 理由</div><p class="reason" data-ui="reason">' + escapeHtml(reason || "没有评分记录。") + '</p>' +
    (english ? '<details class="disc" data-section="english"><summary class="small" data-tip="双语评级才提供英文原文">英文原文</summary><p class="small muted">' + escapeHtml(english) + '</p></details>' : "") +
    '<div class="row review-detail-action"><button type="button" class="btn sm quiet" data-ui-act="score-detail" data-ui-arg="' + escapeHtml(reviewPhotoArg(photo)) +
    '" data-inspector-action="score" data-tip="查看原始观察、证据及计分记录；不会再次上传照片">评分明细</button></div></div>' +
    '<div><div class="sec-t" data-ui="section-title">拍摄参数</div><p class="small num">' + escapeHtml(parameter || "未记录") + '</p></div>' +
    '<details class="disc" data-section="file"><summary class="small" data-tip="尺寸、大小、拍摄时间">文件信息</summary><dl class="kv">' +
    fileRows.map(([title, value]) => '<dt>' + title + '</dt><dd>' + escapeHtml(String(value || "未记录")) + '</dd>').join("") +
    '</dl></details><div class="keys"><span><kbd class="kbd" data-ui="kbd">←</kbd> <kbd class="kbd" data-ui="kbd">→</kbd> 切换</span><span><kbd class="kbd" data-ui="kbd">Enter</kbd> 大图</span><span><kbd class="kbd" data-ui="kbd">?</kbd> 全部快捷键</span></div>';
  inspector.querySelector(".hero").onclick = () => openLightbox({path:photo.path, name, items:allPhotos});
  inspector.querySelector('[data-inspector-action="score"]').onclick = () => openReviewScoreDetail(photo);
  inspector.querySelector('[data-inspector-action="rerate"]')?.addEventListener("click", event => startAiReviewRerate(event.currentTarget, photo));
  inspector.querySelector('[data-inspector-action="group"]')?.addEventListener("click", () => {
    $("ai-review-groups").querySelector('[data-group-index="' + group.index + '"]')?.scrollIntoView({block:"start"});
  });
  const protection = inspector.querySelector(".ai-photo-checkbox");
  if (protection) {
    protection.checked = !!photo.preserve_original;
    protection.dataset.locked = String(!!locked);
    const knownId = photoIdKnown(photo);
    const canLocate = photo.rating_protection_can_locate === true;
    protection.dataset.identityKnown = String(knownId);
    protection.dataset.canLocate = String(canLocate);
    protection.disabled = !!locked || aiAcceptBusy || (!knownId && !canLocate);
    if (canLocate && !locked) protection.title = "勾选时核对这张照片及配对文件的原星级";
    protection.onchange = async () => {
      if (protection.disabled || aiAcceptBusy) {
        protection.checked = !!photo.preserve_original;
        return;
      }
      const preserve = protection.checked;
      const result = await scoreActionV2("/api/ai_review/ratings/protection", {
        ...(knownId ? {photo_id: photo.photo_id} : {photo_path: photo.path}), preserve_original: preserve,
      }, "正在保存原星级保护…");
      if (!result) protection.checked = !!photo.preserve_original;
      else toast(preserve ? "已保护原星级：不打星、不设为备用、不送入擂台。" : "已取消保护，后续按确认的评级写入。");
      if (document.activeElement === document.body && inspector.dataset.path === photo.path) {
        inspector.querySelector(".ai-photo-checkbox")?.focus({preventScroll:true});
      }
    };
  }
  for (const item of inspector.querySelectorAll("details")) item.open = open.includes(item.dataset.section);
  detail.scrollTop = scroll;
  globalThis.ReviewImages?.mount(inspector, aiReviewData.job_id);
}

function openReviewScoreDetail(photo = aiReviewData?.photo_items?.find(item => item.path === $("ai-photo-inspector").dataset.path)) {
  if (!photo) return;
  const name = photo.name || basename(photo.path);
  if (photo.score_status === "not_requested" || photo.score_status === "failed" || !photo.score) {
    return openGlobalDialog("评分明细 · " + name, "没有评分记录。", {ok:"关闭"});
  }
  const group = aiReviewData.groups.find(item => item.index === photo.group_index);
  const score = photo.score;
  const config = aiReviewData.selection_config || {};
  const method = score.experiment_id || config.experiment_id;
  return openScoreDetail(score, name, {
    level:[reviewOrdinalLevel(score), aiReviewRole(group, photo.path)].filter(Boolean).join(" · "),
    stars:Number.isInteger(score.stars) ? score.stars : reviewPhotoStars(photo, group),
    method:({baseline:"标准三档", bilingual_reason:"标准三档 · 中文理由", five_grade:"五档评级",
      four_gates:"四门槛评级", dimensions:"逐维评分"})[method] || genreLabel(score) || score.scoring_protocol || "未记录",
    mapping:({"123":"1–2–3", "345":"3–4–5", main_alt:"首选／次选分星"})[score.star_mapping || config.star_mapping],
    // 标准三档不产生逐维记录；只在确实没有逐维记录时说明，不展示示例
    threeGrade:["baseline", "bilingual_reason"].includes(method),
  });
}

function reviewPhotoStars(photo, group) {
  if (photo.score_status === "failed" || photo.can_supplement) return null;
  return photo.preserve_original ? originalStars(photo) ?? aiReviewStars(photo, group) : aiReviewStars(photo, group);
}

function reviewPhotoDisplay(photo, group) {
  if (photo.is_loser && photo.rating_source === "manual") return {kind:"member", label:"人工淘汰 · 待写入"};
  if (photo.score_status === "failed" || photo.can_supplement) return {kind:"fail", label:"评级失败 · 可补评"};
  if (group?.is_multi && photo.score_status === "not_requested") return {kind:"member", label:"组员 · 未送评"};
  if (photo.preserve_original) {
    const original = originalStars(photo);
    return {kind:"locked", label:original === null ? "保留原星级 · 待核对" : "保留原星级 " + original + " 星"};
  }
  if (photo.applied || ratingWriteCompleted(photo)) return {kind:"written", label:"已写入"};
  if (photo.score_accepted) return {kind:"accepted", label:photo.rating_source === "manual" || photo.rating_source === "arena"
    ? "人工确认 · 待写入" : "已接受 · 待写入"};
  if (photo.needs_review) return {kind:"", label:"待人工复核"};
  return {kind:"", label:"AI 建议"};
}

function appendReviewCard(grid, photo, group, previousCells, renderedCards, select, visiblePhotos) {
  const previous = previousCells.get(photo.path);
  const reuse = previous?._reviewPhoto?.score?.evaluation_id === photo.score?.evaluation_id
    && previous?._reviewPhoto?.url === photo.url && !!previous;
  const cell = reuse ? previous : document.createElement("div");
  const {kind, label} = reviewPhotoDisplay(photo, group);
  const role = aiReviewRole(group, photo.path);
  const stars = reviewPhotoStars(photo, group);
  const title = photo.name || basename(photo.path);
  cell.className = "ai-full-cell";
  cell.dataset.path = photo.path;
  cell._reviewPhoto = photo;
  if (!reuse) {
    cell.innerHTML = '<button type="button" class="ph ai-photo v4-photo-select" data-ui="photo-card" data-ui-act="rv-sel" aria-current="false" data-tip="单击选中并在详情里查看；双击或按 Enter 看大图">' +
      '<span class="img"><img class="art" data-ui="photo-img" alt="" loading="lazy" data-review-src="' + escapeHtml(photo.url || imgUrl(photo.path, 512)) + '"></span>' +
      '<span class="tl"></span><span class="tr"></span><span class="meta" data-ui="caption"><span class="fn"></span><span class="st" data-ui="photo-status"></span></span></button>';
  }
  const button = cell.firstElementChild;
  button.dataset.uiArg = reviewPhotoArg(photo);
  button.setAttribute("aria-label", [title, role + (stars === null ? "" : stars + " 星"), label].filter(Boolean).join("，"));
  button.setAttribute("aria-current", "false");
  button.onclick = () => select(photo.path);
  const open = () => openLightbox({path:photo.path,name:title,items:visiblePhotos()});
  button.ondblclick = open;
  button.onkeydown = event => {
    if (event.key !== "Enter" || event.repeat || event.defaultPrevented || reviewKeyboardBlocked()) return;
    event.preventDefault();
    select(photo.path);
    open();
  };
  button.querySelector(".fn").textContent = title;
  button.querySelector(".tl").innerHTML = role ? '<span class="badge role ' + (role === "次选" ? "second" : "") +
    '" data-ui="role-badge" data-role="' + (role === "次选" ? "second" : "first") + '">' + role + '</span>' : "";
  button.querySelector(".tr").innerHTML = stars > 0 ? '<span class="badge star" data-ui="star-badge">★ ' + stars + '</span>' : "";
  const state = button.querySelector(".st");
  state.className = "st " + kind;
  state.textContent = photo.is_backup ? label + " · 备用" : label;
  renderedCards.set(photo.path, cell);
  grid.appendChild(cell);
}
function pollAiRerate(jobId) {
  if (jobId?.startsWith("project:")) {
    if (aiReratePollTimer) clearInterval(aiReratePollTimer);
    aiReratePollTimer = null;
    aiRerateTask = null;
    return;
  }
  if (!jobId || aiReratePollTimer) return;
  const generation = globalThis.TaskSwitch?.generation();
  const current = () => aiReviewData?.job_id === jobId && generation === globalThis.TaskSwitch?.generation();
  const poll = async () => {
    if (!current()) {
      clearInterval(aiReratePollTimer);
      aiReratePollTimer = null;
      return;
    }
    try {
      const payload = await fetchJSON(`/api/ai_review/rerate?job_id=${encodeURIComponent(jobId)}`);
      if (!current()) return;
      aiRerateTask = payload.task;
      const status = $("ai-rerate-status");
      const dimension = aiRerateTask.dimension_progress;
      if (status) status.textContent = aiRerateTask.status === "running"
        ? `补评 ${aiRerateTask.done}/${aiRerateTask.total}${dimension ? ` · ${dimension.phase === "review" ? "复核" : "分析"} ${dimension.completed}/12 维` : ""}`
        : aiRerateTask.status === "paused" ? "进度已保存，等待处理 API 提示"
        : aiRerateTask.status === "error" ? `补评失败：${aiRerateTask.error || "任务异常"}`
        : aiRerateTask.status === "cancelled" ? "已取消补评，已完成的记录保留。"
        : aiRerateTask.status === "done" ? `补评完成：${Math.max(0, (aiRerateTask.done || 0) - (aiRerateTask.failed?.length || 0))} 张得到评级${aiRerateTask.failed?.length ? `；仍待人工查看 ${aiRerateTask.failed.length} 张` : ""}。` : "";
      updateAiReviewActions();
      if (["done", "error", "cancelled", "idle"].includes(aiRerateTask.status)) {
        clearInterval(aiReratePollTimer);
        aiReratePollTimer = null;
        const latest = await fetchJSON(`/api/ai_review?job_id=${encodeURIComponent(jobId)}`);
        if (current() && latest.job_id === jobId) renderAiReview(latest);
        return;
      }
    } catch (err) {
      if (!current()) return;
      const status = $("ai-rerate-status");
      if (status) status.textContent = `无法读取补评状态：${err.message}`;
    }
  };
  poll();
  aiReratePollTimer = setInterval(poll, 1000);
}

async function startAiReviewRerate(button, photo) {
  const jobId = aiReviewData?.job_id;
  if (!jobId || aiReviewData.merged) return toast("请进入照片所属部分后补评");
  if (photo && (!photo.can_supplement || !photoIdKnown(photo))) return toast("这张照片的评级或身份记录暂不支持单张补评");
  if (startAiReviewRerate.pending || ["pending", "running", "paused"].includes(aiRerateTask?.status)) return;
  const generation = globalThis.TaskSwitch?.generation();
  const current = () => aiReviewData?.job_id === jobId && generation === globalThis.TaskSwitch?.generation();
  const body = {job_id:jobId};
  if (photo) body.selected_photo_ids = [photo.photo_id];
  startAiReviewRerate.pending = true;
  button.disabled = true;
  try {
    const response = await fetchJSON("/api/ai_review/rerate", {method:"POST", body:JSON.stringify(body)});
    if (!current()) return;
    aiRerateTask = response.task;
    const status = $("ai-rerate-status");
    if (status) status.textContent = response.duplicate ? "补评任务已在运行" : `正在补评 ${aiRerateTask.total} 张照片…`;
    updateAiReviewActions();
    pollAiRerate(jobId);
  } catch (err) {
    if (current()) toast("补评失败：" + err.message);
  } finally {
    startAiReviewRerate.pending = false;
    if (current()) updateAiReviewActions();
  }
}
$("btn-ai-rerate")?.addEventListener("click", event => startAiReviewRerate(event.currentTarget));

async function cancelAiReviewRerate() {
  const jobId = aiReviewData?.job_id;
  try {
    const result = await fetchJSON("/api/ai_review/rerate/cancel", {method:"POST", body:JSON.stringify({job_id:jobId})});
    if (aiReviewData?.job_id !== jobId) return;
    aiRerateTask = result.task;
    updateSupplementActions();
  } catch (error) { toast("取消补评失败：" + error.message); }
}
for (const id of ["btn-ai-rerate-cancel", "review-rerate-stop"]) $(id)?.addEventListener("click", cancelAiReviewRerate);

async function acceptAllAi(groupRecommendations = false) {
  if (!groupRecommendations && ["2.0","2.1","2.2","2.3"].includes(aiReviewData?.edition)) return acceptScoresV2();
  if (aiAcceptBusy) return;
  const btn = $("btn-ai-accept");
  const { writableGroups, skippedGroups, pendingArena, complete } = aiReviewCounts();
  if (complete) {
    const status = await fetchJSON("/api/status");
    enterDone(status);
    return;
  }
  if (!writableGroups) {
    updateAiReviewActions();
    const counts = aiReviewCounts();
    let message = aiRedoSet.size
      ? `当前没有可直接接受的有效 AI 建议；已勾选 ${aiRedoSet.size} 项待人工处理，请使用旁边的擂台按钮。`
      : "当前没有可批量接受的有效 AI 建议。";
    if (counts.soloPending > 0) {
      message += ` 有 ${counts.soloPending} 张照片评分失败或待人工处理。`;
    } else if (!aiRedoSet.size && counts.pendingConfirm > 0) {
      message += " 待确认组的 AI 建议均不明确或有评分风险，需人工复核或进擂台重选。";
    } else if (!counts.complete) {
      message += " 其余组已确认或已写入。";
    }
    toast(message, 4800);
    return;
  }
  const proceed = await confirmDialog(
    "一键接受有效 AI 建议",
    `将仅确认 ${writableGroups} 组有效 AI 建议，另有 ${skippedGroups + pendingArena} 组跳过并保留待复核/擂台状态。\n\n此操作只保存人工确认，不写入星级、不移动或复制照片。之后可单独点击“写入星级 / 归档”。继续？`
  );
  if (!proceed || aiAcceptBusy) return;
  aiAcceptBusy = true;
  const jobId = aiReviewData?.job_id;
  const expected = (aiReviewData?.groups || []).filter((g) =>
    !g.finished && !g.applied && aiGroupCanAccept(g) && !aiRedoSet.has(g.index));
  let saved = false;
  async function readSavedReview() {
    let lastError;
    for (let attempt = 0; attempt < 3; attempt++) {
      try {
        const latest = await fetchJSON("/api/ai_review", { cache: "no-store" });
        if (!latest?.ready || (jobId && latest.job_id !== jobId)) {
          const error = new Error("当前任务已切换，请重新打开要处理的任务");
          error.status = 409;
          throw error;
        }
        return latest;
      } catch (error) {
        lastError = error;
        if (error.status || attempt === 2) throw error;
        await sleep(250 * (attempt + 1));
      }
    }
    throw lastError;
  }
  setAiBusy(true, "正在保存有效 AI 建议…");
  if (btn) btn.disabled = true;
  try {
    const r = await fetchJSON("/api/ai_review/accept", {
      method: "POST",
      body: JSON.stringify({ job_id: jobId, exclude_indexes: Array.from(aiRedoSet) }),
    });
    saved = true;
    const latest = r.review || await readSavedReview();
    aiReviewData = latest;
    renderAiReview(latest);
    if (typeof refreshTasks === "function") refreshTasks();
    const accepted = r.accepted || 0;
    const skipped = r.skipped?.length || 0;
    if (accepted > 0) {
      toast(`已接受 ${accepted} 组有效 AI 建议；${skipped} 组跳过。照片尚未写入，可继续复核或单独执行写入。`, 5200);
    } else {
      toast("没有可安全接受的建议；待复核和待擂台项目均未更改", 4500);
    }
  } catch (e) {
    if (saved) {
      toast("AI 建议已保存，页面刷新暂时失败；请重新打开当前任务查看，照片尚未写入。", 6000);
    } else if (e.status) {
      toast("接受建议失败：" + e.message);
    } else {
      // 网络中断不代表 POST 未执行；只读核实，避免盲目重发保存请求。
      try {
        const latest = await readSavedReview();
        aiReviewData = latest;
        renderAiReview(latest);
        const confirmed = jobId ? expected.filter((g) => latest.groups.some((item) =>
          item.index === g.index && item.finished && item.review_status === "confirmed")).length : 0;
        toast(confirmed > 0
          ? `已核实 ${confirmed} 组 AI 建议已保存，页面已同步；照片尚未写入。`
          : "连接中断，已刷新当前状态；尚未核实本次保存，请检查后再操作。", 6000);
      } catch {
        toast("本地服务连接中断，暂时无法核实保存结果；请重新打开当前任务查看，照片尚未写入。", 6000);
      }
    }
  } finally {
    aiAcceptBusy = false;
    setAiBusy(false);
    updateAiReviewActions();
  }
}

async function applyAiDecisions(archive = false, confirmed = false) {
  if (globalThis.ArchiveOperation?.blocked(aiReviewData?.job_id)) return globalThis.ArchiveOperation.show();
  if (aiAcceptBusy || globalThis.TaskSwitch?.blocked()) return;
  const archiveJob = aiReviewData?.job_id, archiveGeneration = globalThis.TaskSwitch?.generation();
  if (!archive && aiReviewData?.edition === "2.3" && aiReviewData.mode !== "rate") archive = true;
  if (!archive && ["2.0","2.1","2.2","2.3"].includes(aiReviewData?.edition)) return writeRatingsV2();
  if (archive && aiReviewData?.pipeline_version) {
    if (aiReviewData.mode === "rate") return writeRatingsV2();
    const action = aiReviewData.mode === "move" ? "移动" : "复制";
    const levels = aiReviewData.selection_config?.archive_layout === "levels_0123";
    const savedDestination = ["selected_root_v1", "task_root_v2"].includes(aiReviewData.archive_layout);
    if (savedDestination && !aiReviewData.archive_root) { toast("本任务缺少归档目标根目录，无法归档"); return; }
    if (!confirmed && !await confirmDialog(`${action}已接受评级的照片`, savedDestination
      ? `将${action}到 ${archiveDescription(aiReviewData)}。未确认的照片保留原位。确定${action}？` : levels
      ? `按已确认评级归入本任务工作目录的「按评分归档/0、1、2、3」：0为人工淘汰，1低、2中、3高。保留原星级不改变归档目录，未确认的照片保留原位。确定${action}？`
      : `按已接受的最终星级归档。未评分和未接受分数的照片保留原位。确定${action}？`)) return;
    if (aiReviewData?.job_id !== archiveJob || archiveGeneration !== globalThis.TaskSwitch?.generation()) return;
    await globalThis.ArchiveOperation.start({pipeline:true, action:`${action}归档`});
    return;
  }
  const btn = $("btn-ai-apply");
  const counts = aiReviewCounts();
  if (counts.pendingConfirm || counts.flagged || counts.skippedGroups) {
    toast("请先接受 AI 建议或完成所选组的人工裁决，全部照片确认后即可写入。", 4800);
    updateAiReviewActions();
    return;
  }
  const { pendingApply, pendingApplyPhotos, skippedGroups, pendingArena } = aiReviewCounts();
  if (!pendingApply) {
    updateAiReviewActions();
    const counts = aiReviewCounts();
    let message = "当前没有可写入的已确认结果。";
    if (counts.pendingConfirm > 0) {
      message += "请先接受有效 AI 建议，或完成独照/擂台的人工决定。";
    } else if (counts.reviewPending > 0) {
      message += `仍有 ${counts.reviewPending} 张照片待人工复核，风险项不会被写入。`;
    } else if (counts.complete) {
      message = "所有结果已经写入，无需重复操作。";
    }
    toast(message, 4800);
    return;
  }
  const isRate = aiReviewMode === "rate";
  const action = isRate ? "写入星级" : (aiReviewMode === "copy" ? "复制归档" : "移动归档");
  const proceed = await confirmDialog(
    `${action}已确认结果`,
    `全部照片已确认，将对 ${pendingApply} 组（${pendingApplyPhotos} 张）执行${action}。\n\n仅操作已确认且安全预检通过的照片。确定继续？`
  );
  if (!proceed) return;
  if (aiReviewData?.job_id !== archiveJob || archiveGeneration !== globalThis.TaskSwitch?.generation()) return;
  if (!isRate) return globalThis.ArchiveOperation.start({pipeline:false, action});
  setAiBusy(true, `正在${action}…`);
  if (btn) btn.disabled = true;
  try {
    const r = await fetchJSON("/api/ai_review/apply", { method: "POST" });
    const latest = await fetchJSON("/api/ai_review");
    aiReviewData = latest;
    renderAiReview(latest);
    if (r.failed?.length) {
      toast(`${r.applied_groups || 0} 组已处理，${r.failed.length} 个文件写入失败；可修复后重试。`, 5000);
    } else if (r.applied_groups > 0) {
      const skipped = r.skipped?.length || 0;
      toast(`已完成 ${r.applied_groups} 组${action}${skipped ? `；${skipped} 组待复核` : ""}。`, 5000);
    } else {
      toast("没有照片被写入。", 3500);
    }
    if (r.all_applied) {
      const s = await fetchJSON("/api/status");
      if (typeof refreshTasks === "function") refreshTasks();
      enterDone(s);
    } else if (typeof refreshTasks === "function") {
      refreshTasks();
    }
  } catch (e) {
    if (e.status === 409 && e.data?.problems) {
      toast("请先完成全部照片的确认或人工裁决，再执行写入。", 5000);
      const latest = await fetchJSON("/api/ai_review");
      aiReviewData = latest;
      renderAiReview(latest);
      showView("ai-review");
    } else {
      toast("写入失败：" + e.message);
    }
  } finally {
    setAiBusy(false);
    updateAiReviewActions();
  }
}

$("btn-ai-accept").addEventListener("click", async () => {
  try {
    await acceptAllAi();
  } catch (err) {
    setAiBusy(false);
    console.error("一键接受异常：", err);
    toast("一键接受执行异常：" + (err?.message || err), 5000);
    updateAiReviewActions();
  }
});

$("btn-ai-apply")?.addEventListener("click", async () => {
  try {
    if (globalThis.OperationMenu) await globalThis.OperationMenu.open();
    else await applyAiDecisions();
  } catch (err) {
    setAiBusy(false);
    console.error("写入/归档异常：", err);
    toast("写入/归档执行异常：" + (err?.message || err), 5000);
    updateAiReviewActions();
  }
});

$("ai-archive-path-copy")?.addEventListener("click", async () => {
  const path = aiReviewData && archiveLocation(aiReviewData).path;
  if (!path) return toast("本任务尚未记录归档目标目录，请先核对任务配置。");
  try {
    if (!navigator.clipboard?.writeText) throw Error("clipboard unavailable");
    await navigator.clipboard.writeText(path);
    toast("归档路径已复制");
  } catch {
    toast("无法自动复制，请选中归档路径后按复制快捷键。");
  }
});

async function enterSelectedAiArena(continueOnly = false) {
  const generation = globalThis.TaskSwitch?.generation();
  const btn = $("btn-ai-arena");
  const solos = continueOnly ? [] : aiReviewData.groups.filter((g) => !g.is_multi && !g.images?.[0]?.preserve_original && aiRedoSet.has(g.index));
  for (const [position, group] of solos.entries()) {
    if (!await decideSoloScore(group.index, solos.length - position - 1)) return;
    if (generation !== globalThis.TaskSwitch?.generation()) return;
  }
  const { pendingArena: p, flagged } = aiReviewCounts();
  const n = continueOnly ? 0 : flagged;
  // 此前已转擂台、中途退出：直接回到擂台继续裁决（组已 reset，无需再调接口）
  if (p > 0 && n === 0) {
    await loadCurrent(true);
    return;
  }
  // 勾选组转人工擂台；其余组保留原状态，完成后仍走复核与归档预检。
  if (n > 0) {
    const indexes = Array.from(aiRedoSet);
    btn.disabled = true;
    setAiBusy(true, "正在整理待重选的组…");
    try {
      const result = await fetchJSON("/api/ai_review/enter_arena", {
        method: "POST",
        body: JSON.stringify({ indexes }),
      });
      if (generation !== globalThis.TaskSwitch?.generation()) return;
      if (!result.ok || result.redo !== indexes.length || result.manual_pending < indexes.length) {
        throw new Error("后端未完整接收重选组，请保留当前复核并在后端更新生效后重试");
      }
      await loadCurrent(true);
      if (generation !== globalThis.TaskSwitch?.generation()) return;
      setAiBusy(false);
      if (typeof refreshTasks === "function") refreshTasks();
    } catch (e) {
      if (generation !== globalThis.TaskSwitch?.generation()) return;
      setAiBusy(false);
      if (e.status === 409 && e.data?.score_review_pending) {
        try {
          const latest = await fetchJSON("/api/ai_review");
          if (generation !== globalThis.TaskSwitch?.generation()) return;
          aiReviewData = latest;
          renderAiReview(latest);
          showView("ai-review");
          setStatus(`有 ${aiReviewCounts(latest).reviewPending} 张照片待人工复核`, "waiting");
          const pending = e.data.score_review_pending || [];
          const details = pending.slice(0, 3).map((item) => {
            const group = item.group_index != null ? `第 ${Number(item.group_index) + 1} 组` : "当前组";
            return `${group}「${item.name || basename(item.path) || "未命名照片"}」：${item.reason || "需要人工复核"}`;
          });
          const suffix = pending.length > 3 ? ` 等 ${pending.length} 项` : "";
          toast(`当前选中的重选组仍有待处理项${suffix}。${details.length ? " " + details.join("；") : " 请先处理当前组的评分问题。"}`, 6800);
        } catch (refreshError) {
          if (generation !== globalThis.TaskSwitch?.generation()) return;
          toast("评分待复核：" + refreshError.message, 4200);
        }
      } else {
        toast("进入擂台失败：" + e.message);
      }
      updateAiReviewActions();
    }
    return;
  }
}

async function openSelectedAiArena(continueOnly = false) {
  if (aiArenaOpening || aiAcceptBusy || globalThis.ArchiveOperation?.blocked(aiReviewData?.job_id) || globalThis.AcceptOperation?.blocked(aiReviewData?.job_id)) return;
  aiArenaOpening = true;
  const generation = globalThis.TaskSwitch?.generation();
  updateAiReviewActions();
  try {
    await enterSelectedAiArena(continueOnly);
  } catch (e) {
    if (generation !== globalThis.TaskSwitch?.generation()) return;
    setAiBusy(false);
    toast("进入人工裁决失败：" + e.message, 4200);
  } finally {
    aiArenaOpening = false;
    updateAiReviewActions();
  }
}
$("btn-ai-arena").addEventListener("click", () => openSelectedAiArena());
$("review-arena-continue")?.addEventListener("click", () => openSelectedAiArena(true));

function confirmArenaScope(result) {
  const body = document.createElement("div");
  const skipped = Object.entries(result.skipped || {}).map(([reason, count]) => `${reason} ${count} 组`).join(" · ");
  for (const line of [result.error, "范围是这个任务里所有可重选的相似组，不随筛选变化。", `当前任务将有 ${result.count} 组进入擂台。`,
    skipped && `跳过：${skipped}。`, "独照不入队。",
    result.accepted_pending && `${result.accepted_pending} 组已接受但未写入，将改由人工裁决。`,
    "明确勾选保留原星级的组会跳过。人工裁决会取代入队组的默认评级处理，当下只保存决定。"].filter(Boolean)) {
    const row = document.createElement("p");
    row.textContent = line;
    body.append(row);
  }
  return openGlobalDialog("全部进入擂台", body, {actions:[
    {className:"btn", label:"取消", marker:"dlg-close", focus:true},
    {className:"btn primary", label:`确认，${result.count} 组入队`, marker:"confirm-ok", value:"confirmed", disabled:!result.count}
  ]});
}
async function allAiArena() {
  if (aiArenaOpening || aiAcceptBusy || globalThis.ArchiveOperation?.blocked(aiReviewData?.job_id)
      || globalThis.AcceptOperation?.blocked(aiReviewData?.job_id)) return;
  const generation = globalThis.TaskSwitch?.generation();
  const job = aiReviewData?.job_id;
  const current = () => aiReviewData?.job_id === job && generation === globalThis.TaskSwitch?.generation();
  aiArenaOpening = true;
  updateAiReviewActions();
  try {
    const submit = body => fetchJSON("/api/ai_review/enter_arena", {method:"POST", headers:{"X-Task-ID":job}, body:JSON.stringify(body)});
    let preview = await submit({scope:"all", preview:true});
    while (current() && await confirmArenaScope(preview) === "confirmed" && current()) {
      try {
        await submit({scope:"all", token:preview.token});
        if (current()) await loadCurrent(true);
        break;
      } catch (err) {
        if (err.data?.code !== "ARENA_SCOPE_CHANGED") throw err;
        preview = err.data;
      }
    }
  } catch (err) {
    if (current()) toast(`无法进入擂台：${err.message}`);
  } finally {
    aiArenaOpening = false;
    updateAiReviewActions();
  }
}
$("btn-ai-arena-all")?.addEventListener("click", () => allAiArena());

async function decideSoloScore(index, remaining) {
  const job = aiReviewData?.job_id, generation = globalThis.TaskSwitch?.generation();
  const current = () => aiReviewData?.job_id === job &&
    generation === globalThis.TaskSwitch?.generation() && document.body.dataset.view === "ai-review";
  const photo = aiReviewData?.groups?.find(group => group.index === index)?.images?.[0];
  if (!photo || photo.preserve_original) return false;
  const name = photo.name || basename(photo.path);
  const body = document.createElement("div");
  const image = new Image();
  image.className = "ai-solo-decision-preview";
  image.alt = name;
  image.src = photo.url || imgUrl(photo.path, 512);
  const advice = document.createElement("p");
  advice.className = "small muted";
  const stars = reviewPhotoStars(photo, null);
  advice.textContent = [stars === null ? "没有评分记录" : `AI 建议 ${stars} 星`, scoreReason(photo.score)].filter(Boolean).join(" · ");
  const note = document.createElement("p");
  note.className = "note";
  note.textContent = `只保存你的决定，不会立即写文件。还剩 ${remaining} 张独照。`;
  body.append(image, advice, note);
  const decision = await openGlobalDialog(`独照确认 · ${name}`, body, {actions:[
    {className:"btn quiet left", label:"取消", marker:"solo-cancel", value:"cancel"},
    {className:"btn", label:"淘汰这张", marker:"solo-do", arg:"drop", value:"reject"},
    {className:"btn primary", label:"保留这张", marker:"solo-do", arg:"keep", value:"keep", focus:true}
  ]});
  if (!current()) return false;
  if (!decision || decision === "cancel") {
    toast("已停止后续独照弹窗，前面保存的决定保留。");
    return false;
  }
  setAiBusy(true, "正在保存人工决定…");
  try {
    await fetchJSON("/api/ai_review/solo_decision", {
      method: "POST",
      headers: {"X-Task-ID":job},
      body: JSON.stringify({ index, decision }),
    });
    if (!current()) return false;
    const latest = await fetchJSON("/api/ai_review", {headers:{"X-Task-ID":job}});
    if (!current() || latest.job_id !== job) return false;
    aiReviewData = latest;
    aiRedoSet.delete(index);
    renderAiReview(latest);
    setStatus("人工决定已保存 · 照片尚未写入", "waiting");
    toast(`${decision === "keep" ? "已保留" : "已淘汰"} ${name.replace(/\.[^.]+$/, "")}（只保存决定，未写文件）`);
    return true;
  } catch (e) {
    if (current()) toast("人工处理失败：" + e.message, 4200);
    return false;
  } finally {
    if (current()) setAiBusy(false);
  }
}

// 卡片「重选本组」：只做前端标记（不立即跳擂台、不打断过目），可取消
function handleAiReviewGroupAction(ev) {
  const resume = ev.target.closest(".ai-continue-arena");
  if (resume) {
    const group = aiReviewData?.groups?.find((item) => item.index === Number(resume.dataset.index));
    if (group?.is_multi && group.ai_picked === false && !group.finished) void openSelectedAiArena(true);
    return;
  }
  const btn = ev.target.closest(".ai-redo");
  if (!btn) return;
  const index = Number(btn.dataset.index);
  const group = aiReviewData?.groups?.find((item) => item.index === index);
  if (group && !group.is_multi && aiSoloRedoState(group) === "protected") {
    // 保留原星级优先：不标记、不发请求，原星级保护不变。
    toast("请先取消保留原星级，再人工确认独照。");
    return;
  }
  if (!aiGroupCanRedo(group)) return;
  if (aiRedoSet.has(index)) aiRedoSet.delete(index);
  else aiRedoSet.add(index);
  renderAiReview(aiReviewData);
}
$("ai-review-groups").addEventListener("click", handleAiReviewGroupAction);
$("ai-photo-inspector")?.addEventListener("click", handleAiReviewGroupAction);

// 次按钮：放弃所有重选勾选，全部按 AI 结果接受
$("btn-ai-accept-all")?.addEventListener("click", async () => {
  aiRedoSet.clear();
  renderAiReview(aiReviewData);
  await acceptAllAi();
});

// 「一键接受所有待复核」：批量确认重组组中评分失败的候选（独照不参与）
$("btn-ai-accept-reviewed")?.addEventListener("click", async () => {
  const btn = $("btn-ai-accept-reviewed");
  const pendingMulti = ((aiReviewData && aiReviewData.score_review_pending) || [])
    .filter((it) => it.is_multi);
  if (!pendingMulti.length) return;
  const names = pendingMulti.slice(0, 5).map((it) => it.name).join("、");
  const more = pendingMulti.length > 5 ? ` 等 ${pendingMulti.length} 组` : "";
  const go = await confirmDialog(
    "一键接受所有待复核",
    `将确认 ${pendingMulti.length} 个重组组的待复核照片（保留，按人工拍板打 4★）：\n${names}${more}\n\n独照不在本次范围内，仍需逐张处理。确定继续？`
  );
  if (!go) return;
  setAiBusy(true, "正在确认待复核…");
  if (btn) btn.disabled = true;
  try {
    const r = await fetchJSON("/api/ai_review/accept_reviewed", { method: "POST" });
    const latest = await fetchJSON("/api/ai_review");
    aiReviewData = latest;
    renderAiReview(latest);
    setAiBusy(false);
    if (btn) btn.disabled = false;
    const { reviewPending: rem, soloPending: remSolo } = aiReviewCounts(latest);
    if (r.accepted === 0 && rem > 0) {
      toast("没有可一键接受的组（待复核仅剩独照，请逐张处理）", 4200);
    } else if (rem > 0) {
      toast(`已确认 ${r.accepted} 组；仍有 ${rem} 张照片待复核（其中独照 ${remSolo} 张需逐张处理）`, 4600);
    } else {
      toast(`已确认 ${r.accepted} 个待复核重组组，需点击主按钮执行归档`, 3600);
    }
    if (typeof refreshTasks === "function") refreshTasks();
  } catch (e) {
    setAiBusy(false);
    if (btn) btn.disabled = false;
    toast("确认失败：" + (e.message || e), 4200);
  }
});

async function readTaskEntry(url, options, generation, current = () => true) {
  const delays = [0, 150, 350, 750];
  for (const [index, delay] of delays.entries()) {
    if (delay) await sleep(delay);
    if (!current() || generation !== globalThis.TaskSwitch?.generation()) return;
    try {
      return await fetchJSON(url, options);
    } catch (error) {
      if (error.code !== "TASK_BUSY" || index === delays.length - 1) throw error;
    }
  }
}

async function enterArena(preparedStatus, preparedGroup, source = "preview") {
  const generation = globalThis.TaskSwitch?.generation();
  const status = preparedStatus || await readTaskEntry("/api/status", {timeoutMs:5000}, generation);
  if (!status || generation !== globalThis.TaskSwitch?.generation()) return;
  if (!status.ready) { enterProcessing("?"); return; }
  if (status.tycoon_ai && !status.ai_reviewed && source !== "done") return enterAiReview(status);
  lastSession = status;
  currentMode = status.mode || "copy";
  const payload = preparedGroup?.queue ? preparedGroup
    : await readTaskEntry("/api/group", {headers:ArenaPage.headers, timeoutMs:5000}, generation);
  if (!payload || generation !== globalThis.TaskSwitch?.generation()) return;
  if (payload.done && payload.awaiting_write && source === "preview") {
    await refreshTasks();
    if (generation === globalThis.TaskSwitch?.generation()) showView("tasks");
    return;
  }
  if (payload.done) return enterDone(status);
  openArenaPage(payload, status, source);
}

function openArenaPage(payload, status, source) {
  if (!payload.done && !payload.group?.left) throw Error("擂台未返回待比对的照片，请重试。");
  arenaPage?.unmount();
  arenaPage = null;
  const generation = globalThis.TaskSwitch?.generation();
  let preparing = true;
  const blocked = () => globalThis.TaskSwitch?.blocked() || globalThis.Onboarding?.active() ||
    !$("lightbox").classList.contains("hidden") || reviewKeyboardBlocked();
  const page = ArenaPage.mount($("view-arena"), {
    request: fetchJSON, imageUrl: imgUrl, notify: toast, blocked,
    current: () => (preparing || document.body.dataset.view === "arena") && generation === globalThis.TaskSwitch?.generation(),
    async leave(origin) {
      try {
        const current = await fetchJSON("/api/status");
        if (generation !== globalThis.TaskSwitch?.generation() || document.body.dataset.view !== "arena") return;
        if (origin === "review") await enterAiReview(current);
        else if (origin === "done") await enterDone(current);
        else await enterPreview(current);
      } catch (error) { toast(error.message); }
    },
    async finished(origin) {
      const current = await fetchJSON("/api/status");
      if (generation !== globalThis.TaskSwitch?.generation() || document.body.dataset.view !== "arena") return;
      lastSession = current;
      if (origin === "review") await enterAiReview(current);
      else if (origin === "done") await enterDone(current);
      else { await refreshTasks(); if (generation === globalThis.TaskSwitch?.generation()) showView("tasks"); }
    },
  });
  try {
    page.update(payload, status, source);
    showView("arena");
    arenaPage = page;
  } catch (error) {
    page.unmount();
    throw error;
  } finally {
    preparing = false;
  }
}

function fmtBytes(n) {
  if (!n) return "";
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(0)} KB`;
  return `${(n / 1024 / 1024).toFixed(1)} MB`;
}

async function loadCurrent(openArena = false) {
  const generation = globalThis.TaskSwitch?.generation();
  const jobId = globalThis.TaskSwitch?.owner();
  const suffix = jobId ? `?job_id=${encodeURIComponent(jobId)}` : "";
  const payload = await fetchJSON(`/api/group${suffix}`, {headers: ArenaPage.headers});
  if (generation !== globalThis.TaskSwitch?.generation()) return;
  const status = await fetchJSON(`/api/status${suffix}`);
  if (generation !== globalThis.TaskSwitch?.generation()) return;
  lastSession = status;
  if (!openArena) return;
  if (payload.done) return enterAiReview(status);
  openArenaPage(payload, status, "review");
}

// =================================================================
// 键盘
// =================================================================
function reviewKeyboardBlocked() {
  return globalThis.Onboarding?.active() || !!$("ai-operation-menu") || !!document.querySelector(
    "dialog[open], .modal:not(.hidden), #ai-busy:not(.hidden), details.menu[open]");
}

function handleReviewKeyboard(event) {
  if (reviewKeyboardBlocked() || !["ArrowLeft", "ArrowRight"].includes(event.key)) return;
  const direction = event.key === "ArrowRight" ? 1 : -1;
  const tab = event.target?.closest?.("#ai-result-filters [role=tab]");
  const targets = tab ? [...$("ai-result-filters").querySelectorAll("[role=tab]")]
    : [...$("ai-review-groups").querySelectorAll(".v4-photo-select")];
  if (!targets.length) return;
  const index = tab ? targets.indexOf(tab) : targets.findIndex(card => card.getAttribute("aria-current") === "true");
  const next = tab ? targets[(index + direction + targets.length) % targets.length] : targets[index + direction];
  if (!next) return;
  event.preventDefault();
  next.click();
  next.focus({preventScroll:true});
  if (!tab) next.scrollIntoView({block:"nearest", inline:"nearest"});
}

document.addEventListener("keydown", (e) => {
  if (globalThis.Onboarding?.active()) return;
  if (e.defaultPrevented || e.isComposing || e.metaKey || e.ctrlKey || e.altKey) return;
  if (!$("lightbox").classList.contains("hidden")) {
    handleLightboxKey(e);
    return;
  }
  if (e.repeat) return;
  if (e.target?.isContentEditable || e.target?.closest?.("input, textarea, select, [role='textbox']")) return;
  if ($("view-ai-review").classList.contains("active") && $("live-review").hidden) {
    handleReviewKeyboard(e);
    return;
  }
  arenaPage?.keyboard(e);
});

// =================================================================
// 完成页
// =================================================================
let archiveActionBusy = false;

function archiveIncomplete(status) {
  return !!(status && !status.dry_run && !status.tycoon_ai && (["copy", "move"].includes(status.mode) || status.arena_write_pending)
    && status.total_groups > 0 && status.finished_groups >= status.total_groups
    && (!Number.isFinite(status.applied_groups) || status.applied_groups < status.total_groups));
}

function canRetryArchive(status) {
  return !!(status?.ready && status.job_id && !status.dry_run && !status.tycoon_ai
    && ["fast", "expert"].includes(status.engine) && (["copy", "move"].includes(status.mode) || status.arena_write_pending)
    && status.total_groups > 0 && Number.isFinite(status.applied_groups)
    && status.finished_groups > status.applied_groups);
}

// 归档受阻页按张计数：后端 archive_photos（基础/专家复制、移动），不可用时回退到按组。
function archivePhotoCounts(session) {
  const photos = session?.archive_photos;
  if (!photos || !Number.isInteger(photos.total) || !Number.isInteger(photos.done) || photos.total <= 0
      || photos.done < 0 || photos.done > photos.total) return null;
  return {done:photos.done, total:photos.total, left:photos.total - photos.done};
}

function showArchiveIncomplete(status, error) {
  const jobId = globalThis.TaskSwitch?.owner() || status?.job_id || lastSession?.job_id || "";
  const session = status || (lastSession?.job_id === jobId ? lastSession : null);
  if (session) lastSession = session;
  const job = lastJobs.find(item => item.job_id === jobId);
  const awaitingWrite = session?.arena_write_pending && !error;
  const photos = awaitingWrite ? null : archivePhotoCounts(session);
  const targetDown = ["missing", "not_writable"].includes(session?.archive_target);
  const detail = error?.message || (awaitingWrite ? "擂台决定已保存，可以写入星级或归档。"
    : photos && photos.done > 0 && photos.left > 0 && session?.mode === "move" && session.archive_target === "missing"
      ? "目标盘在移动途中断开。已完成的文件已记录，没有被覆盖或删除。"
      : "选择已完成，但归档结果尚未全部确认。请检查目标目录后重新检查。");
  $("archive-error-title").textContent = awaitingWrite ? "选片完成，待写入" : "归档没有全部完成";
  const mode = session?.mode || job?.mode;
  const action = {rate:"写入星级", move:"移动", copy:"复制"}[mode];
  const destination = session?.archive_root || job?.archive_root;
  const complete = session?.applied_groups;
  const total = session?.total_groups;
  const retry = session?.job_id === jobId && canRetryArchive(session);
  $("archive-error-retry").textContent = awaitingWrite
    ? action : "重试归档";
  $("archive-error-folder").textContent = session?.folder || job?.folder || "待核对";
  $("archive-error-operation").textContent = action ? destination && mode !== "rate" ? action + "到 " + destination : action : "待核对";
  $("archive-error-complete").textContent = photos ? `${photos.done} / ${photos.total} 张（含配对 RAW 与 XMP）`
    : Number.isFinite(complete) && Number.isFinite(total) ? `${complete} / ${total} 组` : "待核对";
  $("archive-error-incomplete").textContent = photos ? (targetDown ? `${photos.left} 张：目标盘不可写入` : `${photos.left} 张`)
    : Number.isFinite(complete) && Number.isFinite(total) ? `${Math.max(0, total - complete)} 组` : "待核对";
  $("archive-error-guidance").textContent = awaitingWrite ? "核对任务和操作后，再写入已保存的选片结果。"
    : retry ? (mode === "move" && targetDown ? "先重新连接归档盘。不要自行重复提交移动，用下面的「重试归档」接着已有记录继续。"
      : "检查原目标目录后，用「重试归档」接着已有记录继续。")
    : "请先重新检查结果，核对已保存的进度。";
  $("archive-error-message").textContent = detail;
  $("archive-error-recheck").dataset.job = jobId;
  $("archive-error-recheck").disabled = archiveActionBusy;
  $("archive-error-retry").dataset.job = jobId;
  $("archive-error-retry").hidden = !retry;
  $("archive-error-retry").disabled = archiveActionBusy || !!globalThis.TaskSwitch?.blocked();
  showView("archive-error");
  setStatus(awaitingWrite ? "待写入" : "归档未完成，可重新检查", awaitingWrite ? "waiting" : "error");
}

$("archive-error-recheck")?.addEventListener("click", async () => {
  if (archiveActionBusy) return;
  const jobId = $("archive-error-recheck").dataset.job;
  const generation = globalThis.TaskSwitch?.generation();
  if (!jobId || jobId !== globalThis.TaskSwitch?.owner()) return;
  archiveActionBusy = true;
  $("archive-error-recheck").disabled = $("archive-error-retry").disabled = true;
  try {
    const s = await fetchJSON(`/api/status${jobId ? `?job_id=${encodeURIComponent(jobId)}` : ""}`, {timeoutMs:5000});
    if (generation !== globalThis.TaskSwitch?.generation()) return;
    if (!s?.ready) throw new Error("任务状态尚未就绪，请从任务列表重新打开");
    const checked = archivePhotoCounts(s);
    if (checked) toast(`已重新检查：${checked.done} 张已到位，${checked.left} 张未处理。没有提交新操作。`);
    if (s.finished_groups >= s.total_groups) await enterDone(s);
    else if (s.tycoon_ai && !s.ai_reviewed) await enterAiReview(s);
    else await enterArena();
  } catch (error) {
    if (generation === globalThis.TaskSwitch?.generation()) showArchiveIncomplete(null, error);
  } finally {
    archiveActionBusy = false;
    $("archive-error-recheck").disabled = false;
    $("archive-error-retry").disabled = !!globalThis.TaskSwitch?.blocked();
  }
});
$("archive-error-retry")?.addEventListener("click", async () => {
  const jobId = $("archive-error-retry").dataset.job;
  const generation = globalThis.TaskSwitch?.generation();
  const current = () => generation === globalThis.TaskSwitch?.generation() && jobId === globalThis.TaskSwitch?.owner();
  if (archiveActionBusy || !jobId || !current() || globalThis.TaskSwitch?.blocked()
      || lastSession?.job_id !== jobId || !canRetryArchive(lastSession)) return;
  archiveActionBusy = true;
  $("archive-error-recheck").disabled = $("archive-error-retry").disabled = true;
  try {
    const s = await fetchJSON(`/api/status?job_id=${encodeURIComponent(jobId)}`, {timeoutMs:5000});
    if (!current()) return;
    if (s.job_id !== jobId) throw new Error("任务结果归属不符，请重新选择任务");
    if (!canRetryArchive(s)) {
      if (s.ready && s.total_groups > 0 && s.finished_groups >= s.total_groups && !archiveIncomplete(s)) await enterDone(s);
      else showArchiveIncomplete(s, new Error("当前没有可重试的已决定归档组，请重新检查或从任务列表继续"));
      return;
    }
    if (s.arena_write_pending && s.mode === "move") {
      const accepted = await confirmDialog("移动照片？", "按已保存的选片结果移动本任务的照片。", {ok:"移动", danger:true});
      if (!accepted || !current()) return;
    }
    $("archive-error-message").textContent = s.arena_write_pending ? "正在按已保存的结果写入…" : "正在重试原任务的归档，请稍候…";
    const pendingPhotos = s.arena_write_pending ? null : archivePhotoCounts(s);
    if (pendingPhotos?.left) toast(`已接着原记录重试 ${pendingPhotos.left} 张…`);
    const result = await fetchJSON("/api/confirm_prescreen", {method:"POST", headers:{"X-Task-ID":jobId}});
    if (!current()) return;
    if (!result.ok || result.async !== false) throw new Error("归档结果尚未确认，请重新检查结果");
    const updated = await fetchJSON(`/api/status?job_id=${encodeURIComponent(jobId)}`, {timeoutMs:5000});
    if (!current()) return;
    if (!updated.ready || updated.job_id !== jobId) throw new Error("任务状态尚未就绪，请重新检查结果");
    if (updated.total_groups > 0 && updated.finished_groups >= updated.total_groups) await enterDone(updated);
    else showArchiveIncomplete(updated, new Error("归档重试已返回，尚有选择未完成，请从任务列表继续"));
  } catch (error) {
    if (current()) showArchiveIncomplete(null, error);
  } finally {
    archiveActionBusy = false;
    $("archive-error-recheck").disabled = false;
    $("archive-error-retry").disabled = !!globalThis.TaskSwitch?.blocked();
  }
});
$("archive-error-tasks")?.addEventListener("click", openTaskPanel);

function partialDone(status) {
  return !status.tycoon_ai && status.unfinished_groups > 0 && status.applied_groups > 0 && status.winner_count > 0;
}

let doneEpoch = 0;
function donePhoto(item, kind) {
  const cell = document.createElement(kind);
  cell.className = "ph";
  cell.dataset.ui = "photo-card";
  cell.innerHTML = '<div class="img"><img data-ui="photo-img" alt="" loading="lazy" class="art" style="object-fit:cover"></div><div class="meta"><span class="fn"></span></div>';
  cell.querySelector("img").dataset.reviewSrc = imgUrl(item.path, 480);
  cell.querySelector(".fn").textContent = item.name;
  return cell;
}
function doneBadge(text) {
  const badge = document.createElement("span");
  badge.className = "st written";
  badge.textContent = text;
  return badge;
}

async function enterDone(status) {
  const s = status || lastSession || (await fetchJSON("/api/status"));
  if (archiveIncomplete(s)) { showArchiveIncomplete(s); return; }
  if (s.tycoon_ai && ((s.ai_pending_groups || 0) > 0 || (s.applied_groups || 0) < (s.total_groups || 0))) {
    await enterAiReview(s);
    return;
  }
  showView("done");
  return renderDonePage(s);
}

// 路径过长时保留开头一段与最后两段，中段以「…」省略，最后一段过长时再从中间省略；结果不超过 max 个字符。
function compactPath(path, max = 40) {
  const text = String(path || "");
  if (text.length <= max) return text;
  const parts = text.split("/");
  const head = parts[0] === "" ? "/" + (parts[1] || "") : parts[0];
  let tail = parts.slice(-2).join("/");
  const room = max - head.length - 3;
  if (tail.length > room) {
    const last = parts.at(-1);
    const keep = Math.max(8, room - 1);
    const front = Math.ceil(keep / 2), back = Math.floor(keep / 2);
    tail = last.length > keep ? last.slice(0, front) + "…" + last.slice(-back) : last;
  }
  return `${head}/…/${tail}`;
}

// CP11：完成页长路径的完整查看入口（键盘、鼠标、触屏通用，不新增样式）。
// 路径被缩写时，副标题成为可聚焦的切换按钮（role=button、aria-expanded）：Enter／空格／点按在原位切换完整路径与缩写；
// 完整路径在每个「/」后插入 <wbr>，窄屏按原样式折行。路径够短时保持普通文字，与预览一致。
function setupDonePathToggle(sub, prefix, shown, full) {
  if (prefix === null) {
    for (const name of ["tabindex", "role", "aria-expanded", "aria-label"]) sub.removeAttribute?.(name);
    delete sub.dataset.fullPath;
    return;
  }
  Object.assign(sub.dataset, {pathPrefix: prefix, shortPath: shown, fullPath: full});
  sub.setAttribute("tabindex", "0");
  sub.setAttribute("role", "button");
  sub.setAttribute("aria-label", `${prefix}${full}（按 Enter 切换完整路径）`);
  renderDonePath(sub, false);
}

function renderDonePath(sub, expanded) {
  const {pathPrefix: prefix = "", shortPath: shown = "", fullPath: full = ""} = sub.dataset;
  sub.setAttribute("aria-expanded", String(expanded));
  if (!expanded) { sub.textContent = prefix + shown; return; }
  const parts = full.split("/");
  sub.replaceChildren(prefix, ...parts.flatMap((part, i) => i < parts.length - 1 ? [part + "/", document.createElement("wbr")] : [part]));
}

function toggleDonePath(event) {
  const sub = event.target.closest?.("#done-sub");
  if (!sub?.dataset.fullPath) return;
  if (event.type === "keydown" && !["Enter", " "].includes(event.key)) return;
  event.preventDefault?.();
  renderDonePath(sub, sub.getAttribute("aria-expanded") !== "true");
}
document.addEventListener?.("click", toggleDonePath);
document.addEventListener?.("keydown", toggleDonePath);

async function renderDonePage(s) {
  const epoch = ++doneEpoch;
  const generation = globalThis.TaskSwitch?.generation();
  const current = () => epoch === doneEpoch && document.body.dataset.view === "done" && generation === globalThis.TaskSwitch?.generation();
  const read = url => readTaskEntry(url, {timeoutMs:5000}, generation, current);
  lastSession = s;
  const name = basename(s.folder) || "当前任务";
  const unfinished = s.unfinished_groups || 0;
  const label = s.dry_run ? "试运行" : ({rate:"已打星", copy:"已复制", move:"已移动"}[s.mode] || "已确认");
  const results = $("done-album");
  const rejected = $("auto-reject-grid");
  const skipped = $("skipped-list");
  const skippedDetails = $("skipped-details");
  // R-15（用户按 V4 确认）：完成页标题按预览固定为「· 已完成」；未决组仍由下方横幅、「回去处理」与任务真实状态表达。
  $("done-title").textContent = `${name} · 已完成`;
  $("done-task-name").textContent = name;
  $("done-sub").textContent = "正在读取任务结果…";
  $("btn-watermark").disabled = true;
  $("unfinished-notice").hidden = !unfinished;
  $("unfinished-num").textContent = `还有 ${unfinished} 个组没有决出结果。`;
  $("unfinished-first").textContent = s.first_unfinished_group
    ? `组 ${s.first_unfinished_group.index}（${s.first_unfinished_group.size} 张）还在等你选。` : "";
  $("btn-go-unfinished").dataset.uiArg = s.job_id || "";
  results.replaceChildren();
  rejected.replaceChildren();
  skipped.replaceChildren();
  $("skipped-count").textContent = "…";
  skippedDetails.hidden = true;
  skippedDetails.open = false;
  setStatus(unfinished ? "部分结果可查看" : "已完成", unfinished ? "waiting" : "done");
  async function loadWinners() {
    const data = await read("/api/winners");
    if (!current()) return;
    const photos = data.winners.filter(item => item.applied);
    const mode = {fast:"基础模式", expert:"专家模式", tycoon:"深度模式"}[s.engine] || "选片";
    const where = s.result_directory || s.archive_root || s.folder, count = s.image_count ?? 0;
    // CP9：长归档路径用原样 V4 样式显示——中段省略到与预览示例相当的长度，完整路径放在 data-tip／title（不新增样式）。
    const shown = compactPath(where);
    const sub = $("done-sub");
    sub.textContent = s.dry_run || !["copy", "move"].includes(s.mode)
      ? `${mode} · ${count} 张 · 胜出 ${photos.length} 张 · ${label}`
      : s.mode === "copy" ? `${mode} · ${count} 张 · 胜出 ${photos.length} 张 · 已复制到 ${shown}`
      : `${mode} · ${count} 张 · 胜出 ${photos.length} 张 · 已移动到 ${shown}`;
    if (shown !== where && ["copy", "move"].includes(s.mode) && !s.dry_run) {
      sub.dataset.tip = sub.title = where;
      setupDonePathToggle(sub, sub.textContent.slice(0, -shown.length), shown, where);
    } else {
      delete sub.dataset.tip; sub.removeAttribute?.("title");
      setupDonePathToggle(sub, null);
    }
    $("btn-watermark").disabled = !photos.length;
    results.replaceChildren(...photos.map(item => {
      const card = donePhoto(item, "button");
      card.dataset.uiAct = "done-lb";
      card.dataset.tip = "预览这张胜出照片";
      card.querySelector(".meta").append(doneBadge(label));
      card.addEventListener("click", () => openLightbox({...item, items:photos}));
      return card;
    }));
    if (!photos.length) results.textContent = "没有胜出的照片";
  }
  async function loadRejected() {
    const data = await read("/api/auto_rejected");
    if (!current()) return;
    const {items} = data;
    rejected.replaceChildren(...items.map(item => {
      const card = donePhoto(item, "div");
      const meta = card.querySelector(".meta");
      const recalled = doneBadge("已召回");
      if (item.restored) meta.append(recalled);
      else {
        const button = document.createElement("button");
        button.className = "btn sm";
        button.dataset.uiAct = "recall";
        button.dataset.tip = "重新保留这张；失败时不会标记成功";
        button.textContent = "召回";
        button.addEventListener("click", async () => {
          if (!current() || globalThis.TaskSwitch?.blocked() || button.disabled) return;
          button.disabled = true;
          try {
            const result = await fetchJSON("/api/restore_rejected", {
              method:"POST", body:JSON.stringify({group_id:item.group_id, path:item.path}),
            });
            if (!result?.ok) throw new Error(result?.error || "服务没有确认召回结果");
          } catch (error) {
            if (current()) {
              button.disabled = false;
              toast(`召回失败：${error.message}`);
            }
            return;
          }
          if (!current()) return;
          button.replaceWith(recalled);
          toast(`已召回 ${item.name}，它会回到本任务结果中。`);
          loadWinners().then(mountPhotos).catch(error => { if (current()) toast(error.message); });
        });
        meta.append(button);
      }
      return card;
    }));
    if (!items.length) rejected.textContent = "没有可召回的照片";
  }
  async function loadSkipped() {
    const data = await read("/api/skipped");
    if (!current()) return;
    const items = data.skipped;
    $("skipped-count").textContent = `${items.length} 张`;
    for (const item of items) {
      const file = document.createElement("dt");
      file.textContent = basename(item.path);
      file.title = item.path;
      const reason = document.createElement("dd");
      reason.textContent = item.reason;
      skipped.append(file, reason);
    }
    skippedDetails.hidden = !items.length;
  }
  const sections = [
    [loadWinners, () => { $("done-sub").textContent = "无法读取胜出照片。"; }],
    [loadRejected, () => { rejected.textContent = "无法读取可召回的照片。"; }],
    [loadSkipped, () => { skippedDetails.hidden = false; $("skipped-count").textContent = "读取失败"; }],
  ];
  function mountPhotos() {
    if (current()) globalThis.ReviewImages?.mount($("view-done"), s.job_id);
  }
  // Task-scoped endpoints use a non-blocking lock. Sequence local reads to
  // avoid making the three sections contend for their own task.
  for (const [load, failed] of sections) {
    if (!current()) return;
    try { await load(); }
    catch { if (current()) failed(); }
  }
  mountPhotos();
}

$("btn-restart").addEventListener("click", startWorkspaceTask);

$("btn-go-unfinished").addEventListener("click", () => enterArena(undefined, undefined, "done").catch(error => toast(error.message)));

$("btn-open-folder").addEventListener("click", async () => {
  const jobId = lastSession?.job_id;
  if (globalThis.TaskSwitch?.blocked() || !jobId) return;
  try { await fetchJSON("/api/open_folder", {method:"POST", headers:{"X-Task-ID":jobId}, body:JSON.stringify({sub:"result"})}); }
  catch (e) { toast("打开失败：" + e.message); }
});

$("btn-redo-folder").addEventListener("click", async () => {
  const button = $("btn-redo-folder");
  if (button.disabled) return;
  const s = lastSession || (await fetchJSON("/api/status").catch(() => null));
  if (!s || !s.folder) { toast("没有可重做的会话"); return; }
  const generation = globalThis.TaskSwitch?.generation();
  const archiveActive = !s.dry_run && s.mode !== "rate" && s.has_archive_results;
  const body = document.createElement("div");
  const explanation = document.createElement("p");
  explanation.textContent = !archiveActive ? "会按旧任务设置重新分组分析。"
    : s.mode === "copy" ? "会按旧任务设置重新分组分析。之前的复制结果会先清理：" : "会按旧任务设置重新分组分析。之前移动的文件会先还原：";
  const details = document.createElement("dl");
  details.className = "kv";
  const row = (label, value) => {
    const term = document.createElement("dt");
    const description = document.createElement("dd");
    term.textContent = label;
    description.textContent = value;
    details.append(term, description);
  };
  if (archiveActive) {
    const count = Number.isInteger(s.archive_result_files) ? `${s.archive_result_files} 个文件` : "本任务的文件";
    // 张数只取后端 archive_photos（主照片）；文件数含配对 RAW、XMP。没有张数时只写文件数。
    const photos = archivePhotoCounts(s);
    row(s.mode === "copy" ? "将清理" : "将还原",
      s.mode === "copy" ? photos ? `归档目录里本任务生成的 ${photos.done} 张副本（${count}）` : `归档目录里本任务生成的副本（${count}）`
        : `将 ${count} 移回原位置`);
  }
  row("保留", "原片、已导出的水印副本");
  const note = document.createElement("p");
  note.className = "note";
  note.textContent = "这不同于首页的「重新开始」或归档的「从头检查」。";
  body.append(explanation, details, note);
  const ok = await openGlobalDialog(
    `重新分析「${basename(s.folder)}」？`,
    body,
    {ok:"清理并重新分析", cancel:true, danger:true}
  );
  if (!ok || button.disabled || generation !== globalThis.TaskSwitch?.generation()) return;
  button.disabled = true;
  try {
    if (globalThis.TaskSwitch?.blocked()) throw new Error("请先确认任务切换，再重做任务");
    const archiveParent = s.archive_parent || (s.archive_layout === "selected_root_v1" ? s.archive_root : "");
    if (archiveParent && s.mode !== "rate") await fetchJSON("/api/archive/preview", {method:"POST", timeoutMs:5000,
      body:JSON.stringify({folder:s.folder, archive_parent:archiveParent, engine:s.engine, selection_config:s.selection_config})});
    const result = await fetchJSON("/api/start", {
      method: "POST",
      headers: {"X-Task-ID": s.job_id},
      body: JSON.stringify({
        folder: s.folder,
        dry_run: !!s.dry_run,
        history_choice: "restart",
        redo_job_id: s.job_id,
        mode: s.mode || "copy",
        engine: s.engine || "fast",
        runtime: s.runtime || localStorage.getItem(RUNTIME_KEY) || "auto",
        threshold_near: s.threshold_near,
        threshold_far: s.threshold_far,
        near_seconds: s.near_seconds,
        prescreen_enabled: s.prescreen_enabled,
        prescreen_strength: s.prescreen_strength,
        llm_model: s.llm_model || localStorage.getItem("pic_selecter.llm_model") || "",
        selection_config: {...s.selection_config, file_check_mode:s.file_check_mode ?? s.selection_config?.file_check_mode ?? "content"},
        ...(archiveParent && s.mode !== "rate" ? {archive_parent:archiveParent} : {}),
      }),
    });
    if (generation !== globalThis.TaskSwitch?.generation()) return;
    currentMode = s.mode || "copy";
    globalThis.TaskSwitch?.started(result.job_id);
    enterProcessing(s.folder, result.job_id);
  } catch (e) {
    toast("重做失败：" + e.message);
  } finally {
    button.disabled = false;
  }
});

async function reopenGroup(groupId, groupSize, btn) {
  if (!groupId) return;
  const word = groupSize > 1 ? "重选这组" : "重新决定这张";
  const note =
    currentMode === "move" ? "（移动模式：文件会真的搬回去）"
    : currentMode === "rate" ? "（打星模式：星级会恢复为打星前的状态）" : "";
  const ok = await confirmDialog(
    word,
    groupSize > 1
      ? `把这组的胜者和淘汰者从 winners/ 与 losers/ 还原回原位置，回到擂台从头挑。${note}`
      : `把这张从 winners/ 还原回原位置，回到擂台决定保留或淘汰。${note}`
  );
  if (!ok) return;
  if (btn) { btn.disabled = true; btn.textContent = "处理中…"; }
  try {
    const r = await fetchJSON("/api/reopen_group", {
      method: "POST",
      body: JSON.stringify({ group_id: groupId }),
    });
    if (r.failed && r.failed.length) {
      toast(`还原完成，${r.failed.length} 个文件无法还原（详见日志）`);
    }
    enterArena();
  } catch (e) {
    toast("重新选片未完成：" + e.message);
    if (btn) { btn.disabled = false; btn.textContent = `↩ ${word}`; }
  }
}

// =================================================================
// Lightbox
// =================================================================
let lbItem = null;
let lbItems = [];
let lbIndex = -1;
let lbRequested = -1;
let lbVirtual = false;
let lbPending = null;
let lbFocus = null;
let lbScrollPosition = null;
function openLightbox(item) {
  lbPending?.abort(); lbPending = null;
  if ($("lightbox").classList.contains("hidden")) {
    const content = $("lightbox-content");
    $("lightbox").append(content.content);
    lbFocus = document.activeElement;
    lbScrollPosition = {x:window.scrollX, y:window.scrollY, regions:[...document.querySelectorAll(".proc-shell, #proc-wall")].map(el => [el, el.scrollTop])};
  }
  const grid = item.gridSelector ? document.querySelector(item.gridSelector) : null;
  lbItems = (item.items || (grid ? [...grid.querySelectorAll("[data-path]")].map((el) => ({
    path: el.dataset.path || "",
    name: el.dataset.name || el.querySelector(".wall-name, .ai-full-name")?.textContent || "",
  })) : [])).filter(x => x.path);
  lbVirtual = !!item.virtual;
  lbIndex = lbRequested = lbVirtual ? item.index : lbItems.findIndex(x => x.path === item.path);
  showLightboxPhoto(item);
  $("lightbox").classList.remove("hidden");
  document.body.classList.add("lightbox-open");
  $("lb-close").focus({preventScroll:true});
}
function lightboxCount() { return lbVirtual ? globalThis.ProcessingView?.total() || 0 : lbItems.length; }
function updateLightboxControls() {
  const count = lightboxCount();
  $("lb-prev").disabled = lbRequested <= 0;
  $("lb-next").disabled = lbRequested < 0 || lbRequested >= count - 1;
}
function setLightboxOriginal(label, busy = false) {
  const button = $("lb-original");
  button.textContent = label;
  button.setAttribute("aria-busy", String(busy));
}
function showLightboxPhoto(item) {
  lbItem = item;
  updateLightboxControls();
  const img = $("lb-img");
  globalThis.ReviewImages?.release(img);
  img.onload = img.onerror = null;
  img.alt = item.name || basename(item.path);
  $("lb-name").textContent = img.alt;
  const count = lightboxCount();
  $("lb-count").textContent = lbIndex >= 0 ? `${lbIndex + 1} / ${count}` : "1 / 1";
  setLightboxOriginal("原图");
  // 默认只加载受控尺寸的生成预览，避免点击 RAW 时直接解码超大原图。
  if (aiReviewData?.job_id && document.body.dataset.view === "ai-review" && globalThis.ReviewImages) {
    globalThis.ReviewImages.load(img, item.previewUrl || imgUrl(item.path, 1200), aiReviewData.job_id);
  } else img.src = item.previewUrl || imgUrl(item.path, 1200);
}
function closeLightbox() {
  lbPending?.abort(); lbPending = null;
  const img = $("lb-img");
  if (!img) return;
  globalThis.ReviewImages?.release(img);
  img.onload = img.onerror = null;
  $("lightbox").classList.add("hidden");
  document.body.classList.remove("lightbox-open");
  img.removeAttribute("src");
  const content = $("lightbox-content");
  for (const child of [...$("lightbox").children]) {
    if (child !== content) content.content.append(child);
  }
  lbItem = null;
  lbItems = [];
  lbIndex = lbRequested = -1;
  lbVirtual = false;
  if (lbScrollPosition) {
    window.scrollTo(lbScrollPosition.x, lbScrollPosition.y);
    for (const [el, top] of lbScrollPosition.regions) if (el.isConnected) el.scrollTop = top;
    lbScrollPosition = null;
  }
  if (lbFocus?.isConnected && lbFocus !== document.body) lbFocus.focus({preventScroll:true});
  lbFocus = null;
}
async function goLightbox(next) {
  if (next < 0 || next >= lightboxCount() || lbRequested < 0 || next === lbRequested) return;
  lbPending?.abort();
  const request = new AbortController(); lbPending = request;
  lbRequested = next;
  updateLightboxControls();
  try {
    const item = lbVirtual ? await globalThis.ProcessingView.previewPhoto(next, request.signal) : lbItems[next];
    if (request.signal.aborted || lbPending !== request) return;
    if (!item) throw Error("无法读取相邻照片");
    lbIndex = next;
    showLightboxPhoto(item);
  } catch (e) {
    if (request.signal.aborted || lbPending !== request) return;
    lbRequested = lbIndex; updateLightboxControls();
    toast("暂时无法翻到这张照片，再试一次即可。");
  } finally { if (lbPending === request) lbPending = null; }
}
function stepLightbox(delta) { void goLightbox(lbRequested + delta); }
function handleLightboxKey(e) {
  if (e.key === "Escape") { e.preventDefault(); closeLightbox(); return; }
  if (e.key === "Tab") {
    const buttons = [...$("lightbox").querySelectorAll("button")].filter(b => !b.hidden && !b.disabled);
    const index = buttons.indexOf(document.activeElement);
    if (buttons.length && (index < 0 || (e.shiftKey ? index === 0 : index === buttons.length - 1))) {
      e.preventDefault(); buttons[e.shiftKey ? buttons.length - 1 : 0].focus();
    }
    return;
  }
  if (e.target?.isContentEditable || e.target?.closest?.("input, textarea, select, [role='textbox']")) return;
  if (e.key === "ArrowLeft") { e.preventDefault(); stepLightbox(-1); }
  else if (e.key === "ArrowRight") { e.preventDefault(); stepLightbox(1); }
  else if (e.key === "Home") { e.preventDefault(); void goLightbox(0); }
  else if (e.key === "End") { e.preventDefault(); void goLightbox(lightboxCount() - 1); }
}
$("lightbox-content").content.getElementById("lb-close").addEventListener("click", closeLightbox);
$("lightbox-content").content.getElementById("lb-prev").addEventListener("click", () => stepLightbox(-1));
$("lightbox-content").content.getElementById("lb-next").addEventListener("click", () => stepLightbox(1));
$("lightbox").addEventListener("click", (e) => {
  if (e.target.id === "lightbox") closeLightbox();
});
$("lightbox-content").content.getElementById("lb-original").addEventListener("click", () => {
  const original = $("lb-original");
  if (!lbItem || original.getAttribute("aria-busy") === "true" || original.textContent === "已显示原图") return;
  const item = lbItem;
  const img = $("lb-img");
  globalThis.ReviewImages?.release(img);
  setLightboxOriginal("正在加载原图…", true);
  img.onload = () => {
    if (lbItem !== item) return;
    img.onload = img.onerror = null;
    setLightboxOriginal("已显示原图");
  };
  // 原图（RAW/HIF 已在服务端转 JPEG）；万一仍失败，回退到最高分辨率预览，而不是干停在"无法读取"
  img.onerror = () => {
    if (lbItem !== item) return;
    img.onload = img.onerror = null;
    setLightboxOriginal("原图");
    img.src = imgUrl(item.path, 1600);
    toast("原图无法直接加载，已显示最高分辨率预览");
  };
  img.src = originalUrl(item.path);
});

function photoOperationUndoAction(operationId) {
  const job = aiReviewData?.job_id;
  const generation = globalThis.TaskSwitch?.generation();
  if (!operationId || aiReviewData?.last_operation?.operation_id !== operationId ||
      !aiReviewData.last_operation.can_undo) return {};
  return {action:"撤销", fn:() => {
    if (document.body.dataset.view === "ai-review" && aiReviewData?.job_id === job &&
        globalThis.TaskSwitch?.generation() === generation &&
        aiReviewData.last_operation?.operation_id === operationId) void undoLatestPhotoOperation();
  }};
}

async function finishArchiveOperation(result, op, current, error, receipt) {
  if (!current()) return;
  if (error?.code === "ARCHIVE_CANCELLED") {
    toast("已停止安排后续照片；已完成的归档和撤销记录已保留。", 6000);
  } else if (error) {
    if (error.code === "ARCHIVE_INCOMPLETE") showArchiveIncomplete(null, error);
    toast(result?.failed?.length
      ? `${result.applied_groups || 0} 组已处理，${result.failed.length} 项未完成；可修复后重试。${result.failed[0].reason || ""}`
      : error.status === 409 && error.data?.problems
      ? "请先完成全部照片的确认或人工裁决，再执行写入。" : "归档未完成：" + error.message, 5000);
  }
  const latest = await fetchJSON(`/api/ai_review?job_id=${encodeURIComponent(op.job_id)}`, {timeoutMs:10000,cache:"no-store"});
  if (!current()) return;
  if (latest?.job_id !== op.job_id) throw Error("归档结果的任务归属不符");
  renderAiReview(latest);
  globalThis.OperationMenu?.finished();
  if (error) {
    if (error.data?.problems) showView("ai-review");
    if (error.code === "ARCHIVE_CANCELLED" && receipt?.completed > 0) {
      toast(`已停止后续。${op.mode === "move" ? "移动" : "复制"}完成：${receipt.completed} 张。`, photoOperationUndoAction(op.operation_id));
    }
    return;
  }
  if (result?.recovered) {
    toast(result.message || "归档文件已核对；未完成的照片可在确认后继续归档。", 6500);
    if (current() && typeof refreshTasks === "function") void refreshTasks();
    return;
  }
  if (op.pipeline) {
    if (!result.failed?.length && aiReviewCounts().complete) setStatus("任务完成 · 已归档", "done");
    const completed = receipt?.completed ?? result.results?.reduce((sum, item) => sum + (item.archived?.length || 0), 0) ?? 0;
    const verb = op.mode === "move" ? "移动" : "复制";
    if (result.failed?.length) toast(`${result.failed.length} 项未完成，已保留记录。`);
    else if (completed) toast(`${verb}完成：${completed} 张已${verb}到归档目录。`, photoOperationUndoAction(op.operation_id));
    else toast("没有需要归档的照片。");
  } else {
    if (result.failed?.length) toast(`${result.applied_groups || 0} 组已处理，${result.failed.length} 个文件写入失败；可修复后重试。`, 5000);
    else if (result.applied_groups > 0) toast(`已完成 ${result.applied_groups} 组${op.action}${result.skipped?.length ? `；${result.skipped.length} 组待复核` : ""}。`, 5000);
    else toast("没有照片被写入。", 3500);
    if (result.all_applied && !result.failed?.length) {
      const status = await fetchJSON(`/api/status?job_id=${encodeURIComponent(op.job_id)}`, {timeoutMs:10000,cache:"no-store"});
      if (!current()) return;
      enterDone(status);
    }
  }
  if (current() && typeof refreshTasks === "function") void refreshTasks();
}

globalThis.AcceptOperation?.configure({
  element: $,
  getData: () => aiReviewData, render: renderAiReview, update: updateAiReviewActions,
  busy: setAiBusy, toast, accepted: showAcceptedRatings,
  confirm: message => confirmDialog("解除接受评级等待", message)
});
globalThis.ArchiveOperation?.configure({
  element: $,
  getData: () => aiReviewData, complete: finishArchiveOperation, update: updateAiReviewActions,
  busy(on) { aiAcceptBusy = on; if (!on) setAiBusy(false); }, toast
});

globalThis.OperationCheck?.configure({
  element: $,
  getData: () => {
    const job = globalThis.TaskSwitch?.owner();
    return job ? aiReviewData?.job_id === job ? aiReviewData : lastSession?.job_id === job ? lastSession : {job_id:job} : null;
  },
  busy: () => aiAcceptBusy,
  toast,
  save: () => { if (typeof persistUiPreferences === "function") persistUiPreferences(); }
});

function reviewFileOperationSummary(mode, data) {
  const photos = data.photo_items || [];
  const archive = mode !== "rate";
  const check = globalThis.RatingWriteSource?.snapshot(data);
  const sourcePath = check?.sources?.map(source => source.folder).join(" · ") ||
    (lastSession?.job_id === data.job_id ? lastSession.folder : "");
  const inaccessible = check?.sources?.filter(source => /^(source_offline|source_missing|source_inaccessible)$/.test(source.code)) || [];
  const blockers = new Map((check?.blocked || []).map(item => [item.photo_id, item]));
  const complete = photo => photo.applied || !archive && ratingWriteCompleted(photo);
  const targets = photos.filter(photo => photo.can_write_rating && !complete(photo) &&
    (archive ? data.selection_config?.archive_layout !== "levels_0123" || Number.isInteger(photo.archive_level)
      : photoIdKnown(photo) && photo.rating_decision?.version));
  const affected = targets.filter(photo => blockers.has(photo.photo_id) || inaccessible.some(source => photo.path?.startsWith(source.folder + "/")));
  // 已接受但缺少原片身份的照片：后端写星／归档时会以「无法确认原片身份」拒绝（rating_decisions_v2 identity_conflict、
  // _apply_scored_group verified_photo_id），因此计入受阻而不是从三格里消失。
  const identityUnknown = photos.filter(photo => !complete(photo) && !photoIdKnown(photo) && photo.rating_decision?.version
    && (!archive || data.selection_config?.archive_layout !== "levels_0123" || Number.isInteger(photo.archive_level)));
  const reasons = new Set(affected.map(photo => blockers.get(photo.photo_id)?.reason || "原片目录无法访问"));
  if (identityUnknown.length) reasons.add("无法确认原片身份");
  const sourceChecked = check || !data.source_location_available;
  const ready = sourceChecked ? targets.length - affected.length : 0;
  const readyToPreserve = !archive && sourceChecked ? targets.filter(photo => photo.preserve_original).length
    - affected.filter(photo => photo.preserve_original).length : 0;
  // 规格 06 §三.7：打星时「本次可处理」=已接受（不含保留原星级）−受阻；保留原星级单独计数，受阻也不重复计入。
  // ready 仍含「确认保留」的照片：它们需要由打星操作记录为已保留（后端 preserved），只是不改星级。
  const stuck = [...affected, ...identityUnknown];
  const blocked = archive ? stuck.length : stuck.filter(photo => !photo.preserve_original).length;
  return {ready, readyToPreserve, writable:ready - readyToPreserve, identityUnknown:identityUnknown.length,
    blocked, blockedPreserved:stuck.length - blocked, sourcePath, offline:inaccessible.map(source => source.folder).join(" · "),
    reason:[...reasons].join(" · ") || (!check && data.source_location_available ? "正在核对原片" : ""),
    kept:photos.filter(photo => photo.preserve_original).length,
    written:photos.filter(archive ? complete : photo => !photo.preserve_original && complete(photo)).length,
    pending:photos.filter(photo => !photo.score_accepted && !photo.preserve_original && !complete(photo) &&
      !photo.needs_review && photo.score_status !== "not_requested" && scoreComplete(photo.score)).length,
    failed:photos.filter(photo => photo.can_supplement && !scoreComplete(photo.score)).length,
    numeric:data.selection_config?.archive_layout === "levels_0123" && !["selected_root_v1","task_root_v2"].includes(data.archive_layout)};
}

globalThis.OperationMenu?.configure({
  getData: () => aiReviewData, busy: () => aiAcceptBusy,
  active: () => document.body.dataset.view === "ai-review", defaultMode:archiveAction,
  merged: () => !!aiReviewData?.merged, summary:reviewFileOperationSummary,
  destination: (data, root) => root === data.archive_parent ? archiveLocation(data).path || root : root,
  output: (data, root) => {
    const stars = [0, ...archiveStars(data.selection_config)];
    const actualRoot = root === data.archive_parent ? data.archive_root || root : root;
    if (data.selection_config?.archive_layout === "levels_0123" && !["selected_root_v1","task_root_v2"].includes(data.archive_layout) && root === data.archive_parent) {
      return `${archiveLocation(data).path}/0、1、2、3`;
    }
    return `${actualRoot}/${stars.reverse().map(star => star + "星").join("、")}`;
  },
  confirmMove: (count, path) => confirmDialog(`移动 ${count} 张照片？`,
    `原片和配对 RAW、XMP 会移到 ${path}，原位置不再保留。撤销会把文件搬回原位并恢复原星级。`,
    {ok:"确认移动", danger:true}),
  render: renderAiReview, execute: mode => applyAiDecisions(mode !== "rate", true), toast,
  savePreferences: () => { if (typeof persistUiPreferences === "function") persistUiPreferences(); }
});
globalThis.RatingWriteSource?.configure({
  element: $,
  data: () => aiReviewData, targets: data => pendingRatingWrites(data?.photo_items || []),
  active: () => document.body.dataset.view === "ai-review", busy: () => aiAcceptBusy, update: updateAiReviewActions, toast,
  async confirmLocation(result) {
    const body = document.createElement("div");
    body.innerHTML = '<div class="pathrow"><code></code></div><dl class="kv"></dl><p class="note">保留评级、断点和归档记录；不会自动写星、复制、移动或重新评分。这不更改应用数据目录。</p>';
    body.querySelector("code").textContent = result.folder;
    const counts = [["匹配", result.matched], ["缺失", result.missing], ["冲突", result.conflict], ["已归档", result.archived]];
    const list = body.querySelector("dl");
    for (const [label, value] of counts) {
      const term = document.createElement("dt"), count = document.createElement("dd");
      term.textContent = label; count.textContent = value ?? 0; list.append(term, count);
    }
    const actions = [{label:"取消", className:"btn", marker:"dlg-close", focus:true}];
    if (result.can_use) actions.push({label:"使用此位置", className:"btn primary", marker:"src-use", value:"use"});
    return await openGlobalDialog("重新定位原片", body, {actions}) === "use";
  },
  async refresh(task, current) {
    const latest = await fetchJSON(`/api/ai_review?job_id=${encodeURIComponent(task)}`, {cache:"no-store"});
    if (current() && latest.job_id === task && latest.ready) renderAiReview(latest, {reusePhotos:true});
  }
});

// =================================================================
// 启动
// =================================================================
async function bootstrap() {
  const route = (location.hash || "").slice(1);
  const view = SETTINGS_VIEWS.includes(route) || route === "stats" ? route : "landing";
  // macOS 外壳切换数据目录成功后带 ?switched=1&backup=0|1 重新载入（main.swift 成功分支）；只提示一次，随后去掉参数。
  const switched = location.search && typeof URLSearchParams === "function" ? new URLSearchParams(location.search) : null;
  const switchNotice = switched?.get("switched") === "1"
    ? switched.get("backup") === "1" ? "已切换数据目录，设置已备份。" : "已切换数据目录。" : "";
  if (typeof restoreUiPreferences === "function") await restoreUiPreferences();
  globalThis.SettingsPages?.applyAppearance();
  showView(view, false);
  history.replaceState({ view }, "", location.pathname + (view === "landing" ? "" : "#" + view));
  if (switchNotice && typeof toast === "function") toast(switchNotice);
  renderRecent();
  setStatus("引擎就绪", "idle");
  try {
    const data = await fetchJSON("/api/jobs");
    lastJobs = data.jobs || [];
    globalThis.TaskParts?.updateJobs(lastJobs, data.projects);
    if ($("folder-input").value.trim()) globalThis.TaskParts?.restoreHome(data.active_job);
    renderRecent();
    renderLandingResume(lastJobs);
  } catch (error) {
    setStatus("任务记录暂时无法读取，可从全部任务重试", "waiting");
  }
  await globalThis.Onboarding?.init();
}

// =================================================================
// 相机水印导出弹窗
// =================================================================
const WM_TEMPLATES = [
  {id:"parity_classic", name:"经典白边", style:""},
  {id:"parity_bar", name:"参数条", style:"bar"},
  {id:"parity_corner", name:"角标", style:"corner"},
  {id:"parity_film", name:"胶片边框", style:"film"},
];
const WM = {viewSeq:0, previewSeq:0, previewIdx:0, totalWinners:0, pollHandle:null, isExporting:false,
  pollSeq:0,
  template:WM_TEMPLATES[0], status:"idle", generation:undefined, jobId:"", ready:false,
  starting:false, notifyPending:false};

const watermarkDialog = $("wm-modal");
const watermarkContent = watermarkDialog.firstElementChild;
const wmField = id => watermarkContent.querySelector("#" + id);

function wmCurrent(view) {
  return view === WM.viewSeq && WM.generation === globalThis.TaskSwitch?.generation()
    && WM.jobId === (globalThis.TaskSwitch?.owner() || lastSession?.job_id);
}

function wmPreviewControls() {
  wmField("wm-prev").disabled = WM.previewIdx <= 0;
  wmField("wm-next").disabled = WM.previewIdx + 1 >= WM.totalWinners;
  wmField("wm-start").disabled = !WM.ready || WM.isExporting || WM.starting || !WM.totalWinners;
  for (const button of wmField("wm-template-grid").querySelectorAll("button")) {
    button.setAttribute("aria-pressed", String(button.dataset.template === WM.template.id));
  }
  wmField("wm-preview-frame").className = `wm-prev ${WM.template.style}`.trim();
  wmField("wm-start").dataset.tip = `为 ${WM.totalWinners} 张胜出照片生成水印副本`;
}

async function wmRefreshPreview() {
  const view = WM.viewSeq;
  const sequence = ++WM.previewSeq;
  wmField("wm-preview-img").hidden = true;
  wmField("wm-preview-title").textContent = "正在读取预览…";
  wmField("wm-camera").textContent = "";
  wmField("wm-params").textContent = "";
  try {
    const res = await fetchJSON("/api/watermark/preview", {
      method:"POST", body:JSON.stringify({preview_index:WM.previewIdx, metadata_only:true}),
    });
    if (!wmCurrent(view) || sequence !== WM.previewSeq || !watermarkDialog.open) return;
    WM.totalWinners = res.total_winners;
    WM.previewIdx = res.preview_index;
    const img = wmField("wm-preview-img");
    img.src = "data:image/jpeg;base64," + res.thumbnail_b64;
    img.hidden = false;
    wmField("wm-preview-title").textContent = `${res.source_name} · ${WM.previewIdx + 1} / ${WM.totalWinners}`;
    wmField("wm-camera").textContent = res.camera_caption || "";
    wmField("wm-params").textContent = res.parameters_caption || "";
    wmPreviewControls();
  } catch (error) {
    if (!wmCurrent(view) || sequence !== WM.previewSeq) return;
    wmField("wm-preview-title").textContent = `预览失败：${error.message}`;
  }
}

function wmOpen() {
  const dialog = watermarkDialog;
  if (dialog.open || globalThis.TaskSwitch?.blocked()) return;
  const view = ++WM.viewSeq;
  const generation = globalThis.TaskSwitch?.generation();
  if (WM.generation !== generation || WM.jobId !== lastSession?.job_id) {
    WM.template = WM_TEMPLATES[0];
    WM.notifyPending = false;
  }
  WM.generation = generation;
  WM.jobId = lastSession?.job_id;
  WM.previewIdx = 0;
  WM.totalWinners = 0;
  WM.ready = WM.isExporting = WM.starting = false;
  clearTimeout(WM.pollHandle);
  const picker = wmField("wm-template-grid");
  picker.replaceChildren(...WM_TEMPLATES.map(template => {
    const button = document.createElement("button");
    button.className = "wm-tpl";
    button.dataset.uiAct = "wm-tpl";
    button.dataset.uiArg = String(WM_TEMPLATES.indexOf(template));
    button.dataset.template = template.id;
    button.dataset.tip = "切换水印模板；预览不写原片";
    button.textContent = template.name;
    button.addEventListener("click", () => {
      WM.template = template;
      wmPreviewControls();
    });
    return button;
  }));
  wmField("wm-progress").hidden = true;
  wmField("wm-start").hidden = false;
  wmField("wm-stop").hidden = wmField("wm-open-out").hidden = true;
  wmField("wm-cancel").textContent = "关闭";
  wmPreviewControls();
  dialog.append(watermarkContent);
  dialog.showModal();
  wmField("wm-close").focus();
  wmPoll(view).then(() => { if (wmCurrent(view) && dialog.open) wmRefreshPreview(); });
}

function wmClose() {
  ++WM.previewSeq;
  if (!WM.notifyPending && !WM.isExporting && !WM.starting) {
    ++WM.viewSeq;
    clearTimeout(WM.pollHandle);
  }
  if (watermarkDialog.open) watermarkDialog.close();
  watermarkContent.remove();
}

async function wmStart() {
  if (wmField("wm-start").disabled || WM.starting) return;
  const view = WM.viewSeq;
  WM.starting = true;
  wmPreviewControls();
  try {
    const response = await fetchJSON("/api/watermark/start", {
      method:"POST", body:JSON.stringify({template:WM.template.id}),
    });
    if (!response.ok) throw new Error(response.error || "没有确认水印导出已启动");
    if (wmCurrent(view)) WM.notifyPending = true;
  } catch (error) {
    if (wmCurrent(view)) toast(`未确认水印导出已启动：${error.message}`);
  } finally {
    if (wmCurrent(view)) {
      WM.starting = false;
      wmPoll(view);
    }
  }
}

async function wmPoll(view) {
  if (!wmCurrent(view)) return;
  const sequence = ++WM.pollSeq;
  clearTimeout(WM.pollHandle);
  try {
    const status = await fetchJSON("/api/watermark/status");
    if (!wmCurrent(view) || sequence !== WM.pollSeq) return;
    const done = status.done || 0;
    const total = status.total || 0;
    const exported = status.ok || 0;
    const running = status.status === "running";
    const progress = wmField("wm-progress-bar");
    const percent = total ? Math.round(done / total * 100) : 0;
    WM.ready = true;
    WM.isExporting = running;
    wmField("wm-progress").hidden = status.status === "idle";
    progress.setAttribute("aria-valuenow", String(percent));
    progress.firstElementChild.style.width = `${percent}%`;
    wmField("wm-start").hidden = running || status.status === "done";
    wmField("wm-stop").hidden = !running;
    wmField("wm-stop").disabled = !!status.cancel_requested;
    wmField("wm-open-out").hidden = running || !exported;
    wmField("wm-cancel").textContent = running ? "收起" : "关闭";
    wmPreviewControls();
    let message = "";
    if (running) {
      message = `${status.cancel_requested ? "正在停止" : "正在导出"} ${done} / ${total}…`;
      WM.pollHandle = setTimeout(() => wmPoll(view), 500);
    } else if (status.status === "done") {
      message = `已导出 ${exported} 张 JPEG 副本。同名文件会自动加编号。`;
    } else if (status.status === "cancelled") {
      message = `已停止，已导出的 ${exported} 张保留。`;
    } else if (status.status === "error") {
      message = `导出失败，已导出的 ${exported} 张保留。`;
    }
    if (status.failed_count) message += ` · ${status.failed_count} 张失败`;
    if (status.error) message += ` · ${status.error}`;
    wmField("wm-progress-text").textContent = message;
    if (!running && WM.notifyPending && status.status !== "idle") {
      WM.notifyPending = false;
      if (status.status === "done") {
        const jobId = WM.jobId;
        toast(`水印导出完成：${exported} 张。`, {action:"打开导出文件夹", fn:() => wmOpenOut(jobId)});
      }
    }
  } catch (error) {
    if (!wmCurrent(view) || sequence !== WM.pollSeq || error.code === "SWITCH_SUPERSEDED") return;
    WM.ready = false;
    wmField("wm-progress").hidden = false;
    wmField("wm-progress-text").textContent = "暂时无法读取导出进度，正在重试…";
    wmPreviewControls();
    WM.pollHandle = setTimeout(() => wmPoll(view), 1500);
  }
}

async function wmStop() {
  const view = WM.viewSeq;
  wmField("wm-stop").disabled = true;
  try { await fetchJSON("/api/watermark/cancel", {method:"POST"}); }
  catch (error) { if (wmCurrent(view)) toast(`停止失败：${error.message}`); }
  if (wmCurrent(view)) wmPoll(view);
}

async function wmOpenOut(jobId = WM.jobId) {
  if (jobId !== (globalThis.TaskSwitch?.owner() || lastSession?.job_id)) {
    toast("请先重新打开导出水印的任务。");
    return;
  }
  try { await fetchJSON("/api/watermark/open_out_dir", {method:"POST"}); }
  catch (error) { toast(`打开失败：${error.message}`); }
}

$("btn-watermark").addEventListener("click", wmOpen);
wmField("wm-close").addEventListener("click", wmClose);
wmField("wm-cancel").addEventListener("click", wmClose);
wmField("wm-start").addEventListener("click", wmStart);
wmField("wm-stop").addEventListener("click", wmStop);
wmField("wm-open-out").addEventListener("click", () => wmOpenOut());
for (const [id, delta] of [["wm-prev", -1], ["wm-next", 1]]) {
  wmField(id).addEventListener("click", () => {
    const index = WM.previewIdx + delta;
    if (index < 0 || index >= WM.totalWinners) return;
    WM.previewIdx = index;
    wmPreviewControls();
    wmRefreshPreview();
  });
}
watermarkDialog.addEventListener("cancel", event => { event.preventDefault(); wmClose(); });
watermarkDialog.addEventListener("click", event => { if (event.target === event.currentTarget) wmClose(); });

watermarkContent.remove();

bootstrap();

// =================================================================
// 多任务：右下角任务胶囊 + 任务列表面板（v20261012g）
// 后端 /api/jobs 全量任务列表；/api/activate 切换当前激活任务；
// /api/cancel_all 取消全部；/api/cancel_job 取消单个。
// =================================================================
const TASK_RUNNING = ["queued", "pending", "checking", "scanning", "hashing", "grouping", "paused"];
// 引擎已跑完、正在等用户操作（AI 复核 / 初筛确认），不算"完成"也不算"进行中"
const TASK_NEEDS_REVIEW = ["done(ai-review)", "done(prescreen)"];
const TASK_PHASE = {
  prescreen: ["待确认初筛", "初筛完成，待确认", "去确认"],
  selection: ["待选片", "分组完成，待选片", "继续选片"],
  "ai-review": ["待确认结果", "评价完成，待确认", "查看结果"],
  write: ["待处理文件", "选片完成，待处理文件", "查看处理"],
  complete: ["已完成", "任务完成", "查看结果"],
  verify: ["待核查", "请查看结果，核对处理状态", "查看结果"],
};
function taskPhase(j) {
  return j.session_phase || (j.status === "done(prescreen)" ? "prescreen"
    : j.status === "done(ai-review)" ? (j.engine === "tycoon" ? "ai-review" : "selection")
    : "verify");
}
function taskNeedsReview(j) { return !!j.status?.startsWith("done") && taskPhase(j) !== "complete"; }
function taskPhaseWords(j) {
  if (taskPhase(j) === "write") {
    const action = j.mode === "rate" ? "写星" : j.mode === "move" ? "移动" : "复制";
    return [`待${action}`, `选片完成，待${action}`, `去${action}`];
  }
  return TASK_PHASE[taskPhase(j)] || TASK_PHASE.verify;
}
// complete is supplied by the backend after checking current decision/write versions.
function taskIsComplete(j) {
  return ["rate", "copy", "move"].includes(j.mode) && j.status === "done"
    && j.session_phase === "complete" && !j.worker_active
    && !["pending", "running"].includes(j.review_rerate?.status);
}
function taskCollectionComplete(jobs) {
  if (!jobs.length || !jobs.every(taskIsComplete)) return false;
  const counts = new Map();
  for (const job of jobs) if (job.project_id) counts.set(job.project_id, (counts.get(job.project_id) || 0) + (job.merged ? job.child_job_ids?.length || 0 : 1));
  return jobs.every(job => !job.project_id || counts.get(job.project_id) === job.part_count);
}
function taskCompletionLabel(j) {
  return j.mode === "rate" ? "已写星" : j.mode === "move" ? "已移动" : j.mode === "copy" ? "已复制" : "已完成";
}

// Display parents without replacing the physical list used for task ownership and cleanup.
function taskDisplayJobs(jobs, projects = globalThis.TaskParts?.projectInfo?.() || {}) {
  const seen = new Set();
  return jobs.flatMap(job => {
    const info = projects[job.project_id];
    if (!job.project_id || !(info?.merged || job.project_merged) || !info?.task) return [job];
    if (seen.has(job.project_id)) return [];
    seen.add(job.project_id);
    return [info.task];
  });
}

const TASK_BADGE = {
  queued: ["排队中", "task-badge-pending"],
  "part-paused": ["已暂停", "task-badge-pending"],
  pending: ["排队中", "task-badge-pending"],
  checking: ["校验中", "task-badge-running"],
  scanning: ["分析中", "task-badge-running"],
  hashing: ["分析中", "task-badge-running"],
  grouping: ["分组中", "task-badge-running"],
  picking: ["组内选优", "task-badge-running"],
  scoring: ["评分中", "task-badge-running"],
  paused: ["等待选择模型", "task-badge-review"],
  "done(ai-review)": ["待你复核", "task-badge-review"],
  "done(prescreen)": ["待你确认", "task-badge-review"],
  done: ["已完成", "task-badge-done"],
  error: ["失败", "task-badge-error"],
  cancelled: ["已取消", "task-badge-cancelled"],
  interrupted: ["已中断", "task-badge-error"],
};
let tasksPollHandle = null;
let lastJobs = [];
let tasksRefreshPending = false;
let tasksClearPending = false;

function taskIsRunning(j) { return TASK_RUNNING.includes(j.status); }
function taskCanDelete(j) {
  return j.deletable !== false && !j.worker_active && !taskNeedsReview(j)
    && !["pending", "running"].includes(j.review_rerate?.status)
    && ["done", "error", "cancelled", "interrupted"].includes(j.status);
}
function taskHasApiError(j) {
  return j.status === "error" && (typeof j.api_error === "boolean" ? j.api_error : (j.engine === "tycoon" && /API|限流|余额|认证|insufficient_quota|rate.limit|authentication|timeout|请求失败/i.test(j.error || "")));
}

async function refreshTasks() {
  if (tasksRefreshPending) return;
  tasksRefreshPending = true;
  try {
    const data = await fetchJSON("/api/jobs", {timeoutMs: 5000});
    lastJobs = data.jobs || [];
    globalThis.TaskParts?.updateJobs(lastJobs, data.projects);
    if (!globalThis.TaskSwitch?.owner() && data.active_job?.startsWith("project:") && globalThis.TaskParts?.activeId() !== data.active_job) {
      const child = lastJobs.find(j => `project:${j.project_id}` === data.active_job);
      if (child) globalThis.TaskParts?.adopt({...child, job_id:data.active_job, part_index:0, merged:true});
    }
    for (const job of lastJobs) {
      const notice = JSON.stringify([job.job_id, "source_offline"]);
      if (job.source_offline && taskIsRunning(job) && !notifiedJobStates.has(notice)) {
        notifiedJobStates.add(notice);
        try { localStorage.setItem(TASK_NOTICE_STORAGE, JSON.stringify([...notifiedJobStates].slice(-300))); } catch {}
        toast("原照片磁盘已断开，任务继续使用本机缓存分析；写入原片需要重新连接磁盘。", 6500);
      }
    }
    renderLandingResume(lastJobs);
    renderRunningJob(lastJobs);
    renderApiConfigurationNotice(lastJobs);
    if (!tasksClearPending) {
      updateBackgroundStartNotice(lastJobs);
      detectJobTransitions(lastJobs);
    }
    const panel = $("task-panel");
    if (panel && !panel.classList.contains("hidden")) renderTaskList(lastJobs);
  } catch (error) {
    console.warn("任务列表刷新失败:", error);
  } finally {
    tasksRefreshPending = false;
  }
}

// ---- 后台任务状态跳变 → 主动弹窗 ----
// 每次状态结果提醒一次；首次打开时也提示待复核和失败的任务。
let prevJobStates = new Map();
let notifiedJobStates = new Set();
const TASK_NOTICE_STORAGE = "shiguang.task-notices.v1";
try {
  const saved = JSON.parse(localStorage.getItem(TASK_NOTICE_STORAGE) || "[]");
  if (Array.isArray(saved)) notifiedJobStates = new Set(saved.filter(key => {
    try { return typeof key === "string" && Array.isArray(JSON.parse(key)); } catch { return false; }
  }));
} catch {}
let taskNotifyArmed = false;
let taskNotifyShowing = false;
const taskNotifyQueue = [];

let backgroundStartNotice;
function updateBackgroundStartNotice(jobs) {
  const visibleJob = document.body.dataset.view === "processing" ? processingJobId : "";
  if (backgroundStartNotice && !jobs.some(job => job.job_id === backgroundStartNotice.dataset.job &&
      job.worker_active && job.job_id !== visibleJob)) {
    backgroundStartNotice.remove();
    backgroundStartNotice = null;
  }
  const started = jobs.find(job => job.worker_active && job.job_id !== visibleJob &&
    ["checking", "scanning", "hashing", "grouping"].includes(job.status) &&
    ["queued", "pending"].includes(prevJobStates.get(job.job_id)));
  if (!started || backgroundStartNotice) return;
  const notice = $("task-start-notice").content.firstElementChild.cloneNode(true);
  const close = () => {
    notice.remove();
    if (backgroundStartNotice === notice) backgroundStartNotice = null;
  };
  notice.dataset.job = started.job_id;
  const name = started.task_name || basename(started.folder) || "照片任务";
  notice.querySelector("[data-notice-task]").textContent = started.part_index
    ? `${name} · ${workspaceTaskPartName(started.part_index)}` : name;
  notice.querySelector('[data-ui-act="notice-later"]').onclick = () => {
    close();
    toast("稍后提醒。任务继续运行。");
  };
  notice.querySelector('[data-ui-act="notice-open"]').onclick = () => {
    close();
    openTaskPanel(started.job_id);
  };
  $("banners").append(notice);
  backgroundStartNotice = notice;
}

function taskNoticeKey(j) {
  return JSON.stringify([j.job_id, j.status, j.status === "paused" ? j.paused_at || 0 : j.finished_at || 0]);
}

function detectJobTransitions(jobs) {
  for (const j of jobs) {
    const prev = prevJobStates.get(j.job_id);
    // 只有明确的账户问题自动弹窗；完成、审核拒绝及其他错误使用页面提示。
    if (!taskRequiresApiDecision(j)) continue;
    const key = taskNoticeKey(j);
    if (notifiedJobStates.has(key) || taskNotifyQueue.some((item) => taskNoticeKey(item) === key)) continue;
    taskNotifyQueue.push(j);
  }
  taskNotifyArmed = true;
  prevJobStates = new Map(jobs.map((j) => [j.job_id, j.status]));
  drainTaskNotify();
}

function drainTaskNotify() {
  if (taskNotifyShowing) return;
  // Keep historical pauses discoverable in Tasks. Only interrupt the task already open.
  if (document.body.dataset.view !== "processing" || !processingJobId) return;
  // 已有别的确认框开着（初筛确认等）时先让位，下一轮轮询再弹
  if (document.querySelector("dialog[open]")) return;
  const j = lastJobs.find(job => job.job_id === processingJobId);
  if (j?.status !== "paused" || !taskRequiresApiDecision(j)) return;
  const key = taskNoticeKey(j);
  const queued = taskNotifyQueue.findIndex(item => taskNoticeKey(item) === key);
  if (queued < 0 || notifiedJobStates.has(key)) return;
  taskNotifyQueue.splice(queued, 1);
  notifiedJobStates.add(taskNoticeKey(j));
  try { localStorage.setItem(TASK_NOTICE_STORAGE, JSON.stringify([...notifiedJobStates].slice(-300))); } catch {}
  taskNotifyShowing = true;
  showTaskNotifyDialog(j).catch((error) => {
    toast("任务操作失败：" + error.message);
  }).finally(() => {
    taskNotifyShowing = false;
    drainTaskNotify();
  });
}

async function showTaskNotifyDialog(j) {
  if (taskRequiresApiDecision(j)) return showModelDecision(j);
  const folder = shortenHome(j.folder || "") || "(无路径)";
  let title, body, primaryText, secondaryText;
  if (j.status === "error" || j.status === "interrupted") {
    title = j.status === "error" ? "任务失败" : "任务已中断";
    body = `${folder}\n${j.error || "处理过程中出错，可尝试恢复。"}`;
    primaryText = "恢复任务";
    secondaryText = "知道了";
  } else if (taskNeedsReview(j)) {
    const phase = taskPhaseWords(j);
    title = phase[1];
    body = `${folder}\n${phase[1]}。`;
    primaryText = phase[2];
    secondaryText = "稍后";
  } else {
    title = taskIsComplete(j) ? taskCompletionLabel(j) : "任务结果";
    body = `${folder}\n${taskIsComplete(j) ? taskCompletionLabel(j) : "请查看当前处理状态"}。`;
    primaryText = "查看结果";
    secondaryText = "知道了";
  }
  const go = await notifyDialog(title, body, primaryText, secondaryText);
  if (!go) return;
  if (j.status === "error" || j.status === "interrupted") await resumeTask(j.job_id);
  else await enterTask(j.job_id);
}

async function resumeTask(jobId) {
  if (jobId.startsWith("project:")) return enterTask(jobId);
  const job = lastJobs.find(j => j.job_id === jobId);
  if (!job) { toast("任务记录已变化，请打开全部任务重试"); return; }
  if (taskRequiresApiDecision(job)) return showModelDecision(job);
  if (job.status === "paused") return toast("请重新打开软件后从断点继续。");
  if (job.worker_active) { toast("正在保存断点，请稍候"); return; }
  if (resumeDialogPromise) return resumeDialogPromise;
  resumeDialogPromise = openResumeConfirmation(job);
  try { await resumeDialogPromise; }
  finally { resumeDialogPromise = null; }
}

let resumeDialogPromise = null;

function latestResumableJob(jobs) {
  jobs = taskDisplayJobs(jobs);
  const stopped = jobs.filter(j => ["cancelled", "interrupted", "error"].includes(j.status));
  const latest = stopped
    .sort((a,b) => Math.max(b.finished_at || 0,b.started_at || 0,b.created_at || 0)
      - Math.max(a.finished_at || 0,a.started_at || 0,a.created_at || 0))[0];
  return latest?.project_id ? stopped.filter(j => j.project_id === latest.project_id)
    .sort((a,b) => a.part_index-b.part_index)[0] : latest;
}

function renderRunningJob(jobs) {
  const chip = $("running-job");
  const inView = jobs.find(job => job.job_id === processingJobId && document.body.dataset.view === "processing");
  let job = inView || jobs.find(job => job.active && taskIsRunning(job)) || jobs.find(taskIsRunning)
    || jobs.find(job => job.active && (taskNeedsReview(job) || ["cancelled", "part-paused", "interrupted"].includes(job.status)));
  // 分部分任务：排队中的后续部分不能盖过同一任务里正在处理的部分（芯片要指向真正在跑的那一部分）。
  const working = item => taskIsRunning(item) && !["queued", "pending", "paused"].includes(item.status);
  if (job && !inView && job.project_id && !working(job)) {
    job = jobs.find(item => item.project_id === job.project_id && working(item)) || job;
  }
  chip.hidden = !job;
  if (!job) return;
  const stopped = ["cancelled", "interrupted"].includes(job.status);
  const paused = ["paused", "part-paused"].includes(job.status);
  const apiPaused = paused && (Boolean(job.api_error) || String(job.error_kind || "").startsWith("api_"));
  const progress = job.display_progress;
  const scoring = job.ai_stage === "scoring";
  const done = (scoring ? job.scoring_progress?.scored ?? job.ai_done : progress?.done ?? job.done) || 0;
  const total = (scoring ? job.ai_total : progress?.total ?? job.total) || 0;
  const ready = taskNeedsReview(job) || (scoring && total > 0 && done >= total);
  const folder = job.folder ? basename(job.folder) : job.job_id;
  const label = job.part_index ? `${folder} · 第 ${job.part_index} 部分` : folder;
  chip.dataset.job = job.job_id;
  chip.querySelector(".lbl").textContent = `${label} · `;
  chip.querySelector(".dot").classList.toggle("paused", stopped || paused || ready || job.status === "error");
  chip.querySelector(".num").textContent = stopped ? "已中止" : apiPaused ? "API 暂停" : paused ? "已暂停"
    : job.status === "error" ? "处理失败" : ready ? "待确认" : total ? `${done} / ${total}` : "准备中";
}

function renderLandingResume(jobs) {
  jobs = taskDisplayJobs(jobs);
  const box = $("landing-resume");
  if (!box) return;
  const job = jobs.find(j => j.active && (taskIsRunning(j) || taskNeedsReview(j) || j.status === "paused"))
    || jobs.find(j => taskIsRunning(j) || j.status === "paused") || latestResumableJob(jobs)
    || jobs.find(taskNeedsReview);
  box.hidden = !job;
  const showTask = (task, button) => {
    button.dataset.job = task?.job_id || "";
    if (task) button.dataset.uiAct = button.id === "landing-resume-btn" ? "resume-current" : "task-enter";
    else delete button.dataset.uiAct;
  };
  const btn = $("landing-resume-btn");
  showTask(job, btn);
  const savingCheckpoint = Boolean(job?.worker_active && ["cancelled", "interrupted", "error"].includes(job.status));
  btn.disabled = savingCheckpoint;
  btn.textContent = savingCheckpoint ? "正在保存断点…" : "继续任务";
  const allTasks = $("landing-all-tasks");
  if (job) { allTasks.dataset.uiAct = "nav"; allTasks.dataset.uiArg = "tasks"; }
  else { delete allTasks.dataset.uiAct; delete allTasks.dataset.uiArg; }
  const modeName = {fast:"基础",expert:"专家",tycoon:"深度"};
  const setCover = (thumb, task) => {
    const url = task.previews?.[0]?.url;
    if (thumb.dataset.url === (url || "")) return;
    thumb.dataset.url = url || "";
    thumb.replaceChildren();
    if (url) {
      const cover = document.createElement("img");
      cover.alt = "";
      cover.loading = "lazy";
      cover.src = url;
      cover.addEventListener("error", () => cover.remove(), {once:true});
      thumb.append(cover);
    }
  };
  if (job) {
    setCover($("home-resume-cover"),job);
    $("home-resume-name").textContent = job.part_index ? `${basename(job.folder)} · 第 ${job.part_index} 部分` : basename(job.folder);
    const scored = job.engine === "tycoon";
    const stage = job.display_progress || {};
    const [done,total] = scored && job.ai_total ? [job.ai_done || 0,job.ai_total] : [stage.done || 0, stage.total || job.photo_count || 0];
    $("landing-resume-summary").textContent = savingCheckpoint ? "正在保存断点…"
      : ["cancelled","interrupted"].includes(job.status)
        ? Number(job.autosave_at) > 0 && job.autosave_status !== "保存失败" ? "已中止 · 断点已保存" : "已中止"
      : taskRequiresApiDecision(job) ? "API 请求失败，已暂停"
      : taskNeedsReview(job) ? (scored ? "评级完成 · 待人工确认" : "分析完成 · 待人工确认")
      : job.status === "error" ? stage.stage === "grouping" ? "本地分组中断" : "处理失败"
      : (doing => job.engine === "tycoon" && doing === "正在评级" ? "深度选片 · 正在评级" : `${modeName[job.engine] || "照片"}选片 · ${doing}`)(
        scored && job.status === "scoring" ? "正在评级" : stage.label || TASK_BADGE[job.status]?.[0] || "处理中");
    const showProgress = total > 0 && !stage.failed && job.status !== "error";
    $("home-resume-progress").style.width = `${showProgress ? Math.min(100, 100*done/total) : 0}%`;
    $("home-resume-count").textContent = showProgress ? `${done} / ${total} ${scored && job.ai_total ? "张已评级" : stage.unit || "张已处理"}` : "";
  }
  const recent = $("home-recent-tasks");
  const existing = new Map([...recent.children].map(node => [node.dataset.job, node]));
  const recentProjects = new Set([job?.project_id].filter(Boolean));
  const recentJobs = jobs.filter(task => {
    if (task.job_id === job?.job_id || recentProjects.has(task.project_id)) return false;
    if (task.project_id) recentProjects.add(task.project_id);
    return true;
  }).slice(0, 4);
  recentJobs.forEach((task, index) => {
    let row = existing.get(task.job_id);
    if (!row) {
      row = document.createElement("div");
      row.className = "trow";
      row.dataset.ui = "trow";
      row.dataset.job = task.job_id;
      row.innerHTML = '<div class="thumb"></div><div><div class="n"></div><div class="small muted"><span></span><span class="pill" style="height:18px"></span></div></div><button type="button" class="btn sm task-enter" data-tip="进入这个任务的当前阶段"></button>';
      row.querySelector("button").onclick = () => openHomeTask(task.job_id);
    }
    existing.delete(task.job_id);
    setCover(row.querySelector(".thumb"),task);
    row.querySelector(".n").textContent = basename(task.folder);
    row.querySelector(".small > span").textContent = `${modeName[task.engine] || "选片"} · ${task.photo_count || 0} 张 · `;
    const pill = row.querySelector(".pill");
    const complete = taskIsComplete(task);
    const paused = ["paused","part-paused","interrupted","cancelled","error"].includes(task.status);
    pill.textContent = (complete ? taskCompletionLabel(task) : TASK_BADGE[task.status]?.[0]) || "待处理";
    pill.className = `pill ${complete ? "ok" : paused ? "warn" : taskIsRunning(task) ? "blue" : "neutral"}`;
    const button = row.querySelector("button");
    showTask(task, button);
    button.dataset.uiArg = task.job_id;
    button.textContent = complete || taskNeedsReview(task) ? "查看结果" : paused ? "继续" : "进入";
    if (recent.children[index] !== row) recent.insertBefore(row, recent.children[index] || null);
  });
  existing.forEach(row=>row.remove());
}

function openHomeTask(id) {
  const job = taskDisplayJobs(lastJobs).find(task => task.job_id === id);
  if (!job) return;
  const stopped = ["cancelled","interrupted","error","paused"].includes(job.status) && !job.worker_active;
  (stopped ? resumeTask(id) : enterTask(id,{throwOnError:true})).catch(error => toast("打开任务失败：" + error.message));
}

async function openResumeConfirmation(job) {
  // 暂停原因的短标签：只翻译真实记录里的错误类型，未知类型沿用后端给出的原因。
  const resumePauseLabel = (task, fallback = "") => ({api_balance:"API 额度不足", api_authentication:"API 密钥无效",
    content_rejected:"内容审核拒绝"})[task.error_kind] || (task.status === "interrupted" ? "应用退出"
    : task.status === "cancelled" ? "已手动停止" : String(task.pause_reason || fallback || task.error || "未记录").split("\n")[0]);
  const resumeStamp = seconds => {
    if (!(seconds > 0)) return "";
    const t = new Date(seconds * 1000), two = n => String(n).padStart(2, "0");
    return `${two(t.getMonth() + 1)}-${two(t.getDate())} ${two(t.getHours())}:${two(t.getMinutes())}`;
  };
  const resumeSettingsLine = task => {
    const mode = ({fast:"基础", expert:"专家", tycoon:"深度"}[task.engine] || "选片") + "模式";
    if (task.engine !== "tycoon") return mode;
    const experiment = task.selection_config?.experiment_id || "baseline", side = task.score_image_side || 512;
    return experiment === "baseline" ? `${mode} · ${side} px · 标准三档`
      : `${mode} · ${side} px · ${({bilingual_reason:"标准三档 · 中文理由", five_grade:"五档评级", four_gates:"四门槛评级", dimensions:"逐维评分"})[experiment] || experiment}`;
  };
  const info = await fetchJSON(`/api/resume_info?job_id=${encodeURIComponent(job.job_id)}`);
  if (info.worker_active) { toast("正在保存断点，请稍候"); return; }
  const dialog = document.createElement("dialog");
  dialog.className = "resume-confirm";
  dialog.id = "resume-confirm";
  dialog.setAttribute("aria-labelledby", "resume-confirm-title");
  dialog.innerHTML = `<div class="dlg" data-ui="dialog"><div class="dlg-h"><h3 id="resume-confirm-title" data-ui="dialog-title"></h3><button type="button" class="iconbtn" data-resume="close" data-ui-act="dlg-close" aria-label="关闭">×</button></div>
    <div class="dlg-b"><p class="small muted resume-folder"></p><dl class="kv"><dt>断点</dt><dd class="resume-checkpoint"></dd><dt>暂停原因</dt><dd class="resume-reason"></dd><dt>沿用设置</dt><dd class="resume-settings"></dd></dl><p class="note">继续会沿用任务已有的设置和结果，只补未完成的部分。</p><label class="resume-model-label">模型<select class="input" aria-label="继续任务使用的模型"></select></label><p class="resume-source"></p><label class="resume-retry-label">重试次数<select class="input" aria-label="继续任务重试次数"><option value="5">5 次</option><option value="10">10 次</option><option value="25">25 次</option><option value="0">此后不再提醒，持续重试</option></select></label><div class="panel resume-redo-panel" style="padding:14px;display:grid;gap:10px" hidden><b style="font-size:13.5px">重新分析</b><p class="note">另起一次分析。旧结果另存，不会被覆盖。</p><label class="check"><input type="checkbox" class="resume-use-current" checked>使用当前已保存的配置</label></div><p class="decision-cost"></p><p class="decision-error" role="alert"></p></div>
    <div class="dlg-f"><button type="button" class="btn" data-resume="close" data-ui-act="dlg-close">取消</button><button type="button" class="btn" data-resume="restart" data-ui-act="resume-redo">重新分析…</button><button type="button" class="btn primary" data-resume="go" data-ui-act="resume-confirm">确认继续</button></div></div>`;
  const restartButton = dialog.querySelector('[data-resume="restart"]');
  dialog.querySelector(".resume-folder").textContent = `${shortenHome(job.folder)} · ${(job.file_check_mode ?? job.selection_config?.file_check_mode ?? "content") === "filename" ? "文件名检查（快速）" : "内容检查（消耗时间）"}`;
  if (job.mode !== "rate") {
    const destination = document.createElement("p");
    destination.className = "task-archive-path";
    destination.textContent = `继续沿用本任务归档位置：${archiveDescription(job)}`;
    dialog.querySelector(".resume-folder").after(destination);
  }
  const reason = dialog.querySelector(".resume-reason");
  const progress = info.progress || {};
  const summary = [["groups", "批分组"], ["picks", "组推荐"], ["classified", "张已分类"]]
    .filter(([key]) => progress[key] > 0).map(([key, unit]) => `${progress[key]} ${unit}`).join("、");
  const saved = resumeStamp(job.autosave_at || job.paused_at);
  const scored = Number.isInteger(progress.scored) && (Object.values(progress).some(n => n > 0) || !info.can_resume)
    ? `${progress.scored} / ${info.photo_count || job.total || 0} 张已评级` : "";
  dialog.querySelector(".resume-checkpoint").textContent =
    [saved ? `${saved} 保存` : "已保存进度", scored, summary].filter(Boolean).join(" · ");
  // 已知的暂停类型用短标签，并保留后端给出的完整说明（例如不能继续的原因）。
  const label = resumePauseLabel(job, info.reason);
  reason.textContent = label === info.reason || !info.reason ? label : `${label}。${info.reason}`;
  dialog.querySelector(".resume-settings").textContent = resumeSettingsLine(job);
  let canResume = info.can_resume;
  let restart = false;
  let pending = false;
  const needsModels = job.engine === "tycoon" && !info.restore_only;
  const modelChoices = new Map();
  const modelErrors = {};
  let currentLoading = needsModels;
  let selectionChanged = false;
  let configChanged = false;
  const select = dialog.querySelector('[aria-label="继续任务使用的模型"]');
  const go = dialog.querySelector('[data-resume="go"]');
  const updateAction = () => {
    go.textContent = pending ? "正在恢复…" : restart ? "确认重新分析" : "确认继续";
    go.dataset.uiAct = restart ? "resume-redo-ok" : "resume-confirm";
    go.classList.toggle("danger", restart);
    go.classList.toggle("primary", !restart);
    go.disabled = pending || (restart ? info.can_restart === false : !canResume) ||
      (needsModels && (currentLoading || configChanged || !modelChoices.has(select.value)));
    restartButton.hidden = info.can_restart === false || info.restore_only === true;
    restartButton.textContent = restart ? "收起" : "重新分析…";
    dialog.querySelector(".resume-redo-panel").hidden = !restart;
    dialog.querySelector("h3").textContent = `继续「${job.task_name || basename(job.folder) || "任务"}」`;
    dialog.querySelector(".decision-cost").textContent = restart
      ? `将重新分析 ${info.photo_count || job.total || "全部"} 张照片，可能重复产生 API 费用。`
      : "已有成功结果保留；换模型只补未完成部分。新增照片不会加入本任务。API 调用可能产生费用。";
  };
  updateAction();
  const retries = dialog.querySelector('[aria-label="继续任务重试次数"]');
  retries.value = String(job.rate_limit_retries ?? 5);
  const updateModelSource = () => {
    const choice = modelChoices.get(select.value);
    dialog.querySelector(".resume-source").textContent = choice
      ? choice.provider_pool ? "按当前勾选供应商并发，每个供应商使用各自配置的模型。"
        : `${choice.source === "current" ? "当前配置" : "原任务配置"}：${choice.base_url}`
      : currentLoading ? "正在读取当前配置…" : "请选择配置和模型。";
    updateAction();
  };
  select.addEventListener("change", () => {
    selectionChanged = true;
    const choice = modelChoices.get(select.value);
    if (choice) dialog.querySelector(".resume-use-current").checked = choice.source === "current";
    updateModelSource();
  });
  // 「使用当前已保存的配置」= 当前配置；取消勾选 = 原任务配置（与模型列表的两个分组对应）。
  dialog.querySelector(".resume-use-current").addEventListener("change", event => {
    const source = event.target.checked ? "current" : "original";
    const model = modelChoices.get(select.value)?.model;
    const entries = [...modelChoices.entries()].filter(([, choice]) => choice.source === source);
    const match = entries.find(([, choice]) => choice.model === model) || entries[0];
    if (!match) { event.target.checked = !event.target.checked; return; }
    select.value = match[0]; selectionChanged = true; updateModelSource();
  });
  if (!needsModels) {
    dialog.querySelector(".resume-model-label").hidden = true;
    dialog.querySelector(".resume-retry-label").hidden = true;
  } else {
    select.add(new Option("请选择配置和模型", ""));
    const currentModel = $("llm-model-select")?.value || "";
    for (const source of ["current", "original"]) {
      fetchJSON(`/api/resume_models?job_id=${encodeURIComponent(job.job_id)}&source=${source}&current_model=${encodeURIComponent(currentModel)}`).then(data => {
        if (!dialog.isConnected) return;
        const config = data.sources?.find(item => item.source === source);
        if (!config || config.error) throw new Error(config?.error || "模型列表格式错误");
        if (source === "original" && config.same_as_current) return;
        const group = document.createElement("optgroup");
        group.label = source === "current" ? "当前配置" : "原任务配置";
        const previous = select.value;
        const choices = config.provider_pool
          ? [{id:config.model, label:`${source === "current" ? "当前勾选" : "原任务"}供应商并发（${config.models.length} 个配置）`}] : config.models;
        for (const model of choices) {
          const value = JSON.stringify([source, model.id]);
          modelChoices.set(value, {...config, model:model.id});
          group.appendChild(new Option(model.label || model.id, value));
        }
        select.appendChild(group);
        select.value = source === "current" && !selectionChanged && config.model
          ? JSON.stringify([source, config.model]) : previous;
      }).catch(err => {
        if (!dialog.isConnected) return;
        modelErrors[source] = `${source === "current" ? "当前配置" : "原任务配置"}模型列表加载失败：${err.message}`;
        dialog.querySelector(".decision-error").textContent = Object.values(modelErrors).join("；");
      }).finally(() => {
        if (!dialog.isConnected) return;
        if (source === "current") currentLoading = false;
        updateModelSource();
      });
    }
  }
  document.body.appendChild(dialog);
  await new Promise(resolve => {
    const close = () => { dialog.close(); dialog.remove(); resolve(); };
    dialog.addEventListener("cancel", e => { e.preventDefault(); if (!pending) close(); });
    dialog.addEventListener("click", async e => {
      const button = e.target.closest("[data-resume]");
      if (!button || button.hidden || button.disabled || pending) return;
      if (button.dataset.resume === "close") { close(); return; }
      if (button.dataset.resume === "restart") { restart = !restart; updateAction(); return; }
      if (go.disabled) return;
      pending = true;
      dialog.querySelectorAll("button").forEach(b => b.disabled = true);
      dialog.querySelector(".decision-error").textContent = "";
      go.textContent = "正在恢复…";
      try {
        const choice = modelChoices.get(select.value);
        const result = await fetchJSON("/api/resume", {method:"POST",body:JSON.stringify({
          job_id:job.job_id, model:needsModels ? choice.model : job.llm_model,
          ...(needsModels ? {config_source:choice.source, config_revision:choice.revision} : {}),
          rate_limit_retries:Number(retries.value), restart,
        })});
        close();
        const name = job.task_name || basename(job.folder) || "任务";
        const sameModel = !needsModels || choice?.model === (info.llm_model || job.llm_model);
        toast(restart ? `已按新参数重新分析「${name}」，旧结果另存。`
          : sameModel ? `已从断点继续「${name}」，沿用原设置和结果。` : `已从断点继续「${name}」，沿用已有结果，改用 ${choice.model}。`);
        await enterTask(result.job_id);
      } catch (err) {
        if (err.data?.config_changed) configChanged = true;
        if (err.data?.restart_required) {
          canResume = false;
          restart = false;
          reason.textContent = err.message;
        }
        dialog.querySelector(".decision-error").textContent = err.message;
        updateAction();
      } finally {
        pending = false;
        dialog.querySelectorAll("button").forEach(b => b.disabled = false);
        updateAction();
      }
    });
    dialog.showModal();
    if (!go.disabled) go.focus();
  });
}

// R-17：V4 已移除右下角浮动任务提示（#task-fab），运行时不再调用本函数；进度由顶栏 .runchip（renderRunningJob）
// 与「任务」页表达。函数暂留作旧前端测试的源码切片锚点与计数逻辑，后续统一清理。
function renderTaskFab(jobs) {
  jobs = taskDisplayJobs(jobs);
  const allComplete = taskCollectionComplete(jobs);
  const allWritten = allComplete && jobs.every(j => j.mode === "rate");
  // Count a split project once in the compact indicator.
  const projects = new Map(), separate = [];
  const priority = j=>j.status==="paused"?5:taskIsRunning(j)?4:taskNeedsReview(j)?3:["error","interrupted","cancelled","part-paused"].includes(j.status)?2:1;
  for(const job of jobs){if(!job.project_id)separate.push(job);else if(!projects.has(job.project_id)||priority(job)>priority(projects.get(job.project_id)))projects.set(job.project_id,job);}
  jobs = separate.concat([...projects.values()]);
  const fab = $("task-fab");
  if (!fab) return;
  const running = jobs.filter(taskIsRunning);
  const paused = jobs.filter(j => j.status === "paused");
  const review = jobs.filter(taskNeedsReview);
  const errCount = jobs.filter((j) => ["error", "interrupted", "cancelled", "part-paused"].includes(j.status)).length;
  const doneCount = jobs.filter(taskIsComplete).length;
  fab.classList.remove("is-running", "is-error", "is-review");
  if (paused.length > 0) {
    fab.classList.remove("hidden");
    fab.classList.add("is-review");
    $("task-fab-text").textContent = `${paused.length} 个任务等待选择`;
    $("task-fab-count").textContent = paused.length;
    $("task-fab-count").classList.remove("hidden");
  } else if (running.length > 0) {
    fab.classList.remove("hidden");
    fab.classList.add("is-running");
    $("task-fab-text").textContent = `${running.length} 个任务进行中`;
    $("task-fab-count").textContent = running.length;
    $("task-fab-count").classList.remove("hidden");
  } else if (review.length > 0) {
    fab.classList.remove("hidden");
    fab.classList.add("is-review");
    $("task-fab-text").textContent = `${review.length} 个任务待处理`;
    $("task-fab-count").textContent = review.length;
    $("task-fab-count").classList.remove("hidden");
  } else if (doneCount > 0 || errCount > 0) {
    fab.classList.remove("hidden");
    if (errCount > 0) fab.classList.add("is-error");
    $("task-fab-text").textContent = errCount > 0 ? `${errCount} 个任务待恢复` : allWritten ? "已写星" : allComplete ? "任务全部完成" : "还有任务待处理";
    $("task-fab-count").classList.add("hidden");
  } else {
    fab.classList.add("hidden");
  }
}

let workspaceTaskFolder = "";
let workspaceTaskQuery = "";
const workspaceTaskHistory = new Set();
const workspaceTaskScroll = new Map();

function workspaceTaskKey(job) {
  return job.project_id || job.job_id;
}

function workspaceTaskMode(job) {
  return {fast:"基础", expert:"专家", tycoon:"深度"}[job.engine] || "选片";
}

function workspaceTaskState(job) {
  if (taskIsComplete(job)) return {label:"已完成", tone:"ok", action:"查看结果", view:"done"};
  if (job.worker_active && ["cancelled","interrupted"].includes(job.status)) {
    return {label:"正在保存断点…", tone:"info", action:"查看进度"};
  }
  if (["paused","part-paused","cancelled","interrupted"].includes(job.status)) {
    const label = job.autosave_status === "保存失败" ? "已暂停 · 断点保存失败"
      : job.autosave_at > 0 || job.status === "paused" && job.paused_at > 0 ? "已暂停 · 断点已保存" : "已暂停";
    return {label, tone:"warn", action:"继续"};
  }
  if (job.status === "error") return {label:"分析失败", tone:"danger", action:"继续"};
  if (["queued","pending"].includes(job.status)) return {label:"排队中", tone:"", action:"开始"};
  if (taskIsRunning(job) || job.worker_active) {
    const stage = {grouping:"分组中",picking:"组内选优",scoring:"正在评级"};
    return {label:stage[job.ai_stage] || "正在分析", tone:"info", action:"查看进度", running:true};
  }
  if (taskPhase(job) === "prescreen") return {label:"初筛待复核", tone:"warn", action:"进入初筛复核", view:"prescreen"};
  const [label,,action] = taskPhaseWords(job);
  return {label:job.project_id && taskNeedsReview(job) ? "待人工确认" : label, tone:"warn",
    action:job.project_id && taskNeedsReview(job) ? "进入选片" : action};
}

function workspaceTaskPill(state) {
  return `<span class="pill ${state.tone}" data-ui="pill"><span class="d"></span>${escapeHtml(state.label)}</span>`;
}

function workspaceTaskCover(preview) {
  if (!preview?.url) return '<div class="ph-empty">待缓存</div>';
  return `<img class="art" data-ui="photo-img" src="${escapeHtml(preview.url)}" alt="" loading="lazy" decoding="async" style="object-fit:cover">`;
}

function workspaceTaskRecovery(key, jobs) {
  const resumeStamp = seconds => {
    if (!(seconds > 0)) return "";
    const t = new Date(seconds * 1000), two = n => String(n).padStart(2, "0");
    return `${two(t.getMonth() + 1)}-${two(t.getDate())} ${two(t.getHours())}:${two(t.getMinutes())}`;
  };
  // 恢复记录只读：开始分析、应用退出时保存的断点、每次继续或重新分析，均来自任务已保存的字段。
  const entries = jobs.flatMap(job => [
    ...(job.started_at > 0 ? [{job, item:{at:job.started_at, action:"start"}}] : []),
    ...(job.status === "interrupted" && job.autosave_at > 0 ? [{job, item:{at:job.autosave_at, action:"exit-saved"}}] : []),
    ...(job.resume_history || []).map(item => ({job,item})),
  ]).sort((a,b) => a.item.at - b.item.at);
  const history = entries.map(({job,item}) => {
    const part = job.project_id ? `第 ${job.part_index} 部分 · ` : "";
    const model = item.model ? ` · ${escapeHtml(item.model)}` : "";
    const action = item.action === "start" ? `开始分析，参数：${({fast:"基础", expert:"专家", tycoon:"深度"})[job.engine] || "选片"}${job.part_size ? `、每部分 ${job.part_size} 张` : ""}`
      : item.action === "exit-saved" ? "断点已保存（应用退出）"
      : item.action === "restart" ? `重新分析${model}` : `使用断点继续，沿用原参数${model}`;
    return `<div><time>${resumeStamp(item.at)}</time>${part}${action}</div>`;
  }).join("");
  return `<details class="disc" id="workspace-task-history" style="margin-top:14px" ${workspaceTaskHistory.has(key) ? "open" : ""}>
    <summary data-tip="只展开历史，不会重放任何操作">恢复记录</summary><div class="hist">${history || "<div>没有恢复记录。</div>"}</div></details>`;
}

function workspaceTaskPartName(index) {
  return `第${["","一","二","三","四","五","六","七","八","九","十"][index] || ` ${index} `}部分`;
}

function workspaceTaskPart(job) {
  const state = workspaceTaskState(job);
  const total = job.ai_stage === "scoring" ? job.ai_total : job.display_progress?.total ?? job.total;
  const done = (job.ai_stage === "scoring" ? job.scoring_progress?.scored ?? job.ai_done : job.display_progress?.done ?? job.done) || 0;
  const progress = job.status?.startsWith("done") ? 100 : total > 0 ? Math.min(100, Math.round(done * 100 / total)) : 0;
  const name = workspaceTaskPartName(job.part_index);
  const id = escapeHtml(job.job_id);
  return `<article class="pcard" data-ui="part-card" aria-label="${name}">
    <div class="thumb">${workspaceTaskCover(job.previews?.[0])}</div>
    <div class="n"><span>${name}</span>${workspaceTaskPill(state)}</div>
    <div class="bar ${state.running ? "brand" : ""}"><i style="width:${progress}%"></i></div>
    <div class="row"><span class="small muted num">${job.photo_count || 0} 张${state.running && total > 0 ? ` · ${done}/${total}` : ""}</span><span class="spacer"></span>
      ${state.running ? `<button type="button" class="btn sm quiet task-cancel" data-ui-act="task-cancel" data-job="${id}" data-tip="申请停止这一部分的分析；不是删除任务">取消</button>` : ""}
      <button type="button" class="btn sm task-enter ${state.running ? "primary" : ""}" data-ui-act="part-open" data-ui-arg="${job.part_index - 1}" data-job="${id}">${state.action}</button>
    </div></article>`;
}

function workspaceTaskDetail(entry, projectInfo) {
  if (!entry) return '<div class="empty"><h2>还没有任务</h2><p>回首页选择一个照片文件夹开始。</p><button type="button" class="btn primary" data-ui-act="nav" data-ui-arg="home">新建任务</button></div>';
  const {jobs, key, project, folder, name, photoCount} = entry;
  const job = jobs[0];
  const head = `<div class="head" style="margin-bottom:12px"><div><h1 style="font-size:22px">${escapeHtml(name)}</h1>
    <p class="sub">${workspaceTaskMode(job)}模式 · ${photoCount} 张${project ? ` · ${entry.partCount} 个部分` : ""}</p>
    <p class="small muted" style="word-break:break-all">${escapeHtml(folder)}</p></div>`;
  const history = workspaceTaskRecovery(key, jobs);
  if (project) {
    const info = projectInfo[project];
    const held = jobs.some(part => part.part_hold);
    const manage = held || jobs.some(part => part.worker_active || part.status === "queued");
    const unfinished = jobs.find(part => !part.status?.startsWith("done"));
    const pending = unfinished || jobs.find(part => info?.problem_parts?.includes(part.part_index));
    const projectId = escapeHtml(project);
    return `${head}<div class="row">
      ${manage ? `<button type="button" class="btn" id="workspace-task-management" data-ui-act="pause-all" data-project="${projectId}" data-action="${held ? "continue" : "pause"}" data-tip="请求暂停或继续这个项目的全部部分；是否停稳以保存状态为准">${held ? "继续全部" : "暂停全部"}</button>` : ""}
      <button type="button" class="btn ${info?.ready ? "primary" : ""}" id="workspace-task-merge" data-ui-act="merge" data-project="${projectId}" ${info?.ready ? "" : "disabled"} data-tip="所有部分分析完成后可合并结果；合并只汇总，不重新复制或移动照片">${info?.merged ? "查看合并任务" : "合并任务"}</button></div></div>
      ${info?.ready ? "" : `<div class="banner info" data-ui="banner" data-tone="info"><span>${unfinished
        ? `合并前，每个部分都需要完成分析。<b>${workspaceTaskPartName(unfinished.part_index)}</b>还没有完成。`
        : escapeHtml(info?.problems?.join("；") || "正在检查各部分能否合并。")}</span>
      ${pending ? `<div class="row"><button type="button" class="btn sm task-enter" id="workspace-task-check" data-ui-act="part-open" data-ui-arg="${pending.part_index - 1}" data-job="${escapeHtml(pending.job_id)}" data-tip="进入待检查的部分">查看待检查部分</button></div>` : ""}</div>`}
      <div class="parts-strip"><button type="button" class="iconbtn" data-ui="icon-button" data-ui-act="pcards-scroll" data-ui-arg="-1" aria-label="上一部分" data-tip="左右浏览部分卡片"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" aria-hidden="true"><path d="m15 5-7 7 7 7"/></svg></button>
      <div class="pcards" id="pcards">${jobs.map(workspaceTaskPart).join("")}</div>
      <button type="button" class="iconbtn" data-ui-act="pcards-scroll" data-ui-arg="1" aria-label="下一部分" data-tip="左右浏览部分卡片"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" aria-hidden="true"><path d="m9 5 7 7-7 7"/></svg></button></div>${history}`;
  }
  const state = workspaceTaskState(job);
  const id = escapeHtml(job.job_id);
  const isResume = state.action === "继续";
  const savedCount = Number(job.checkpoint_completed) || 0;
  const pausedSaved = ({api_balance:"上次因 API 额度不足暂停，已保存", api_authentication:"上次因 API 密钥无效暂停，已保存"})[job.error_kind];
  const reason = !isResume ? "" : pausedSaved && savedCount
    ? `${pausedSaved} ${savedCount} / ${job.total || photoCount} 张评级。`
    : job.pause_reason || job.error || "";
  const primaryLabel = isResume ? "继续任务" : state.action;
  return `${head}<div class="row">${taskCanDelete(job) ? `<button type="button" class="btn quiet task-delete" data-ui-act="task-delete" data-ui-arg="${id}" data-job="${id}" data-tip="删除这条任务记录；原照片、已处理结果和磁盘断点保留">删除任务记录</button>` : ""}
    ${state.running ? `<button type="button" class="btn quiet task-cancel" data-ui-act="task-cancel" data-job="${id}">取消</button>` : ""}
    <button type="button" class="btn primary ${isResume ? "task-resume" : "task-enter"}" data-ui-act="${isResume ? "task-resume" : state.view ? "nav" : "task-open"}" data-ui-arg="${isResume ? id : state.view || id}" data-job="${id}">${primaryLabel}</button></div></div>
    <div class="row" style="margin-bottom:12px">${workspaceTaskPill(state)}${reason ? `<span class="small muted">${escapeHtml(reason)}</span>` : ""}</div>
    <div class="album">${(job.previews || []).map(preview => `<div style="border-radius:8px;overflow:hidden;aspect-ratio:3/2">${workspaceTaskCover(preview)}</div>`).join("")}</div>${history}`;
}

function renderTaskList(jobs) {
  const list = $("task-list");
  if (!list || $("task-panel").classList.contains("hidden")) return;
  const entries = new Map();
  for (const job of jobs) {
    const key = workspaceTaskKey(job);
    if (!entries.has(key)) {
      const folder = job.folder || "";
      const title = job.task_name || basename(folder.replace(/\\/g, "/").replace(/\/$/, "")) || "未命名文件夹";
      entries.set(key, {key, folder, name:title, project:job.project_id, jobs:[], photoCount:0});
    }
    entries.get(key).jobs.push(job);
  }
  const months = new Map();
  const query = workspaceTaskQuery.trim();
  const search = query.normalize("NFKC").toLocaleLowerCase();
  const projects = globalThis.TaskParts?.projectInfo?.() || {};
  if (!entries.has(workspaceTaskFolder)) workspaceTaskFolder = entries.keys().next().value || "";
  for (const entry of entries.values()) {
    const latest = entry.jobs[0];
    entry.jobs.sort((a,b) => a.part_index - b.part_index);
    entry.photoCount = entry.jobs.reduce((count, job) => count + (job.photo_count || job.total || 0), 0);
    entry.partCount = Math.max(entry.jobs.length, ...entry.jobs.map(job => job.part_count || 0));
    if (search && ![entry.name,entry.folder].some(value => value.normalize("NFKC").toLocaleLowerCase().includes(search))) continue;
    const timestamp = latest.created_at || latest.started_at;
    const date = timestamp ? new Date(timestamp * 1000) : null;
    const month = date ? `${date.getFullYear()} 年 ${date.getMonth() + 1} 月` : "时间未记录";
    if (!months.has(month)) months.set(month, []);
    months.get(month).push(entry);
  }
  const directory = $("workspace-task-directory");
  const tree = [...months].map(([month, items]) => `<div class="tmonth" data-ui="task-month">${month}</div>${items.map(entry => {
    const job = projects[entry.project]?.task || entry.jobs.find(part => part.worker_active && taskIsRunning(part))
      || entry.jobs.find(part => !taskIsComplete(part)) || entry.jobs[0];
    return `<button type="button" class="titem" data-ui="task-item" aria-current="${workspaceTaskFolder === entry.key}" data-ui-act="task-sel" data-ui-arg="${escapeHtml(entry.key)}" data-tip="查看这个任务的部分和状态"><span class="n">${escapeHtml(entry.name)}</span><span class="small muted num">${entry.photoCount} 张</span>
      <span class="m">${workspaceTaskMode(job)} · ${escapeHtml(workspaceTaskState(job).label)}${entry.project ? ` · ${entry.partCount} 个部分` : ""}</span></button>`;
  }).join("")}`).join("");
  const empty = query ? `没有符合「${escapeHtml(query)}」的任务。` : "任务列表是空的。";
  updateWorkspaceTaskMarkup(directory, tree || `<div class="empty"><p>${empty}</p></div>`);
  const entry = entries.get(workspaceTaskFolder);
  if (updateWorkspaceTaskMarkup(list, workspaceTaskDetail(entry, projects))) {
    const strip = $("pcards");
    if (strip && entry) {
      strip.scrollLeft = workspaceTaskScroll.get(entry.key) || 0;
      strip.addEventListener("scroll", () => {
        if (strip.isConnected) workspaceTaskScroll.set(entry.key, strip.scrollLeft);
      }, {passive:true});
    }
    const history = $("workspace-task-history");
    if (history && entry) history.addEventListener("toggle", () => {
      if (!history.isConnected) return;
      if (history.open) workspaceTaskHistory.add(entry.key);
      else workspaceTaskHistory.delete(entry.key);
    });
    list.querySelectorAll("img").forEach(image => {
      const fallback = () => {
        const label = document.createElement("div");
        label.className = "ph-empty";
        label.textContent = "预览暂不可用";
        image.replaceWith(label);
      };
      if (image.complete && !image.naturalWidth) fallback();
      else image.addEventListener("error", fallback, {once:true});
    });
  }
  const cancelSlot = $("task-cancel-all-slot");
  updateWorkspaceTaskMarkup(cancelSlot, jobs.some(job => taskIsRunning(job) && job.status !== "paused") ?
    '<button type="button" id="task-cancel-all" class="btn danger" data-ui-act="cancel-all" data-tip="申请停止所有可取消的任务；不是删除任务或回滚文件">取消所有任务</button>' : "");
  $("task-clear-old").disabled = tasksClearPending || !jobs.length;
}

function updateWorkspaceTaskMarkup(node, markup) {
  // Signed previews rotate on each poll. The payload identifies the image,
  // so keep the existing nodes while only the signing timestamp changes.
  const signature = markup.replace(/(folder_preview\?token=\.[\w-]+|folder_preview\?token=[\w-]+)\.[\w-]+\.[\w-]+/g, "$1");
  if (node.workspaceTaskMarkup === signature) return false;
  const active = node.contains(document.activeElement) ? document.activeElement : null;
  const selector = active ? [...node.querySelectorAll("button,summary")] : [];
  const index = active ? selector.indexOf(active) : -1;
  node.innerHTML = markup;
  node.workspaceTaskMarkup = signature;
  if (index !== -1) {
    const buttons = [...node.querySelectorAll("button,summary")];
    const match = buttons.find(button => button.dataset.uiAct === active.dataset.uiAct &&
      button.dataset.uiArg === active.dataset.uiArg && button.dataset.job === active.dataset.job);
    (match || buttons[Math.min(index,buttons.length - 1)])?.focus({preventScroll:true});
  }
  return true;
}

async function deleteTasks(ids, {clearAll = false, reversible = false} = {}) {
  const tasksPage = reversible && document.body.dataset.view === "tasks";
  ids = [...new Set(ids.flatMap(id => id.startsWith("project:")
    ? taskDisplayJobs(lastJobs).find(job => job.job_id === id)?.child_job_ids || [] : [id]))];
  if (!ids.length || tasksClearPending) return;
  tasksClearPending = true;
  const button = $("task-clear-old");
  button.disabled = true;
  try {
    const job = lastJobs.find(item => item.job_id === ids[0]);
    const name = job?.task_name || basename(job?.folder) || "任务";
    const body = document.createDocumentFragment();
    if (clearAll) {
      const keep = document.createElement("b");
      keep.textContent = "原照片、已处理结果和磁盘断点都保留";
      body.append("待确认、待写入、暂停和已结束的任务都会从列表移除；运行中的会先请求停止。 ",
        keep, "，未写入的项不会执行，已完成的操作也不会撤销。");
    } else body.append("只从列表移除这条记录。原照片、已处理结果和磁盘断点保留。");
    const ok = await confirmDialog(clearAll ? "清空全部任务记录？" : `删除「${name}」的记录？`, body,
      {ok:clearAll ? "清空列表" : "删除记录", danger:true});
    if (!ok) return;
    let result;
    do {
      result = await fetchJSON("/api/delete_jobs", { method: "POST", body: JSON.stringify({
        job_ids:ids, clear_all:clearAll, ...(reversible ? {reversible:true} : {}),
      }) });
      if (result.pending?.length) {
        button.textContent = "正在停止并清空…";
        await new Promise(resolve => setTimeout(resolve, 750));
      }
    } while (clearAll && result.pending?.length);
    const removed = new Set(result.deleted);
    lastJobs = lastJobs.filter(j => !removed.has(j.job_id));
    for (let i = taskNotifyQueue.length - 1; i >= 0; i--) {
      if (removed.has(taskNotifyQueue[i].job_id)) taskNotifyQueue.splice(i, 1);
    }
    for (const id of removed) prevJobStates.delete(id);
    for (const key of notifiedJobStates) {
      try { if (removed.has(JSON.parse(key)[0])) notifiedJobStates.delete(key); } catch {}
    }
    try { localStorage.setItem(TASK_NOTICE_STORAGE, JSON.stringify([...notifiedJobStates].slice(-300))); } catch {}
    if (result.active_deleted) {
      stopJobPolling(); currentGroup = null; lastSession = null;
      if (!tasksPage) showView("landing");
      setStatus("引擎就绪", "idle");
    }
    renderTaskList(lastJobs); renderLandingResume(lastJobs);
    const message = clearAll ? "已清空任务列表。" : "已删除任务记录。";
    toast(message, result.undo_token ? {
      action:clearAll ? "恢复" : "撤销",
      ms:Math.max(6000, (result.undo_seconds - 2) * 1000),
      fn:async () => {
        try {
          await fetchJSON("/api/restore_task_list", {method:"POST", body:JSON.stringify({undo_token:result.undo_token})});
          await refreshTasks();
          toast("已恢复任务记录。");
        } catch (error) { toast("无法恢复任务记录：" + error.message); }
      },
    } : undefined);
    await refreshTasks();
  } catch (error) {
    toast("未能确认清理结果，请刷新任务列表后重试：" + error.message);
    await refreshTasks();
  }
  finally {
    tasksClearPending = false;
    button.textContent = "清空全部任务";
    button.disabled = !lastJobs.length;
  }
}

function openTaskPanel(jobId) {
  if (!$('lightbox').classList.contains('hidden')) closeLightbox();
  const owner = typeof jobId === "string" ? jobId : globalThis.TaskSwitch?.owner();
  const current = lastJobs.find(job => job.job_id === owner || `project:${job.project_id}` === owner);
  if (current) workspaceTaskFolder = workspaceTaskKey(current);
  showView("tasks");
  void refreshTasks();
}
function closeTaskPanel() {
  $("task-panel").classList.add("hidden");
}

function updateWorkspaceSummary(photos) {
  const field = $("workspace-photo-summary");
  if (!field) return;
  if (photos !== undefined) field.textContent = photos;
  const size = $("task-part-size");
  homeControls("[data-ui-act='home-split']").forEach(button => {
    button.setAttribute("aria-pressed", String(size.value === (button.dataset.uiArg === "none" ? "0" : button.dataset.uiArg)));
    button.disabled = size.disabled;
  });
  $("workspace-part-summary").textContent = size.selectedOptions[0]?.textContent || "不分割";
  $("workspace-mode-summary").textContent = {fast:"基础模式", expert:"专家模式", tycoon:"深度选片模式"}[currentEngine()];
  $("workspace-settings-folder").textContent = $("folder-input").value.trim() || "尚未选择";
}

function openWorkspaceSettings() {
  const dialog = $("workspace-settings");
  if (!dialog || dialog.open) return;
  if (document.body.dataset.view !== "landing") showView("landing");
  updateWorkspaceSummary();
  dialog.showModal();
}

function openKeyboardShortcuts() {
  const sections = [
    ["选片", [["← →", "切换照片"], ["Enter", "看大图"], ["Esc", "关闭弹窗或大图"]]],
    ["大图", [["← →", "上一张 / 下一张"], ["Home End", "跳到首尾"], ["Esc", "关闭"]]],
    ["擂台", [["←", "选左"], ["→", "选右"], ["↑", "都留 / 保留这张"], ["↓", "都弃 / 淘汰这张"], ["[ ]", "淘汰左 / 右"], ["S", "稍后再决"], ["Shift Z", "撤销"], ["Z", "缩放 1× 2× 4×"]]],
    ["教程", [["← →", "上一步 / 下一步"], ["Esc", "关闭"]]],
    ["全局", [["?", "快捷键一览"]]],
  ];
  const content = document.createElement("template");
  content.innerHTML = `<div class="grid2">${sections.map(([title, shortcuts]) => `<div><div class="sec-t">${title}</div><dl class="kv">${shortcuts.map(([key, summary]) => `<dt>${key.split(" ").map(word => `<kbd class="kbd">${word}</kbd>`).join(" ")}</dt><dd>${summary}</dd>`).join("")}</dl></div>`).join("")}</div><p class="note">输入框和教程打开时，擂台快捷键不会触发。</p>`;
  return openGlobalDialog("快捷键", content.content, {ok:"关闭", wide:true});
}

async function openWorkspaceAbout() {
  const version = await fetchJSON("/api/version", {timeoutMs:5000});
  const content = document.createElement("dl");
  content.className = "kv";
  content.innerHTML = "<dt>版本</dt><dd></dd><dt>平台</dt><dd></dd>";
  const [release, platform] = content.querySelectorAll("dd");
  release.textContent = version.version;
  const browserPlatform = navigator.userAgentData?.platform || navigator.platform;
  platform.textContent = /mac/i.test(browserPlatform) ? "macOS" : /win/i.test(browserPlatform) ? "Windows" : browserPlatform;
  return openGlobalDialog("关于 拾光 · LumeSift", content, {ok:"好"});
}

function openWorkspaceReady(part, folder) {
  $("ready-title").textContent = `${basename(folder)} · 第 ${String(part.index).padStart(2, "0")} 部分`;
  $("ready-mode").textContent = `待开始 · ${$("workspace-mode-summary").textContent}`;
  $("ready-count").textContent = part.countLabel;
  $("ready-folder").textContent = folder;
  $("ready-error").textContent = "";
  showView("ready");
}

// The request record, never the current active snapshot, resolves a lost activation ACK.
let unconfirmedSwitch = null, rejectedSwitch = null;
async function reconcileTaskSwitch(ticket) {
  const body = ticket.body;
  return fetchJSON(`/api/activate?request_id=${encodeURIComponent(body.request_id)}&switch_epoch=${encodeURIComponent(body.switch_epoch)}`,
    {timeoutMs:5000, cache:"no-store"});
}

function validateTaskSwitch(ticket, result) {
  const switches = globalThis.TaskSwitch;
  if (result?.state !== "committed" || result.job_id !== ticket.jobId || result.request_id !== ticket.body.request_id
      || result.switch_seq !== ticket.body.switch_seq || result.switch_epoch !== ticket.body.switch_epoch || !result.activation_id) {
    throw switches.error("SWITCH_UNCONFIRMED", "切换提交结果尚未确认");
  }
  if ((result.current_activation_id !== undefined && result.current_activation_id !== result.activation_id)
      || (result.current_job_id !== undefined && result.current_job_id !== ticket.jobId)) {
    throw switches.error("SWITCH_UNCONFIRMED", "活跃任务已再次改变，请重新选择任务");
  }
}

function taskSwitchFailureMessage(error) {
  const data = error.data || error;
  if ((error.code || data.code) === "TASK_BUSY") {
    return data.error || ({target_task_lock:"目标任务正在保存或处理，请等待当前操作结束后重试",
      global_commit_lock:"任务状态正在提交，请稍后重试"}[data.busy_reason]) || "任务正忙，请稍后重试";
  }
  return error.message || data.error || "切换未提交，请重试";
}

async function finishTaskSwitch(ticket, result) {
  const switches = globalThis.TaskSwitch;
  if (!switches.current(ticket)) return;
  validateTaskSwitch(ticket, result);
  ticket.committed = true;
  const id = encodeURIComponent(ticket.jobId), options = switches.readOptions(ticket);
  const j = await fetchJSON(`/api/job?job_id=${id}`, options);
  if (!switches.current(ticket)) return;
  if (j?.job_id !== ticket.jobId || j.status === "idle") throw switches.error("TASK_MISMATCH", "任务状态未就绪，请重试");
  const processing = taskIsRunning(j) || ["error", "interrupted"].includes(j.status);
  let s, review, group, rejected, preview;
  if (!processing && !["cancelled", "part-paused"].includes(j.status)) {
    s = await fetchJSON(`/api/status?job_id=${id}`, options);
    if (!switches.current(ticket)) return;
    if (!s?.ready || s.job_id !== ticket.jobId) throw switches.error("TASK_MISMATCH", "任务结果暂时无法读取，请重试");
    if (shouldShowPrescreen(s)) {
      rejected = await fetchJSON(`/api/auto_rejected?job_id=${id}`, options);
    } else if (s.tycoon_ai && !s.ai_reviewed) {
      review = await fetchJSON(`/api/ai_review?job_id=${id}`, options);
      if (!review?.ready) throw switches.error("TASK_NOT_READY", "任务复核结果尚未就绪，请重试");
    } else if (partialDone(s)) {
      // Existing results can be viewed while other groups still need a decision.
    } else if (shouldPreviewGroups(s)) {
      preview = await fetchJSON(`/api/preview_groups?job_id=${id}&full=1`, options);
    } else if (s.finished_groups < s.total_groups) {
      group = await fetchJSON(`/api/group?job_id=${id}`, {...options, headers:ArenaPage.headers});
    }
  }
  if (!switches.current(ticket)) return;
  // Target snapshots alone do not prove that another window has not switched again.
  const confirmed = await reconcileTaskSwitch(ticket);
  if (!switches.current(ticket)) return;
  validateTaskSwitch(ticket, confirmed);
  if (confirmed.activation_id !== result.activation_id) throw switches.error("SWITCH_UNCONFIRMED", "活跃任务已变化，请重新选择任务");
  // All required data is ready before replacing the old view or its task ownership.
  photoViewEpoch += 1;
  stopJobPolling();
  if (aiReratePollTimer) clearInterval(aiReratePollTimer);
  aiReratePollTimer = null;
  aiRerateTask = null;
  switches.commit(ticket);
  globalThis.TaskParts?.adopt(j);
  closeTaskPanel();
  if (processing) enterProcessing(j.folder || "", j.job_id, j);
  else if (["cancelled", "part-paused"].includes(j.status)) {
    if (j.project_id) globalThis.TaskParts?.home();
    else showView("landing");
    toast(j.status === "part-paused" ? "任务已暂停，可点击继续全部" : "任务已保存，可从任务列表继续");
  } else {
    lastSession = s; currentMode = s.mode || "copy";
    if (rejected?.items?.length) await enterPrescreen(s, rejected);
    else if (rejected) await confirmPrescreenAndContinue();
    else if (review) await enterAiReview(s, review);
    else if (preview) await enterPreview(s, preview);
    else if (group) await enterArena(s, group);
    else await enterDone(s);
  }
  if (!switches.current(ticket)) return;
  unconfirmedSwitch = null;
  if (review && typeof pollAiRerate === "function") pollAiRerate(ticket.jobId);
  refreshTasks();
}

async function enterTask(jobId, {throwOnError = false} = {}) {
  const switches = globalThis.TaskSwitch;
  const ticket = switches.begin(jobId);
  unconfirmedSwitch = null; rejectedSwitch = null;
  let result;
  try {
    const body = await switches.allocate(ticket);
    if (!switches.current(ticket)) return;
    ticket.sent = true;
    try {
      result = await fetchJSON("/api/activate", {method:"POST", timeoutMs:15000, body:JSON.stringify(body)});
    } catch (error) {
      if (!switches.current(ticket)) return;
      // A rejected intent must never acquire a newer sequence and take over another window.
      if (error.code === "SWITCH_SUPERSEDED" || ["failed", "superseded"].includes(error.data?.state)) throw error;
      try { result = await reconcileTaskSwitch(ticket); }
      catch { throw switches.error("SWITCH_UNCONFIRMED", "切换结果尚未确认，请重新选择任务或核对原请求"); }
    }
    if (["failed", "superseded"].includes(result?.state)) {
      throw Object.assign(new Error(result.error || "切换未提交，请重试"), {data:result, code:result.code});
    }
    if (!switches.current(ticket)) return;
    await finishTaskSwitch(ticket, result);
  } catch (error) {
    if (!switches.current(ticket)) return;
    if (error.code === "SWITCH_SUPERSEDED" || error.data?.state === "superseded") {
      switches.unknown(ticket, "已有更新的任务选择，本次切换已停止。当前页面仅供浏览；如需切换，请重新选择任务。");
      unconfirmedSwitch = null;
      refreshTasks();
    } else if (ticket.committed || (ticket.sent && !["failed", "superseded"].includes(error.data?.state))) {
      unconfirmedSwitch = ticket;
      switches.unknown(ticket, ticket.committed
        ? `目标任务曾提交激活，但页面尚未加载并确认完成：${error.message}。当前页面仅供浏览；点击核对原请求并重载目标任务，或重新选择任务。` : undefined);
    } else {
      rejectedSwitch = ticket;
      switches.failed(ticket, taskSwitchFailureMessage(error));
      refreshTasks();
    }
    if (throwOnError) throw error;
    toast("无法切换任务：" + error.message);
  }
}

$("task-switch-recheck")?.addEventListener("click", async () => {
  const rejected = rejectedSwitch;
  if (rejected && globalThis.TaskSwitch.current(rejected)) {
    await enterTask(rejected.jobId);
    return;
  }
  const ticket = unconfirmedSwitch;
  if (!ticket || !globalThis.TaskSwitch.current(ticket) || ticket.reloading) return;
  ticket.reloading = true;
  try {
    const record = await reconcileTaskSwitch(ticket);
    if (!globalThis.TaskSwitch.current(ticket)) return;
    if (["failed", "superseded"].includes(record?.state)) {
      // Keep writes blocked if an earlier switch may have changed active ownership.
      if (record.state === "superseded") globalThis.TaskSwitch.unknown(ticket,
        "已有更新的任务选择，本次切换已停止。当前页面仅供浏览；如需切换，请重新选择任务。");
      else {
        rejectedSwitch = ticket;
        globalThis.TaskSwitch.failed(ticket, taskSwitchFailureMessage(record));
      }
      unconfirmedSwitch = null;
      toast(record.error || "本次切换未提交，请重新选择任务");
    } else {
      await finishTaskSwitch(ticket, record);
      // 只是告知结果；任何异常都不能影响已确认的切换状态。
      try {
        const job = globalThis.TaskSwitch.current(ticket) && typeof lastJobs !== "undefined" ? lastJobs.find(item => item.job_id === ticket.jobId) : null;
        if (job) toast(`已核对：当前任务是「${basename(job.folder)}${job.part_index ? ` · 第 ${job.part_index} 部分` : ""}」。`);
      } catch {}
    }
  } catch (error) {
    if (globalThis.TaskSwitch.current(ticket)) {
      globalThis.TaskSwitch.unknown(ticket, `尚未确认切换：${error.message}。当前页面仅供浏览；点击核对原请求并重载，或重新选择任务。`);
      toast("尚未确认切换：" + error.message);
    }
  } finally { ticket.reloading = false; }
});

// ---- 事件绑定 ----
const workspaceTools = $("help-menu");
const showWorkspaceHome = event => {
  event?.preventDefault();
  workspaceTools.open = false;
  showView("landing");
};
function startWorkspaceTask(event) {
  const folder = $("folder-input");
  folder.value = "";
  requestFolderPeek("");
  showWorkspaceHome(event);
  folder.focus();
}
for (const id of ["workspace-brand", "workspace-home"]) $(id)?.addEventListener("click", showWorkspaceHome);
$("task-panel-close")?.addEventListener("click", startWorkspaceTask);
for (const id of ["workspace-tasks", "workspace-processing-tasks"]) $(id)?.addEventListener("click", event => {
  event.preventDefault();
  openTaskPanel();
});
$("ready-back")?.addEventListener("click", showWorkspaceHome);
$("workspace-settings-open")?.addEventListener("click", openWorkspaceSettings);
$("workspace-tool-settings")?.addEventListener("click", event => {
  event.preventDefault();
  workspaceTools.open = false;
  showView("prefs");
});
$("workspace-tool-help")?.addEventListener("click", () => { workspaceTools.open = false; $("onboarding-help").click(); });
$("workspace-tool-statistics")?.addEventListener("click", event => { event.preventDefault(); workspaceTools.open = false; showView("stats"); });
$("workspace-tool-keys")?.addEventListener("click", openKeyboardShortcuts);
$("workspace-tool-about")?.addEventListener("click", () => {
  openWorkspaceAbout().catch(error => toast("无法读取版本信息：" + error.message));
});
$("workspace-tool-notices")?.addEventListener("click", () => showView("about"));
$("running-job")?.addEventListener("click", event => {
  event.preventDefault();
  const id = event.currentTarget.dataset.job;
  if (id) enterTask(id).catch(error => toast("打开任务失败：" + error.message));
});
$("workspace-settings-browse")?.addEventListener("click", () => $("browse-btn").click());
for (const id of ["workspace-settings-close", "workspace-settings-done"]) $(id)?.addEventListener("click", () => $("workspace-settings").close());
$("task-part-size")?.addEventListener("change", () => updateWorkspaceSummary());
document.querySelectorAll("[data-ui-act='home-split']").forEach(button => {
  button.addEventListener("click", () => {
    const size = $("task-part-size");
    size.value = button.dataset.uiArg === "none" ? "0" : button.dataset.uiArg;
    size.dispatchEvent(new Event("change",{bubbles:true}));
  });
});
$("btn-clear-cache")?.addEventListener("click", () => showView("storage"));
$("home-clear-cache").addEventListener("click", event => openCacheInventory(event.currentTarget));
$("home-tour").addEventListener("click", () => $("onboarding-help").click());
$("tq").addEventListener("input", event => {
  workspaceTaskQuery = event.currentTarget.value;
  renderTaskList(lastJobs);
});
$("workspace-task-directory").addEventListener("click", event => {
  const button = event.target.closest(".titem");
  if (!button) return;
  workspaceTaskFolder = button.dataset.uiArg;
  renderTaskList(lastJobs);
});
document.addEventListener("click", event => {
  for (const menu of document.querySelectorAll("details.menu[open]")) {
    if (!menu.contains(event.target) || menu.querySelector(".pop")?.contains(event.target)) menu.open = false;
  }
});
document.addEventListener("keydown", event => {
  if (event.key !== "?" || event.defaultPrevented || event.isComposing || event.repeat || event.metaKey || event.ctrlKey || event.altKey) return;
  if (globalThis.Onboarding?.active() || document.querySelector("dialog[open]") ||
      $("ai-operation-menu") ||
      !$("lightbox").classList.contains("hidden") || event.target?.isContentEditable ||
      event.target?.closest?.("input, textarea, select, [role='textbox']")) return;
  event.preventDefault();
  workspaceTools.open = false;
  openKeyboardShortcuts();
});
workspaceTools?.addEventListener("keydown", event => {
  if (event.key === "Escape" && workspaceTools.open) { workspaceTools.open = false; workspaceTools.querySelector("summary").focus(); }
});
$("landing-all-tasks").addEventListener("click", openTaskPanel);
$("landing-resume-btn").addEventListener("click", () => openHomeTask($("landing-resume-btn").dataset.job));
$("task-clear-old").addEventListener("click", () => deleteTasks(lastJobs.map(j => j.job_id), {clearAll:true, reversible:true}));
$("task-cancel-all-slot").addEventListener("click", async event => {
  const button = event.target.closest("#task-cancel-all");
  if (!button) return;
  const ok = await confirmDialog(
    "取消所有任务？",
    "会申请停止所有正在运行和排队的分析，并保存断点。不会删除任务或回滚文件。",
    {ok:"取消所有任务", danger:true}
  );
  if (!ok) return;
  try {
    await fetchJSON("/api/cancel_all", { method: "POST" });
    toast("已申请停止所有任务。");
    refreshTasks();
  } catch (e) { toast("取消失败：" + e.message); }
});
const workspaceTaskControlsPending = new Set();
$("task-list").addEventListener("click", async ev => {
  const button = ev.target.closest("button");
  if (!button) return;
  const {uiAct, uiArg} = button.dataset;
  if (uiAct === "pcards-scroll") {
    const cards = $("pcards");
    const card = cards.querySelector(".pcard");
    if (card) cards.scrollBy({left:Number(uiArg) * (card.offsetWidth + 12)});
    return;
  }
  if (uiAct === "pause-all") {
    const {project, action} = button.dataset;
    if (workspaceTaskControlsPending.has(project)) return;
    workspaceTaskControlsPending.add(project);
    button.disabled = true;
    try {
      await fetchJSON("/api/task_parts/control", {method:"POST",body:JSON.stringify({project_id:project,action})});
      toast(action === "pause" ? "已请求暂停全部部分。保存完成后状态会更新。" : "已请求继续全部部分。");
      await refreshTasks();
    } catch (error) { toast(error.message); }
    finally { workspaceTaskControlsPending.delete(project); button.disabled = false; }
    return;
  }
  if (uiAct === "merge") return enterTask(`project:${button.dataset.project}`);
  if (uiAct === "nav" && uiArg === "home") return startWorkspaceTask(ev);
  const cBtn = ev.target.closest(".task-cancel");
  const eBtn = ev.target.closest(".task-enter");
  const rBtn = ev.target.closest(".task-resume");
  const dBtn = ev.target.closest(".task-delete");
  if (dBtn) {
    ev.stopPropagation();
    await deleteTasks([dBtn.dataset.job], {reversible:true});
  } else if (cBtn) {
    ev.stopPropagation();
    const jid = cBtn.dataset.job;
    const job = lastJobs.find(item => item.job_id === jid);
    if (!job) return;
    const name = job.project_id ? workspaceTaskPartName(job.part_index) : basename(job.folder) || "任务";
    if (!await confirmDialog(`取消${name}的分析？`, "会申请停止当前分析并保存断点。已保存的评级保留，可以之后继续。这不是删除任务。", {ok:"取消分析",danger:true})) return;
    try {
      await fetchJSON("/api/cancel_job", {
        method: "POST",
        body: JSON.stringify({ job_id: jid }),
      });
      toast("已申请停止，断点保存后可继续。");
      refreshTasks();
    } catch (e) { toast("取消失败：" + e.message); }
  } else if (rBtn) {
    ev.stopPropagation();
    rBtn.disabled = true;
    try {
      await resumeTask(rBtn.dataset.job);
    } catch (e) {
      rBtn.disabled = false;
      toast("恢复失败：" + e.message);
      refreshTasks();
    }
  } else if (eBtn) {
    ev.stopPropagation();
    const job = lastJobs.find(item => item.job_id === eBtn.dataset.job);
    if (!job) return toast("任务记录已变化，请刷新后重试");
    if (job.status === "queued" && job.project_id) {
      return toast(`${workspaceTaskPartName(job.part_index)}还在排队，前一部分完成后自动开始。`);
    }
    if (job.status === "part-paused") {
      if (job.part_hold) return toast("这个部分已暂停。点击「继续全部」恢复此项目。");
      return resumeTask(job.job_id);
    }
    if (workspaceTaskState(job).action === "继续") return resumeTask(job.job_id);
    return enterTask(job.job_id);
  }
});

function taskPollingDelay(jobs, panelOpen) {
  return panelOpen || jobs.some(job => job.worker_active || (job.status !== "paused" && taskIsRunning(job))) ? 1500 : 5000;
}
async function pollTasks() {
  clearTimeout(tasksPollHandle);
  await refreshTasks();
  tasksPollHandle = setTimeout(pollTasks, taskPollingDelay(lastJobs, $("task-panel")?.classList.contains("hidden") === false));
}
window.addEventListener("focus", refreshTasks);
void pollTasks();

$("ordinal-experiment")?.addEventListener("change", updateAdvancedSettings);
$("star-mapping")?.addEventListener("change", updateAdvancedSettings);
updateAdvancedSettings();
updateWorkspaceSummary();
