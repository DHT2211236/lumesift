/* The home control is a new-task default; only the review control writes a task. */
globalThis.OperationCheck = (() => {
  let ui, flight = null, checkedOperation = '';
  const element = id => ui?.element ? ui.element(id) : document.getElementById(id);
  const control = () => element('file-check-mode');
  const taskControl = () => element('operation-file-check-mode');
  const modeOf = data => data?.operation_check_mode || data?.file_check_mode || data?.selection_config?.file_check_mode || 'content';
  const blocked = job => !!flight || !!ui?.busy?.() || !!globalThis.OperationMenu?.blocked() || !!globalThis.TaskSwitch?.blocked()
    || (!!globalThis.ArchiveOperation?.blocked(job) && !globalThis.ArchiveOperation?.policyContext?.(job)?.change_allowed)
    || !!globalThis.AcceptOperation?.blocked(job);
  function sync() {
    if (!ui || !control()) return;
    const data = ui.getData(), job = data?.job_id || '';
    const pending = !!globalThis.ArchiveOperation?.blocked(job);
    const policy = globalThis.ArchiveOperation?.policyContext?.(job);
    const checkKey = `${job}:${globalThis.TaskSwitch?.generation()}`;
    if (pending && !ui.busy?.() && !policy && !globalThis.TaskSwitch?.blocked()
        && globalThis.ArchiveOperation?.policyReady?.(job) && checkedOperation !== checkKey) {
      checkedOperation = checkKey;
      void globalThis.ArchiveOperation?.checkPolicy?.(job);
    }
    if (!pending) checkedOperation = '';
    if (taskControl()) {
      taskControl().value = job ? modeOf(data) : control().value;
      taskControl().disabled = !job || blocked(job);
    }
    const taskStatus = element('operation-file-check-status');
    if (taskStatus) taskStatus.textContent = flight ? '正在保存…'
      : pending ? policy?.change_allowed ? '已停止，可更换检查方式。' : '请先核对原操作是否已停止。'
      : job && blocked(job) ? '当前操作结束后可更换检查方式。'
      : modeOf(data) === 'mixed' ? '各部分继续使用原检查方式；选择新方式将应用到全部部分。' : '';
  }
  function retryPolicy() {
    const job = ui?.getData()?.job_id || '';
    if (globalThis.ArchiveOperation?.policyReady?.(job)) { checkedOperation = ''; sync(); }
  }
  async function changeTask(mode) {
    const data = ui.getData(), job = data?.job_id;
    if (!job || blocked(job) || (mode !== 'filename' && mode !== 'content')) { sync(); return; }
    const policy = globalThis.ArchiveOperation?.policyContext?.(job);
    const operationId = policy?.change_allowed ? policy.operation_id : null;
    const token = {job, generation:globalThis.TaskSwitch?.generation()};
    const current = () => ui.getData()?.job_id === job && token.generation === globalThis.TaskSwitch?.generation()
      && (!operationId || globalThis.ArchiveOperation?.policyContext?.(job)?.operation_id === operationId);
    flight = token;
    sync();
    globalThis.OperationMenu?.sync();
    try {
      const result = await fetchJSON('/api/ai_review/operation_check_mode', {method:'POST',
        headers:{'X-Task-ID':job}, body:JSON.stringify({job_id:job,operation_check_mode:mode,
          ...(operationId ? {operation_id:operationId} : {})})});
      if (!current()) return;
      if (result?.job_id !== job || result.operation_check_mode !== mode) throw Error('检查方式保存回执不完整');
      ui.getData().operation_check_mode = mode;
      control().value = mode;
      ui.save();
    } catch (error) {
      if (current()) ui.toast('检查方式未更改：' + error.message);
    } finally {
      if (flight === token) flight = null;
      sync();
      globalThis.OperationMenu?.sync();
    }
  }
  return {sync, changeTask, modeOf, busy:()=>!!flight, configure(callbacks) {
    ui = callbacks;
    // The home control is saved by preferences.js like the other new-task defaults.
    taskControl()?.addEventListener('change', event => void changeTask(event.target.value));
    taskControl()?.addEventListener('focus', retryPolicy);
    // Disabled selects cannot receive focus; returning to the app permits one GET retry.
    globalThis.addEventListener?.('focus', retryPolicy);
    sync();
  }};
})();
