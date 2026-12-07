/* Cache responses include a status header, so a bounded lazy fetch owns each image. */
globalThis.ReviewImages = (() => {
  const entries = new Set(), queue = [];
  const delays = [250, 750, 1500];
  // 与擂台相同：缓存都丢失时，只有手动「重试」才请求服务端核对原片身份并补建（rebuild=1）。
  const rebuildReasons = {
    offline: '原片目录未连接，连接后再重试。',
    changed: '原片在分析后已改动，不能用它补建预览；请重新分析这个任务。',
    unverified: '缺少分析时的原片身份记录，无法安全补建预览。',
    unreadable: '原片无法读取，未能补建预览。',
  };
  const pathOf = e => { try { return new URL(e.url, location.href).searchParams.get('path'); } catch { return null; } };
  function refreshSamePath(source) {
    // 补建成功后，同一照片在网格或详情里加载失败的其他图片按普通请求重载（不再带 rebuild）。
    const path = pathOf(source);
    for (const e of entries) {
      if (e === source || !e.failed || e.controller || e.queued || !valid(e) || e.jobId !== source.jobId || pathOf(e) !== path) continue;
      e.attempt = 0; e.recovered = false; e.failed = false;
      enqueue(e);
    }
  }
  let active = 0;
  const observer = typeof IntersectionObserver !== "undefined" ? new IntersectionObserver(items => {
    for (const item of items) if (item.isIntersecting) { observer.unobserve(item.target); const e = item.target._reviewImage; if (e) e.waiting = false; enqueue(e); }
  }) : null;
  const valid = e => !e.disposed && e.img.isConnected &&
    e.generation === globalThis.TaskSwitch?.generation() &&
    (!globalThis.TaskSwitch?.owner() || globalThis.TaskSwitch.owner() === e.jobId);
  function visible(e) {
    if (!e.img.getClientRects().length) return false;
    const rect = e.img.getBoundingClientRect();
    return rect.bottom > 0 && rect.top < innerHeight && rect.right > 0 && rect.left < innerWidth;
  }
  function revoke(e) {
    if (e.objectUrl) URL.revokeObjectURL(e.objectUrl);
    e.objectUrl = '';
  }
  function dispose(e) {
    e.disposed = true;
    observer?.unobserve(e.img);
    clearTimeout(e.timer); clearTimeout(e.deadline);
    e.controller?.abort();
    e.img.onload = e.img.onerror = null;
    e.img.removeAttribute('src');
    e.button?.remove(); revoke(e);
    entries.delete(e);
    if (e.img._reviewImage === e) delete e.img._reviewImage;
  }
  function placeholder(e, message) {
    if (!valid(e)) return;
    e.failed = true;
    e.img.alt = message;
    e.img.classList.add('review-image-failed');
    // A result card is already a button that opens the full preview.
    if (e.img.closest?.('button.ph')) return;
    if (!e.button) {
      const button = document.createElement('button');
      button.type = 'button'; button.className = 'review-image-retry';
      button.textContent = '预览加载失败 · 重试';
      button.addEventListener('click', event => {
        event.stopPropagation(); event.preventDefault();
        if (!e || !valid(e) || e.queued || e.controller) return;
        e.attempt = 0; e.recovered = false; e.rebuild = true;
        enqueue(e);
      });
      e.button = button;
      const photoButton = e.img.closest?.('.v4-photo-select');
      (photoButton?.parentElement || e.img.parentElement).appendChild(button);
    }
    e.button.hidden = false;
    e.button.dataset.tip = message;
  }
  function enqueue(e) {
    if (!e || !e.url || !valid(e) || e.queued || e.controller) return;
    clearTimeout(e.timer); e.timer = null;
    e.queued = true; queue.push(e); drain();
  }
  function drain() {
    while (active < 4 && queue.length) {
      const e = queue.shift(); e.queued = false;
      if (!valid(e)) { dispose(e); continue; }
      if (!visible(e)) { e.waiting = true; observer?.observe(e.img); continue; }
      active++;
      probe(e).finally(() => { active--; drain(); });
    }
  }
  async function probe(e) {
    const controller = new AbortController(); e.controller = controller;
    e.deadline = setTimeout(() => controller.abort(), 5000);
    try {
      const rebuild = e.rebuild; e.rebuild = false;
      const response = await fetch(rebuild ? e.url + '&rebuild=1' : e.url, {signal:controller.signal, cache:'no-store', headers:{'X-Task-ID':e.jobId}});
      if (!valid(e) || controller.signal.aborted) return;
      if (!response.ok) {
        let data;
        if (response.status === 409) { try { data = await response.json(); } catch {} }
        if (!valid(e) || controller.signal.aborted) return;
        e.busy = response.status === 409 && data?.code === 'TASK_BUSY';
        if (e.busy && e.attempt < delays.length) {
          const delay = delays[e.attempt++];
          e.timer = setTimeout(() => { e.timer = null; enqueue(e); }, delay);
          placeholder(e, '任务忙，稍后重试预览');
        } else placeholder(e, e.busy ? '任务忙，预览暂未加载' : '缓存预览不可用');
        return;
      }
      e.busy = false;
      if (response.headers.get('X-Image-Status') === 'failed') {
        placeholder(e, rebuildReasons[response.headers.get('X-Image-Reason')] || '缓存预览缺失或不可用');
        return;
      }
      const rebuilt = response.headers.get('X-Image-Rebuilt') === '1';
      const blob = await response.blob();
      if (!valid(e) || controller.signal.aborted) return;
      if (!blob.type.startsWith('image/')) { placeholder(e, '缓存预览不可用'); return; }
      revoke(e); e.objectUrl = URL.createObjectURL(blob);
      e.img.src = e.objectUrl;
      if (rebuilt) refreshSamePath(e);
    } catch {
      if (valid(e)) { e.busy = false; placeholder(e, '预览连接中断，请手动重试'); }
    } finally {
      clearTimeout(e.deadline);
      if (e.controller === controller) e.controller = null;
    }
  }
  function mount(root, jobId) {
    for (const e of entries) if (!valid(e)) dispose(e);
    root.querySelectorAll('img[data-review-src]').forEach(img => {
      if (img._reviewImage) return;
      const e = {img, jobId, generation:globalThis.TaskSwitch?.generation(), attempt:0};
      img._reviewImage = e; entries.add(e);
      let url;
      try {
        url = new URL(img.dataset.reviewSrc, location.href);
        if (!jobId || url.origin !== location.origin || url.pathname !== '/api/image') throw Error();
        url.searchParams.set('job_id', jobId);
        e.url = url.pathname + url.search;
      } catch { placeholder(e, '缓存预览地址不可用'); return; }
      img.onload = () => {
        if (!valid(e)) return;
        e.failed = e.busy = false;
        e.img.classList.remove('review-image-failed'); e.img.alt = '';
        if (e.button) e.button.hidden = true;
      };
      img.onerror = () => {
        if (!valid(e)) return;
        revoke(e); e.busy = false; placeholder(e, '缓存预览无法解码');
      };
      e.waiting = true;
      if (observer) observer.observe(img);
    });
    if (!observer) scanVisible();
  }
  function recover(jobId) {
    for (const e of entries) {
      if (valid(e) && e.jobId === jobId && e.failed && e.busy && !e.recovered &&
          !e.timer && !e.controller && e.img.getClientRects().length) {
        const rect = e.img.getBoundingClientRect();
        if (rect.bottom <= 0 || rect.top >= innerHeight || rect.right <= 0 || rect.left >= innerWidth) continue;
        e.recovered = true; e.attempt = delays.length; enqueue(e);
      }
    }
  }
  function scanVisible() {
    for (const e of entries) {
      if (!e.waiting || !valid(e) || !visible(e)) continue;
      e.waiting = false; enqueue(e);
    }
  }
  if (!observer) {
    let scanTimer = null;
    const schedule = () => {
      if (scanTimer !== null) return;
      scanTimer = setTimeout(() => { scanTimer = null; scanVisible(); }, 50);
    };
    document.addEventListener('scroll', schedule, true);
    document.addEventListener('toggle', schedule, true);
    window.addEventListener('resize', schedule);
  }
  // Removed cards release their object URLs even when a filter replaces the grid.
  if (typeof MutationObserver !== 'undefined') new MutationObserver(() => {
    for (const e of entries) if (!e.img.isConnected) dispose(e);
  }).observe(document.body, {childList:true, subtree:true});
  function release(img) {
    if (img._reviewImage) dispose(img._reviewImage);
    delete img.dataset.reviewSrc;
  }
  return {mount, recover, release, load(img, url, jobId) {
    release(img); img.dataset.reviewSrc = url;
    mount({querySelectorAll:()=>[img]}, jobId);
  }, releaseAll() {
    for (const e of entries) dispose(e);
    queue.length = 0;
  }};
})();
