/* The server owns every verdict. The view only keeps preview and zoom state. */
globalThis.ArenaPage = (() => {
  const headers = {"X-LumeSift-Arena": "2.4"};

  function mount(host, {request, imageUrl, notify, leave, finished, current, blocked}) {
    const escape = value => String(value ?? "").replace(/[&<>"']/g, character =>
      ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"})[character]);
    const fileName = path => String(path).split(/[/\\]/).pop();
    const key = symbol => `<kbd>${symbol}</kbd>`;
    const action = (name, arg) => `data-ui-act="${name}"${arg ? ` data-ui-arg="${arg}"` : ""}`;
    const button = (name, label, {arg, tip, id, disabled, variant = "", main = false} = {}) =>
      `<button type="button" class="btn${variant ? ` ${variant}` : ""}" ${action(name, arg)}${main ? ' data-ui="arena-action"' : ""}${id ? ` id="${id}"` : ""}${disabled ? " disabled" : ""}${tip ? ` data-tip="${tip}"` : ""}>${label}</button>`;
    const decisionButton = (name, label, options) => button(name, label, {...options, main:true});

    const previews = new Map();
    const thumbs = new Map();
    const groupNumbers = new Map();
    let active = true, group, session, queueSize = 0, completed = 0, source;
    let saving = false, suggestion = "", scale = 1, x = 0, y = 0, drag, dragged = false;
    let suggestedPair = 0;
    let imageQueue = Promise.resolve();
    const isCurrent = () => active && current();
    const visiblePair = () => [group?.left, group?.right].filter(Boolean);
    const failure = () => visiblePair().some(path => previews.get(path)?.state === "failed");
    const ready = () => visiblePair().every(path => previews.get(path)?.state === "ready");
    const number = () => group.arena_number || groupNumbers.get(group.id) || Number(group.index) + 1 || 1;

    function pane(path, side, single) {
      const preview = previews.get(path);
      const failed = preview?.state === "failed";
      const left = side === "l";
      const arrow = left ? "←" : "→";
      const bracket = left ? "[" : "]";
      const stars = (left ? group.left_meta : group.right_meta)?.stars;
      return `<div class="pane"><div class="view" data-ui="arena-view" data-view="${side}" ${failed ? "" : action("arena-pick", side)}
        aria-label="${left ? "左" : "右"}侧照片 ${escape(fileName(path))}"
        data-tip="${single ? "" : `点击或按 ${arrow} 选这一张`}；滚轮缩放 1×–8×，放大后可拖动">
        ${failed ? `<div style="position:absolute;inset:0;display:grid;place-items:center;color:#ccc;text-align:center"><div><p>预览加载失败</p>${preview.reason ? `<p class="small" data-ui="preview-reason">${escape(preview.reason)}</p>` : ""}${button("preview-retry", "重试", {variant: "sm review-image-retry", tip: "重试本任务的预览请求，不重新评级"})}</div></div>` :
        `<div class="zoomer"><img class="img" data-ui="photo-img" ${preview?.url ? `src="${escape(preview.url)}"` : ""} draggable="false" alt="" style="object-fit:contain"></div>`}
        ${single ? "" : `<span class="side badge" data-ui="arena-side-badge">${left ? "左" : "右"} ${arrow}</span>`}<span class="zl badge num"></span></div>
        <div class="pane-f"><span class="fn" data-ui="arena-filename">${escape(fileName(path))}</span>${Number(stars) > 0 ? `<span class="badge star">★ ${escape(stars)}</span>` : ""}<span class="spacer"></span>
        ${single ? "" : button("arena-kick", `淘汰 ${key(bracket)}`, {arg: side, variant: "sm danger kick-btn", tip: `只淘汰这一张（快捷键 ${bracket}）；淘汰不是删除原片`})}</div></div>`;
    }

    function render() {
      if (!isCurrent()) return;
      if (!group) {
        host.innerHTML = `<div class="center-page empty"><h2>擂台里没有待比较的组</h2><p>在评级结果里给组标记「加入擂台重选」，或使用「全部进入擂台」。</p>${button("nav", "回到评级结果", {arg: "review", variant: "primary"})}</div>`;
        return;
      }
      const single = !group.right;
      const disabled = !ready() || saving;
      const candidates = (group.members || []).map((item, index) => {
        const state = visiblePair().includes(item.path) ? "on" : {loser: "gone", winner: "kept"}[item.status] || "";
        const url = thumbs.get(item.path)?.url;
        return `<span class="${state}" data-ui="candidate" title="${escape(item.name)}"><span style="display:block;aspect-ratio:3/2"><img data-ui="photo-img" data-candidate="${index}" alt="" ${url ? `src="${escape(url)}"` : ""} width="60" height="40" style="object-fit:cover"></span></span>`;
      }).join("");
      host.innerHTML = `<div class="arena"><div class="ar-top"><h1 data-ui="arena-title">擂台 · 组 ${number()}</h1><span class="small muted num">第 ${completed + 1} / ${queueSize} 组 · 剩余 ${group.remaining_in_group} / ${group.total_images} 张</span><span class="spacer"></span>
        ${source === "done" || single ? "" : button("arena-suggest", "AI 建议", {variant: "sm", id: "btn-llm-suggest", tip: "让模型比较左右两张并给出构图建议，可能计费；不代替人工选择"})}
        ${button("arena-undo", `撤销 ${key("⇧Z")}`, {variant: "sm", id: "btn-undo", disabled: !group.can_undo || saving, tip: "撤销擂台里上一次选择（Shift+Z）；不同于文件操作的撤销"})}
        ${button("arena-zoom", `缩放 ${key("Z")}`, {variant: "sm", tip: "在 1×、2×、4× 之间切换缩放（Z）"})}
        ${button("arena-skip", `稍后再决 ${key("S")}`, {variant: "sm", id: "btn-skip-group", tip: "暂缓这一组，稍后再决（S）；不是「都弃」"})}
        ${button("arena-exit", "退出擂台", {variant: "sm", id: "btn-arena-exit", tip: "离开擂台并保留进度"})}</div>
        <div class="panes${single ? " single" : ""}">${pane(group.left, "l", single)}${single ? "" : pane(group.right, "r", false)}</div>
        ${suggestion ? `<div class="suggest" role="status">${escape(suggestion)}</div>` : ""}
        <div class="ar-act">${single ?
          decisionButton("arena-single", `淘汰这张 ${key("↓")}`, {arg: "drop", tip: "淘汰这一张（↓）"}) +
          decisionButton("arena-single", `保留这张 ${key("↑")}`, {arg: "keep", variant: "primary", disabled, tip: "保留这一张（↑）；无法读取的照片不能保留"}) :
          decisionButton("arena-pick", `选左 ${key("←")}`, {arg: "l", disabled, tip: "选左侧，推进比较"}) +
          decisionButton("arena-both", `都弃 ${key("↓")}`, {arg: "drop", id: "btn-both", tip: "两张都淘汰（↓）；不是删除原片"}) +
          decisionButton("arena-both", `都留 ${key("↑")}`, {arg: "keep", id: "btn-both-keep", disabled, tip: "两张都保留（↑）；无法读取的照片不能保留"}) +
          decisionButton("arena-pick", `选右 ${key("→")}`, {arg: "r", disabled, tip: "选右侧，推进比较"})}</div>
        <div class="cands" aria-label="组内候选">${candidates}</div></div>`;
      applyZoom();
    }

    function applyZoom() {
      for (const el of host.querySelectorAll(".zoomer")) el.style.transform = `translate(${x}px,${y}px) scale(${scale})`;
      for (const el of host.querySelectorAll(".zl")) el.textContent = `${scale.toFixed(Number.isInteger(scale) ? 0 : 1)}×`;
    }

    function release(path, entries = previews) {
      const item = entries.get(path);
      item?.controller.abort();
      if (item?.url) URL.revokeObjectURL(item.url);
      entries.delete(path);
    }

    // 缓存都丢失时，只有用户点「重试」才请求服务端核对原片身份并补建预览（rebuild=1）。
    const reasons = {
      offline: "原片目录未连接，连接后再重试。",
      changed: "原片在分析后已改动，不能用它补建预览；请重新分析这个任务。",
      unverified: "缺少分析时的原片身份记录，无法安全补建预览。",
      unreadable: "原片无法读取，未能补建预览。",
    };
    async function fetchImage(path, item, retry, width) {
      for (const wait of [0, 200, 500, 1100]) {
        if (wait) await new Promise(resolve => setTimeout(resolve, wait));
        if (!isCurrent() || item.controller.signal.aborted) return;
        const url = imageUrl(path, width) + (retry && !width ? "&rebuild=1" : "");
        const response = await fetch(url, {cache: retry ? "reload" : "default", signal: item.controller.signal});
        if (response.status === 409 && (await response.json().catch(() => null))?.code === "TASK_BUSY") continue;
        if (!response.ok || response.headers.get("X-Image-Status") === "failed") {
          item.reason = reasons[response.headers.get("X-Image-Reason")] || "";
          return;
        }
        item.rebuilt = response.headers.get("X-Image-Rebuilt") === "1";
        return response.blob();
      }
    }

    function queueImage(path, {retry = false, width} = {}) {
      const entries = width ? thumbs : previews;
      if (entries.has(path)) return;
      const item = {state: "loading", controller: new AbortController()};
      entries.set(path, item);
      const valid = () => isCurrent() && entries.get(path) === item;
      imageQueue = imageQueue.then(async () => {
        if (!valid()) return;
        const timeout = setTimeout(() => item.controller.abort(), 6000);
        try {
          const blob = await fetchImage(path, item, retry, width);
          if (!valid()) return;
          if (!blob?.type.startsWith("image/")) throw Error("预览加载失败");
          item.url = URL.createObjectURL(blob);
          const probe = new Image();
          probe.src = item.url;
          await probe.decode();
          item.state = "ready";
          if (retry && valid()) notify(item.rebuilt ? "已核对原片未改动，并重建了预览。没有重新评级。" : "预览已重新加载。没有重新评级。");
          if (item.rebuilt && valid()) {
            // 补建后，同一照片此前加载失败的候选缩略图按普通请求重载。
            if (thumbs.get(path)?.state === "failed") release(path, thumbs);
            queueImage(path, {width: 128});
          }
        } catch {
          if (item.url) { URL.revokeObjectURL(item.url); delete item.url; }
          item.state = "failed";
        } finally {
          clearTimeout(timeout);
        }
        if (!valid()) return;
        if (width) {
          const index = group?.members?.findIndex(member => member.path === path);
          const img = host.querySelector(`[data-candidate="${index}"]`);
          if (img && item.url) img.src = item.url;
        } else if (!drag) render();
      });
    }

    function update(payload, status, origin = source) {
      if (!isCurrent()) return;
      source = origin;
      session = status;
      if (payload.queue) {
        queueSize ||= payload.queue.length;
        for (const item of payload.queue) if (!groupNumbers.has(item.id)) groupNumbers.set(item.id, item.number);
      }
      const next = payload.group;
      if (next?.id !== group?.id) for (const path of thumbs.keys()) release(path, thumbs);
      const pairChanged = next?.id !== group?.id || next?.left !== group?.left || next?.right !== group?.right;
      group = next;
      queueSize ||= Math.max(1, Number(status?.unfinished_groups) || 0);
      if (pairChanged) {
        suggestedPair++;
        suggestion = "";
        scale = 1; x = 0; y = 0;
        drag = null;
      }
      for (const path of previews.keys()) if (!visiblePair().includes(path)) release(path);
      render();
      for (const path of visiblePair()) queueImage(path);
      for (const item of group?.members || []) queueImage(item.path, {width: 128});
    }

    async function suggest() {
      if (!group?.right || source === "done" || saving || blocked()) return;
      if (suggestion === "正在请求模型比较左右两张…") return;
      const pair = suggestedPair;
      const samePair = () => isCurrent() && pair === suggestedPair;
      suggestion = "正在请求模型比较左右两张…";
      render();
      try {
        const result = await request("/api/llm_suggest", {method: "POST", headers, body: JSON.stringify({
          left: group.left, right: group.right, model: session?.llm_model || "",
        })});
        if (!samePair()) return;
        const side = {left: "建议左侧", right: "建议右侧", tie: "两张难分高下"}[result.winner] || "AI 建议";
        suggestion = `${side}：${result.reason || "请根据画面决定。"}`;
      } catch (error) {
        if (samePair()) suggestion = `AI 建议失败：${error.message}`;
      }
      if (samePair()) render();
    }

    async function submit(name, arg) {
      if (!isCurrent() || !group || saving || blocked()) return;
      const pair = Boolean(group.right);
      if ((!pair && ["arena-pick", "arena-kick", "arena-both"].includes(name)) || (pair && name === "arena-single")) return;
      const keep = name === "arena-pick" || arg === "keep";
      if (keep && !ready()) {
        if (failure()) notify("有照片预览加载失败，先重试再选择。");
        return;
      }
      const expected = {id: group.id, left: group.left || null, right: group.right || null, remaining: group.remaining_in_group};
      const side = arg === "r" ? "right" : "left";
      const endpoints = {
        "arena-pick": ["/api/choose", {loser: side === "left" ? "right" : "left"}],
        "arena-kick": ["/api/kick", {side}], "arena-undo": ["/api/undo", {}],
        "arena-skip": ["/api/skip_group", {}],
        "arena-both": ["/api/choose", {loser: keep ? "neither" : "both"}],
        "arena-single": ["/api/choose", {loser: keep ? "neither" : "both"}],
      };
      if (!endpoints[name] || (name === "arena-undo" && !group.can_undo)) return;
      const [endpoint, body] = endpoints[name];
      const groupNumber = number();
      saving = true;
      try {
        const result = await request(endpoint, {method: "POST", headers, body: JSON.stringify({...body, expected})});
        if (!isCurrent()) return;
        const resolved = result.resolved;
        if (resolved) {
          completed++;
          notify(`组 ${groupNumber} 已决出：保留 ${resolved.kept} 张，淘汰 ${resolved.dropped} 张。只保存了决定，写文件是单独一步。`);
        } else if (result.last_group) {
          notify("这是最后一组，没有可以往后排的组。");
        } else if (name === "arena-skip") {
          notify(`组 ${groupNumber} 已排到最后，稍后再决。`);
        } else if (result.undone) {
          notify("已撤销上一次擂台选择。");
        }
        if (result.done) {
          await finished(source, result);
        } else {
          update(result, session);
        }
      } catch (error) {
        if (!isCurrent()) return;
        notify(error.message);
        try {
          const latest = await request("/api/group", {headers});
          if (isCurrent() && !latest.done) update(latest, session);
          else if (isCurrent()) await finished(source, latest);
        } catch { /* Retain the displayed pair and report the original request error. */ }
      } finally {
        saving = false;
        if (isCurrent()) render();
      }
    }

    function zoom(next) {
      scale = Math.max(1, Math.min(8, next));
      if (scale === 1) x = y = 0;
      applyZoom();
    }

    function click(event) {
      const el = event.target.closest("[data-ui-act]");
      if (!el || !host.contains(el) || el.disabled || !isCurrent() || blocked()) return;
      const name = el.dataset.uiAct;
      if (name === "arena-pick" && dragged) { dragged = false; return; }
      if (name === "arena-zoom") { zoom(scale >= 4 ? 1 : scale >= 2 ? 4 : 2); return; }
      if (name === "arena-suggest") { void suggest(); return; }
      if (name === "arena-exit" || name === "nav") {
        if (saving) return;
        if (name === "arena-exit") notify("已退出擂台，进度保留。");
        void leave(name === "nav" ? "review" : source);
        return;
      }
      if (name === "preview-retry") {
        const path = el.closest("[data-view]")?.dataset.view === "r" ? group?.right : group?.left;
        if (path) { release(path); queueImage(path, {retry: true}); render(); }
        return;
      }
      void submit(name, el.dataset.uiArg);
    }

    function keyboard(event) {
      if (!isCurrent() || !group || blocked() || event.defaultPrevented || event.isComposing || event.repeat ||
          event.metaKey || event.ctrlKey || event.altKey || event.target?.isContentEditable ||
          event.target?.closest?.("input, textarea, select, [role='textbox']")) return;
      const actions = {
        ArrowLeft: ["arena-pick", "l"], ArrowRight: ["arena-pick", "r"],
        ArrowUp: [group.right ? "arena-both" : "arena-single", "keep"],
        ArrowDown: [group.right ? "arena-both" : "arena-single", "drop"],
        "[": ["arena-kick", "l"], "]": ["arena-kick", "r"],
        s: ["arena-skip"], z: [event.shiftKey ? "arena-undo" : "arena-zoom"],
      };
      const selected = actions[event.key] || actions[event.key.toLowerCase()];
      if (!selected) return;
      event.preventDefault();
      if (selected[0] === "arena-zoom") zoom(scale >= 4 ? 1 : scale >= 2 ? 4 : 2);
      else void submit(...selected);
    }

    const listeners = new AbortController();
    const options = {signal: listeners.signal};
    host.addEventListener("click", click, options);
    host.addEventListener("wheel", event => {
      if (!isCurrent() || blocked() || !event.target.closest(".view")) return;
      event.preventDefault();
      zoom(scale * (event.deltaY < 0 ? 1.15 : 1 / 1.15));
    }, {...options, passive: false});
    host.addEventListener("pointerdown", event => {
      const view = event.target.closest(".view");
      dragged = false;
      if (!isCurrent() || blocked() || scale <= 1 || !view || event.button !== 0 || event.target.closest("button")) return;
      drag = {id: event.pointerId, view, startX: event.clientX, startY: event.clientY, x, y};
      view.setPointerCapture(event.pointerId);
    }, options);
    host.addEventListener("pointermove", event => {
      if (!drag || drag.id !== event.pointerId) return;
      const dx = event.clientX - drag.startX, dy = event.clientY - drag.startY;
      if (!dragged && Math.hypot(dx, dy) < 4) return;
      dragged = true;
      drag.view.classList.add("drag");
      const limitX = drag.view.clientWidth * (scale - 1) / 2;
      const limitY = drag.view.clientHeight * (scale - 1) / 2;
      x = Math.max(-limitX, Math.min(limitX, drag.x + dx));
      y = Math.max(-limitY, Math.min(limitY, drag.y + dy));
      applyZoom();
    }, options);
    function endDrag(event) {
      if (drag?.id !== event.pointerId) return;
      drag.view.classList.remove("drag");
      drag = null;
    }
    for (const type of ["pointerup", "pointercancel", "lostpointercapture"]) host.addEventListener(type, endDrag, options);
    return {
      update, keyboard,
      unmount() {
        active = false;
        listeners.abort();
        for (const path of previews.keys()) release(path);
        for (const path of thumbs.keys()) release(path, thumbs);
        host.replaceChildren();
      },
    };
  }
  return {headers, mount};
})();
