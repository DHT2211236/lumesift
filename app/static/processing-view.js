/* A bounded window over the full photo manifest; no full-size previews or full-list polling. */
globalThis.ProcessingView = (() => {
  const PAGE = 100, MAX_PAGES = 8, ROW = 280, GAP = 10, MAX_HEIGHT = 8000000;
  const colors = ['#e8b04b', '#5cc2b4', '#b39bf0', '#ef8a73', '#7fb2ee', '#a8d16a'];
  const stages = ['扫描清单', '缓存预览', '相似分组', '组内推荐', 'API 评级'];
  const byId = id => document.getElementById(id);
  let jobId = '', epoch = 0, total = 0, latest = {}, progress = {}, current = '', follow = true;
  let pages = new Map(), pending = new Map(), failures = new Map(), nodes = new Map(), recent = new Map(), frame = 0, timer = 0;
  let scrollTimer = 0, fastUntil = 0, previousTop = 0, previousScroll = -Infinity, direction = 1;
  // CP14：最近一次绘制所用的 scrollTop 与「持续逐帧绘制」截止时间（WebKit 线程化滚动可先于 scroll 事件改变位置）
  let paintedTop = -1, followFramesUntil = 0;
  // CP16：快速滚动期按输入方向与最近位移的有界预挂载（参照 TanStack Virtual overscan；沿用本项目行高逻辑）。
  // WebKit 可先把整次滚轮位移（2500–4000px）画到屏幕再执行绘制；预先挂载该方向上的这段范围，避免空白帧。
  // CP17：按像素覆盖计算两侧所需行数（用实际行高），两侧共享节点预算；预挂载格只显示骨架，不解码、不请求。
  // CP19：WebKit 线程化滚动可在 wheel／scroll 事件到达主线程前就把整次位移画上屏；往返快滑中反向位移须在上一次事件时就已覆盖。
  // 窗口延长到 1500ms 并保留两侧覆盖量；共享预算提高到 300 节点／60 行（预挂载格只显示骨架，不解码、不请求，并发加载上限 4 不变）。
  const OVERSCAN_MAX_PX = 6000, OVERSCAN_MAX_ROWS = 60, OVERSCAN_MAX_NODES = 300, OVERSCAN_MS = 1500;
  // CP20：WebKit 在主线程收到 wheel／scroll 之前即可画出整次位移（会话首步、往返反向首步）；按已见输入预测总会慢一步。
  // 改为对称常驻覆盖：两侧至少 IDLE_RESERVE_PX，快滑时取最近位移较大值对称扩展；仍受共享节点预算约束（骨架、不解码、不请求）。
  const IDLE_RESERVE_PX = 4000;
  let overscanUp = 0, overscanDown = 0, overscanUntil = 0;
  const noteMotion = (dy, now) => {
    if (now > overscanUntil) overscanUp = overscanDown = 0;
    overscanUntil = now + OVERSCAN_MS;
    if (dy > 0) overscanDown = Math.min(OVERSCAN_MAX_PX, Math.max(overscanDown, dy));
    else if (dy < 0) overscanUp = Math.min(OVERSCAN_MAX_PX, Math.max(overscanUp, -dy));  // 反向时两侧并存，覆盖突然反向
  };
  let wall, canvas, observer, columns = 5, scale = 1, baseline = null, locating = '';
  let measuredWidth = 0;
  let groupColor = true;
  let highlight = '';

  function highlightGroup(group) {
    highlight = groupColor ? group : '';
    wall?.classList.toggle('hl', Boolean(highlight));
    for (const card of nodes.values()) card.classList.toggle('on', Boolean(highlight) && card.dataset.g === highlight);
  }

  function updateWorkspaceStages(job, stage, done, count) {
    const host = byId('stages');
    if (!host.firstChild) {
      host.innerHTML = stages.map(name => `<div class="stage" data-ui="stage"><b data-ui="stage-name">${name}</b><div class="bar"><i data-ui="progress-fill"></i></div><span class="muted num"></span></div>`).join('');
    }
    const phase = ({queued:-1, preparation:0, scan:0, cache:1, local:2, grouping:2, picking:3, scoring:4, done:5})[stage] ?? -1;
    const photoCount = job.scan_total || total;
    const local = job.local_grouping_progress;
    const groupCount = local?.group_count ?? job.burst_group_count ?? 0;
    const reviewingGroups = local?.phase === 'picking' || local?.phase === 'completed';
    const pickDone = reviewingGroups ? local.done : stage === 'picking' ? done : 0;
    const pickTotal = reviewingGroups || local?.phase === 'grouped' ? local.total : stage === 'picking' ? count : null;
    const picksStillRunning = local?.phase === 'picking' && pickDone < pickTotal;
    const counts = [
      phase === 0 && count ? [done, count, progress.unit || '张'] : [job.scan_done || 0, photoCount, '张'],
      [job.thumb_done || 0, job.thumb_total || photoCount, '张'],
      [groupCount, null, '组'],
      [pickDone, pickTotal, '组'],
      [job.scoring_progress?.scored ?? (job.ai_stage === 'scoring' ? job.ai_done || 0 : 0), job.ai_stage === 'scoring' ? job.ai_total : 0, '张'],
    ];
    for (const [index, cell] of Array.from(host.children).entries()) {
      const parallelPicking = index === 3 && phase === 4 && picksStillRunning;
      const completed = index < phase && !parallelPicking && !(index === 4 && job.engine !== 'tycoon');
      const active = (index === phase || parallelPicking) && !progress.paused && !progress.failed;
      const [processed, totalCount, unit] = counts[index];
      const percent = completed ? 100 : index === 2 ? (index === phase && count ? 100 * done / count : 0)
        : totalCount ? 100 * processed / totalCount : 0;
      cell.classList.toggle('done', completed);
      cell.classList.toggle('active', active);
      cell.dataset.state = completed ? 'done' : active ? 'active' : 'waiting';
      cell.querySelector('i').style.width = `${Math.min(100, percent)}%`;
      const prefix = completed ? '已完成 · ' : index > phase ? '等待 · ' : '';
      const unitLabel = index === 0 && stage === 'preparation' ? '个候选文件组' : unit;
      cell.lastElementChild.textContent = index === 3 && totalCount === null ? `${prefix}—`
        : totalCount === null ? `${prefix}${processed} ${unitLabel}` : `${prefix}${processed} / ${totalCount || 0} ${unitLabel}`;
    }
  }
  class PreviewImage {
    constructor(img, button, queued = null) { this.img = img; this.img.hidden = true; this.button = button; this.source = ''; this.serial = 0; this.timer = 0; this.attempt = 0; this.failed = false; this.disposed = false; this.loading = false; this.ready = false; this.queued = queued; }
    cancel() {
      this.serial++; clearTimeout(this.timer); this.timer = 0;
      this.img.onload = this.img.onerror = null;
      this.img.removeAttribute('src');
      this.loading = this.ready = false;
    }
    dispose() { this.disposed = true; this.cancel(); }
    update(source) {
      if (this.source === source || this.disposed) return;
      this.cancel(); this.source = source; this.attempt = 0; this.failed = false;
      this.img.dataset.source = source; this.img.hidden = true;
      this.button.classList.remove('unavailable');
      if (source && !this.queued) this.load();
    }
    get canLoad() { return this.source && !this.loading && !this.ready && !this.timer && this.attempt <= 4 && !this.disposed; }
    load() {
      if (!this.canLoad) return;
      this.loading = true;
      const serial = ++this.serial;
      this.img.onload = () => {
        if (this.disposed || serial !== this.serial) return;
        clearTimeout(this.timer); this.timer = 0; this.failed = false;
        this.loading = false; this.ready = true;
        this.img.hidden = false; this.button.classList.remove('unavailable');
        this.button.title = this.title || '';
        this.queued?.();
      };
      this.img.onerror = () => {
        if (this.disposed || serial !== this.serial || this.failedSerial === serial) return;
        this.failedSerial = serial; this.failed = true; this.loading = false;
        this.img.hidden = true;
        const delay = [500, 1500, 4000, 10000][this.attempt++];
        if (delay) {
          this.button.title = '预览加载中，正在重试';
          this.timer = setTimeout(() => { this.timer = 0; if (serial === this.serial) this.queued ? this.queued() : this.load(); }, delay);
        } else {
          this.button.classList.add('unavailable');
          this.button.title = '预览暂不可用，点击重试';
        }
        this.queued?.();
      };
      // A new URL bypasses cached error responses; successful images retain their original URL.
      this.img.src = this.source + (this.attempt ? `${this.source.includes('?') ? '&' : '?'}preview_retry=${this.attempt}` : '');
    }
    reconnect() {
      if (!this.failed || this.disposed) return;
      clearTimeout(this.timer); this.timer = 0; this.attempt = 0;
      this.button.classList.remove('unavailable');
      if (this.queued) this.queued(); else this.load();
    }
  }
  const reconnectPreviews = () => { for (const node of nodes.values()) node._parts.preview.reconnect(); };
  // Sparse prefix sums retain measured row heights without allocating one DOM node per photo.
  class RowLayout {
    constructor(count = 0) { this.count = count; this.heights = new Map(); this.sums = new Map(); }
    resize(count) {
      if (count === this.count) return;
      const heights = [...this.heights]; this.count = count; this.heights.clear(); this.sums.clear();
      for (const [row, height] of heights) if (row < count) this.measure(row, height);
    }
    measure(row, height) {
      // CP14：不再向上取整（与 V4 网格的小数行高一致；此前每行多 1px，2560 宽 2 行累计 2px）
      height = Math.max(110, height);
      const delta = height - (this.heights.get(row) || ROW);
      if (!delta || row >= this.count) return false;
      this.heights.set(row, height);
      for (let i = row + 1; i <= this.count; i += i & -i) this.sums.set(i, (this.sums.get(i) || 0) + delta);
      return true;
    }
    offset(row) {
      let result = row * ROW;
      for (let i = row; i > 0; i -= i & -i) result += this.sums.get(i) || 0;
      return result;
    }
    rowAt(offset) {
      let lo = 0, hi = this.count;
      while (lo < hi) { const mid = Math.floor((lo + hi) / 2); if (this.offset(mid + 1) <= offset) lo = mid + 1; else hi = mid; }
      return Math.min(Math.max(0, this.count - 1), lo);
    }
  }
  let layout = new RowLayout();
  const content = (el, value) => { if (el.textContent !== value) el.textContent = value; };
  const text = (id, value) => { const el = byId(id); if (el) el.textContent = value; };
  function metadata(m = {}) {
    const aperture = m.aperture ? 'f/' + String(m.aperture).replace(/^(?:f\s*\/\s*)+/i, '') : '光圈未记录';
    const date = m.datetime ? String(m.datetime).replace('T', ' ') : '未记录';
    return {lines: [m.shutter || '快门未记录', aperture, m.iso ? `ISO ${m.iso}` : 'ISO未记录',
      m.focal_length || '焦距未记录', date === '未记录' ? '时间未记录' : date.slice(11, 19) || date],
      tooltip: `拍摄时间：${date}\n相机：${m.camera || '未记录'}\n镜头：${m.lens || '未记录'}\n原图尺寸：${m.width && m.height ? `${m.width} × ${m.height}` : '未记录'}`};
  }
  function windowRange(count, width, height, top, measured = null) {
    const cols = Math.max(1, Math.floor((Math.max(0, width) + GAP) / (150 + GAP)));
    const rowCount = Math.ceil(count / cols);
    // CP13：行高含行间距，最后一行之后不再留间距（与 V4 .wall 网格一致：间距只在行之间）
    const full = (measured ? measured.offset(rowCount) : rowCount * ROW) - (rowCount ? GAP : 0);
    const canvasHeight = Math.min(MAX_HEIGHT, full);
    const ratio = Math.max(1, (full - height) / Math.max(1, canvasHeight - height));
    const first = Math.max(0, (measured ? measured.rowAt(top * ratio) : Math.floor(top * ratio / ROW)) - 1);
    const last = measured ? measured.rowAt(top * ratio + height) + 3 : first + Math.ceil(height / ROW) + 3;
    return {columns: cols, scale: ratio, height: canvasHeight, start: Math.min(count, first * cols), end: Math.min(count, last * cols)};
  }
  function range() {
    const width = canvas.clientWidth;
    const cols = windowRange(total, width, wall.clientHeight, wall.scrollTop).columns;
    if (Math.abs(measuredWidth - width) > 1 || cols !== columns) {
      const anchor = layout.rowAt(wall.scrollTop * scale) * columns;
      layout = new RowLayout(Math.ceil(total / cols)); measuredWidth = width; columns = cols;
      for (const node of nodes.values()) node._naturalHeight = 0;
      wall.scrollTop = layout.offset(Math.floor(anchor / cols)) / windowRange(total, width, wall.clientHeight, 0, layout).scale;
    }
    layout.resize(Math.ceil(total / cols));
    return windowRange(total, width, wall.clientHeight, wall.scrollTop, layout);
  }
  function syncFollowButton() {
    const button = byId('proc-follow');
    if (follow || !jobId || !current) {
      button?.remove();
      return;
    }
    if (button) return;
    const template = byId('proc-follow-template');
    const control = template.content.firstElementChild.cloneNode(true);
    control.addEventListener('click', () => {
      if (document.activeElement === control) wall.focus({preventScroll: true});
      follow = true;
      syncFollowButton();
      if (current) locate(current);
    });
    template.after(control);
  }
  function mount() {
    wall = byId('proc-wall');
    if (!wall || wall.dataset.virtual === 'true') return;
    wall.dataset.virtual = 'true';
    wall.replaceChildren();
    canvas = document.createElement('div'); canvas.id = 'proc-wall-canvas'; wall.append(canvas);
    const pause = () => { follow = false; locating = ''; syncFollowButton(); };
    wall.addEventListener('wheel', event => {
      pause(); const now = performance.now(); followFramesUntil = now + 400;
      noteMotion(event.deltaMode === 1 ? event.deltaY * 40 : event.deltaMode === 2 ? event.deltaY * wall.clientHeight : event.deltaY, now);
      schedule();
    }, {passive: true});
    wall.addEventListener('touchmove', pause, {passive: true});
    wall.addEventListener('pointerdown', pause);
    wall.addEventListener('keydown', e => { if (['ArrowDown','ArrowUp','PageDown','PageUp','Home','End',' '].includes(e.key)) pause(); });
    wall.addEventListener('scroll', () => {
      const top = wall.scrollTop, delta = top - previousTop, now = performance.now();
      if (delta) direction = Math.sign(delta);
      if (Math.abs(delta) > Math.max(180, wall.clientHeight / 2) || (Math.abs(delta) > 24 && now - previousScroll < 55)) {
        fastUntil = now + 120;
        clearTimeout(scrollTimer); scrollTimer = setTimeout(schedule, 125);
      }
      followFramesUntil = now + 250;
      if (Math.abs(delta) > wall.clientHeight / 2) noteMotion(delta, now);
      previousTop = top; previousScroll = now; schedule();
    }, {passive: true});
    globalThis.addEventListener?.('online', reconnectPreviews);
    byId('proc-group-color').addEventListener('click', event => {
      groupColor = !groupColor;
      event.currentTarget.setAttribute('aria-pressed', String(groupColor));
      event.currentTarget.textContent = groupColor ? '关闭组别着色' : '按组着色';
      highlightGroup('');
      schedule();
    });
    const targetGroup = event => highlightGroup(event.target.closest('[data-g]')?.dataset.g || '');
    wall.addEventListener('pointerover', targetGroup);
    wall.addEventListener('pointerleave', () => highlightGroup(''));
    wall.addEventListener('focusin', targetGroup);
    wall.addEventListener('focusout', event => highlightGroup(event.relatedTarget?.closest('[data-g]')?.dataset.g || ''));
    observer = new ResizeObserver(() => { if (follow && current && jobId) locate(current); schedule(); }); observer.observe(wall);
  }
  function toolbar(active) {
    const host = byId('proc-toolbar');
    if (active && !host) return;
    for (const el of [byId('part-breadcrumb')]) {  // R-17：#task-fab 已移除
      if (!el) continue;
      if (active) { if (!el._processingHome) el._processingHome = {parent: el.parentNode, next: el.nextSibling}; host.append(el); }
      else if (el._processingHome) { const {parent, next} = el._processingHome; parent.insertBefore(el, next?.parentNode === parent ? next : null); delete el._processingHome; }
    }
  }
  function reset(id) {
    release(); mount(); jobId = id || ''; total = 0; latest = {}; progress = {}; current = ''; follow = true; baseline = null;
    syncFollowButton();
    byId('proc-terminal').classList.add('expanded');
    delete byId('proc-terminal').dataset.reviewing;
    byId('proc-terminal-header').setAttribute('aria-expanded', 'true');
    byId('proc-terminal-track').hidden = false;
    text('proc-detail-summary', '0 条');
    updateWorkspaceStages({}, 'queued', 0, 0);
    toolbar(true); schedule();
  }
  function release() {
    epoch++; clearTimeout(timer); clearTimeout(scrollTimer); cancelAnimationFrame(frame); frame = 0; locating = '';
    for (const request of pending.values()) request.abort();
    for (const node of [...nodes.values(), ...recent.values()]) node._parts.preview.dispose();
    pending.clear(); pages.clear(); failures.clear(); nodes.clear(); recent.clear();
    highlightGroup('');
    fastUntil = previousTop = 0; previousScroll = -Infinity;
    canvas?.replaceChildren(); toolbar(false); jobId = '';
    syncFollowButton();
    layout = new RowLayout(); measuredWidth = 0; columns = 5; scale = 1;
  }
  function schedule() { if (!frame && wall) frame = requestAnimationFrame(paint); }
  function paintNow() { if (frame) { cancelAnimationFrame(frame); frame = 0; } paint(); }
  async function load(offset, force = false, target = '') {
    if (!jobId || pending.has(offset) || pending.size >= 3 || (failures.get(offset) || 0) > Date.now() || (!force && pages.has(offset))) return;
    const generation = epoch, controller = new AbortController(); pending.set(offset, controller);
    try {
      const res = await fetch(`/api/job/photos?job_id=${encodeURIComponent(jobId)}&offset=${offset}&limit=${PAGE}${target ? '&path=' + encodeURIComponent(target) : ''}`, {signal: controller.signal});
      if (!res.ok) throw new Error('照片清单读取失败');
      const data = await res.json();
      if (controller.signal.aborted || generation !== epoch || data.job_id !== jobId) return;
      failures.delete(offset);
      pages.delete(data.offset); pages.set(data.offset, data.items); total = data.total;
      while (pages.size > MAX_PAGES) pages.delete(pages.keys().next().value);
      if (target && data.position != null && locating === target) {
        const r = range(); canvas.style.height = `${r.height}px`;
        wall.scrollTop = Math.max(0, (layout.offset(Math.floor(data.position / r.columns)) - Math.max(0, wall.clientHeight - ROW) / 2) / r.scale);
      }
      schedule();
    } catch (err) {
      if (err.name !== 'AbortError' && generation === epoch) {
        failures.set(offset, Date.now() + 2000);
        if (failures.size > MAX_PAGES) failures.delete(failures.keys().next().value);
        wall.dataset.loadError = 'true';
        text('proc-wall-message', '照片清单暂时无法读取，正在重试');
        clearTimeout(timer); timer = setTimeout(() => { if (generation === epoch) { pages.delete(offset); schedule(); } }, 2000);
      }
    } finally { if (generation === epoch && pending.get(offset) === controller) { pending.delete(offset); schedule(); } }
  }
  async function previewPhoto(index, signal) {
    if (!jobId || index < 0 || index >= total) return null;
    const offset = Math.floor(index / PAGE) * PAGE;
    let item = pages.get(offset)?.[index - offset];
    if (!item) {
      const generation = epoch, owner = jobId;
      const response = await fetch(`/api/job/photos?job_id=${encodeURIComponent(owner)}&offset=${index}&limit=1`, {signal});
      if (!response.ok) throw new Error('无法读取相邻照片');
      const data = await response.json();
      if (signal?.aborted || generation !== epoch || owner !== data.job_id) return null;
      item = data.items?.[0];
    }
    return item?.path ? {path:item.path, name:item.name, index, virtual:true} : null;
  }
  function locate(path) {
    if (wall?.hidden) return;
    locating = path;
    for (const items of pages.values()) {
      const item = items.find(x => x.path === path);
      if (item) {
        const r = range();
        wall.scrollTop = Math.max(0, (layout.offset(Math.floor(item.index / r.columns)) - Math.max(0, wall.clientHeight - ROW) / 2) / r.scale);
        // G6：跳转后在同一任务内按新位置绘制，不把首帧留给下一个 rAF（WebKit 844×390 上曾出现一帧整墙空白），之后照滚动逐帧补绘
        followFramesUntil = performance.now() + 250; paintNow(); return;
      }
    }
    load(-1, true, path);
  }
  function makeNode(index) {
    const el = document.createElement('article'); el.className = 'cell wall-cell processing-photo'; el.dataset.index = index; el.dataset.ui = 'wall-cell';
    const button = document.createElement('button'); button.type = 'button'; button.className = 'img processing-image';
    button.dataset.uiAct = 'proc-lb'; button.dataset.uiArg = index;
    const img = document.createElement('img'); img.className = 'art'; img.dataset.ui = 'photo-img';
    img.alt = ''; img.decoding = 'async'; button.append(img);
    const empty = document.createElement('div'); empty.className = 'ph-empty'; empty.textContent = '待缓存';
    const caption = document.createElement('div'); caption.className = 'cap'; caption.dataset.ui = 'caption';
    const name = document.createElement('span'); name.className = 'num';
    const state = document.createElement('span'); state.className = 'muted';
    const group = document.createElement('span'); group.dataset.ui = 'group-tag';
    const rating = document.createElement('span'); rating.className = 'badge star'; rating.dataset.ui = 'star-badge';
    rating.setAttribute('style', 'position:absolute;right:6px;top:6px');
    const scan = document.createElement('span'); scan.className = 'scan'; scan.setAttribute('aria-hidden', 'true');
    const detail = document.createElement('button'); detail.type = 'button'; detail.className = 'btn sm quiet tt-ai-detail';
    detail.dataset.uiAct = 'score-detail'; detail.dataset.uiArg = `p${index}`;
    detail.dataset.tip = '查看评分理由与结构化记录；不会再次上传照片';
    detail.setAttribute('style', 'height:20px;padding:0 4px'); detail.textContent = '详情';
    detail.onclick = () => openScoreDetail(el._item.event.ai, el._item.name);
    caption.append(name, state);
    el.append(button, empty, scan, rating, group, caption);
    button.onclick = () => {
      const preview = el._parts.preview;
      if (preview.attempt > 4 && preview.failed) return preview.reconnect();
      if (el._item?.thumb_ready && typeof openLightbox === 'function') openLightbox({path:el._item.path, name:el._item.name, index, virtual:true});
    };
    el._parts = {button, img, preview: new PreviewImage(img, button, schedule), caption, name, state, group, rating, scan, detail, empty}; return el;
  }
  function render(el, item) {
    const p = el._parts; el._item = item; el.dataset.path = item?.path || '';
    const active = Boolean(item && item.path === current && !progress.paused && progress.stage !== 'done');
    el.classList.toggle('cur', active);
    if (active) el.setAttribute('aria-current', 'true');
    else el.removeAttribute('aria-current');
    const group = item?.group;
    const grouped = group?.count > 1;
    const groupLabel = grouped ? `组 ${group.number}` : '';
    if (grouped) el.dataset.g = group.number;
    else delete el.dataset.g;
    el.classList.toggle('ingrp', grouped && groupColor);
    el.classList.toggle('on', Boolean(highlight) && el.dataset.g === highlight);
    if (grouped && groupColor) el.style.setProperty('--gc', colors[(Number(group.number) || 0) % colors.length]);
    else el.style.removeProperty('--gc');
    const name = item?.name?.replace(/\.[^.]+$/, '') || '';
    content(p.name, name || '正在读取照片…'); p.name.title = item?.name || '';
    const m = metadata(item?.metadata);
    p.preview.title = `${item?.name || '照片'}\n${m.tooltip}`;
    if (!p.preview.failed) p.button.title = p.preview.title;
    p.button.setAttribute('aria-label', `查看 ${name} 大图${grouped ? `，${groupLabel} 共 ${group.count} 张` : '，独照'}`);
    p.button.dataset.tip = grouped ? `查看这张照片的预览；它属于${groupLabel}（共 ${group.count} 张）` : '查看这张照片的预览';
    const src = item?.thumb_ready ? (item.thumb_url || `/api/image?path=${encodeURIComponent(item.path)}&w=384`) : '';
    p.preview.update(src);
    const event = item?.event, score = event?.ai;
    const member = grouped && group.rank !== 1 && group.rank !== 2 && !group.recommended;
    const rated = !member && typeof scoreComplete === 'function' && scoreComplete(score);
    const state = !item?.thumb_ready ? '' : member ? '组员' : active && progress.stage === 'scoring' ? '评级中' : '待评级';
    content(p.state, state);
    p.state.hidden = rated || !state;
    if (rated && !p.detail.parentNode) p.caption.append(p.detail);
    if (!rated) p.detail.remove();
    p.button.hidden = !item?.thumb_ready;
    p.empty.hidden = Boolean(item?.thumb_ready);
    content(p.empty, item?.thumb_error ? '预览暂不可用' : '待缓存');
    p.scan.hidden = !active;
    p.group.className = groupColor ? 'gtag' : 'badge';
    if (groupColor) p.group.removeAttribute('style');
    else p.group.setAttribute('style', 'position:absolute;left:6px;top:6px');
    content(p.group, grouped ? groupLabel + (group.rank === 1 ? ' · 首选' : group.rank === 2 ? ' · 次选' : '') : '');
    p.group.hidden = !grouped;
    content(p.rating, rated ? `★ ${score.stars}` : '');
    p.rating.hidden = !rated;
    el.classList.toggle('pending', !rated && !active && !member);
    const heightKey = JSON.stringify([measuredWidth, p.name.textContent, state, rated, p.group.textContent, p.empty.hidden]);
    if (el._heightKey !== heightKey) { el._heightKey = heightKey; el._naturalHeight = 0; }
  }
  function paint() {
    frame = 0; if (!jobId || !canvas || wall.hidden) return;
    paintedTop = wall.scrollTop;
    wall.dataset.paintTop = String(Math.round(paintedTop));  // CP15：诊断用（最近一次绘制所用的 scrollTop），无样式
    const withOverscan = v => {
      if (!(performance.now() < overscanUntil)) overscanUp = overscanDown = 0;
      const reserve = Math.min(OVERSCAN_MAX_PX, Math.max(IDLE_RESERVE_PX, overscanUp, overscanDown));
      const wantPxUp = reserve, wantPxDown = reserve;  // 对称：覆盖突然反向与会话首步
      const top = wall.scrollTop * v.scale, anchorRow = layout.rowAt(top), bottomRow = layout.rowAt(top + wall.clientHeight);
      // 每侧按像素需求换算行数（实际行高），再在共享预算内按像素比例分配
      let wantUp = anchorRow - layout.rowAt(Math.max(0, top - wantPxUp * v.scale));
      let wantDown = layout.rowAt(top + wall.clientHeight + wantPxDown * v.scale) - bottomRow;
      const budget = Math.max(2, Math.min(OVERSCAN_MAX_ROWS, Math.floor(OVERSCAN_MAX_NODES / Math.max(1, v.columns))));
      if (wantUp + wantDown > budget) {
        const share = 0.5;
        wantUp = Math.min(wantUp, Math.round(budget * share)); wantDown = Math.min(wantDown, budget - wantUp);
      }
      const firstRow = Math.max(0, anchorRow - wantUp), lastRow = bottomRow + wantDown;
      wall.dataset.overscanUp = String(Math.round(Math.max(0, top - layout.offset(firstRow))));
      wall.dataset.overscanDown = String(Math.round(Math.max(0, layout.offset(lastRow + 1) - top - wall.clientHeight)));
      return {...v, start: Math.min(v.start, firstRow * v.columns), end: Math.min(total, Math.max(v.end, (lastRow + 1) * v.columns))};
    };
    let visible = withOverscan(range());
    columns = visible.columns; scale = visible.scale;
    canvas.style.height = `${Math.max(total ? 0 : 100, visible.height)}px`;
    let message = byId('proc-wall-message');
    if (!total) {
      if (!message) { message = document.createElement('p'); message.id = 'proc-wall-message'; canvas.append(message); }
      message.textContent = '正在扫描照片，清单准备完成后显示全部照片';
    } else message?.remove();
    const width = Math.max(1, (canvas.clientWidth - GAP * (columns - 1)) / columns);
    // CP13：格子位置。新挂载或从 recent 取回的格子在插入画布前就写好目标 transform——旧版 .wall-cell 带
    // transform 0.7s 过渡，若插入后才改位置，格子会从 0（或旧位置）滑行数十万像素，长列表快滑／跳底时整墙空白约 0.7 秒。
    const place = (el, i) => {
      // CP16：画布内已有格子位移超过视口 1/4 时先取下再插回——旧版 .wall-cell 的 transform 0.7s 过渡只对已渲染元素生效，
      // 否则行高修正后格子会滑行数千像素，快滑时整墙空白（CP13 只处理了新插入的格子）。定位语句与原版逐字相同，不新增样式设置。
      const row = Math.floor(i / columns), y = layout.offset(row) - wall.scrollTop * scale + wall.scrollTop;
      const moved = el.isConnected && el._y !== undefined && Math.abs(y - el._y) > wall.clientHeight / 4;
      if (moved) el.remove();
      el.style.transform = `translate(${(i % columns) * (width + GAP)}px, ${layout.offset(row) - wall.scrollTop * scale + wall.scrollTop}px)`;
      el._y = y;
      if (moved) canvas.append(el);
    };
    // CP13：同一帧内「挂载 → 测量 → 修正锚点 → 按修正后的滚动位置重新挂载」，最多 3 轮，范围稳定后才定位格子。
    // 此前测量改变行高后只修正 scrollTop 并延到下一帧，快速滚动／跳底时挂载范围会落在视口外，出现整墙空白。
    for (let pass = 0; pass < 3; pass++) {
      for (const [index, node] of nodes) if (index < visible.start || index >= visible.end) {
        if (node._parts.preview.ready) recent.set(index, node); else node._parts.preview.dispose();
        node.remove(); nodes.delete(index);
      }
      while (recent.size > 48) { const oldest = recent.keys().next().value; recent.get(oldest)._parts.preview.dispose(); recent.delete(oldest); }
      const desiredPages = new Set();
      for (let i = visible.start; i < visible.end; i++) desiredPages.add(Math.floor(i / PAGE) * PAGE);
      for (const [offset, request] of pending) if (offset >= 0 && !desiredPages.has(offset)) { request.abort(); pending.delete(offset); }
      for (let i = visible.start; i < visible.end; i++) {
        const offset = Math.floor(i / PAGE) * PAGE, item = pages.get(offset)?.[i - offset];
        if (!pages.has(offset)) load(offset);
        let el = nodes.get(i);
        // 数据未返回时立即挂载中性骨架（「待缓存」格），从可绘制帧起可见范围不留空白
        if (!el) { el = recent.get(i) || makeNode(i); recent.delete(i); place(el, i); nodes.set(i, el); canvas.append(el); }
        el.style.width = `${width}px`;
        render(el, item);
        if (!el._naturalHeight) el.style.height = 'auto';
      }
      const anchor = layout.rowAt(wall.scrollTop * scale), inset = wall.scrollTop * scale - layout.offset(anchor);
      const heights = new Map();
      for (const [i, el] of nodes) {
        if (!el._naturalHeight) el._naturalHeight = el.getBoundingClientRect().height;
        const row = Math.floor(i / columns);
        heights.set(row, Math.max(heights.get(row) || 0, el._naturalHeight + GAP));
      }
      let changed = false;
      for (const [row, height] of heights) if (layout.measure(row, height)) changed = true;
      if (!changed) break;
      visible = withOverscan(windowRange(total, canvas.clientWidth, wall.clientHeight, wall.scrollTop, layout)); scale = visible.scale;
      canvas.style.height = `${visible.height}px`;
      wall.scrollTop = (layout.offset(anchor) + inset) / scale;
      visible = withOverscan(windowRange(total, canvas.clientWidth, wall.clientHeight, wall.scrollTop, layout)); scale = visible.scale;
      if (pass === 2) schedule();
    }
    const anchor = layout.rowAt(wall.scrollTop * scale);
    for (const [i, el] of nodes) {
      const row = Math.floor(i / columns);
      el.style.height = `${(layout.heights.get(row) || ROW) - GAP}px`;
      place(el, i);
    }
    // CP14：快速滚动、滚轮之后的短时间内每帧按最新 scrollTop 重绘；位置在绘制后又被线程化滚动改变时也补一帧，
    // 不等 scroll 事件，避免出现「位置已变、格子未更新」的整墙空白帧。
    if (performance.now() < Math.max(fastUntil, followFramesUntil) || wall.scrollTop !== paintedTop) schedule();
    if (performance.now() >= fastUntil) {
      const lastRow = layout.rowAt((wall.scrollTop + wall.clientHeight) * scale);
      const priority = i => {
        const row = Math.floor(i / columns);
        return row >= anchor && row <= lastRow ? 0 : 10 * Math.max(anchor-row, row-lastRow) + (direction === Math.sign(row-anchor) ? 0 : 1);
      };
      // CP16：只为视口及前后各 1 行的格子解码预览；预挂载范围只显示骨架，不主动解码
      const nearRow = i => { const row = Math.floor(i / columns); return row >= anchor - 1 && row <= lastRow + 1; };
      const loads = [...nodes].filter(([i, el]) => el._parts.preview.canLoad && nearRow(i)).sort(([a],[b]) => priority(a)-priority(b));
      const active = [...nodes.values()].filter(el => el._parts.preview.loading).length;
      loads.slice(0, Math.max(0, 4-active)).forEach(([, el]) => el._parts.preview.load());
    }
  }
  function statusTitle(job, progress) {
    if (progress.stage === 'queued') return '排队中，等待电脑资源';
    if (progress.failed) return ({storage:'存储空间不足，进度已保存', source:'文件读取中断，进度已保存',
      access:'文件访问受限，进度已保存', memory:'可用内存不足，进度已保存'})[progress.halt_reason] || '处理已中断，进度已保存';
    if (progress.paused) return '任务已暂停，进度已保存';
    if(progress.stage==='preparation')return (job.file_check_mode ?? job.selection_config?.file_check_mode ?? 'content')==='filename' ? '文件名配对' : '配对内容核验';
    return progress.label || job.label || '准备处理照片';
  }
  function update(job) {
    if (!jobId) jobId = job.job_id;
    if (job.job_id !== jobId) return;
    const previousStage = progress.stage;
    const reconnected = latest.source_offline && job.source_offline === false;
    latest = job; total = job.photo_count || 0; progress = job.display_progress || {};
    if (reconnected) reconnectPreviews();
    if (previousStage && previousStage !== progress.stage) current = '';
    const stage = progress.stage || 'scan';
    document.body.dataset.procStage = stage;
    const done = Math.min(progress.done || 0, progress.total || Infinity), count = progress.total || 0;
    updateWorkspaceStages(job, stage, done, count);
    const paused = progress.paused, terminal = stage === 'done';
    const key = [jobId, stage, progress.label, count, paused].join('|');
    if (!baseline || baseline.key !== key || done < baseline.done) baseline = {key, done, time: performance.now()};
    const elapsed = (performance.now() - baseline.time) / 1000, advanced = done - baseline.done;
    const percent = count ? Math.min(100, 100 * done / count) : 0;
    const fill = byId('progress-fill'); fill.classList.toggle('indeterminate', !count && !paused); fill.style.width = `${percent}%`;
    text('progress-count', count ? `${done.toLocaleString()} / ${count.toLocaleString()} ${progress.unit || '张'}` : paused ? '已暂停' : '准备中');
    text('progress-pct', progress.failed ? '已中断' : count ? `${Math.floor(percent)}%` : '');
    const part = progress.part_count > 1 ? `第 ${progress.part_index}/${progress.part_count} 部分 · ` : '';
    const phaseLabel=stage==='preparation' ? ((job.file_check_mode ?? job.selection_config?.file_check_mode ?? 'content')==='filename' ? '文件名配对' : '配对内容核验') : progress.label || job.label || '准备中';
    text('progress-label', `${part}${progress.failed ? '处理中断 · ' : paused ? (stage === 'queued' ? '排队中 · ' : '已暂停 · ') : ''}${phaseLabel}${job.source_offline ? ' · 磁盘已断开，使用缓存继续' : ''}`);
    text('proc-title', statusTitle(job, progress));
    text('proc-file-check-mode', `本任务：${(job.file_check_mode ?? job.selection_config?.file_check_mode ?? 'content')==='filename'?'文件名检查（快速）':'内容检查（更严格，较慢）'}`);
    text('proc-title-eyebrow', part || '当前任务');
    text('proc-eta', !paused && !terminal && count > done && advanced >= 3 && elapsed >= 2 ? `预计还剩 ${Math.ceil((count - done) * elapsed / advanced)} 秒` : '');
    const caps = document.querySelectorAll('.proc-stat-cap'); if (caps[0]) caps[0].textContent = stage === 'preparation' ? '已准备组' : stage === 'cache' ? '已缓存' : '已扫描';
    if (caps[1]) caps[1].textContent = stage === 'preparation' ? '候选文件组' : '总张数';
    text('proc-counter-scanned', (stage === 'preparation' ? done : stage === 'cache' ? job.thumb_done || 0 : job.scan_done || 0).toLocaleString());
    text('proc-counter-total', (stage === 'preparation' ? count : job.scan_total || job.total || total).toLocaleString());
    byId('proc-phase-status').hidden = true;
    byId('proc-local-status').hidden = true;
    byId('first-run-hint')?.classList.toggle('hidden', !['scan','local'].includes(stage));
    const path = paused || terminal ? '' : progress.path || current;
    if (path !== current) { current = path; if (current && follow) locate(current); }
    syncFollowButton();
    const visible = new Set([...nodes.keys()].map(i => Math.floor(i / PAGE) * PAGE));
    if (!visible.size && total && !wall?.hidden) visible.add(0);
    for (const offset of visible) load(offset, true);
    schedule(); toolbar(true);
  }
  function event(ev) {
    if (!jobId || !ev.path) return;
    for (const items of pages.values()) {
      const item = items.find(x => x.path === ev.path);
      if (item && ev.kind === 'ai' && ev.ai_stage === 'scoring' && (!item.event || ev.seq >= item.event.seq)) item.event = ev;
    }
    // A completed result is not an in-flight photo. Local grouping supplies its current path separately.
    if (ev.kind === 'ai' && ev.ai?.score_status === 'analyzing' && ev.path !== current) { current = ev.path; if (follow) locate(current); }
    else if (ev.path === current && ev.ai_stage === 'scoring' && ev.ai?.score_status !== 'analyzing') current = '';
    syncFollowButton();
    schedule();
  }
  return {reset, release, update, event, locate, previewPhoto, total: () => total, metadata, windowRange, RowLayout, PreviewImage, statusTitle,
    metrics: () => ({total, nodes: nodes.size, pages: pages.size, pending: pending.size, columns, follow})};
})();
