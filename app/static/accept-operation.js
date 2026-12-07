/* One retained operation per task; closing a wait never cancels server work. */
globalThis.AcceptOperation = (() => {
  const prefix = 'pic_selecter.accept_operation.v1.';
  const stages = {validating:'校验输入', originals:'核对原星级', identity:'核对照片身份',
    accepting:'整理接受决定', committing:'正在保存决定', completed:'决定已保存', failed:'接受评级失败'};
  let ui, flight = null;
  const memory = new Map();
  const key = job => prefix + encodeURIComponent(job);
  function read(job) {
    try {
      const raw = localStorage.getItem(key(job));
      if (!raw) { memory.delete(job); return null; }
      const op = JSON.parse(raw);
      if (op.job_id !== job || !/^[A-Za-z0-9_.:-]{1,128}$/.test(op.operation_id)) throw Error();
      return op;
    } catch { return memory.get(job) || null; }
  }
  function save(op) {
    localStorage.setItem(key(op.job_id), JSON.stringify(op));
    memory.set(op.job_id, op);
  }
  function clear(op) {
    if (read(op.job_id)?.operation_id !== op.operation_id) return;
    localStorage.removeItem(key(op.job_id)); memory.delete(op.job_id);
  }
  function owned(token) {
    return flight === token && !token.controller.signal.aborted &&
      ui.getData()?.job_id === token.op.job_id &&
      token.generation === globalThis.TaskSwitch?.generation() &&
      (!globalThis.TaskSwitch?.owner() || globalThis.TaskSwitch.owner() === token.op.job_id) &&
      read(token.op.job_id)?.operation_id === token.op.operation_id;
  }
  function text(data) {
    const count = n => Number.isInteger(n) && n >= 0 ? n : null;
    const processed = count(data.processed), total = count(data.total);
    const counts = processed !== null && total !== null ? ` · 已处理 ${processed}/${total} 张` : '';
    const elapsed = Number.isFinite(data.elapsed_ms) && data.elapsed_ms >= 0
      ? ` · 已耗时 ${Math.floor(data.elapsed_ms / 1000)} 秒` : '';
    return `${stages[data.stage] || '正在核对操作状态'}${counts}${elapsed}${data.status === 'running' ? '（完成保存前不代表已保存）' : ''}`;
  }
  function sourceWarning(result) {
    const counts = new Map();
    for (const item of result?.skipped || []) {
      if (item?.code !== 'source_identity') continue;
      const reason = item.reason || '无法核对原片身份';
      counts.set(reason, (counts.get(reason) || 0) + 1);
    }
    return [...counts].map(([reason, count]) => `${count} 张未接受（${reason}）。`).join('');
  }
  function paint(message) {
    const node = element('ai-accept-operation-text');
    if (node) node.textContent = message;
    const modal = document.getElementById('ai-busy-text');
    if (flight && modal) modal.textContent = message;
  }
  const element = id => ui?.element ? ui.element(id) : document.getElementById(id);
  function sync() {
    if (!ui) return;
    const op = read(ui.getData()?.job_id || '');
    const banner = element('ai-accept-operation');
    if (banner) banner.hidden = !op;
    const release = element('btn-ai-accept-release');
    if (release) release.hidden = !op?.snapshot_checked;
    const check = element('btn-ai-accept-check');
    if (check) check.disabled = !!flight;
    const stop = document.getElementById('btn-ai-accept-stop');
    if (stop) stop.hidden = !flight;
    if (op) paint(op.message || '接受评级状态待核对；请重查原操作，暂不能写入或重复提交。');
    globalThis.ArchiveOperation?.sync();
    ui.update();
  }
  function blocked(job) { return !!read(job); }
  function guard(url, options) {
    if ((options.method || 'GET').toUpperCase() !== 'POST') return;
    const path = url.split('?')[0];
    if (!path.startsWith('/api/ai_review/') && !['/api/choose','/api/undo','/api/kick','/api/skip_group',
      '/api/reopen_group','/api/restore_rejected','/api/confirm_prescreen','/api/regroup','/api/llm_suggest'].includes(path)) return;
    let body = {};
    try { body = JSON.parse(options.body || '{}'); } catch {}
    const headers = options.headers || {};
    const job = headers['X-Task-ID'] || headers['x-task-id'] || body.job_id || globalThis.TaskSwitch?.owner();
    const op = read(job || '');
    if (!op) return;
    if (path === '/api/ai_review/scores/accept' && options.acceptOperationId === op.operation_id && body.operation_id === op.operation_id) return;
    throw Object.assign(Error('请先重查接受评级状态并刷新完整结果，再执行任务操作'), {code:'ACCEPT_UNCONFIRMED'});
  }
  function validate(data, op) {
    if (data?.job_id !== op.job_id || data?.operation_id !== op.operation_id ||
      !['running','completed','failed'].includes(data.status)) throw Error('接受操作状态归属或格式不符');
    return data;
  }
  function delay(ms, signal) {
    return new Promise(resolve => {
      const done = () => { clearTimeout(timer); signal.removeEventListener('abort', done); resolve(); };
      const timer = setTimeout(done, ms);
      signal.addEventListener('abort', done, {once:true});
      if (signal.aborted) done();
    });
  }
  async function snapshot(token) {
    const data = await fetchJSON(`/api/ai_review?job_id=${encodeURIComponent(token.op.job_id)}`,
      {timeoutMs:10000, cache:'no-store', signal:token.controller.signal});
    if (!owned(token)) return false;
    if (data?.job_id !== token.op.job_id || !Array.isArray(data.photo_items) || !Array.isArray(data.groups))
      throw Error('完整任务快照尚未返回');
    ui.render(data, {reusePhotos:true});
    return owned(token);
  }
  async function finish(token, data) {
    if (!owned(token)) return;
    validate(data, token.op);
    token.op.message = text(data); save(token.op); paint(token.op.message);
    if (data.status === 'running') return false;
    const done = data.status === 'completed';
    if (done && (!data.result || !['accepted','unchanged','skipped'].every(k=>Array.isArray(data.result[k]))))
      throw Error('保存回执不完整，请重查原操作');
    try {
      if (!await snapshot(token)) return true;
    } catch (error) {
      if (owned(token)) {
        token.op.message = `${done ? '操作已保存' : '操作失败'}，完整界面刷新失败：${error.message}。请重查原操作。`;
        save(token.op);
      }
      return true;
    }
    if (!owned(token)) return true;
    if (done && token.manual) {
      // R23（V4）：手动核对查到原请求后，已刷新完整权威快照；保留原请求 ID 的等待记录，
      // 由用户点「已核对保存决定，解除等待」明确解除（R24）。解除前 guard() 继续拦截任务写请求，旧决定不会被重复提交。
      const count = data.result.accepted.length + data.result.unchanged.length;
      Object.assign(token.op, {snapshot_checked:true, found:true,
        message:`已查到原请求：决定已保存（${count} 张）。请核对后解除等待；尚未写入原片。`});
      save(token.op);
      ui.toast(`已查到原请求：决定已保存（${count} 张）。`);
      globalThis.ReviewImages?.recover(token.op.job_id);
      if (typeof refreshTasks === 'function') void refreshTasks();
      return true;
    }
    clear(token.op);
    if (done && data.result.accepted.length && ui.accepted) {
      ui.accepted(data.result, token.op.operation_id, token.op.job_id, token.generation, token.manual);
    } else {
      const warning = done ? sourceWarning(data.result) : '';
      const found = done && token.manual ? `已查到原请求：决定已保存（${data.result.accepted.length + data.result.unchanged.length} 张）。` : '';
      ui.toast(done ? `${found}已保存 ${data.result.accepted.length} 张决定 · ${data.result.unchanged.length} 张已接受 · 跳过 ${data.result.skipped.length} 张。照片文件尚未修改。${warning}`
        : `接受评级失败：${data.error || data.code || '请核对已保存结果'}。已重新读取完整结果。`, warning ? 12000 : 6000);
    }
    globalThis.ReviewImages?.recover(token.op.job_id);
    if (typeof refreshTasks === 'function') void refreshTasks();
    return true;
  }
  async function watch(op, body, manual = false) {
    if (flight) return;
    // manual：用户点「核对」重查原请求；结果提示写明「已查到原请求」。
    const token = {op, manual, generation:globalThis.TaskSwitch?.generation(), controller:new AbortController()};
    flight = token;
    // A previously checked snapshot cannot authorize release after another wait begins.
    delete op.snapshot_checked; save(op);
    ui.busy(true, '正在核对接受评级状态…'); sync();
    let timedOut = false;
    const timer = setTimeout(() => {
      timedOut = true;
      token.controller.abort();
    }, 60000);
    let postData = null, postError = null;
    if (body) {
      fetchJSON('/api/ai_review/scores/accept', {method:'POST', timeoutMs:60000,
        acceptOperationId:op.operation_id, headers:{'X-Task-ID':op.job_id},
        body:JSON.stringify({...body, job_id:op.job_id, operation_id:op.operation_id}), signal:token.controller.signal})
        .then(data => {
          // Legacy array response is tolerated only when both retained IDs match.
          if (!data.status && Array.isArray(data.accepted)) data = {...data,status:'completed',stage:'completed',result:data};
          postData = data;
        }).catch(error => { postError = error; });
    }
    try {
      if (body) await delay(1000, token.controller.signal);
      while (owned(token)) {
        if (postData) { const done = await finish(token, postData); postData = null; if (done) break; }
        if (!owned(token)) break;
        let data;
        try {
          data = await fetchJSON(`/api/ai_review/scores/accept/status?job_id=${encodeURIComponent(op.job_id)}&operation_id=${encodeURIComponent(op.operation_id)}`,
            {timeoutMs:5000, cache:'no-store', signal:token.controller.signal});
        } catch (error) {
          if (!owned(token)) break;
          if (error.status === 404 && error.code === 'OPERATION_NOT_FOUND' &&
              error.data?.job_id === op.job_id && error.data?.operation_id === op.operation_id) {
            if (body && !postError && !postData) { await delay(1000, token.controller.signal); continue; }
            const refreshed = await snapshot(token);
            if (refreshed) {
              op.snapshot_checked = true;
              op.message = '原操作未知（可能服务重启或请求未到达）。已读取当前保存决定，请核对后明确解除等待；未确认原请求已执行或取消。';
              save(op);
            }
            break;
          }
          throw error;
        }
        if (!owned(token)) break;
        if (await finish(token, data)) break;
        await delay(1000, token.controller.signal);
      }
    } catch (error) {
      if (owned(token)) { op.message = `状态连接中断：${error.message}。后台可能仍在处理，请重查原操作；不要重复提交。`; save(op); }
    } finally {
      clearTimeout(timer);
      if (flight === token) {
        const retained = read(op.job_id);
        if (retained && !retained.snapshot_checked && token.controller.signal.aborted) {
          retained.message = timedOut
            ? '上次「接受 AI 建议」请求超时，结果不明。先核对，不要重复提交。后台可能仍在处理，等待结束不等于取消。'
            : '等待已结束，后台可能仍在处理；这不等于取消。请重查原操作，核对完成前暂停任务写入。';
          save(retained);
        }
        token.controller.abort(); flight = null;
        ui.busy(false); sync();
      }
    }
  }
  async function start() {
    const job = ui.getData()?.job_id;
    if (!job || globalThis.TaskSwitch?.blocked()) return;
    const old = read(job);
    if (old) return watch(old);
    if (!navigator.locks?.request) { ui.toast('当前窗口无法安全协调接受操作，请在支持任务锁的应用窗口重试'); return; }
    let op, created = false;
    try {
      await navigator.locks.request(key(job), () => {
        op = read(job);
        if (op) return;
        op = {job_id:job,operation_id:crypto.randomUUID(),message:'正在提交接受评级…'};
        op.submitted = true; save(op); created = true;
      });
    } catch (error) { ui.toast('无法保存接受操作编号：' + error.message); return; }
    if (ui.getData()?.job_id !== job || globalThis.TaskSwitch?.blocked()) return;
    // A competing window may already own this ID; only its creator sends POST.
    const body = {policy:ui.getData()?.selection_config?.rating_policy || 'preserve_manual',selected_photo_ids:[]};
    return watch(op, created ? body : undefined);
  }
  function leave() {
    if (flight) { const token = flight; flight = null; token.controller.abort(); ui?.busy(false); }
    if (ui) sync();
  }
  async function release() {
    const job = ui.getData()?.job_id, op = read(job || '');
    if (!op?.snapshot_checked || flight) return;
    const generation = globalThis.TaskSwitch?.generation();
    if (!await ui.confirm(op.found
      ? '已查到原请求，决定已保存，并已刷新完整结果。请先核对。解除等待后才能继续任务操作；这不代表照片已写入原片。是否解除等待？'
      : '原操作无法确认。已刷新保存决定，请先核对。解除等待后可由你再次点击接受评级；旧请求仍可能完成，解除等待不代表取消。是否解除等待？')) return;
    if (ui.getData()?.job_id !== job || generation !== globalThis.TaskSwitch?.generation()) return;
    clear(op); sync();
    ui.toast('已解除等待。这不代表照片已写入原片。');
  }
  window.addEventListener('storage', event => {
    if (!event.key?.startsWith(prefix) || !ui) return;
    // Another window's new state cannot authorize this window's old response.
    const op = read(ui.getData()?.job_id || "");
    if (flight && op?.operation_id !== flight.op.operation_id) leave();
    sync();
  });
  return {start, blocked, guard, sync, leave, text, sourceWarning, configure(callbacks) {
    ui = callbacks;
    document.getElementById('btn-ai-accept-check')?.addEventListener('click', () => { const op = read(ui.getData()?.job_id || ''); if (op) void watch(op, undefined, true); });
    document.getElementById('btn-ai-accept-stop')?.addEventListener('click', () => flight?.controller.abort());
    document.getElementById('btn-ai-accept-release')?.addEventListener('click', release);
  }};
})();
