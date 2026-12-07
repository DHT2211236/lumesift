/* Task ownership stays with the displayed result until a complete target is ready. */
globalThis.TaskSwitch = (() => {
  let generation = 0, displayed = '', pending = null, uncertain = false;
  let epoch = '', sequence = 0, epochFlight = null;
  const taskReads = new Set(['/api/job', '/api/status', '/api/ai_review', '/api/group',
    '/api/auto_rejected', '/api/winners', '/api/skipped', '/api/grouping_progress', '/api/preview_groups', '/api/watermark/status']);
  const taskWrites = new Set(['/api/choose', '/api/kick', '/api/undo', '/api/skip_group',
    '/api/reopen_group', '/api/restore_rejected', '/api/confirm_prescreen', '/api/regroup', '/api/llm_suggest',
    '/api/watermark/preview', '/api/watermark/start', '/api/watermark/cancel', '/api/watermark/open_out_dir']);
  const error = (code, message) => Object.assign(new Error(message), {code});
  const owner = () => displayed || globalThis.TaskParts?.activeId() || '';
  function notice(message = '') {
    const banner = document.getElementById('task-switch-banner');
    if (banner) {
      banner.hidden = !message;
      document.getElementById('task-switch-title').textContent = pending ? '正在准备目标任务…' : '任务切换结果未确认。';
      document.getElementById('task-switch-detail').textContent = pending
        ? message.replace(/^正在准备目标任务…\s*/, '')
        : message;
      const recheck = document.getElementById('task-switch-recheck');
      recheck.hidden = !!pending;
      if (message && !pending) recheck.dataset.uiAct = 'taskswitch-check';
      else delete recheck.dataset.uiAct;
    }
    document.body.dataset.taskSwitch = pending ? 'pending' : uncertain ? 'unknown' : '';
  }
  async function serverEpoch() {
    if (!epochFlight) epochFlight = fetchJSON('/api/activate', {timeoutMs:5000, cache:'no-store'})
      .then(data => {
        if (!data?.switch_epoch) throw error('SWITCH_PROTOCOL_ERROR', '切换服务返回不完整，请重试');
        if (epoch !== data.switch_epoch) { epoch = data.switch_epoch; sequence = 0; }
        sequence = Math.max(sequence, Number(data.latest_seq) || 0);
        return epoch;
      }).finally(() => { epochFlight = null; });
    return epochFlight;
  }
  async function allocate(ticket) {
    await serverEpoch();
    const next = () => {
      const key = `pic_selecter.switch_seq.${epoch}`;
      let stored = 0;
      try { stored = Number(localStorage.getItem(key)) || 0; } catch {}
      sequence = Math.max(sequence, stored) + 1;
      try { localStorage.setItem(key, String(sequence)); } catch {}
      return sequence;
    };
    const locks = globalThis.navigator?.locks;
    const seq = locks?.request ? await locks.request(`pic_selecter.switch_seq.${epoch}`, next) : next();
    ticket.body = {job_id:ticket.jobId, switch_epoch:epoch, switch_seq:seq,
      request_id:globalThis.crypto?.randomUUID?.() || `${epoch}-${seq}-${Math.random().toString(36).slice(2)}`};
    return ticket.body;
  }
  function begin(jobId) {
    globalThis.ReviewImages?.releaseAll();
    globalThis.AcceptOperation?.leave();
    globalThis.ArchiveOperation?.leave();
    displayed ||= globalThis.TaskParts?.activeId() || '';
    const ticket = {generation:++generation, jobId, previous:owner(), wasUncertain:uncertain || !!pending};
    pending = ticket;
    notice('正在准备目标任务… 当前任务可继续浏览，确认切换后恢复操作。后台任务继续运行。');
    return ticket;
  }
  const current = ticket => ticket.generation === generation;
  function unknown(ticket, message) {
    if (!current(ticket)) return;
    pending = null; uncertain = true;
    notice(message || '切换结果尚未确认，当前页面仅供浏览。请重新选择任务以确认，或点击此处核对原请求。');
  }
  function failed(ticket, message = "切换未提交") {
    if (!current(ticket)) return;
    pending = null;
    // Keep failed selections read-only until an explicit selection is fully confirmed.
    uncertain = ticket.wasUncertain || !!ticket.sent || !!ticket.committed;
    notice(`${message}。点击重试切换目标任务，或从任务列表重新选择。${uncertain ? '活跃任务仍需核对，当前页面仅供浏览。' : ''}`);
  }
  function commit(ticket) {
    if (!current(ticket)) return false;
    displayed = ticket.jobId; pending = null; uncertain = false;
    notice();
    return true;
  }
  function started(jobId) {
    globalThis.ReviewImages?.releaseAll();
    globalThis.AcceptOperation?.leave();
    globalThis.ArchiveOperation?.leave();
    generation += 1; displayed = jobId; pending = null; uncertain = false; notice();
  }
  function leave() {
    globalThis.ReviewImages?.releaseAll();
    globalThis.AcceptOperation?.leave();
    globalThis.ArchiveOperation?.leave();
    uncertain ||= !!pending?.sent;
    generation += 1; pending = null;
    notice(uncertain ? '切换结果尚未核对，请从任务列表重新选择任务。' : '');
  }
  function scope(url, opts) {
    const path = url.split('?')[0];
    const method = (opts.method || 'GET').toUpperCase();
    const write = method === 'POST' && (path.startsWith('/api/ai_review/') || taskWrites.has(path));
    const read = method === 'GET' && (taskReads.has(path) || path === '/api/ai_review/rerate');
    if (!write && !read) return {url, validate(){}};
    if (write && (pending || uncertain)) throw error('SWITCH_UNCONFIRMED', '请先确认任务切换，再执行任务操作');
    const captured = generation;
    const params = new URLSearchParams(url.split('?')[1] || '');
    const id = params.get('job_id') || owner();
    if (read && id) { params.set('job_id', id); url = `${path}?${params}`; }
    if (write && id && !Object.keys(opts.headers || {}).some(k=>k.toLowerCase()==='x-task-id')) {
      opts.headers = {...opts.headers, 'X-Task-ID':id};
    }
    const explicitSwitch = opts.switchGeneration;
    return {url, validate(data) {
      if (captured !== generation || (explicitSwitch !== undefined && explicitSwitch !== generation)
          || (explicitSwitch === undefined && id && id !== owner())) {
        throw error('SWITCH_SUPERSEDED', '已选择其他任务，忽略旧请求结果');
      }
      if (read && id && data?.job_id !== id) throw error('TASK_MISMATCH', '任务结果归属不符，请重新选择任务');
    }};
  }
  return {begin, allocate, current, unknown, failed, commit, scope, error, notice, started, leave,
    owner, blocked:()=>!!pending || uncertain, generation:()=>generation,
    readOptions:ticket=>({switchGeneration:ticket.generation, timeoutMs:5000, cache:'no-store'}),
    isCurrentGeneration:value=>value===generation};
})();
