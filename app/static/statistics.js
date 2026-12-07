/* 统计按需读取；不参与评分，不修改选片决定。 */
globalThis.StatisticsPage = (() => {
  const number = value => Number.isFinite(value) ? value.toLocaleString("zh-CN", {maximumFractionDigits: 1}) : "未记录";
  const duration = value => {
    if (!Number.isFinite(value)) return "未记录";
    const seconds = Math.round(Math.max(0, value));
    return `${String(Math.floor(seconds / 60)).padStart(2, "0")}:${String(seconds % 60).padStart(2, "0")}`;
  };
  function mount(host) {
    host.innerHTML = `<div class="page wide"><div class="head"><div><h1>任务统计</h1><p class="sub">按 全部 → 日期 → 文件夹 → 部分 选择统计范围。选择节点不会切换后台正在处理的任务。</p></div>
      <div class="row"><button type="button" class="btn" data-ui-act="stats-export" data-tip="把所选范围保存为 JSON 报告；不修改照片，也不请求评分" disabled>导出报告…</button></div></div>
      <div class="stats"><nav class="panel" style="padding:12px" aria-label="统计范围"><label class="sr" for="stq">搜索</label>
      <input class="input" id="stq" style="width:100%;margin-bottom:8px" placeholder="搜索任务" data-ui-change="stats-q" data-tip="筛选任务树">
      <div class="tree" role="tree" id="stats-tree" aria-label="任务树"></div></nav><div class="stack">
      <div class="panel empty" data-stats-empty><h2>这个范围还没有统计数据</h2><p>开始后这里会显示用时和星级分布。</p></div>
      <div class="kpis" data-stats-kpis hidden><div data-ui="kpi"><span>照片</span><b data-ui="kpi-value"></b></div><div data-ui="kpi"><span>任务用时</span><b data-ui="kpi-value"></b></div><div data-ui="kpi"><span>API 评级用时</span><b data-ui="kpi-value"></b></div><div data-ui="kpi"><span>已回传 Token</span><b data-ui="kpi-value"></b></div></div>
      <div class="cols2" data-stats-results hidden><section class="panel"><h2>星级分布</h2><div class="dist"></div><p class="note" style="margin-top:8px">未送评的照片不计入，不代表低评级。</p></section>
      <section class="panel"><h2>处理耗时</h2><table class="t"><thead><tr><th data-ui="table-head">阶段</th><th data-ui="table-head">用时</th></tr></thead><tbody><tr><td>准备预览</td><td></td></tr><tr><td>相似分组</td><td></td></tr><tr><td>API 评级</td><td></td></tr></tbody></table><p class="note" data-stats-missing style="margin-top:8px"></p></section></div>
      <section class="panel" data-stats-more hidden><details class="disc" data-toggle="stats-more"><summary data-tip="API 用量、重试、等待等">详细统计</summary><dl class="kv" style="margin-top:8px"><dt>API 请求</dt><dd></dd><dt>重试</dt><dd></dd><dt>排队等待</dt><dd></dd><dt>缺失 Token 记录</dt><dd></dd></dl></details>
      <details class="disc" data-toggle="stats-perf"><summary data-tip="只统计本次启动后；重启后重新计数，无记录不等于零">本次启动性能</summary><dl class="kv" style="margin-top:8px"><dt>内存峰值</dt><dd></dd><dt>图片读取</dt><dd></dd><dt>数据转移</dt><dd></dd></dl></details></section></div></div></div>`;
    const find = selector => host.querySelector(selector);
    const output = find("[data-stats-empty]");
    const exportButton = find('[data-ui-act="stats-export"]');
    const perf = find('[data-toggle="stats-perf"]');
    const facts = host.querySelectorAll(".kpis b");
    const stages = host.querySelectorAll("table.t td:nth-child(2)");
    const metrics = host.querySelectorAll('[data-toggle="stats-more"] dd');
    const performance = perf.querySelectorAll("dd");
    const toastStatus = message => { if (typeof toast === "function") toast(message); };
    let scope = "all", report, active = false, exporting = false, epoch = 0, timer, performanceEpoch = 0;
    const picker = StatisticsTree.mountPage(find("#stats-tree"), find("#stq"), id => {
      scope = id;
      render(null);
      void load();
    });
    const set = (nodes, values) => nodes.forEach((node, i) => { node.textContent = values[i]; });
    const statUrl = exportReport => `/api/statistics?${new URLSearchParams({v2_3: scope, ...(exportReport ? {export: "1"} : {})})}`;
    const isWaiting = selected => ["queued", "pending"].includes(selected?.task_state?.status);
    function render(selected) {
      const usage = selected?.usage || {};
      const hasRecords = selected?.runs?.length || usage.requests || selected?.completed_count
        || selected?.new_scored || selected?.baseline_scored;
      const hasData = Boolean(hasRecords || (selected?.photo_count && !isWaiting(selected)));
      report = hasData ? selected : null;
      output.hidden = hasData;
      exportButton.disabled = !hasData || exporting;
      for (const panel of host.querySelectorAll("[data-stats-kpis], [data-stats-results], [data-stats-more]")) panel.hidden = !hasData;
      if (!hasData) return;

      set(facts, [number(selected.photo_count), duration(selected.active_seconds), duration(selected.scoring_active_seconds), number(usage.total_tokens)]);
      const counts = [1, 2, 3, 4, 5].map(star => selected.stars?.[star] || 0);
      const maximum = Math.max(1, ...counts);
      const dist = find(".dist");
      dist.replaceChildren(...counts.map((count, i) => {
        const row = document.createElement("div"), label = document.createElement("span");
        const bar = document.createElement("i"), value = document.createElement("span");
        label.textContent = `${i + 1} 星`;
        bar.dataset.ui = "dist-bar";
        bar.style.width = `${count / maximum * 100}%`;
        value.className = "num";
        value.textContent = `${number(count)} 张`;
        row.append(label, bar, value);
        return row;
      }));
      const unit = (value, suffix) => Number.isFinite(value) ? `${number(value)} ${suffix}` : "未记录";
      set(stages, [unit(selected.preview_seconds, "秒"), unit(selected.grouping_seconds, "秒"), unit(selected.scoring_active_seconds, "秒")]);
      const missing = usage.unknown_usage_requests;
      find("[data-stats-missing]").textContent = Number.isFinite(missing) ? `有 ${number(missing)} 次请求未回传 Token，单独标为缺失。` : "缺失 Token 记录未统计。";
      set(metrics, [unit(usage.requests, "次"), unit(usage.retry_requests, "次"), unit(usage.queue_wait_seconds, "秒"), unit(missing, "次")]);
    }
    async function load() {
      const requestEpoch = ++epoch;
      clearTimeout(timer);
      try {
        const data = await fetchJSON(statUrl(false), {timeoutMs: 15000});
        if (!active || requestEpoch !== epoch) return;
        const summary = data.editions?.["2.3"];
        const selected = summary?.selected;
        scope = selected?.job_id || "all";
        picker.update(summary?.jobs || [], scope);
        output.querySelector("p").textContent = data.errors?.join("；") || (isWaiting(selected)
          ? "还没开始分析。开始后这里会显示用时和星级分布。"
          : "开始后这里会显示用时和星级分布。");
        render(selected);
      } catch (error) {
        if (active && requestEpoch === epoch && !report) output.querySelector("p").textContent = `读取统计失败：${error.message}`;
      } finally {
        if (active && requestEpoch === epoch) timer = setTimeout(load, 5000);
      }
    }
    async function loadPerformance() {
      const request = ++performanceEpoch;
      if (!active || !perf.open) return;
      try {
        const data = await fetchJSON("/api/performance", {timeoutMs: 5000});
        if (!active || request !== performanceEpoch || !perf.open) return;
        const decode = data.images?.stages?.source_decode;
        const peak = data.images?.peak_rss_bytes;
        const bytes = data.transfers?.copied_bytes;
        set(performance, [Number.isFinite(peak) ? `${number(peak / 1048576)} MB` : "未记录",
          decode?.count ? `${number(decode.count)} 次 · 平均 ${number(decode.seconds * 1000 / decode.count)} ms` : "未记录",
          Number.isFinite(bytes) ? `${number(bytes / 1048576)} MB` : "未记录"]);
      } catch (error) {
        if (active && request === performanceEpoch && perf.open) set(performance, ["未记录", "未记录", "未记录"]);
      }
    }
    perf.addEventListener("toggle", loadPerformance);
    exportButton.addEventListener("click", async () => {
      if (!active || !report || exporting) return;
      exportButton.disabled = exporting = true;
      try {
        const exportScope = scope;
        const data = await fetchJSON(statUrl(true));
        if (data.editions?.["2.3"]?.selected?.job_id !== exportScope) throw new Error("统计范围已变更，请重新选择后导出。");
        const content = JSON.stringify(data, null, 2);
        const handler = window.webkit?.messageHandlers?.saveStatistics;
        if (handler) {
          const result = await handler.postMessage({content});
          toastStatus(result.cancelled ? "已取消导出" : "报告已保存");
        } else {
          const link = document.createElement("a");
          link.href = URL.createObjectURL(new Blob([content], {type:"application/json"}));
          link.download = "拾光-任务统计.json";
          link.click();
          setTimeout(() => URL.revokeObjectURL(link.href), 1000);
        }
      } catch (error) { toastStatus(`导出失败：${error.message}`); }
      finally { exporting = false; exportButton.disabled = !report; }
    });
    return {
      open() { active = true; void load(); void loadPerformance(); },
      close() { active = false; ++epoch; ++performanceEpoch; clearTimeout(timer); },
    };
  }
  return {mount};
})();

(() => {
  // The workspace parks inactive pages in a fragment. The nav stays mounted.
  if (document.querySelector('#workspace-tool-statistics[href="#stats"]')) return;
  const toolEntry = document.getElementById("workspace-tool-statistics");
  const entries = toolEntry ? [toolEntry] : [];
  for (const view of document.querySelectorAll("section.old-view")) {
    if (toolEntry && view.id === "view-landing") continue;
    const toolbar = view.querySelector("#proc-toolbar, .header-actions, .arena-h-right, .done-h-right") || view.querySelector(".site-header");
    if (!toolbar) continue;
    const entry = document.createElement("button");
    entry.type = "button";
    entry.className = "btn sm statistics-entry btn-ghost small";
    entry.textContent = "统计";
    entry.setAttribute("aria-haspopup", "dialog");
    toolbar.append(entry); entries.push(entry);
  }
  const dialog = document.createElement("dialog");
  dialog.className = "statistics-dialog";
  dialog.setAttribute("aria-labelledby", "statistics-title");
  dialog.innerHTML = `<div class="statistics-head">
      <div><p class="statistics-eyebrow">用量 · 速度 · 评级</p><h2 id="statistics-title">任务统计</h2></div>
      <button type="button" class="btn btn-ghost" data-export disabled>导出报告</button>
      <button type="button" class="btn btn-ghost statistics-close" data-close aria-label="关闭统计">×</button>
    </div>
    <div class="statistics-toolbar"><label for="statistics-task">选择任务</label><div class="statistics-picker"></div></div>
    <p id="statistics-task-info" data-task-info></p><p data-status role="status" aria-live="polite">正在读取统计…</p>
    <div class="statistics-content">
      <div class="statistics-empty" data-empty hidden><span aria-hidden="true">—</span><h3>暂无统计记录</h3><p>开始任务后自动记录用量、速度与评级分布。未记录的历史用量不会补算成零。</p></div>
      <div data-dashboard hidden>
        <div class="statistics-summary" role="group" aria-label="任务概览">
          <article class="statistics-card"><h3>已完成评级</h3><strong data-value="completed">—</strong><p data-hint="completed"></p></article>
          <article class="statistics-card"><h3>已记录 Token</h3><strong data-value="tokens">—</strong><p data-hint="tokens"></p></article>
          <article class="statistics-card"><h3 data-title="active">实际运行时间</h3><strong data-value="active">—</strong><p data-hint="active">排除暂停与停止，包含重试等待</p></article>
          <article class="statistics-card"><h3>处理速度</h3><strong data-value="speed">—</strong><p data-hint="speed">新增完成评级／实际运行分钟</p></article>
          <article class="statistics-card"><h3>API 响应中位数</h3><strong data-value="response">—</strong><p>单次响应耗时，不含本地排队等待</p></article>
        </div>
        <section class="statistics-section" aria-labelledby="statistics-distribution-title"><div class="statistics-section-head"><h3 id="statistics-distribution-title">评级分布</h3><span>按各自尺度分别统计</span></div><div data-levels></div><div data-stars></div></section>
        <section class="statistics-section" aria-labelledby="statistics-providers-title"><div class="statistics-section-head"><h3 id="statistics-providers-title">API 使用情况</h3><span>按供应商与模型统计</span></div><p class="statistics-caption">用量包含分类、失败与重试。处理照片可能不同，分布不代表准确度排名。</p><div data-providers></div></section>
        <details class="statistics-technical"><summary>详细统计 <span>用量明细、等待与重试、阶段与运行条件</span></summary><div data-details></div><div data-probes></div><div data-notes></div></details>
      </div>
      <details class="statistics-technical" data-performance>
        <summary>本次启动性能 <span>内存、图片读取与文件转移</span></summary>
        <p class="statistics-caption">自本次启动累计，包含所有任务；重启后清零。阶段时间可能重叠，不等于总耗时。</p>
        <div data-performance-content role="status" aria-live="polite">展开后读取，不扫描原照片。</div>
      </details>
    </div>`;
  document.body.append(dialog);
  // 模态窗口内的方向键不能触发底下擂台的选片快捷键。
  dialog.addEventListener("keydown", event => event.stopPropagation());
  let report, timer, generation = 0, exporting = false, performanceTimer, performanceGeneration = 0;
  const choices = {};
  const find = selector => dialog.querySelector(selector);
  const text = (selector, value) => { const node = find(selector); if (node.textContent !== String(value)) node.textContent = value; };
  const el = (tag, value, parent) => {
    const item = document.createElement(tag);
    if (value != null) item.textContent = String(value);
    if (parent) parent.append(item);
    return item;
  };
  const number = value => value == null || !Number.isFinite(Number(value)) ? "未记录" : Number(value).toLocaleString("zh-CN", {maximumFractionDigits: 1});
  const seconds = value => value == null ? "未记录" : value > 0 && value < .1 ? "不足0.1秒" : `${number(value)} 秒`;
  const duration = value => value == null ? "未记录" : value < 60 ? seconds(value)
    : value < 3600 ? `${number(value / 60)} 分钟` : `${number(value / 3600)} 小时`;
  const json = value => JSON.stringify(value, null, 2);
  async function loadPerformance() {
    const details = find('[data-performance]'), content = find('[data-performance-content]');
    const epoch = ++performanceGeneration;
    clearTimeout(performanceTimer);
    if (!dialog.open || !details.open) return;
    try {
      const data = await fetchJSON('/api/performance', {timeoutMs:5000});
      if (epoch !== performanceGeneration || !dialog.open || !details.open) return;
      content.replaceChildren();
      const images = data.images || {}, transfers = data.transfers || {};
      el('p', `当前内存 ${number(images.rss_bytes == null ? null : images.rss_bytes / 1048576)} MB · 图片读取 ${number(images.active)}／${number(images.capacity)} · 排队 ${number(images.waiting)}`, content);
      el('p', `文件转移 ${number(transfers.active)}／${number(transfers.limit)} · 累计复制 ${number((transfers.copied_bytes || 0) / 1048576)} MB · 累计等待 ${seconds(transfers.wait_seconds)}`, content);
      const names = {source_decode:'图片解码', source_metadata:'原图信息', source_hash:'原图检查', preview_cache:'照片缓存', cached_image:'缓存读取', preview_cache_hit:'缓存命中', local_features:'本地特征', vision_request:'本地模型'};
      for (const [stage, item] of Object.entries(images.stages || {})) {
        el('p', `${names[stage] || '图片处理'}：${number(item.count)} 次 · 处理 ${seconds(item.seconds)} · 等待 ${seconds(item.wait_seconds)} · 异常 ${number(item.errors)} 次`, content);
      }
    } catch (error) {
      if (epoch === performanceGeneration && dialog.open && details.open) content.textContent = `性能信息暂不可用：${error.message}`;
    } finally {
      if (epoch === performanceGeneration && dialog.open && details.open) performanceTimer = setTimeout(loadPerformance, 5000);
    }
  }
  find('[data-performance]').addEventListener('toggle', loadPerformance);
  const statusName = value => ({pending:"等待开始", checking:"准备中", scanning:"扫描中", hashing:"分析中", grouping:"分组中",
    scoring:"评价中", queued:"排队中", "part-paused":"已暂停", paused:"已暂停", cancelled:"已取消", error:"需要处理", interrupted:"已中断", done:"分析已完成",
    "done(ai-review)":"等待确认", "done(prescreen)":"等待初筛确认"}[value] || "历史记录");
  const picker = StatisticsTree.mount(find(".statistics-picker"), id => {
    choices.v2_3 = id;
    report = null; find("[data-export]").disabled = true;
    find("[data-dashboard]").hidden = true; find("[data-empty]").hidden = true;
    text("[data-task-info]", "正在切换统计范围…"); text("[data-status]", "正在读取统计…"); load();
  }, statusName);
  choices.v2_3 = picker.value;
  function changed(node, value) {
    const signature = json(value);
    if (node.dataset.signature === signature) return false;
    node.dataset.signature = signature; node.replaceChildren(); return true;
  }
  function table(parent, headers, rows) {
    const scroll = el("div", null, parent); scroll.className = "statistics-scroll";
    const t = el("table", null, scroll);
    const head = el("tr", null, el("thead", null, t));
    headers.forEach(h => el("th", h, head));
    const body = el("tbody", null, t);
    rows.forEach(row => { const tr = el("tr", null, body); row.forEach(v => el("td", v ?? "未记录", tr)); });
  }
  function renderPicker(group, version) {
    picker.update(group?.jobs || [], group?.selected?.job_id);
    choices[`v${version.replace(".", "_")}`] = picker.value;
  }
  function bars(parent, title, entries) {
    const total = entries.reduce((sum, [, value]) => sum + value, 0);
    if (!total) return false;
    const group = el("div", null, parent); group.className = "statistics-bars";
    el("h4", `${title} · ${number(total)} 张`, group);
    entries.forEach(([label, count], index) => {
      const row = el("div", null, group); row.className = "statistics-bar-row";
      el("span", label, row);
      const track = el("div", null, row); track.className = "statistics-bar-track"; track.setAttribute("aria-hidden", "true");
      const fill = el("span", null, track); fill.className = `statistics-bar-fill tone-${index}`; fill.style.width = `${count / total * 100}%`;
      el("span", `${number(count)} 张 · ${number(count / total * 100)}%`, row);
    });
    return true;
  }
  function renderDistributions(s) {
    const levels = s.level_distribution || {}, scores = s.score_distribution || {}, stars = s.stars || {};
    const parent = find("[data-levels]");
    if (changed(parent, [levels, scores])) {
      let visible = false;
      visible = bars(parent, "三档评级", [["低", levels.low || 0], ["中", levels.middle || 0], ["高", levels.high || 0]]) || visible;
      visible = bars(parent, "五档评级", [["0 · 差",levels.poor || 0],["1 · 普通",levels.ordinary || 0],["2 · 好看",levels.pleasing || 0],["3 · 优秀",levels.excellent || 0],["4 · 精品",levels.exceptional || 0]]) || visible;
      visible = bars(parent, "百分制评分", ["<50", "50–64.9", "65–79.9", "80–89.9", "90–100"].map(key=>[key, scores[key] || 0])) || visible;
      if (!visible) el("p", "尚无可展示的评级，完成评分后自动更新。", parent);
    }
    const starBox = find("[data-stars]");
    if (changed(starBox, stars)) {
      el("h4", "评级结果对应星级", starBox);
      const row = el("div", null, starBox); row.className = "statistics-stars";
      const entries = Object.entries(stars).filter(([key])=>/^[0-5]$/.test(key)).sort(([a],[b])=>Number(a)-Number(b));
      for (const [star, count] of entries) el("span", `${star}星  ${number(count)}张`, row);
      if (!entries.length) el("p", "尚无星级结果。", row);
      el("p", "这里统计评级结果对应的星级，不代表已写入照片；原有星级保留与人工决定可能使实际写入结果不同。", starBox).className = "statistics-caption";
    }
  }
  function renderDetails(s, data) {
    const usage = s.usage || {}, parent = find("[data-details]");
    const rows = [
      ["输入／输出 Token", `${number(usage.input_tokens)} / ${number(usage.output_tokens)}`],
      ["缺少回执的估算 Token", number(usage.estimated_unknown_tokens)],
      ["用量回执完整率", usage.usage_coverage == null ? "未记录" : `${number(usage.usage_coverage * 100)}%`],
      ["缺少用量回执的请求", number(usage.unknown_usage_requests)],
      ["缓存／思考 Token（已包含于用量，不重复相加）", `${number(usage.cached_tokens)} / ${number(usage.reasoning_tokens)}`],
      ["请求／失败／重试", `${number(usage.requests)} / ${number(usage.failures)} / ${number(usage.retry_requests)}`],
      ["失败请求／重试请求的已记录 Token（可能重叠）", `${number(usage.failed_total_tokens)} / ${number(usage.retry_total_tokens)}`],
      ["经过时间／实际运行／评分运行", `${duration(s.elapsed_seconds)} / ${duration(s.active_seconds)} / ${duration(s.scoring_active_seconds)}`],
      ["API 响应中位数／P95", `${seconds(usage.api_response_median_seconds)} / ${seconds(usage.api_response_p95_seconds)}`],
      ["平均排队／其中额度等待", `${seconds(usage.queue_wait_mean_seconds)} / ${seconds(usage.quota_wait_mean_seconds)}`],
      ["平均重试退避／冷却等待", `${seconds(usage.retry_wait_mean_seconds)} / ${seconds(usage.cooldown_wait_mean_seconds)}`],
      ["复用在途请求／恢复已返回结果", `${number(s.scheduler_events?.inflight_reused)} / ${number(s.scheduler_events?.saved_response_reused)}`],
      ["起点已有评级／本次新增出分／本次新增完成", `${number(s.baseline_scored)} / ${number(s.new_scored)} / ${number(s.new_completed)}`],
      ["完整新样本／已有维度续评", `${number(s.full_new_scored)} / ${number(s.continued_samples)}`],
      ["每新增出分照片的已记录 Token", number(s.tokens_per_new_photo)],
    ];
    if (s.mean != null || s.median != null) rows.push(["百分制平均分／中位分", `${number(s.mean)} / ${number(s.median)}`]);
    const conditions = {评分协议:s.protocols, 当前条件:s.settings,
      运行段:(s.runs || []).map(r=>({开始:r.started,结束:r.ended,类型:r.kind,条件:r.settings}))};
    const conditionsOpen = parent.querySelector("details")?.open;
    const conditionsScroll = parent.querySelector("pre")?.scrollTop || 0;
    if (changed(parent, [rows, s.stages, conditions])) {
      table(parent, ["指标", "记录值"], rows);
      const stages = Object.entries(s.stages || {});
      if (stages.length) {
        el("h4", "阶段用量", parent);
        const names = {classify:"题材识别", observe:"整体评级", scoring:"评分", classification_v42:"题材识别", observation_v42:"维度观察"};
        table(parent, ["阶段", "请求", "已记录 Token", "响应中位数"], stages.map(([key,u])=>[names[key] || key, number(u.requests), number(u.total_tokens), seconds(u.api_response_median_seconds)]));
      }
      const conditionsBox = el("details", null, parent);
      conditionsBox.open = !!conditionsOpen;
      el("summary", "运行条件原始记录", conditionsBox);
      el("pre", json(conditions), conditionsBox).scrollTop = conditionsScroll;
    }
    const probes = find("[data-probes]");
    if (changed(probes, data.image_probes || {})) {
      el("h4", "图片能力测试 · 不计入任务用量", probes);
      const p = data.image_probes || {};
      el("p", `${number(p.requests)} 次请求 · 已记录 ${number(p.total_tokens)} Token`, probes);
    }
    const notes = find("[data-notes]");
    if (changed(notes, data.notes || [])) (data.notes || []).forEach(note=>el("p", note, notes));
  }
  function render(data) {
    const [version, group] = Object.entries(data.editions || {}).find(([v])=>v === "2.3") || Object.entries(data.editions || {})[0] || ["2.3", null];
    const s = group?.selected;
    renderPicker(group, version);
    find("[data-export]").disabled = !s || exporting;
    find("[data-empty]").hidden = !!s;
    find("[data-dashboard]").hidden = !s;
    if (!s) { text("[data-task-info]", ""); return; }
    const u = s.usage || {}, state = s.task_state || {};
    const engines = {fast:"基础模式", expert:"专家模式", tycoon:"深度选片模式"};
    text("[data-task-info]", `${statusName(state.status)} · ${s.scope_count > 1 ? `汇总${number(s.scope_count)}个部分／任务` : engines[s.settings?.engine] || "选片任务"}`);
    const completed = s.completed_count ?? s.new_completed;
    text('[data-value="completed"]', completed == null ? "未记录" : `${number(completed)} 张`);
    text('[data-hint="completed"]', `${state.pending_ratings == null ? "待评数量未记录" : `当前待评 ${number(state.pending_ratings)} 张`} · 本次新增 ${number(s.new_completed)} 张`);
    text('[data-value="tokens"]', number(u.total_tokens));
    text('[data-hint="tokens"]', u.usage_coverage == null ? "接口尚未返回用量记录" : `回执完整率 ${number(u.usage_coverage * 100)}% · 估算值另列明细`);
    text('[data-value="active"]', duration(s.active_seconds));
    text('[data-title="active"]', s.scope_count > 1 ? "累计任务运行时间" : "实际运行时间");
    text('[data-hint="active"]', s.scope_count > 1 ? "各任务运行时间累计，并行部分可能重叠" : "排除暂停与停止，包含重试等待");
    text('[data-hint="speed"]', s.speed_basis === "elapsed" ? "新增完成评级／整体时间跨度，包含暂停与排队" : "新增完成评级／实际运行分钟");
    text('[data-value="speed"]', s.photos_per_minute == null ? "未记录" : `${number(s.photos_per_minute)} 张/分`);
    text('[data-value="response"]', seconds(u.api_response_median_seconds));
    renderDistributions(s);
    const providers = find("[data-providers]");
    if (changed(providers, s.providers || [])) {
      if (!s.providers?.length) el("p", "尚无 API 请求记录。本地处理与未记录的历史请求不会计为零用量。", providers);
      else table(providers, ["供应商／模型", "已完成", "已记录 Token", "响应中位数", "请求／失败／重试"], s.providers.map(p=>[
        `${p.name}\n${p.model || "模型未记录"}`, `${number(p.completed)} 张`, number(p.usage?.total_tokens), seconds(p.usage?.api_response_median_seconds),
        `${number(p.usage?.requests)} / ${number(p.usage?.failures)} / ${number(p.usage?.retry_requests)}`]));
    }
    renderDetails(s, data);
  }
  async function load() {
    const epoch = ++generation;
    clearTimeout(timer);
    try {
      const data = await fetchJSON(`/api/statistics?${new URLSearchParams(choices)}`, {timeoutMs:15000});
      if (epoch !== generation || !dialog.open) return;
      report = data;
      render(data);
      text("[data-status]", data.errors?.join("；") || "每5秒更新 · 未记录不等于零 · 统计从启用时开始");
      find("[data-status]").dataset.state = data.errors?.length ? "error" : "ready";
    } catch (error) {
      if (epoch === generation && dialog.open) {
        text("[data-status]", error.status === 404 ? "当前后台尚未加载统计功能，任务保存后重新打开软件即可使用。"
          : `读取统计失败，5秒后重试：${error.message}`);
        find("[data-status]").dataset.state = "error";
      }
    } finally {
      if (epoch === generation && dialog.open) timer = setTimeout(load, 5000);
    }
  }
  entries.forEach(entry => { entry.onclick = () => { dialog.showModal(); load(); loadPerformance(); }; });
  find("[data-close]").onclick = () => dialog.close();
  dialog.addEventListener("close", () => { ++generation; ++performanceGeneration; clearTimeout(timer); clearTimeout(performanceTimer); picker.close(); });
  dialog.querySelector("[data-export]").onclick = async () => {
    const button = dialog.querySelector("[data-export]");
    if (!report || button.disabled) return;
    button.disabled = true; exporting = true;
    try {
      const content = json(await fetchJSON(`/api/statistics?${new URLSearchParams({...choices, export:"1"})}`));
      if (window.webkit?.messageHandlers?.saveStatistics) {
        const result = await window.webkit.messageHandlers.saveStatistics.postMessage({content});
        dialog.querySelector("[data-status]").textContent = result.cancelled ? "已取消导出" : "报告已保存";
      } else {
        const url = URL.createObjectURL(new Blob([content], {type:"application/json"}));
        const link = el("a"); link.href = url; link.download = "拾光-任务统计.json"; link.click();
        setTimeout(() => URL.revokeObjectURL(url), 1000);
      }
    } catch (error) { dialog.querySelector("[data-status]").textContent = `导出失败：${error.message}`; }
    finally { exporting = false; button.disabled = !report; }
  };
})();
