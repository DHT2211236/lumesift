/* 目录与汇总共用稳定任务 ID；展开时只绘制可见行。 */
globalThis.StatisticsTree = (() => {
  const key = "shiguang.statistics.tree.v1";
  const engines = {fast:"基础", expert:"专家", tycoon:"深度"};
  function build(jobs, statusName, {byMonth = false} = {}) {
    const root = {id:"all", label:"全部任务", children:[], path:"全部任务"};
    const dates = new Map(), projects = new Map();
    const physical = jobs.filter(j => j.job_id !== "all" && !/^(date|month):/.test(j.job_id));
    const node = job => ({id:job.job_id, job, children:[], label:"", path:""});
    for (const job of physical.filter(j => j.job_id.startsWith("project:") || !j.settings?.project_id)) {
      const date = (job.date_key || "unknown").slice(0, byMonth ? 7 : 10);
      if (!dates.has(date)) {
        const [year, month] = date.split("-");
        const label = date === "unknown" ? "日期未记录" : byMonth ? `${year} 年 ${Number(month)} 月` : date;
        dates.set(date, {id:`${byMonth ? "month" : "date"}:${date}`, label, children:[]});
      }
      const item = node(job), folder = (job.settings?.folder || "任务").replace(/\/+$/, "").split("/").pop();
      const time = job.started ? new Date(job.started*1000).toLocaleTimeString("zh-CN", {hour:"2-digit",minute:"2-digit",hour12:false}) : "";
      item.label = byMonth ? folder : [folder, time, engines[job.settings?.engine]].filter(Boolean).join(" · ");
      item.title = job.settings?.folder || folder;
      dates.get(date).children.push(item);
      if (job.job_id.startsWith("project:")) projects.set(job.settings.project_id, item);
    }
    for (const job of physical.filter(j => !j.job_id.startsWith("project:") && j.settings?.project_id)) {
      const parent = projects.get(job.settings.project_id);
      if (!parent) continue;
      const item = node(job);
      item.label = `第${job.settings.part_index || "?"}部分`;
      item.title = `第${job.settings.part_index || "?"} / ${job.settings.part_count || "?"}部分`;
      parent.children.push(item);
    }
    root.children = [...dates.entries()].sort(([a],[b]) => a === "unknown" ? 1 : b === "unknown" ? -1 : b.localeCompare(a)).map(([,date]) => date);
    const indexed = new Map();
    function visit(item, parent, level) {
      item.parent = parent; item.level = level;
      item.path = parent ? `${parent.path} / ${item.label}` : item.label;
      item.detail = item.job ? statusName(item.job.task_state?.status) : `${item.children.length}个${level === 1 ? "日期" : "任务"}`;
      if (item.children.length && level === 3) item.detail = `${item.children.length}部分 · ${item.detail}`;
      indexed.set(item.id, item);
      if (level === 2) {
        item.children.sort((a,b) => (b.job.started || 0)-(a.job.started || 0) || a.id.localeCompare(b.id));
        const counts = new Map();
        item.children.forEach(c => counts.set(c.label, (counts.get(c.label) || 0)+1));
        item.children.forEach(c => { if (counts.get(c.label) > 1) c.label += ` · ${c.id.replace(/^project:/, "").slice(0,8)}`; });
      }
      if (level === 3) item.children.sort((a,b) => (a.job.settings.part_index || 0)-(b.job.settings.part_index || 0) || a.id.localeCompare(b.id));
      item.children.forEach(c => visit(c, item, level+1));
    }
    visit(root, null, 1);
    return {root, indexed};
  }
  function mount(host, onSelect, statusName) {
    let saved = {};
    try { saved = JSON.parse(localStorage.getItem(key) || "{}") || {}; } catch (_) {}
    let selected = typeof saved.selected === "string" ? saved.selected : "all";
    const expanded = new Set(Array.isArray(saved.expanded) ? saved.expanded : ["all"]);
    let model, signature, focused = selected, rows = [], open = false;
    host.innerHTML = `<button type="button" id="statistics-task" class="statistics-tree-trigger" aria-expanded="false" aria-controls="statistics-tree-panel" aria-describedby="statistics-task-info" disabled>正在读取…</button>
      <div id="statistics-tree-panel" class="statistics-tree-panel" hidden><input type="search" class="statistics-tree-search" placeholder="搜索文件夹、日期或部分" aria-label="搜索统计任务"><div class="statistics-tree-list" role="tree" aria-label="统计任务范围" tabindex="0"><div class="statistics-tree-spacer"></div></div><p class="statistics-tree-help">点击箭头展开，点击文字查看统计</p></div>`;
    const trigger = host.querySelector("button"), panel = host.querySelector(".statistics-tree-panel");
    const search = host.querySelector("input"), list = host.querySelector("[role=tree]"), spacer = list.firstElementChild;
    function persist() {
      saved.scroll=list.scrollTop;
      try { localStorage.setItem(key, JSON.stringify({selected, expanded:[...expanded], scroll:list.scrollTop})); } catch (_) {}
    }
    function reveal(id) { for (let n = model?.indexed.get(id)?.parent; n; n=n.parent) expanded.add(n.id); }
    function flatten() {
      const query = search.value.trim().toLocaleLowerCase();
      const matches = new Set();
      if (query) {
        for (const item of model.indexed.values()) if (`${item.label} ${item.title || ""}`.toLocaleLowerCase().includes(query)) {
          for (let n=item; n; n=n.parent) matches.add(n.id);
        }
      }
      rows = [];
      function visit(item, inherited=false) {
        if (query && !inherited && !matches.has(item.id)) return;
        rows.push(item);
        const ownMatch = query && `${item.label} ${item.title || ""}`.toLocaleLowerCase().includes(query);
        if (query || expanded.has(item.id)) item.children.forEach(c => visit(c, inherited || ownMatch));
      }
      visit(model.root);
    }
    function paint() {
      spacer.replaceChildren(); spacer.style.height = `${Math.max(1,rows.length)*40}px`;
      const start = Math.max(0, Math.floor(list.scrollTop/40)-4), end = Math.min(rows.length, start+Math.ceil((list.clientHeight || 280)/40)+8);
      for (let index=start; index<end; index++) {
        const item = rows[index], row = document.createElement("div");
        row.className = "statistics-tree-row"; row.id = `statistics-node-${encodeURIComponent(item.id)}`;
        row.dataset.id = item.id; row.style.top = `${index*40}px`; row.style.paddingLeft = `${8+(item.level-1)*18}px`;
        row.setAttribute("role", "treeitem"); row.setAttribute("aria-level", item.level);
        row.setAttribute("aria-selected", String(item.id === selected));
        row.setAttribute("aria-setsize", item.parent?.children.length || 1);
        row.setAttribute("aria-posinset", item.parent ? item.parent.children.indexOf(item)+1 : 1);
        row.classList.toggle("is-focused", item.id === focused);
        if (item.children.length) row.setAttribute("aria-expanded", String(!!search.value.trim() || expanded.has(item.id)));
        const arrow = document.createElement("span"); arrow.className = "statistics-tree-arrow"; arrow.dataset.toggle = "true";
        arrow.setAttribute("aria-hidden", "true"); arrow.textContent = item.children.length ? (row.getAttribute("aria-expanded") === "true" ? "▾" : "▸") : "";
        const title = document.createElement("span"); title.className = "statistics-tree-label"; title.textContent = item.label;
        const detail = document.createElement("span"); detail.className = "statistics-tree-detail"; detail.textContent = item.detail;
        row.title = item.title || item.path; row.append(arrow, title, detail); spacer.append(row);
      }
      const focusRow = document.getElementById(`statistics-node-${encodeURIComponent(focused)}`);
      if (focusRow) list.setAttribute("aria-activedescendant", focusRow.id); else list.removeAttribute("aria-activedescendant");
      if (!rows.length) { const empty = document.createElement("p"); empty.textContent="没有匹配的任务"; spacer.append(empty); }
    }
    function rebuild() {
      flatten(); list.style.height=`min(280px,35dvh,${Math.max(1,rows.length)*40}px)`; paint();
    }
    function focusIntoView() {
      const next=rows.findIndex(n => n.id === focused);
      if (next < 0) return;
      if (next*40 < list.scrollTop) list.scrollTop=next*40;
      else if ((next+1)*40 > list.scrollTop+list.clientHeight) list.scrollTop=(next+1)*40-list.clientHeight;
      paint();
    }
    function close() { open=false; panel.hidden=true; trigger.setAttribute("aria-expanded","false"); persist(); }
    function choose(id) {
      selected=id; focused=id; reveal(id); trigger.textContent=model.indexed.get(id).path;
      close(); trigger.focus(); onSelect(id);
    }
    trigger.onclick = () => {
      if (open) { close(); return; }
      reveal(selected); open=true; panel.hidden=false; trigger.setAttribute("aria-expanded","true");
      rebuild(); list.scrollTop=Number(saved.scroll) || 0;
      if (!list.scrollTop && selected !== "all") {
        const index=rows.findIndex(n => n.id === selected);
        if (index*40 > list.clientHeight) list.scrollTop=Math.max(0,index*40-list.clientHeight/2);
      }
      paint(); search.focus();
    };
    search.oninput = () => { list.scrollTop=0; rebuild(); };
    list.onscroll = () => { paint(); persist(); };
    list.onclick = event => {
      const row = event.target.closest("[data-id]"); if (!row) return;
      focused=row.dataset.id;
      if (event.target.dataset.toggle && model.indexed.get(focused).children.length) {
        const wasOpen=row.getAttribute("aria-expanded") === "true";
        if (search.value.trim()) {
          rows.filter(n => n.children.length).forEach(n => expanded.add(n.id)); search.value="";
        }
        wasOpen ? expanded.delete(focused) : expanded.add(focused); rebuild(); focusIntoView(); persist(); list.focus();
      } else choose(focused);
    };
    panel.onkeydown = event => {
      if (event.key === "Escape") { event.preventDefault(); event.stopPropagation(); close(); trigger.focus(); return; }
      if (event.target === search) {
        if (event.key !== "ArrowDown") return;
        event.preventDefault(); focused=rows[0]?.id; list.focus(); paint(); return;
      }
      const index = rows.findIndex(n => n.id === focused), item=rows[index];
      if (!item) return;
      if (!["ArrowDown","ArrowUp","ArrowLeft","ArrowRight","Home","End","Enter"," "].includes(event.key)) return;
      event.preventDefault(); event.stopPropagation();
      if (event.key === "Enter" || event.key === " ") { choose(item.id); return; }
      if (event.key === "ArrowRight") {
        if (item.children.length) {
          if (expanded.has(item.id) || search.value.trim()) focused=item.children[0].id; else expanded.add(item.id);
        }
      } else if (event.key === "ArrowLeft") {
        if (search.value.trim()) {
          rows.filter(n => n.children.length).forEach(n => expanded.add(n.id)); search.value="";
        }
        if (expanded.has(item.id) && item.children.length) expanded.delete(item.id); else focused=item.parent?.id || item.id;
      } else focused=rows[event.key === "Home" ? 0 : event.key === "End" ? rows.length-1 : Math.max(0,Math.min(rows.length-1,index+(event.key === "ArrowDown" ? 1 : -1)))].id;
      flatten(); focusIntoView(); persist();
    };
    // 行重绘会移除点击目标，必须检查原始事件路径，不能检查新 DOM 的 contains。
    document.addEventListener("click", event => { if (open && !event.composedPath().includes(host)) close(); });
    return {
      get value() { return selected; }, close,
      update(jobs, current) {
        const nextSignature=JSON.stringify(jobs);
        if (nextSignature !== signature) { signature=nextSignature; model=build(jobs,statusName); }
        if (current && model.indexed.has(current)) selected=current;
        if (!model.indexed.has(focused)) focused=selected;
        trigger.disabled=!jobs.length;
        trigger.textContent=jobs.length ? (model.indexed.get(selected)?.path || "全部任务") : "暂无记录";
        trigger.title=trigger.textContent;
        if (open) rebuild(); persist();
      }
    };
  }
  function mountPage(list, search, onSelect) {
    const expanded = new Set(["all"]);
    const searchClosed = new Set();
    let model, selected = "all", signature;
    function render(focusId) {
      if (!model) return;
      const query = search.value.trim().toLocaleLowerCase();
      const matches = new Set();
      const direct = new Set();
      if (query) {
        for (const item of model.indexed.values()) {
          if (!`${item.label} ${item.title || ""}`.toLocaleLowerCase().includes(query)) continue;
          direct.add(item.id);
          for (let node = item; node; node = node.parent) matches.add(node.id);
        }
      }
      const fragment = document.createDocumentFragment();
      let firstRow, selectedRow, focusRow;
      function add(item, inherited = false) {
        if (query && !inherited && !matches.has(item.id)) return;
        const row = document.createElement("div");
        row.setAttribute("role", "treeitem");
        row.setAttribute("aria-level", item.level);
        row.setAttribute("aria-selected", String(item.id === selected));
        row.dataset.node = item.id;
        row.dataset.ui = "tree-item";
        row.dataset.uiAct = "stats-sel";
        row.dataset.uiArg = item.id;
        row.dataset.tip = "选择统计范围；↑↓ 移动，→ 展开，← 收起，Enter 选择";
        row.style.paddingLeft = `${8 + (item.level - 1) * 16}px`;
        row.tabIndex = -1;
        firstRow ||= row;
        if (item.id === selected) selectedRow = row;
        if (item.id === focusId) focusRow = row;

        const isBranch = item.children.length > 0;
        const isOpen = isBranch && (query ? !searchClosed.has(item.id) : expanded.has(item.id));
        const arrow = document.createElement("button");
        arrow.type = "button";
        arrow.tabIndex = -1;
        arrow.className = isBranch ? "tw" : "tw leaf";
        if (isBranch) {
          row.setAttribute("aria-expanded", String(isOpen));
          arrow.setAttribute("aria-label", "展开或收起");
          arrow.dataset.uiAct = "stats-tw";
          arrow.dataset.uiArg = item.id;
        } else arrow.setAttribute("aria-hidden", "true");
        row.append(arrow, item.label);
        fragment.append(row);
        if (isOpen) item.children.forEach(child => add(child, inherited || direct.has(item.id)));
      }
      add(model.root);
      if (firstRow) (selectedRow || firstRow).tabIndex = 0;
      else {
        const empty = document.createElement("p");
        empty.className = "note";
        empty.style.padding = "8px";
        empty.textContent = "没有匹配的任务。";
        fragment.append(empty);
      }
      list.replaceChildren(fragment);
      if (focusId) (focusRow || selectedRow || firstRow)?.focus();
    }
    function toggle(row, open) {
      const id = row.dataset.node;
      const query = search.value.trim();
      const set = query ? searchClosed : expanded;
      if (query ? !open : open) set.add(id); else set.delete(id);
      render(id);
    }
    function choose(id) {
      if (id === selected) return;
      selected = id;
      render(id);
      onSelect(id);
    }
    search.addEventListener("input", () => { searchClosed.clear(); render(); });
    list.addEventListener("click", event => {
      const row = event.target.closest("[data-node]");
      if (!row) return;
      if (event.target.closest(".tw.leaf")) return;
      if (event.target.closest(".tw")) toggle(row, row.getAttribute("aria-expanded") !== "true");
      else { row.focus(); choose(row.dataset.node); }
    });
    list.addEventListener("keydown", event => {
      const row = event.target.closest("[data-node]");
      if (!row || !["ArrowDown", "ArrowUp", "ArrowLeft", "ArrowRight", "Home", "End", "Enter", " "].includes(event.key)) return;
      event.preventDefault();
      event.stopPropagation();
      const state = row.getAttribute("aria-expanded");
      switch (event.key) {
        case "ArrowLeft": if (state === "true") toggle(row, false); break;
        case "ArrowRight": if (state === "false") toggle(row, true); break;
        case "ArrowDown": row.nextElementSibling?.focus(); break;
        case "ArrowUp": row.previousElementSibling?.focus(); break;
        case "Home": list.firstElementChild?.focus(); break;
        case "End": list.lastElementChild?.focus(); break;
        default: choose(row.dataset.node);
      }
    });
    return {
      update(jobs, current) {
        const nextSignature = JSON.stringify(jobs);
        if (signature === nextSignature && selected === current) return;
        const focusId = list.contains(document.activeElement) ? document.activeElement.closest("[data-node]")?.dataset.node : null;
        if (signature !== nextSignature) {
          signature = nextSignature;
          model = build(jobs, () => "", {byMonth: true});
        }
        if (selected !== current) {
          selected = model.indexed.has(current) ? current : "all";
          for (let item = model.indexed.get(selected)?.parent; item; item = item.parent) expanded.add(item.id);
        }
        render(focusId);
      },
    };
  }
  return {build, mount, mountPage};
})();
