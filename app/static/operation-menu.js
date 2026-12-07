/* The drawer only drafts choices. File operations retain their existing task-scoped contracts. */
globalThis.OperationMenu = (() => {
  const node = id => document.getElementById(id);
  const labels = {rate:"打星", copy:"复制", move:"移动"};
  const startLabels = {rate:"开始打星", copy:"开始复制", move:"开始移动"};
  const notes = {rate:"星级写入原片，RAW 用 XMP 侧车，配对文件同步。",
    copy:"原片保留，副本按 0–5 星分文件夹。", move:"原片会离开原位置。撤销会把文件搬回原位并恢复原星级。"};
  let ui, draft, configuring, picker, writeActive, drawer, scrim;
  let drawerNodes, checkSlot;
  const slots = new Map();
  const field = id => drawerNodes.get(id);

  const archivePending = () => globalThis.ArchiveOperation?.blocked(ui.getData()?.job_id);
  const canChangeRecoveryCheck = job => !!globalThis.ArchiveOperation?.policyContext(job)?.change_allowed;
  const blocked = () => !!(configuring || picker || ui.busy() || globalThis.OperationCheck?.busy?.() ||
    globalThis.TaskSwitch?.blocked() || globalThis.AcceptOperation?.blocked(ui.getData()?.job_id) ||
    globalThis.RatingWriteSource?.locating?.());
  const current = token => token && token.job === ui.getData()?.job_id &&
    token.generation === globalThis.TaskSwitch?.generation() && ui.active();
  const text = (id, value) => { field(id).textContent = value; };

  function mount(id, visible) {
    const element = field(id);
    if (visible && !element.parentNode) slots.get(id).after(element);
    else if (!visible && element.parentNode) element.remove();
  }

  function close(restore = true) {
    if (!drawer?.isConnected) return;
    drawer.remove();
    scrim.remove();
    node("btn-ai-apply").setAttribute("aria-expanded", "false");
    node("stage").inert = false;
    if (restore && ui.active()) node("btn-ai-apply").focus();
  }

  function sync() {
    if (!drawer?.isConnected) return;
    if (!current(draft)) { close(false); return; }
    const data = ui.getData();
    const pending = archivePending();
    const active = !!(pending || writeActive);
    const record = pending ? globalThis.ArchiveOperation?.progress?.(data.job_id) : null;
    const recoveryCheck = pending && !record?.running && canChangeRecoveryCheck(data.job_id);
    const summary = active ? null : ui.summary(draft.mode, data);
    const focused = drawer.contains(document.activeElement) ? document.activeElement : null;
    const checkMode = field("op-check-mode");
    const checkField = checkMode.parentElement;
    const checkAnchor = recoveryCheck ? field("op-progress-actions") : checkSlot;
    if (checkField.parentNode !== checkAnchor.parentNode) {
      checkAnchor.parentNode.insertBefore(checkField, checkAnchor);
    }
    mount("op-config", !active);
    mount("op-footer", !active);
    mount("op-active", active);
    mount("op-stop", pending && record?.running);
    mount("op-check", pending);
    mount("op-pending", !!summary?.pending);
    mount("op-offline", !!summary?.offline);
    mount("ai-operation-destination", !active && draft.mode !== "rate");
    mount("op-last", !active && data.last_operation && data.last_operation.kind !== "accept");
    if (focused && document.activeElement !== focused) {
      (drawer.contains(focused) ? focused : drawer.querySelector(".dlg-h button")).focus();
    }
    if (active) {
      if (recoveryCheck) {
        const selected = globalThis.OperationCheck.modeOf(data);
        for (const button of checkMode.querySelectorAll("button")) {
          button.setAttribute("aria-pressed", String(button.dataset.value === selected));
          button.disabled = blocked() || button.dataset.value === "mixed";
        }
      }
      const label = labels[record?.mode] || (pending ? "归档" : "打星");
      const valid = Number.isInteger(record?.total) && record.total > 0 &&
        Number.isInteger(record?.completed) && record.completed >= 0 && record.completed <= record.total;
      const message = document.createDocumentFragment();
      message.append(recoveryCheck ? "归档已停止，等待核对" : record?.preparing ? "正在检查文件" : record?.recovering ? "正在核对原归档文件"
        : record?.running || writeActive ? "正在" + label : label + "进度待确认");
      if (valid) {
        const count = document.createElement("b");
        count.className = "num";
        count.textContent = record.completed + " / " + record.total;
        message.append(" ", count, record.preparing ? " 项" : " 张");
      }
      if (record?.cancelRequested) message.append("，收尾后停止");
      else if (record?.cancelMessage) message.append("，停止请求状态待确认");
      const progressLabel = field("op-progress-label");
      progressLabel.replaceChildren(message);
      progressLabel.title = record?.details || "";
      const bar = field("op-progress-bar");
      bar.hidden = !valid;
      if (valid) {
        bar.setAttribute("role", "progressbar");
        bar.setAttribute("aria-label", "照片归档进度");
        bar.setAttribute("aria-valuemax", record.total);
        bar.setAttribute("aria-valuenow", record.completed);
        bar.firstElementChild.style.width = record.completed / record.total * 100 + "%";
      }
      field("op-stop").disabled = !record?.canStop || !!(record?.cancelRequested || record?.cancelPending);
      field("op-check").disabled = !!globalThis.OperationCheck?.busy?.();
      return;
    }
    const busy = blocked();
    for (const button of drawer.querySelectorAll("button[data-value]")) {
      const action = button.dataset.uiAct;
      const selected = action === "op-mode" ? draft.mode : action === "op-check-mode" ? draft.check : draft.strategy;
      button.setAttribute("aria-pressed", String(button.dataset.value === selected));
      button.disabled = busy || (button.dataset.value === "mixed" && !ui.merged());
    }
    text("op-pending-count", summary.pending);
    text("op-offline-path", summary.offline || "");
    text("op-mode-note", draft.mode === "copy" && summary.numeric
      ? "原片保留，副本按任务的评分档位分文件夹。" : notes[draft.mode]);
    const path = field("ai-operation-root");
    path.textContent = path.title = draft.root || "请选择目标目录";
    // 规格 06 §三.4：「实际输出：…/任务名/5 星、4 星 …」；省略父目录，悬停显示完整路径。文件夹名按真实输出。
    const output = draft.root ? ui.output(data, draft.root) : "";
    const tail = output.split("/").filter(Boolean).slice(-2).join("/");
    text("op-output", output ? "实际输出：…/" + tail : "");
    field("op-output").title = output;
    field("btn-ai-operation-folder").disabled = busy;
    field("ai-archive-copy").disabled = !draft.root;
    field("op-source-check").disabled = field("op-source-locate").disabled = busy;
    // 主按钮 N 与「本次可处理」同源：打星时不含仅需确认保留的照片（它们计入「保留原星级」）。
    const preserve = draft.mode === "rate" ? summary.readyToPreserve || 0 : 0;
    const change = summary.ready - preserve;
    text("op-ready-count", change);
    text("op-kept-count", summary.kept);
    text("op-blocked-count", summary.blocked);
    text("op-source-path", summary.sourcePath || "");
    text("op-written-count", summary.written + " 张（不会重复处理）");
    text("op-unaccepted-count", summary.pending + " 张（不计入本次）");
    text("op-failed-count", summary.failed + " 张");
    text("op-blocked-reason", summary.reason || "无");
    const run = field("btn-ai-operation-run");
    run.textContent = preserve && !change ? `确认保留 ${preserve} 张`
      : `${startLabels[draft.mode]} ${change} 张${preserve ? ` · 保留 ${preserve} 张` : ""}`;
    run.disabled = busy || summary.ready === 0 || (draft.mode !== "rate" && !draft.root);
  }

  function open() {
    const data = ui.getData();
    if (!data || !ui.active()) return;
    if (drawer.isConnected) return;
    if (!archivePending() && !writeActive && blocked()) return;
    const preferred = ui.defaultMode();
    draft = {job:data.job_id, generation:globalThis.TaskSwitch?.generation(),
      mode:preferred === "copy" ? "copy" : "rate", root:data.archive_parent || data.archive_root || "",
      check:"filename", strategy:"continue"};
    node("layer").append(scrim, drawer);
    field("ai-archive-operation-details").open = false;
    node("btn-ai-apply").setAttribute("aria-expanded", "true");
    node("stage").inert = true;
    sync();
    node("ai-operation-menu").querySelector(".dlg-h button").focus();
    if (archivePending()) void globalThis.ArchiveOperation.show(false);
    else if (!writeActive) void globalThis.RatingWriteSource?.prepare();
  }

  async function chooseFolder() {
    if (!current(draft) || blocked() || archivePending() || draft.mode === "rate") return;
    const token = {draft, mode:draft.mode, requestId:crypto.randomUUID()};
    picker = token;
    sync();
    try {
      const native = globalThis.webkit?.messageHandlers?.chooseFolder;
      const reply = await (native ? native.postMessage({purpose:"archive", requestId:token.requestId,
        operation:token.mode, initialDirectory:token.draft.root}) : fetchJSON("/api/browse_folder", {method:"POST"}));
      if (draft !== token.draft || !current(draft) || !drawer.isConnected || draft.mode !== token.mode || archivePending()) return;
      if ((reply.requestId && reply.requestId !== token.requestId) || (reply.purpose && reply.purpose !== "archive")) return;
      if (!reply.cancelled && typeof reply.folder === "string" && reply.folder.startsWith("/")) {
        draft.root = reply.folder;
        ui.toast("目标目录已更新。");
      }
    } catch (error) { if (current(token.draft)) ui.toast("无法选择目录：" + error.message); }
    finally { if (picker === token) picker = null; sync(); }
  }

  async function run() {
    if (!current(draft) || blocked() || archivePending()) return;
    const token = draft, data = ui.getData();
    const {job, mode, root, strategy, check} = token;
    const {ready} = ui.summary(mode, data);
    if (!ready || (mode !== "rate" && !root)) return;
    configuring = token;
    sync();
    try {
      if (mode === "move" && !await ui.confirmMove(ready, ui.destination(data, root))) return;
      if (!current(token) || !drawer.isConnected) return;
      const request = {method:"POST", headers:{"X-Task-ID":job}};
      const savedCheck = data.operation_check_mode || data.file_check_mode || data.selection_config?.file_check_mode || "content";
      if (check !== "mixed" && check !== savedCheck) {
        const saved = await fetchJSON("/api/ai_review/operation_check_mode", {...request,
          body:JSON.stringify({job_id:job,operation_check_mode:check})});
        if (!current(token)) return;
        if (saved.job_id !== job || saved.operation_check_mode !== check) throw Error("检查方式保存回执不完整");
        const home = node("file-check-mode");
        if (home) { home.value = check; ui.savePreferences(); }
      }
      const response = await fetchJSON("/api/ai_review/operation/configure", {...request,
        body:JSON.stringify({job_id:job,mode,archive_parent:root,check_strategy:strategy})});
      if (!current(token)) return;
      if (response?.job_id !== job || response.review?.job_id !== job || response.review.mode !== mode) {
        throw Error("操作设置回执不完整，请重新打开任务核对");
      }
      ui.render(response.review);
      configuring = null;
      if (mode === "rate") { writeActive = true; sync(); }
      await ui.execute(mode);
    } catch (error) { if (current(token)) ui.toast("操作未继续：" + error.message); }
    finally {
      if (configuring === token) configuring = null;
      if (mode === "rate") writeActive = false;
      sync();
    }
  }

  function hideProgress() {
    const pending = archivePending() || writeActive;
    const task = draft;
    close();
    if (pending) {
      const message = canChangeRecoveryCheck(task?.job) ? "已收起归档进度。" : "已收起进度，后台仍在运行。";
      ui.toast(message, {action:"查看当前进度", fn:() => { if (current(task)) open(); }});
    }
  }

  function finished() { if (ui && current(draft)) close(); }
  function acceptFromDrawer() {
    if (blocked()) return;
    node("btn-ai-accept").click();
  }

  function configure(callbacks) {
    ui = callbacks;
    drawer = node("ai-operation-menu");
    scrim = node("ai-operation-scrim");
    drawerNodes = new Map([...drawer.querySelectorAll("[id]")].map(element => [element.id, element]));
    for (const id of ["op-active", "op-config", "op-footer", "op-stop", "op-check", "op-pending",
      "op-offline", "ai-operation-destination", "op-last"]) {
      const anchor = document.createComment(id);
      field(id).before(anchor);
      slots.set(id, anchor);
    }
    checkSlot = document.createComment("op-check-mode");
    field("op-check-mode").parentElement.before(checkSlot);
    drawer.hidden = scrim.hidden = false;
    drawer.remove();
    scrim.remove();
    drawer.addEventListener("click", event => {
      const button = event.target.closest("[data-ui-act]");
      const action = button?.dataset.uiAct;
      if (action === "drawer-close") { hideProgress(); return; }
      if (action === "accept") { acceptFromDrawer(); return; }
      if (!button?.dataset.value || button.disabled || blocked()) return;
      if (archivePending()) {
        const job = ui.getData()?.job_id;
        if (action === "op-check-mode" && canChangeRecoveryCheck(job)
            && button.getAttribute("aria-pressed") !== "true") {
          void globalThis.OperationCheck.changeTask(button.dataset.value);
        }
        return;
      }
      const field = {"op-mode":"mode", "op-check-mode":"check", "op-strategy":"strategy"}[action];
      if (!field || (button.dataset.value === "mixed" && !ui.merged())) return;
      draft[field] = button.dataset.value;
      sync();
    });
    document.addEventListener("keydown", event => {
      if (event.key !== "Escape" || event.defaultPrevented || !drawer.isConnected ||
          document.querySelector("dialog[open]")) return;
      event.preventDefault();
      hideProgress();
    });
    drawer.addEventListener("keydown", event => {
      if (event.key !== "Tab") return;
      const focusable = [...drawer.querySelectorAll("button:not(:disabled),summary")]
        .filter(item => !item.closest("[hidden]"));
      const target = event.shiftKey ? focusable.at(-1) : focusable[0];
      if (document.activeElement === (event.shiftKey ? focusable[0] : focusable.at(-1))) {
        event.preventDefault(); target?.focus();
      }
    });
    scrim.addEventListener("click", hideProgress);
    drawer.querySelector("#btn-ai-operation-folder").addEventListener("click", chooseFolder);
    drawer.querySelector("#btn-ai-operation-run").addEventListener("click", run);
    drawer.querySelector("#ai-archive-copy").addEventListener("click", async () => {
      try { await navigator.clipboard.writeText(draft.root); ui.toast("路径已复制到剪贴板。没有复制照片。"); }
      catch { ui.toast("无法自动复制，请选中归档路径后按复制快捷键。"); }
    });
    drawer.querySelector("#op-stop").addEventListener("click", () => void globalThis.ArchiveOperation.cancel());
    drawer.querySelector("#op-check").addEventListener("click", () => void globalThis.ArchiveOperation.recheck());
    drawer.querySelector("#op-source-check").addEventListener("click", () => void globalThis.RatingWriteSource?.recheck());
    drawer.querySelector("#op-source-locate").addEventListener("click", () => void globalThis.RatingWriteSource?.locate());
  }

  return {configure, open, close, sync, finished, managesWrite:() => !!writeActive,
    blocked:() => !!(configuring || picker)};
})();
