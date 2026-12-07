/* Settings pages mirror live controls in the new-task form and share its persistence. */
(() => {
  const labels = {prefs:"使用偏好", providers:"API 供应商", storage:"存储与清理", about:"关于与许可"};
  const modes = {fast:"基础", expert:"专家", tycoon:"深度"};
  const modeKeys = {
    "selection-preset":"preset", "ordinal-experiment":"experiment_id", "star-mapping":"star_mapping",
    "group-strictness":"strictness",
    "original-rating-policy":"rating_policy", "rated-as-singles":"rated_as_singles",
  };
  const presets = {light:[75,0,0,25], balanced:[40,25,20,15], sharp:[70,10,10,10], aesthetic:[20,60,10,10], portrait:[25,15,50,10]};
  const weights = ["sharpness","aesthetic","face","exposure"];
  const components = [
    ["DINOv2","相似照片特征","https://github.com/facebookresearch/dinov2"],
    ["LightGlue","连拍匹配","https://github.com/cvg/LightGlue"],
    ["FGAesQ","美学评估","https://github.com/yzc-ippl/FG-IAA"],
    ["Driver.js","教程组件","https://github.com/nilbuild/driver.js","/static/vendor/driverjs-1.14.0/LICENSE"],
  ];
  let engine = null;

  function applyAppearance() {
    const root = document.documentElement;
    const theme = $("pref-theme").value;
    if (["light","dark"].includes(theme)) root.dataset.theme = theme;
    else delete root.dataset.theme;
    root.dataset.gray = $("pref-gray").value === "mid" ? "mid" : "dark";
  }

  const row = (title, description, control) => `<div class="setrow" data-ui="setting-row"><div class="t" data-ui="setting-title">${title}</div><div class="d" data-ui="setting-desc">${description}</div><div class="c">${control}</div></div>`;
  const panel = (name, body) => `<section class="panel"><h2 data-ui="panel-title">${name}</h2>${body}</section>`;
  const pathValue = (id, value = "") => `<code class="small" id="${id}" style="max-inline-size:min(40vw,40ch);overflow-wrap:anywhere" title="${escapeHtml(value)}">${escapeHtml(value)}</code>`;
  const common = new Set(["pref-theme","pref-gray","ft-jpg","ft-hif","ft-raw","opt-prefer-preview","file-check-mode","mode","performance-profile"]);
  const isLive = id => common.has(id) || engine === currentEngine();

  function origin(id, type, value) {
    return type === "radio"
      ? homeControl(`#start-form input[name="${id}"]${value === undefined ? ":checked" : `[value="${value}"]`}`)
      : $(id);
  }

  function loadMode() {
    try { return JSON.parse(localStorage.getItem("pianke.selection." + engine)) || {}; }
    catch { return {}; }
  }

  function read(id, type = "value") {
    if (isLive(id)) return readModeControl(id, type);
    const saved = loadMode();
    const preset = saved.preset || (engine === "fast" ? "light" : "balanced");
    if (id === "selection-preset") return preset;
    if (id.startsWith("weight-")) {
      const key = id.slice(7);
      return saved.weights?.[key] ?? (presets[preset] || presets.light)[weights.indexOf(key)];
    }
    if (saved[modeKeys[id]] !== undefined) return type === "checked" ? saved[modeKeys[id]] : String(saved[modeKeys[id]]);
    if (type === "radio") {
      const inputs = [...homeControls(`#start-form input[name="${id}"]`)];
      return (inputs.find(input => saved.ui_controls?.[preferenceKey(input)] === true) ||
        inputs.find(input => input.defaultChecked))?.value;
    }
    const input = origin(id, type);
    const initial = type === "checked" ? input.defaultChecked
      : input.tagName === "SELECT" ? ([...input.options].find(option => option.defaultSelected) || input.options[0]).value
      : input.defaultValue;
    return saved.ui_controls?.[preferenceKey(input)] ?? initial;
  }

  function write(id, type, value) {
    if (isLive(id)) {
      const input = origin(id, type, value);
      if (!input) return;
      if (type === "value") input.value = value;
      else input.checked = type === "radio" || value;
      if (id === "mode") {
        // Changing the default must not open a picker or start an operation.
        archiveLastAction = value;
        resetArchiveDestination();
      }
      input.dispatchEvent(new Event(id.startsWith("weight-") ? "input" : "change", {bubbles:true}));
      renderHomeModeOptions();
    } else {
      const saved = loadMode();
      if (id === "selection-preset") {
        saved.preset = value;
        if (value !== "custom") delete saved.weights;
      } else if (id.startsWith("weight-")) {
        saved.weights = Object.fromEntries(weights.map(key => [key, key === id.slice(7) ? Number(value) : Number(read("weight-" + key))]));
        saved.preset = "custom";
      } else if (modeKeys[id]) saved[modeKeys[id]] = value;
      else {
        saved.ui_controls ||= {};
        if (type === "radio") {
          for (const input of homeControls(`#start-form input[name="${id}"]`)) {
            saved.ui_controls[preferenceKey(input)] = input.value === value;
          }
        } else saved.ui_controls[preferenceKey(origin(id, type))] = value;
      }
      try { localStorage.setItem("pianke.selection." + engine, JSON.stringify(saved)); }
      catch (error) { toast("无法保存此模式的设置：" + error.message); return; }
    }
    applyAppearance();
    persistUiPreferences();
  }

  const seg = (id, options, tip, key, type = "value") => `<div class="seg" role="group">${options.map(([value, text]) =>
    `<button type="button" data-setting="${id}" data-type="${type}" data-value="${value}" data-ui-act="${key === "theme" ? key : "pref"}" data-ui-arg="${key === "theme" ? (value === "system" ? "" : value) : key + "|" + (key === "gray" ? value : text)}" aria-pressed="${value === read(id,type)}" data-tip="${tip}">${text}</button>`).join("")}</div>`;
  const check = (id, text, tip, key, disabled = false) => `<label class="check" data-ui="checkbox-label" data-tip="${tip}"><input type="checkbox" aria-label="${id.startsWith("ft-") ? text : tip}" data-setting="${id}" data-ui-change="pref-bool" data-ui-arg="${key}" ${read(id,"checked") ? "checked" : ""} ${disabled ? "disabled" : ""}>${text}</label>`;
  const select = (id, label, options, tip, key, type = "value") => `<select class="input" aria-label="${label}" data-setting="${id}" data-type="${type}" data-ui-change="pref-sel" data-ui-arg="${key}" data-tip="${tip}">${options.map(([value, text]) =>
    `<option value="${value}" ${value === read(id,type) ? "selected" : ""}>${text}</option>`).join("")}</select>`;
  const action = (label, name, tip, cls = "") => `<button type="button" class="btn${cls ? " " + cls : ""}" data-ui-act="${name}" data-tip="${tip}">${label}</button>`;

  // Move the shared default instead of maintaining competing values across forms.
  function placeFileCheck(slot) {
    const field = $("file-check-mode");
    if (!field) return;
    field.classList.toggle("input", Boolean(slot));
    if (slot) {
      field.setAttribute("aria-label", "文件检查方式");
      field.removeAttribute("aria-describedby");
      field.setAttribute("data-ui-change", "pref-sel");
      field.setAttribute("data-ui-arg", "check");
      field.setAttribute("data-tip", "内容检查读取文件算哈希，更慢");
      field.options[0].textContent = "文件名检查";
      field.options[1].textContent = "内容检查";
      slot.append(field);
    } else if (field.closest("#view-prefs")) {
      for (const attribute of ["aria-label", "data-ui-change", "data-ui-arg", "data-tip"]) field.removeAttribute(attribute);
      field.setAttribute("aria-describedby", "help-file-check-mode");
      field.options[0].textContent = "文件名检查（快速）";
      field.options[1].textContent = "内容检查（更严格，较慢）";
      $("help-file-check-mode").before(field);
    }
  }

  function renderPreferences() {
    const body = $("view-prefs").querySelector(".stack");
    placeFileCheck();
    body.innerHTML = panel("审片显示",
      row("审片背景","选片、擂台、处理中和完成页使用中性灰，避免暖色底影响判断照片色彩。",
        seg("pref-gray",[["dark","深灰"],["mid","中灰"]],"切换审片区域的背景灰度","gray")) +
      row("界面主题","首页、任务和设置的配色。",
        seg("pref-theme",[["system","跟随系统"],["light","浅色"],["dark","深色"]],"切换界面主题","theme"))) +
      panel("照片与文件",
        row("扫描照片格式","至少勾选一种；其他支持的格式仍会扫描。",
          check("ft-jpg","JPG","扫描 JPG","jpg") + check("ft-hif","HIF / HEIC","扫描 HIF / HEIC","hif") + check("ft-raw","RAW","扫描 RAW","raw")) +
        row("同名 RAW＋JPG/HIF 优先分析 JPG/HIF","配对只分析一次，配对文件同步写星和归档。不会删除同名 RAW。",
          check("opt-prefer-preview","开启","开启后对实际配对只分析一次","preferPreview",!read("ft-raw","checked"))) +
        row("文件检查方式","只保存新任务默认值。已建任务在其文件操作菜单里修改。",
          '<span id="prefs-file-check-slot"></span>')) +
      panel("相似照片",
        row("分组严格度","严格保留更多独照，宽松更容易成组。按模式记忆，不改变 API 评级标准。",
          seg("group-strictness",[["loose","宽松"],["standard","标准"],["strict","严格"]],"调整本地相似成组条件","strict","radio")) +
        row("已有星级处理","原片已有星级时如何处理。",
          select("original-rating-policy","已有星级处理",[["preserve_manual","保留原星级"],["use_ai","覆盖原星级"],["original_5","已有星级统一为 5 星"]],"「统一为 5 星」只把已核实有星的照片作为独照且不送评","origPolicy")) +
        row("已有星级的照片作为独照","这些照片不参与相似分组。",
          check("rated-as-singles","开启","开启后已有星级的照片作为独照处理","ratedSingles"))) +
      `<section class="panel"><div class="row" style="margin-bottom:6px"><h2 data-ui="panel-title" style="margin:0">模式设置</h2><span class="spacer"></span><div class="seg" role="tablist" aria-label="模式">${Object.entries(modes).map(([id, label]) =>
        `<button type="button" role="tab" aria-selected="${engine === id}" data-ui-act="prefs-mode" data-ui-arg="${label}" data-pref-engine="${id}" data-tip="查看${label}模式的专属设置">${label}</button>`).join("")}</div></div><div id="prefs-mode-options"></div></section>` +
      panel("文件操作（新任务）",row("默认操作","只选择模式和目录不会处理照片。",
        seg("mode",[["rate","打星"],["copy","复制"],["move","移动"]],"设置新任务的执行方式","fileMode","radio")) +
        (archiveAction() === "rate" ? "" : row("归档父目录","实际输出会按任务名和星级建子文件夹。",
          pathValue("prefs-archive-path", $("pref-archive-directory").value) + action("选择目录…","archive-root","选择归档父目录；允许新建目录","sm")))) +
      panel("性能",row("性能档","调整本地资源占用。",
        select("performance-profile","性能档",[["auto","自动"],["low","低"],["balanced","中"],["high","高"]],"不会改变评分标准","perf")) +
        row("运行设备","选 GPU 不代表设备可用；不可用时看系统提示。",
          select("runtime","运行设备",[["auto","自动"],["cpu","CPU"],["gpu","GPU"]],"本地计算设备","runtime","radio"))) +
      panel("数据目录",row("应用数据目录","存放任务库、断点和缓存。不是照片的位置。",
        pathValue("prefs-data-path")) +
        `<div class="row" style="justify-content:flex-end">${action("在访达显示","reveal","只在访达中定位目录","sm")}${action("重新定位数据目录…","datadir","重新指向应用数据目录；需核对迁移提示","sm")}</div>`);
    placeFileCheck($("prefs-file-check-slot").parentElement);
    $("prefs-file-check-slot").remove();
    renderHomeModeOptions($("prefs-mode-options"), engine, read);
    updateDataDirectory();
  }

  function updateDataDirectory() {
    const path = $("prefs-data-path");
    if (path) path.title = path.textContent = $("data-directory-path").textContent;
    const reveal = $("view-prefs").querySelector('[data-ui-act="reveal"]');
    if (reveal) reveal.disabled = $("data-directory-reveal").disabled;
  }

  async function chooseDefaultArchive(button) {
    button.disabled = true;
    try {
      const purpose = "archive";
      const requestId = "archive-default-" + Date.now();
      const picker = window.webkit?.messageHandlers?.chooseFolder;
      const result = picker ? await picker.postMessage({purpose, requestId, operation:archiveAction(), initialDirectory:$("pref-archive-directory").value})
        : await fetchJSON("/api/browse_folder", {method:"POST"});
      if (!result.cancelled && typeof result.folder === "string" && result.folder &&
          (!result.requestId || result.requestId === requestId) && (!result.purpose || result.purpose === purpose)) {
        $("pref-archive-directory").value = result.folder;
        persistUiPreferences();
        if (document.body.dataset.view === "prefs") renderPreferences();
        renderArchiveDestination();
        toast("归档父目录已更新。只选择目录不会处理照片。");
      }
    } catch (error) { toast("无法选择归档目录：" + error.message); }
    finally { button.disabled = false; }
  }

  function open(view) {
    const section = $("view-" + view);
    for (const nav of document.querySelectorAll(".snav[data-settings-nav]")) nav.remove();
    if (!section.querySelector(".page")) {
      const stack = $("provider-manager") && view === "providers" ? $("provider-manager") : document.createElement("div");
      stack.classList.add("stack");
      section.innerHTML = '<div class="page"><div class="head"><div><h1>设置</h1><p class="sub">设置自动保存，主要用于新任务；继续旧任务时沿用原任务设置。</p></div></div><div class="shell"></div></div>';
      section.querySelector(".shell").append(stack);
    }
    section.querySelector(".shell").insertAdjacentHTML("afterbegin", `<nav class="snav" aria-label="设置分类" data-settings-nav>${Object.entries(labels).map(([id, label]) =>
      `<a href="#${id}" data-ui="settings-nav" ${id === view ? 'aria-current="page"' : ""}>${label}</a>`).join("")}</nav>`);
    const body = section.querySelector(".stack");
    if (view === "prefs") { engine ||= "tycoon"; renderPreferences(); }
    if (view === "providers") void window.refreshProviders?.();
    if (view === "storage") {
      body.innerHTML = panel("清理缓存",`<p class="note">先盘点可清理的项目并估算大小，确认后才删除。默认保留原片、导出、任务进度、评级、人工选择和 API 配置。</p><div class="row" style="margin-top:12px;justify-content:flex-end">${action("盘点可清理项目","cache-open","盘点可清理项目；这一步不删除任何东西","primary")}</div>`) +
        panel("任务记录",`<p class="note">清空任务列表记录不会删除照片，也不会撤销已完成的操作。</p><div class="row" style="margin-top:12px;justify-content:flex-end">${action("清空全部任务…","clear-all","清空任务列表记录")}</div>`);
    }
    if (view === "about") {
      body.innerHTML = panel("拾光 · LumeSift",'<dl class="kv"><dt>版本</dt><dd id="about-release">正在读取…</dd><dt>平台</dt><dd id="about-platform"></dd></dl>') +
        panel("第三方许可与来源",components.map(([name, use, url, license]) =>
          `<div class="pv"><div><div class="n">${name}</div><div class="m">${use}</div></div><div class="row">${license ? action("许可原文","license","查看随应用附带的许可原文（本机文件）","sm") : ""}<a class="btn sm" href="${url}" data-ui-act="ext-link" data-ui-arg="${name}" data-tip="在浏览器打开项目主页，需要联网">项目主页</a></div></div>`).join("") +
          '<div class="row" style="margin-top:12px;justify-content:flex-end"><a class="btn" href="#home" data-ui-act="nav" data-ui-arg="home" data-tip="返回首页">返回拾光 · LumeSift</a></div>');
      const release = $("about-release");
      const client = navigator.userAgentData?.platform || navigator.platform;
      $("about-platform").textContent = /mac/i.test(client) ? "macOS" : /win/i.test(client) ? "Windows" : client;
      fetchJSON("/api/version",{timeoutMs:5000}).then(version => {
        release.textContent = version.build ? `${version.version}（构建 ${version.build}）` : version.version;
      }).catch(() => { release.textContent = "暂时无法读取"; });
    }
  }

  function leave(view) {
    if (view === "prefs") placeFileCheck();
    const section = $("view-" + view);
    section.querySelector(".snav")?.remove();
    if (view !== "providers") section.querySelector(".stack")?.replaceChildren();
  }

  document.addEventListener("click", async event => {
    const link = event.target.closest('a[href^="#"]');
    if (link && !event.defaultPrevented && !event.metaKey && !event.ctrlKey && !event.shiftKey && !event.altKey) {
      const view = link.hash.slice(1);
      if (SETTINGS_VIEWS.includes(view) || (view === "home" && link.closest("#view-about"))) {
        event.preventDefault();
        showView(view === "home" ? "landing" : view);
        return;
      }
    }
    const button = event.target.closest("button");
    if (!button?.closest("#view-prefs,#view-storage,#view-about")) return;
    const {uiAct, prefEngine, setting, control, type, value} = button.dataset;
    if (prefEngine) { engine = prefEngine; renderPreferences(); $("view-prefs").querySelector(`[data-pref-engine="${engine}"]`)?.focus({preventScroll:true}); }
    else if (setting || control) {
      write(setting || control, type || (["prescreen-strength","score-image-side"].includes(control) ? "radio" : "value"), value);
      renderPreferences();
      $("view-prefs").querySelector(`button[data-${setting ? "setting" : "control"}="${setting || control}"][data-value="${value}"]`)?.focus({preventScroll:true});
    } else if (uiAct === "mode-reset") {
      const selected = engine;
      const mode = modes[selected];
      if (!await openGlobalDialog(`恢复${mode}模式默认？`, "只重置这个模式的分组、推荐和专属参数。共用设置、API 供应商和历史任务都保留。", {ok:"恢复默认", cancel:true})) return;
      if (selected === currentEngine()) { resetCurrentModeSettings(); renderHomeModeOptions(); }
      else localStorage.setItem("pianke.selection." + selected, "{}");
      persistUiPreferences();
      if (document.body.dataset.view === "prefs") renderPreferences();
      toast(`已恢复${mode}模式默认。`);
    } else if (uiAct === "archive-root") await chooseDefaultArchive(button);
    else if (uiAct === "reveal") $("data-directory-reveal").click();
    else if (uiAct === "datadir") $("data-directory-choose").click();
    else if (uiAct === "cache-open") await openCacheInventory(button);
    else if (uiAct === "clear-all") await deleteTasks(lastJobs.map(job => job.job_id), {clearAll:true});
    else if (uiAct === "license") {
      try {
        const response = await fetch(components[3][3]);
        if (!response.ok) throw new Error("许可原文暂时无法读取");
        const content = document.createElement("div");
        content.innerHTML = '<p class="note">随应用附带的许可原文存放在本机，打开不需要联网。</p><pre class="score-audit"></pre><p class="small muted">完整条款见应用包内的 LICENSE 文件。</p>';
        content.querySelector("pre").textContent = await response.text();
        await openGlobalDialog("Driver.js 许可", content, {ok:"关闭",wide:true});
      } catch (error) { toast(error.message); }
    }
  });

  function updateField(event) {
    const field = event.target;
    if (!field.closest("#view-prefs") || (event.type === "input") !== (field.type === "range")) return;
    const {setting, control, type} = field.dataset;
    const id = setting || control;
    if (!id) return;
    if (id.startsWith("ft-") && !field.checked && ["ft-jpg","ft-hif","ft-raw"].every(key => key === id || !$(key).checked)) {
      field.checked = true;
      toast("至少保留一种扫描格式。");
      return;
    }
    write(id, type || (field.type === "checkbox" ? "checked" : "value"), field.type === "checkbox" ? field.checked : field.value);
    if (field.type === "range") {
      field.closest("label").querySelector(".num").textContent = field.value;
      $("prefs-mode-options").querySelector('[data-control="selection-preset"]').value = "custom";
    } else {
      renderPreferences();
      $("view-prefs").querySelector(`[data-${setting ? "setting" : "control"}="${id}"]`)?.focus({preventScroll:true});
    }
  }
  $("view-prefs").addEventListener("input",updateField);
  $("view-prefs").addEventListener("change",updateField);
  if (typeof MutationObserver !== "undefined") new MutationObserver(updateDataDirectory).observe($("data-directory-path"), {childList:true});
  globalThis.SettingsPages = {open,leave,applyAppearance};
})();
