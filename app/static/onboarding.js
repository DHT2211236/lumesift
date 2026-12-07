// 本地、只读的分阶段教程；状态独立合并，不受普通设置保存顺序影响。
(() => {
  const KEY = "pianke.onboarding.v1";
  const INTRO = "quick-start";
  const BLOCKING_DIALOG = "dialog[open]:not(#onboarding-menu), .modal:not(.hidden), #lightbox:not(.hidden), #ai-busy:not(.hidden)";
  const chapters = {
    [INTRO]: {label: "一分钟入门", steps: [
      ["#dropzone", "拾光做什么", "从一整个文件夹开始：本地把相似照片分组，AI 评价每组的首选和次选，最后由你确认写星或归档。原片在你确认前不会改动。"],
      [null, "三个模式", "基础和专家只在本地分析；深度会把推荐照片和独照送去你配置的 API 评级，可能计费。"],
      [null, "最后一步永远是你", "「接受 AI 建议」只保存决定；写星、复制、移动是单独的一步，执行前都会给出摘要。可撤销的操作会显示「撤销」。"],
    ]},
    landing: {label: "导入 · 模式与任务分割", steps: [
      ["#dropzone", "从照片文件夹开始", "选择、拖入文件夹，或粘贴完整路径。先看扫描到的照片数量。模式卡按可比较的本机任务记录估算耗时和 Token，记录不足时显示待估算。"],
      [".modes", "选择适合这批照片的模式", "在首页选择模式。基础模式用本地分组和轻量推荐，专家模式增加本地视觉分析，深度选片模式用本地分组和你配置的图片 API，显示美学评级和理由。"],
      ["[aria-label='任务分割']", "大批照片可以分段处理", "在首页选择每部分 100／150 张或不分割。需要分割时，先确认预览。任务启动后可在顶栏「任务」按月份浏览或搜索文件夹，再直接打开对应部分。"],
      ["#start-btn", "确认后再开始", "点击「开始选片」提交任务。顶栏「设置 → 使用偏好」可调整新任务的默认操作和归档父目录。在当前任务的设置中核对实际处理方式和目录。同一文件夹已有历史任务时，按提示继续原进度或重新开始。"],
    ]},
    api: {label: "API 配置 · 添加与并发加速", steps: [
      [".modes", "深度模式需要图片 API", "在深度模式的缺少 API 提示里点「API 设置」，或从「设置 → API 供应商」进入。接口须支持图片输入和 OpenAI 兼容图片聊天格式。基础、专家模式可在本地处理。"],
      ["#provider-add", "添加供应商与密钥", "点击「添加供应商」，填写便于辨认的名称、服务商提供的 API 地址和 API 密钥。密钥从服务商后台获取，不是网页登录密码；配置保存在本机，请勿分享密钥或包含密钥的截图。配置窗口内也有可展开的填写说明。"],
      ["#provider-manager", "获取模型，再确认图片能力", "输入地址与密钥后会自动获取模型列表，也可点「获取模型列表」。选择支持图片的模型；列表缺失时手动填写服务商提供的准确模型 ID。能列出模型不代表支持图片，也不保证评级效果。"],
      ["#provider-manager", "测试由你决定，保存后才启用", "「测试图片支持」会发送内置色块，可能计费，只在你主动点击时执行。保存并启用供应商后，接口可参与后续评级，已完成的结果不会因此重算。深度评级会把缩小的照片预览发送给实际参与评价的供应商，请先确认其费用和隐私政策；教程本身不会上传。"],
      ["#provider-cards", "多个 API 可以加快整批处理", "添加并勾选多个可用接口，软件会将不同照片分配给它们并行评价，通常能缩短整批等待。正常分配不是向所有接口重复评价同一张照片，异常重试另计。优先使用同一模型，避免混用模型的评级尺度不同；实际速度不保证翻倍，费用也不一定降低。"],
      ["#provider-privacy", "先用自动并发，留意接口状态", "速度受接口限额、网络和本地照片准备影响。同一账号的多个密钥可能共享限额，请在高级设置填写相同「共享额度分组」；并发、每分钟请求及 Token 上限先保持 0（自动）。评级因接口问题暂停时，检查模型、地址、密钥和余额，修正后在任务的 API 暂停提示中点「恢复…」。"],
    ]},
    processing: {label: "处理中 · 缓存与分组", steps: [
      ["#stages", "查看每个处理阶段", "扫描清单在准备时按候选文件组计数，配对完成后按照片张数计数。随后可查看缓存预览、相似分组和组内推荐的进度；深度模式还会显示 API 评级进度。"],
      ["#proc-wall", "浏览照片与评级", "同色边框和组号标识同组照片。可关闭着色，也可在手动滚动后点「回到当前」恢复跟随。深度模式可以点「查看已评级照片」先浏览已完成的评级。"],
      ["#proc-terminal-header", "查看进度与断点", "点击「处理明细」可逐行查看记录。点页首「任务」可随时离开，并从任务列表返回。需要停止时点「终止分析」，等页面显示断点结果后再继续。"],
    ]},
    prescreen: {label: "初筛 · 人工复核", steps: [
      ["#prescreen-chips", "先检查建议放手的照片", "按原因筛选。点击单张卡片可保留该照片；需要逐组再比较时，点「全部保留，我自己看」。"],
      ["#btn-prescreen-continue", "核对数量后进入选片", "按钮会显示仍建议放手的张数。确认后进入分组预览。使用「跳过复核」时，弹窗会请你确认是否按当前结果继续。"],
    ]},
    preview: {label: "分组 · 预览与选片", steps: [
      ["#preview-grid", "先看相似照片如何成组", "预览各组照片和推荐结果，确认分组是否符合本次拍摄。你可以先浏览，再进入擂台逐组比较。"],
      ["#btn-preview-continue", "对已有分组开始选片", "点击「开始选片」继续。有待比较的照片会进入擂台。想调整成组条件，可打开「如何调整分组？」。"],
    ]},
    "ai-review": {label: "AI 结果 · 接受与擂台", steps: [
      ["#ai-result-filters", "查看分组和评级", "每组照片沿原顺序显示，首选和次选在左上角，星级在右上角。用筛选切换结果，用缩略图滑杆调整尺寸，或展开「全部照片」定位。遇到评级失败，可在详情补评单张，或打开「批量操作」一键补评。补评可能产生 API 费用。"],
      ["#btn-ai-detail-toggle", "查看所选照片详情", "点照片查看拍摄参数、文件信息和完整评级理由。接受 AI 建议前，也可以在详情勾选「保留原星级」。旧任务可能会先核对所选照片和配对文件的原星级。宽窗口的详情在右侧，窄窗口则看窗口是否容得下。双击或在照片卡上按 Enter 看大图。大图中用 ←／→ 切换，Home／End 跳到首尾，Esc 关闭，点「原图」加载原始分辨率。按 ? 查看快捷键。"],
      ["#view-ai-review .rv-head .menu", "按组进入擂台", "先按组标记「加入擂台重选」，再点「所选进入擂台」。也可从「批量操作」打开「全部进入擂台…」，核对适用组数再确认。组内有照片勾选保留原星级时，整组暂不入队。确认只是入队，不写文件。"],
      ["#btn-ai-accept", "接受 AI 建议只保存决定", "先复核，再点「接受 AI 建议」并核对结果。原片身份核对失败时，提示会显示未接受的张数和原因。可从提示条撤销接受或打开「写入／归档…」。收起保存进度后仍可从「查看详情」核对原操作。"],
      ["#btn-ai-apply", "在「写入／归档…」选择文件操作", "打星写元数据，已写星和已保留原星级分别计数。复制保留原片，移动改变原片位置。确认操作和路径后点「开始」。归档结果按本次提交的照片计算。中断后选「继续原操作」或「从头检查」，已保存的决定和操作记录会保留。"],
      ["#ai-archive-operation-details", "恢复原片位置或撤销", "磁盘重新连接后可点「重查原片」；文件夹位置改变时用「重新定位原片」，核对后再使用新位置。定位不改文件或评级。遇到受阻先看详情；需要恢复最近的文件操作时，只有显示可用的「撤销」才可执行。"],
    ]},
    arena: {label: "擂台 · 比较与快捷键", steps: [
      [".ar-act", "一组一组比较", "← 选左，→ 选右，↑ 都留，↓ 都弃。[／] 单独淘汰一侧，S 稍后再决，Z 切换缩放。剩一张时用 ↑ 保留或 ↓ 淘汰。"],
      ["#btn-undo", "撤销当前组的上一步", "按 Shift+Z 或点「撤销」可恢复当前组上一步。擂台会先保存决定。基础与专家模式结束后从任务页执行文件操作，深度模式回到评级结果后可以打开「写入／归档…」。"],
    ]},
    done: {label: "完成 · 结果与后续", steps: [
      ["#done-title", "核对结果和实际保存位置", "查看胜出、淘汰、未决照片与归档目录，确认数量和文件操作结果；未完成或失败项按页面提示继续处理。复制保留原片，移动改变原片位置，打星写入原位置的元数据。"],
      ["#btn-open-folder", "核对文件后再开始下一批", "可打开结果文件夹核对，或返回主页继续其他任务。需要撤销时回到该任务的对应入口，只能撤销仍支持恢复的操作。当前页标题栏的「使用教程」可随时重新打开。"],
      ["#btn-redo-folder", "按原设置重新分析", "确认前核对将清理或移回的文件。应用会逐个验证旧归档，发现原位置有同名文件或无法确认文件归属时会暂停。已经导出的水印副本会保留。"],
    ]},
    "archive-error": {label: "归档受阻 · 检查与恢复", steps: [
      ["#archive-error-message", "任务和已确认的决定仍保留", "先看本页提示，确认原片和目标目录均可访问，必要时重新连接磁盘并检查可用空间。没有核对前，不重复提交归档。"],
      ["#archive-error-recheck", "核对原操作，再补做未完成的部分", "「重新检查结果」用于查看结果，不会重新归档。出现「重试归档」时，可在解决受阻原因后重试；只需回看任务时可从「全部任务」进入。"],
    ]},
  };
  let state = {seen: [], dismissed: false}, ready = false, view = "landing", timer, tour, autoIntro = false;
  let allowAutoIntro = true;
  let saving = Promise.resolve();
  const menu = document.getElementById("onboarding-menu");
  const el = id => document.getElementById(id) || menu.querySelector("#" + id);
  const help = el("onboarding-help");
  let returnToStep = null;
  // 后台结果可能在讲解进行到一半时弹出确认；不要让教程继续拦截键盘。
  const dialogs = new MutationObserver(() => {
    if (!document.querySelector(BLOCKING_DIALOG)) return;
    returnToStep = null;
    stop();
    if (menu.open) menu.close();
  });
  function watchDialogs() {
    dialogs.observe(document.body, {subtree: true, childList: true, attributes: true, attributeFilter: ["class", "open"]});
  }
  function normalise(value) {
    return {seen: [...new Set((Array.isArray(value?.seen) ? value.seen : []).filter(key => typeof key === "string" && Object.hasOwn(chapters, key)))], dismissed: value?.dismissed === true};
  }
  function combine(a, b) {
    return normalise({seen: [...a.seen, ...b.seen], dismissed: a.dismissed || b.dismissed});
  }
  function localState() {
    try { return normalise(JSON.parse(localStorage.getItem(KEY) || "{}")); } catch { return normalise({}); }
  }
  function storeLocally() {
    try { localStorage.setItem(KEY, JSON.stringify(state)); return true; } catch { return false; }
  }
  function save() {
    const storedLocally = storeLocally();
    const snapshot = {seen: [...state.seen], dismissed: state.dismissed};
    saving = saving.catch(() => {}).then(async () => {
      try {
        const result = await fetchJSON("/api/preferences/onboarding", {method: "POST", body: JSON.stringify(snapshot)});
        state = combine(state, normalise(result));
        storeLocally();
        el("onboarding-save-status").textContent = "教程进度已保存在本机。";
      } catch (error) {
        const fallback = storedLocally ? "只保留在当前浏览器" : "只保留到本次窗口关闭";
        el("onboarding-save-status").textContent = `教程进度暂未保存到应用，${fallback}：${error.message}`;
        toast(el("onboarding-save-status").textContent);
      }
    });
    return saving;
  }
  function stop() {
    clearTimeout(timer);
    tour?.destroy();
  }
  function available(target) {
    return target?.isConnected && !target.closest("[hidden], [inert], [aria-hidden=true]") &&
      !target.matches(":disabled, [aria-disabled=true]") && target.getClientRects().length > 0 &&
      getComputedStyle(target).visibility === "visible";
  }
  function restoreFocus(opener) {
    // Driver.js 先收起浮层，再恢复它记住的焦点；也覆盖 Safari 鼠标点击不聚焦按钮的情况。
    queueMicrotask(() => {
      if (tour || menu.open || document.querySelector(BLOCKING_DIALOG)) return;
      const target = available(opener) ? opener : help;
      if (available(target)) target.focus({preventScroll: true});
    });
  }
  function start(phase, opener = help, automatic = false, step = 0) {
    stop();
    if (!automatic) allowAutoIntro = false;
    const chapter = chapters[phase];
    if (!chapter || menu.open || document.querySelector(BLOCKING_DIALOG)) return;
    if (!globalThis.driver?.js?.driver) { toast("教程组件未能加载，请重新打开应用。"); return; }
    autoIntro = automatic;
    let skipped = false;
    const steps = chapter.steps.map(([selector, title, description]) => {
      const onPage = phase === view || (phase === INTRO && view === "landing") ||
        (phase === "api" && ["landing", "providers"].includes(view));
      const element = onPage && selector ? () => {
        const target = document.querySelector(selector);
        return available(target) ? target : undefined;
      } : undefined;
      return {element, popover: {title, description, side: "bottom", align: "start"}};
    });
    tour = globalThis.driver.js.driver({
      steps, animate: false, smoothScroll: false, disableActiveInteraction: true,
      overlayClickBehavior: "none", overlayOpacity: 0.42, stagePadding: 8,
      popoverClass: "pianke-onboarding", showProgress: true,
      progressText: "{{current}} / {{total}}", nextBtnText: "下一步", prevBtnText: "上一步",
      doneBtnText: phase === INTRO ? "完成入门" : "读完了", closeBtnLabel: "关闭教程",
      onPopoverRender(popover) {
        // CP15：引导浮层页脚按钮使用 V4 小按钮类（不再依赖 v4-theme.css 旧规则）
        for (const button of [popover.previousButton, popover.nextButton]) button?.classList.add("btn", "sm");
        popover.closeButton.dataset.uiAct = "tour-close";
        popover.previousButton.dataset.uiAct = "tour-step";
        popover.previousButton.dataset.uiArg = "-1";
        popover.nextButton.dataset.uiAct = "tour-step";
        popover.nextButton.dataset.uiArg = "1";
        if (phase === INTRO) {
          const skip = document.createElement("button");
          skip.type = "button"; skip.className = "onboarding-skip"; skip.textContent = "跳过入门";
          skip.dataset.uiAct = "tour-close";
          skip.addEventListener("click", () => { skipped = true; tour.destroy(); });
          popover.wrapper.appendChild(skip);
        }
        const directory = document.createElement("button");
        directory.type = "button";
        directory.className = "btn sm quiet";
        directory.dataset.uiAct = "tour-menu";
        directory.textContent = chapter.label + " ▾";
        directory.setAttribute("aria-haspopup", "dialog");
        directory.addEventListener("click", () => {
          returnToStep = {phase, opener, automatic, step: tour.getActiveIndex()};
          stop();
          openMenu();
        });
        popover.wrapper.prepend(directory);
      },
      onDestroyed(_, __, {reason}) {
        tour = null;
        autoIntro = false;
        if (!menu.open) dialogs.disconnect();
        document.body.classList.remove("tutorial-open");
        if (reason === "done" && !state.seen.includes(phase)) {
          state.seen.push(phase);
          void save();
        } else if (phase === INTRO && !state.dismissed && !state.seen.includes(INTRO) &&
            (skipped || (!state.seen.length && (reason === "close" || reason === "escape")))) {
          state.dismissed = true;
          void save();
        }
        restoreFocus(opener);
      },
    });
    document.body.classList.add("tutorial-open");
    tour.drive(step);
    if (tour) watchDialogs();
  }
  function viewChanged(name) {
    if (view !== name) {
      view = name;
      allowAutoIntro = false;
      returnToStep = null;
      stop();
      if (menu.open) menu.close();
    }
    placeHelp(name);
  }
  function placeHelp(name) {
    const page = el(`view-${name}`);
    if (!page) return;
    const host = page.querySelector(".header-actions, .arena-h-right, .done-h-right") || page.querySelector("header") || page;
    if (help.parentNode !== host) host.appendChild(help);
    const current = el("onboarding-current-chapter");
    current.hidden = !chapters[name];
    current.textContent = chapters[name] ? `当前章节：${chapters[name].label}` : "查看当前章节";
  }
  async function init() {
    if (ready) return;
    ready = true;
    const savedLocally = localState();
    try {
      const saved = normalise(await fetchJSON("/api/preferences/onboarding"));
      state = combine(combine(state, saved), savedLocally);
      if (state.seen.length !== saved.seen.length || state.dismissed !== saved.dismissed) void save();
      // 只在首次打开首页时提示；不在跨页、返回主页或已有用户升级时重复出现。
      if (allowAutoIntro && view === "landing" && !state.seen.length && !state.dismissed) {
        timer = setTimeout(() => {
          if (allowAutoIntro && !el("help-menu")?.open && !state.seen.length && !state.dismissed) start(INTRO, help, true);
        }, 400);
      }
    } catch (error) {
      state = combine(state, savedLocally);
      el("onboarding-save-status").textContent = "教程进度读取失败，可手动查看：" + error.message;
      toast(el("onboarding-save-status").textContent);
    }
  }
  function menuChapter(phase) {
    returnToStep = null;
    menu.close();
    start(phase);
  }
  for (const [phase, chapter] of Object.entries(chapters)) {
    const button = document.createElement("button");
    button.type = "button"; button.className = "btn"; button.textContent = chapter.label;  // CP15：V4 按钮类
    button.dataset.uiAct = "tour-ch";
    button.addEventListener("click", () => menuChapter(phase));
    el("onboarding-chapters").appendChild(button);
  }
  function openMenu() {
    document.body.appendChild(menu);
    menu.showModal();
    watchDialogs();
  }
  help.addEventListener("click", () => {
    if (menu.open || document.querySelector(BLOCKING_DIALOG)) return;
    allowAutoIntro = false;
    stop();
    openMenu();
  });
  el("onboarding-current-chapter").addEventListener("click", () => menuChapter(view));
  el("onboarding-menu-close").addEventListener("click", () => menu.close());
  // Driver.js handles Escape on keyup. Resume only after that key is released.
  menu.addEventListener("keydown", event => {
    if (returnToStep && event.key === "Escape") event.preventDefault();
  });
  menu.addEventListener("keyup", event => {
    if (returnToStep && event.key === "Escape") menu.close();
  });
  menu.addEventListener("close", () => {
    if (menu.open) return;
    menu.remove();
    if (!tour) dialogs.disconnect();
    const resume = returnToStep;
    returnToStep = null;
    if (resume && !document.querySelector(BLOCKING_DIALOG)) {
      start(resume.phase, resume.opener, resume.automatic, resume.step);
      return;
    }
    restoreFocus(help);
  });
  menu.remove();
  window.addEventListener("storage", event => {
    if (event.key !== KEY) return;
    state = combine(state, localState());
    if (autoIntro && (state.seen.length || state.dismissed)) stop();
  });
  globalThis.Onboarding = {init, viewChanged, active: () => !!tour || menu.open};
})();
