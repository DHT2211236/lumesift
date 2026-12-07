/* Retain the operation ID: ending a wait never cancels or resubmits archive work. */
globalThis.ArchiveOperation = (() => {
  const prefix = 'pic_selecter.archive_operation.v1.';
  const stages = {preparing:'准备中', validating:'核对归档条件', archiving:'正在归档', transferring:'正在归档',
    copying:'正在复制', moving:'正在移动', finalizing:'正在保存归档记录',
    committing:'正在保存归档记录', recovering:'正在核对原归档文件', completed:'归档处理结束', failed:'归档未完成'};
  let ui, flight = null;
  const memory = new Map(), receipts = new Map(), policyStates = new Map(), policyQueries = new Map();
  const key = job => prefix + encodeURIComponent(job);
  function read(job) {
    try {
      const raw = localStorage.getItem(key(job));
      if (!raw) { memory.delete(job); return null; }
      const op = JSON.parse(raw);
      return op?.job_id === job && /^[A-Za-z0-9_.:-]{1,128}$/.test(op.operation_id) ? op : null;
    } catch { return memory.get(job) || null; }
  }
  function save(op) {
    localStorage.setItem(key(op.job_id), JSON.stringify(op)); memory.set(op.job_id, op);
  }
  function clear(op) {
    if (read(op.job_id)?.operation_id !== op.operation_id) return;
    localStorage.removeItem(key(op.job_id)); memory.delete(op.job_id);
    policyStates.delete(op.job_id);
  }
  function policyContext(job) {
    const op = read(job), record = policyStates.get(job);
    return op && record?.operation_id === op.operation_id ? record : null;
  }
  const policyReady = job => ui?.getData()?.job_id === job && !globalThis.TaskSwitch?.blocked()
    && !flight && !policyQueries.has(job);
  async function checkPolicy(job) {
    const op = read(job);
    if (!op || !policyReady(job) || policyContext(job)) return;
    const generation = globalThis.TaskSwitch?.generation();
    policyQueries.set(job, op.operation_id);
    try {
      const data = await fetchJSON(`/api/ai_review/apply/status?job_id=${encodeURIComponent(job)}&operation_id=${encodeURIComponent(op.operation_id)}`,
        {timeoutMs:5000,cache:'no-store',handleArchiveError:false});
      if (ui.getData()?.job_id !== job || generation !== globalThis.TaskSwitch?.generation() || read(job)?.operation_id !== op.operation_id) return;
      if (data?.job_id !== job || data.operation_id !== op.operation_id || !['running','failed','completed'].includes(data.status)) return;
      policyStates.set(job, {operation_id:op.operation_id,status:data.status,
        recovery_required:!!data.recovery_required,change_allowed:data.status !== 'running' && !!data.recovery_required});
      if (data.error) { op.error = data.error; save(op); }
    } catch { /* A missing or unreachable receipt stays unconfirmed. */ }
    finally { policyQueries.delete(job); if (ui.getData()?.job_id === job) sync(); }
  }
  function owned(token) {
    return flight === token && !token.controller.signal.aborted &&
      ui.getData()?.job_id === token.op.job_id &&
      token.generation === globalThis.TaskSwitch?.generation() &&
      (!globalThis.TaskSwitch?.owner() || globalThis.TaskSwitch.owner() === token.op.job_id) &&
      read(token.op.job_id)?.operation_id === token.op.operation_id;
  }
  const nonnegativeInteger = n => Number.isInteger(n) && n >= 0;
  function countsFor(data = {}) {
    const preparing = data.stage === 'preparing';
    const recovering = data.stage === 'recovering';
    const total = preparing ? data.check_total : data.total;
    const completed = preparing ? data.check_done : recovering ? data.completed + data.skipped + data.failed_count : data.completed;
    return {preparing, recovering, total, completed};
  }
  function paint(data = {}) {
    const {preparing, recovering, total, completed} = countsFor(data);
    const known = nonnegativeInteger(total) && total > 0 && nonnegativeInteger(completed) && completed <= total;
    const percent = known ? Math.floor(completed / total * 100) : null;
    const counts = known ? `${preparing ? '检查文件' : recovering ? '核对文件' : '已完成'} ${completed}／${total} ${preparing ? '项' : '张'}（${percent}%）` : preparing ? '正在准备归档清单' : '准备中';
    const details = [stages[data.stage] || '正在归档',
      data.current_file ? `当前文件：${data.current_file}` : '',
      nonnegativeInteger(data.failed_count) && data.failed_count ? `失败 ${data.failed_count} 张` : '',
      nonnegativeInteger(data.skipped) && data.skipped ? `跳过 ${data.skipped} 张` : '',
      Number.isFinite(data.elapsed_ms) && data.elapsed_ms >= 0 ? `已耗时 ${Math.floor(data.elapsed_ms / 1000)} 秒` : '']
      .filter(Boolean).join(' · ');
    document.getElementById('ai-busy-text').textContent = counts;
    if (flight) flight.progressText = counts;
    document.getElementById('ai-archive-stage').textContent = [details, flight?.op.cancel_message].filter(Boolean).join(' · ');
    const bar = document.getElementById('ai-archive-progress');
    bar.hidden = !known;
    if (known) { bar.value = completed; bar.max = total; bar.setAttribute('aria-valuetext', counts); }
  }
  const element = id => ui?.element ? ui.element(id) : document.getElementById(id);
  // CP10（V4 选片 390×844 留白）：操作信息区的子项全部隐藏时整块隐藏，不在工具栏与照片组之间留空。
  function syncActionsRow() {
    const row = element('ai-review-actions');
    if (!row?.children) return;
    row.hidden = [...row.children].every(child => child.hidden || child.classList?.contains('sr'));
  }
  function sync() {
    if (!ui) return;
    const job = ui.getData()?.job_id || '', pending = read(job), receipt = receipts.get(job);
    const last = ui.getData()?.last_operation;
    const lastLabel = last?.kind === 'accept' ? '接受建议' : last?.kind === 'write' ? '打星' : last?.mode === 'move' ? '移动' : '复制';
    const op = pending || receipt;
    const active = !!flight && flight.op.job_id === job;
    const state = active && flight.lastStatus === 'running' ? 'running' : pending ? 'unknown' : receipt?.state || '';
    const node = element('ai-archive-operation');
    // R-16（V4）：没有当前、历史或待确认的文件操作时整行隐藏；原片核对／写星结果有内容时仍显示其详情入口。
    const hasOperation = !!(op || active || last || globalThis.AcceptOperation?.blocked(job));
    if (node.dataset) { node.dataset.state = state; node.dataset.empty = hasOperation ? '' : '1'; }
    const extra = (element('ai-rating-source-details')?.textContent || '') + (element('ai-rating-write-result')?.textContent || '');
    node.hidden = !hasOperation && !extra.trim();
    syncActionsRow();
    const title = element('ai-archive-operation-title');
    if (title) title.textContent = op?.cancelled ? '归档已停止' : (op?.undo ? {unknown:'撤销状态待确认',partial:'撤销部分完成',completed:'撤销已完成',failed:'撤销未完成'}
      : {running:'正在归档',unknown:'归档状态待确认',partial:'归档部分完成',completed:'归档已完成',failed:'归档未完成'})[state]
      || (globalThis.AcceptOperation?.blocked(job) ? '建议保存状态待确认'
        : last && !last.can_undo && last.reason ? '操作范围待核对' : last ? `最近一次${lastLabel}` : '尚未执行');
    element('ai-archive-operation-text').textContent = active ? [flight.progressText || '正在查询原操作的进度。', flight.op.cancel_message].filter(Boolean).join(' · ')
      : pending ? '上次查看已结束，归档结果尚未确认。'
      : op?.cancelled ? '已停止安排后续照片；已完成的归档和撤销记录已保留。'
      : op?.undo ? op.message
      : state === 'partial' ? '已完成部分照片；剩余项目可继续归档。'
      : state === 'completed' ? '已确认本次归档结果。' : op ? '已确认本次操作结束，请查看详情。' : last ? '操作记录已保存' : '';
    const details = element('ai-archive-operation-error');
    if (details) details.textContent = op ? [...(op.errors || []), op.message, op.error, op.progress,
      `任务：${op.job_id}`, `操作编号：${op.operation_id}`, op.action ? `原操作：${op.action}` : '',
      op.operation_check_mode ? `原操作检查：${op.operation_check_mode === 'mixed' ? '沿用各部分' : op.operation_check_mode === 'filename' ? '文件名检查（不核验内容完整性）' : '内容检查'}` : '',
      op.archive_root || ui.getData()?.archive_root ? `归档目录：${op.archive_root || ui.getData().archive_root}` : '',
      op.undo ? '请核对撤销结果；未还原项目保留现状，状态不明时先重新打开结果核对。' : '收起进度不会取消后台操作；重查沿用原操作编号，不会重复提交。',
      last?.reason,
      '接受建议只保存决定。文件操作保留人工决定和原星级保护；冲突文件不覆盖。'].filter(Boolean).join('\n')
      : [last ? `${last.reason ? '已有操作记录' : `最近一次${lastLabel}`}，操作编号：${last.operation_id}` : '',last?.reason,
        '接受建议只保存决定；执行打星、移动或复制后才处理文件。原星级保护和人工决定保留。'].filter(Boolean).join('\n');
    const check = element('btn-ai-archive-check');
    check.disabled = active;
    check.hidden = !pending;
    document.getElementById('btn-ai-archive-stop').hidden = !flight;
    const cancel = document.getElementById('btn-ai-archive-cancel');
    if (cancel) {
      cancel.hidden = !active || flight.lastStatus !== 'running';
      cancel.disabled = !!flight?.cancelPending || !!flight?.op.cancel_requested;
      cancel.textContent = flight?.op.cancel_requested ? '正在安全收尾…' : '停止后续';
    }
    document.getElementById('ai-archive-detail').hidden = !flight;
    globalThis.OperationMenu?.sync();
    globalThis.OperationCheck?.sync();
    ui.update();
  }
  function guard(url, options) {
    if ((options.method || 'GET').toUpperCase() !== 'POST') return;
    const path = url.split('?')[0];
    if (!path.startsWith('/api/ai_review/') && !['/api/choose','/api/undo','/api/kick','/api/skip_group',
      '/api/reopen_group','/api/restore_rejected','/api/confirm_prescreen','/api/regroup','/api/llm_suggest'].includes(path)) return;
    let body = {};
    try { body = JSON.parse(options.body || '{}'); } catch {}
    const headers = options.headers || {};
    const op = read(headers['X-Task-ID'] || headers['x-task-id'] || body.job_id || globalThis.TaskSwitch?.owner() || '');
    if (!op) return;
    if (path === '/api/ai_review/operation_check_mode' && body.operation_id === op.operation_id && policyContext(op.job_id)?.change_allowed) return;
    if (path === '/api/ai_review/apply/recover' && body.operation_id === op.operation_id) return;
    if (path === '/api/ai_review/apply' && body.operation_id === op.operation_id && flight?.op.operation_id === op.operation_id && flight.allowSubmit) {
      flight.allowSubmit = false; return;
    }
    throw Object.assign(Error('请先重查原归档操作，确认归档结果后再执行任务操作'), {code:'ARCHIVE_UNCONFIRMED'});
  }
  function delay(ms, signal, token) {
    return new Promise(resolve => {
      const done = () => {
        clearTimeout(timer);
        signal.removeEventListener('abort', done);
        if (token?.wake === done) token.wake = null;
        resolve();
      };
      const timer = setTimeout(done, ms);
      if (token) token.wake = done;
      signal.addEventListener('abort', done, {once:true});
      if (signal.aborted) done();
    });
  }
  async function recover(token) {
    document.getElementById('ai-archive-stage').textContent = '正在核对原归档文件，不会重新提交移动或写星。';
    return fetchJSON('/api/ai_review/apply/recover', {method:'POST',timeoutMs:10000,
      headers:{'X-Task-ID':token.op.job_id}, body:JSON.stringify({job_id:token.op.job_id,operation_id:token.op.operation_id}),
      signal:token.controller.signal,handleArchiveError:false});
  }
  async function finish(token, data) {
    if (!owned(token)) return true;
    if (data?.job_id !== token.op.job_id || data?.operation_id !== token.op.operation_id ||
        !['running','completed','failed'].includes(data.status)) throw Error('归档状态归属或格式不符');
    token.lastStatus = data.status;
    token.snapshot = data;
    if (token.explainCheck && data.status === 'running' && nonnegativeInteger(data.completed)) {
      token.explainCheck = false;
      ui.toast(`按原操作查询：已完成 ${data.completed} 张。没有重新提交。`);
    }
    if (data.cancel_requested && !token.op.cancel_requested) {
      token.op.cancel_requested = true;
      token.op.cancel_message = '已请求停止后续；当前照片将安全收尾并保存记录。';
      save(token.op);
    }
    policyStates.set(token.op.job_id, {operation_id:token.op.operation_id,status:data.status,
      recovery_required:!!data.recovery_required,change_allowed:data.status !== 'running' && !!data.recovery_required});
    token.op.progress = [stages[data.stage], Number.isInteger(data.total) ? `本次清单 ${data.total} 张；新完成 ${data.completed || 0} 张；之前完成或跳过 ${data.skipped || 0} 张；失败 ${data.failed_count || 0} 张` : '',
      data.current_file ? `当前文件：${data.current_file}` : '', data.error].filter(Boolean).join('\n');
    paint(data);
    if (data.status === 'running' || (data.status === 'completed' && data.stage !== 'completed')) { sync(); return false; }
    if (data.recovery_required) {
      if (!token.allowRecovery) {
        token.op.error = data.error || token.op.error;
        save(token.op);
        return true;
      }
      if (token.recoveryAttempted) throw Error(data.error || '文件核对尚未完成，请检查目录或冲突后重新核对');
      token.recoveryAttempted = true;
      return finish(token, await recover(token));
    }
    const failed = data.status === 'failed';
    if (!failed && (!data.result || !Array.isArray(data.result.failed))) throw Error('归档回执不完整');
    if (!failed && data.result.ok === false) throw Error('归档完成状态与回执不符');
    if (!failed && data.failed_count > 0 && !data.result.failed.length) throw Error('归档失败记录与回执不符');
    // A terminal receipt is kept until the matching task has refreshed successfully.
    const error = failed ? Object.assign(Error(data.error || data.result?.error || '归档未完成'),
      {code:data.result?.code || data.code, status:data.http_status || 409, data:data.result || data}) : null;
    token.terminal = data.status;
    await ui.complete(data.result, token.op, () => owned(token), error, data);
    if (!owned(token)) return true;
    const result = data.result || {};
    // Task-wide pending groups can include photos outside the confirmed archive list.
    const hasScopedCounts = token.op.pipeline && nonnegativeInteger(data.total) && nonnegativeInteger(data.completed);
    const unfinished = hasScopedCounts
      ? data.completed + (data.skipped || 0) < data.total
      : !!result.pending_groups?.length || (Number.isInteger(data.total) && data.completed + (data.skipped || 0) < data.total);
    const partial = unfinished || result.failed?.length || result.pending_paths?.length || data.failed_count > 0;
    receipts.set(token.op.job_id, {...token.op, cancelled:!!result.cancelled || data.code === 'ARCHIVE_CANCELLED', state:failed ? 'failed' : partial ? 'partial' : 'completed',
      error:[data.error, result.error, ...(result.failed || []).map(item => typeof item === 'string' ? item : JSON.stringify(item)),
        result.pending_paths?.length ? `待完成文件：\n${result.pending_paths.join('\n')}` : ''].filter(Boolean).join('\n')});
    clear(token.op);
    return true;
  }
  async function watch(op, submit = false, allowRecovery = true) {
    if (flight) return;
    const token = {op, allowSubmit:submit, allowRecovery, generation:globalThis.TaskSwitch?.generation(), controller:new AbortController()};
    flight = token;
    ui.busy(true, submit ? '正在提交归档…' : '正在查询归档状态…');
    document.getElementById('ai-archive-stage').textContent = submit ? '正在建立归档操作。' : '归档结果待确认，正在查询原操作。';
    document.getElementById('ai-archive-progress').hidden = true;
    sync();
    let postData, postError, errors = 0;
    if (submit) {
      fetchJSON('/api/ai_review/apply', {method:'POST', timeoutMs:10000,
        headers:{'X-Task-ID':op.job_id}, body:JSON.stringify({job_id:op.job_id, operation_id:op.operation_id}),
        signal:token.controller.signal, handleArchiveError:false})
        .then(data => {
          // Older servers return the archive result directly; never infer it from a failed POST.
          postData = !data?.status && Array.isArray(data?.failed) &&
            (!data.job_id || data.job_id === op.job_id) && (!data.operation_id || data.operation_id === op.operation_id)
            ? {job_id:op.job_id,operation_id:op.operation_id,status:'completed',stage:'completed',result:data} : data;
        }).catch(error => {
          if (error.data?.job_id === op.job_id && error.data?.operation_id === op.operation_id &&
              ['running','completed','failed'].includes(error.data?.status)) postData = error.data;
          else postError = error;
        });
    }
    try {
      if (submit) await delay(1000, token.controller.signal);
      while (owned(token)) {
        if (postData) { const done = await finish(token, postData); postData = null; if (done) break; }
        if (!owned(token)) break;
        if (postError?.status >= 400 && postError.status < 500) {
          if (postError.data?.problems || postError.code === 'ARCHIVE_INCOMPLETE') {
            await ui.complete(null, op, () => owned(token), postError);
            if (owned(token)) clear(op);
            break;
          }
          throw postError;
        }
        let data;
        try {
          data = await fetchJSON(`/api/ai_review/apply/status?job_id=${encodeURIComponent(op.job_id)}&operation_id=${encodeURIComponent(op.operation_id)}`,
            {timeoutMs:5000,cache:'no-store',signal:token.controller.signal,handleArchiveError:false});
          errors = 0;
        } catch (error) {
          if (!owned(token)) break;
          if (error.code === 'OPERATION_NOT_FOUND' && token.allowRecovery && !token.recoveryAttempted) {
            token.recoveryAttempted = true;
            data = await recover(token);
            if (await finish(token, data)) break;
            await delay(1000, token.controller.signal, token);
            continue;
          }
          if (error.code === 'OPERATION_NOT_FOUND' || error.status === 409 || ++errors >= 3) throw error;
          document.getElementById('ai-archive-stage').textContent = `状态查询失败：${error.message}。正在重查原操作（${errors}/3）…`;
          await delay(errors * 1000, token.controller.signal, token);
          continue;
        }
        if (await finish(token, data)) break;
        await delay(1000, token.controller.signal, token);
      }
    } catch (error) {
      if (owned(token)) {
        if (op.message && op.message !== op.errors?.at(-1)) op.errors = [...(op.errors || []), op.message];
        op.message = token.terminal
          ? `归档${token.terminal === 'completed' ? '处理已结束' : '未完成'}，界面刷新失败：${error.message}。请重查原操作。`
          : `归档状态尚未核对：${error.message}。请检查目录后再次核对；不会自动重复提交。`;
        op.error = error.message;
        save(op); ui.toast(op.message, 6500);
      }
    } finally {
      if (flight === token) {
        token.controller.abort(); flight = null; ui.busy(false); sync();
      }
    }
  }
  async function start({pipeline, action}) {
    const job = ui.getData()?.job_id, generation = globalThis.TaskSwitch?.generation();
    if (!job || globalThis.TaskSwitch?.blocked()) return;
    if (flight) { if (flight.op.job_id === job) ui.busy(true); return; }
    const old = read(job);
    if (old) return show();
    if (globalThis.AcceptOperation?.blocked(job)) { ui.toast('请先重查接受评级状态，再执行归档'); return; }
    if (!navigator.locks?.request) { ui.toast('当前窗口无法安全协调归档操作，请在支持任务锁的应用窗口重试'); return; }
    let op, created = false;
    try {
      await navigator.locks.request(key(job), () => {
        if (ui.getData()?.job_id !== job || generation !== globalThis.TaskSwitch?.generation()) return;
        op = read(job);
        if (op) return;
        op = {job_id:job,operation_id:crypto.randomUUID(),pipeline,action,
          mode:ui.getData()?.mode,archive_root:ui.getData()?.archive_root || '',
          operation_check_mode:ui.getData()?.operation_check_mode || ui.getData()?.file_check_mode || ui.getData()?.selection_config?.file_check_mode || 'content'};
        save(op); created = true;
      });
    } catch (error) { ui.toast('无法保存归档操作编号：' + error.message); return; }
    if (!op || ui.getData()?.job_id !== job || generation !== globalThis.TaskSwitch?.generation()) {
      if (created && read(job)?.operation_id === op.operation_id) clear(op);
      return;
    }
    return watch(op, created);
  }
  function leave() {
    if (flight) {
      const token = flight; flight = null;
      if (read(token.op.job_id)?.operation_id === token.op.operation_id) {
        token.op.message ||= '上次查看已结束，归档结果尚未确认。收起进度不会取消后台归档。';
        try { save(token.op); } catch {}
      }
      token.controller.abort(); ui.busy(false);
    }
    sync();
  }
  window.addEventListener('pagehide', leave);
  window.addEventListener('storage', event => {
    if (!event.key?.startsWith(prefix) || !ui) return;
    if (flight && read(flight.op.job_id)?.operation_id !== flight.op.operation_id) leave();
    sync();
  });
  function show(allowRecovery = true) {
    const op = read(ui.getData()?.job_id || '');
    if (!op || globalThis.OperationCheck?.busy?.() || globalThis.TaskSwitch?.blocked()) return;
    if (flight?.op.operation_id === op.operation_id) { ui.busy(true); return; }
    if (!allowRecovery && policyContext(op.job_id)?.change_allowed) return;
    return watch(op, false, allowRecovery);
  }
  async function cancel() {
    const token = flight;
    if (!token || !owned(token) || globalThis.TaskSwitch?.blocked() || token.lastStatus !== 'running'
        || token.cancelPending || token.op.cancel_requested) return;
    token.cancelPending = true;
    sync();
    try {
      const data = await fetchJSON('/api/cancel_job', {method:'POST',timeoutMs:10000,
        headers:{'X-Task-ID':token.op.job_id},body:JSON.stringify({job_id:token.op.job_id,operation_id:token.op.operation_id}),
        signal:token.controller.signal,handleArchiveError:false});
      if (!owned(token)) return;
      if (data?.ok !== true || data.job_id !== token.op.job_id || data.operation_id !== token.op.operation_id || data.cancel_requested !== true)
        throw Error('停止请求的任务或操作回执不符');
      token.op.cancel_requested = true;
      token.op.cancel_message = '已请求停止后续；当前照片将安全收尾并保存记录。';
      save(token.op);
    } catch (error) {
      if (owned(token)) {
        token.op.cancel_message = `停止请求状态待确认：${error.message}。正在查询原归档进度。`;
        save(token.op);
      }
    } finally {
      if (flight === token) { token.cancelPending = false; sync(); }
    }
  }
  function recordUndo(job, operationId, result) {
    const failed = result.failed || [], restored = result.restored || [];
    receipts.set(job, {job_id:job,operation_id:operationId,undo:true,
      state:result.unknown ? 'unknown' : result.error || failed.length ? restored.length ? 'partial' : 'failed' : 'completed',
      message:result.error ? `撤销${result.unknown ? '结果尚未确认' : '未完成'}：${result.error}` : `已还原 ${restored.length} 张 · 失败 ${failed.length} 项`,
      errors:failed.map(item => typeof item === 'string' ? item : JSON.stringify(item))});
    if (ui.getData()?.job_id === job) sync();
  }
  function progress(job) {
    const op = read(job);
    if (!op) return null;
    const active = flight?.op.job_id === job ? flight : null;
    const data = active?.snapshot;
    return {mode:op.mode, running:!!active && !active.terminal,
      ...countsFor(data), cancelRequested:!!op.cancel_requested,
      cancelMessage:op.cancel_message, details:active ? document.getElementById('ai-archive-stage').textContent : '',
      cancelPending:!!active?.cancelPending, canStop:data?.status === 'running'};
  }
  function recheck() {
    const job = ui.getData()?.job_id;
    if (globalThis.OperationCheck?.busy?.()) return;
    if (!flight) return show();
    if (flight.op.job_id !== job) return;
    flight.allowRecovery = true;
    flight.explainCheck = true;
    flight.wake?.();
  }
  return {start, show, recheck, cancel, progress, guard, sync, syncActionsRow, leave, recordUndo, policyContext, policyReady, checkPolicy, blocked:job=>!!read(job), state:job=>read(job) ? (flight?.op.job_id === job && flight.lastStatus === 'running' ? 'running' : 'unknown') : receipts.get(job)?.state || '', configure(callbacks) {
    ui = callbacks;
    document.getElementById('btn-ai-archive-check').addEventListener('click', () => {
      void show();
    });
    document.getElementById('btn-ai-archive-stop').addEventListener('click', leave);
    document.getElementById('btn-ai-archive-cancel')?.addEventListener('click', cancel);
  }};
})();
