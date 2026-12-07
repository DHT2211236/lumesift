/* A source check is read-only. It can exclude blocked targets, never authorize a write. */
globalThis.RatingWriteSource = (() => {
  let ui, checked = null, flight = null, outcome = null, choice = null;
  const el = id => ui?.element ? ui.element(id) : document.getElementById(id);
  const path = '/api/ai_review/ratings/source';
  const locatePath = '/api/ai_review/source_location';
  const sourceCodes = ['source_offline', 'source_missing', 'source_inaccessible'];
  const generation = () => globalThis.TaskSwitch?.generation();
  const busy = job => ui.busy() || globalThis.TaskSwitch?.blocked() || globalThis.AcceptOperation?.blocked(job)
    || globalThis.ArchiveOperation?.blocked(job);
  const same = (a, b) => a && b && a.job === b.job && a.generation === b.generation && a.key === b.key;
  function scope(data) {
    return {job:data?.job_id, generation:generation(), key:JSON.stringify([data?.mode,
      ui.targets(data).map(im => [im.photo_id, im.rating_decision.version])])};
  }
  function availability(data) {
    const targets = ui.targets(data), token = scope(data);
    if (!targets.length) return {targets, ready:[], blocked:0, unknown:false};
    if (same(flight, token) || !same(checked, token) || checked.error) {
      return {targets, ready:[], blocked:0, unknown:true, error:same(checked, token) && checked.error};
    }
    const blocks = new Set(checked.result.blocked.map(item => item.photo_id));
    const ready = targets.filter(im => !blocks.has(im.photo_id));
    return {targets, ready, blocked:targets.length - ready.length, unknown:false};
  }
  function issues(items = []) {
    const details = new Map();
    for (const item of items) {
      if (!item.reason) continue;
      const key = item.code || item.reason;
      const record = details.get(key) || {reason:item.reason, count:0};
      record.count++;
      details.set(key, record);
    }
    return [...details.values()].map(item => `${item.count} 张 · ${item.reason}`);
  }
  function paint(data) {
    const row = el('ai-rating-source'), text = el('ai-rating-source-text'), button = el('btn-ai-rating-source-check');
    const details = el('ai-rating-source-details'), resultNode = el('ai-rating-write-result');
    const token = scope(data), state = availability(data);
    const evaluation = same(checked, token) ? checked : null;
    const result = evaluation?.result, checking = same(flight, token);
    const saved = data?.photo_items?.filter(im => im.score_accepted || im.can_write_rating).length || 0;
    const rating = data?.mode === 'rate';
    const origins = result?.sources?.filter(s => sourceCodes.includes(s.code)) || [];
    const locating = same(choice, token) ? choice : null;
    const disconnected = result?.blocked?.filter(item => item.code === 'source_offline').length || 0;
    text.textContent = checking && flight.force ? '正在重查原片…'
      : evaluation?.error ? '暂时无法核对原片，评级已保留。'
      : !rating ? origins.length ? '找不到原片位置，评级已保留。' : ''
      : disconnected && !state.ready.length && disconnected === result?.summary.pending ? `原片未连接，${saved} 张评级已保存。`
      : origins.length && !state.blocked ? '找不到原片位置，评级已保留。'
      : state.blocked ? `${state.ready.length ? `可处理 ${state.ready.length} 张 · ` : ''}${state.blocked} 张暂不能写星${disconnected ? '（含未连接的原片）' : ''}。`
      : '';
    button.hidden = !(checking && flight.force || evaluation?.error || origins.length || rating && state.blocked);
    button.disabled = checking || busy(token.job) || !!locating?.busy;
    row.hidden = !text.textContent && !locating;
    const locate = el('btn-ai-source-locate'), panel = el('ai-source-choice');
    locate.hidden = !ui.active() || !origins.length;
    locate.disabled = checking || busy(token.job) || !!locating?.busy;
    locate.title = origins[0]?.folder || '';
    panel.hidden = !locating;
    const candidate = el('ai-source-candidate');
    candidate.textContent = candidate.title = locating?.folder || '';
    el('ai-source-match').textContent = locating?.message || '';
    // 从「写入／归档」抽屉发起时，选片页的状态行被模态抽屉挡住；同一条消息镜像到抽屉内。
    const mirror = el('op-source-status');
    if (mirror) { mirror.textContent = locating?.message || ''; mirror.hidden = !mirror.textContent; }
    el('btn-ai-source-use').hidden = !locating?.result?.can_use;
    el('btn-ai-source-use').disabled = busy(token.job) || !!locating?.busy;
    el('btn-ai-source-cancel').disabled = !!locating?.busy;
    const sourceHint = origins.length ? '原盘恢复后可重查；文件夹位置变了可重新定位原片。这不是重新定位应用数据目录。' : '';
    details.textContent = [evaluation?.error, ...issues(result?.blocked), ...origins.map(s => `任务原片目录：${s.folder}`), sourceHint]
      .filter(Boolean).join('\n');
    const last = rating && outcome?.job === token.job && outcome?.generation === token.generation ? outcome : null;
    resultNode.textContent = last ? [last.text, ...last.issues].join('\n') : '';
    // R-16：操作信息行在空状态下只为原片核对／写星结果显示（与 archive-operation.js 的 dataset.empty 配合）
    const opRow = el('ai-archive-operation');
    if (opRow?.dataset?.empty === '1') opRow.hidden = !(details.textContent.trim() || resultNode?.textContent?.trim());
    globalThis.ArchiveOperation?.syncActionsRow?.();
  }
  function sync() {
    if (!ui) return;
    const data = ui.data(), token = scope(data);
    if (ui.active() && data && (data.source_location_available || data.mode === 'rate' && ui.targets(data).length) && !busy(token.job)
        && !same(checked, token) && !same(flight, token)) void check(false);
    paint(data);
  }
  async function check(force) {
    const data = ui.data(), token = scope(data);
    if (!ui.active() || !token.job || !(data.source_location_available || data.mode === 'rate' && ui.targets(data).length)
        || busy(token.job) || same(choice, token) && choice.busy) return;
    if (force) choice = null;
    if (same(flight, token)) return flight.promise;
    if (!force && same(checked, token)) return;
    flight = token;
    token.force = force;
    token.promise = (async () => {
      let response;
      try {
        response = await fetchJSON(path, {method:'POST', headers:{'X-Task-ID':token.job},
          body:JSON.stringify({job_id:token.job}), timeoutMs:15000, cache:'no-store'});
        if (!response?.ok || response.job_id !== token.job || !Array.isArray(response.blocked) || !response.summary) {
          throw Error('原片状态回执不完整');
        }
        if (same(token, scope(ui.data()))) checked = {...token, result:response};
      } catch (error) {
        if (same(token, scope(ui.data()))) checked = {...token, error:`未完成原片核对：${error.message}`};
      } finally {
        if (flight === token) flight = null;
        if (same(token, scope(ui.data()))) ui.update();
      }
    })();
    ui.update();
    return token.promise;
  }
  async function locate() {
    const token = scope(ui.data());
    if (!ui.active() || busy(token.job) || same(flight, token) || same(choice, token) && choice?.busy || !same(checked, token)) return;
    const source = checked.result?.sources?.find(s => sourceCodes.includes(s.code))?.folder;
    if (!source) return;
    const requestId = crypto.randomUUID();
    choice = Object.assign(token, {source, busy:true, message:'请选择这批照片所在的文件夹。'});
    ui.update();
    try {
      const native = globalThis.webkit?.messageHandlers?.chooseFolder;
      const picked = await (native ? native.postMessage({purpose:'relink', requestId})
        : fetchJSON('/api/browse_folder', {method:'POST'}));
      if (!ui.active() || choice !== token || !same(token, scope(ui.data()))) return;
      if (picked.cancelled || !picked.folder || picked.purpose && picked.purpose !== 'relink'
          || picked.requestId && picked.requestId !== requestId) { choice = null; return; }
      token.folder = picked.folder;
      token.message = '正在核对原片…';
      ui.update();
      const result = await submitLocation(token);
      if (choice !== token || !same(token, scope(ui.data()))) return;
      token.folder = result.folder;
      token.result = result;
      token.message = [`匹配 ${result.matched} 张`, result.archived ? `已归档 ${result.archived} 张` : '',
        result.missing ? `缺失 ${result.missing} 张` : '', result.conflict ? `不匹配 ${result.conflict} 张` : ''].filter(Boolean).join(' · ');
      if (ui.confirmLocation) {
        token.busy = false;
        if (await ui.confirmLocation(result) && choice === token && same(token, scope(ui.data()))) {
          await useLocation();
        }
        if (choice === token) choice = null;
      }
    } catch (e) { token.message = e.message; }
    finally { token.busy = false; ui.update(); }
  }
  async function submitLocation(token, confirmation) {
    const result = await fetchJSON(locatePath, {method:'POST', headers:{'X-Task-ID':token.job},
      body:JSON.stringify({job_id:token.job, source:token.source, folder:token.folder, confirmation}), timeoutMs:60000, cache:'no-store'});
    if (!result?.ok || result.job_id !== token.job) throw Error(result?.error || '原片位置回执不完整');
    return result;
  }
  async function useLocation() {
    const token = choice;
    if (!token?.result?.can_use || token.busy || busy(token.job) || !same(token, scope(ui.data()))) return;
    token.busy = true;
    token.message = '正在保存原片位置…';
    ui.update();
    try {
      const result = await submitLocation(token, token.result.token);
      if (ui.active() && same(token, scope(ui.data()))) {
        checked = {...token,result};
        choice = null;
        await ui.refresh?.(token.job, () => ui.active() && same(token, scope(ui.data())));
        ui.toast?.(`已使用新位置：${result.folder || token.folder}`);
      }
    } catch (e) {
      token.message = e.message;
      token.result = null;
      if (choice === token && same(token, scope(ui.data()))) checked = null;
    }
    finally { token.busy = false; ui.update(); }
  }
  function record(result, text) {
    const data = ui.data();
    outcome = {job:data?.job_id, generation:generation(), text,
      issues:issues([...(result.blocked || []), ...(result.failed || []).filter(item => !result.blocked?.some(block => block.photo_id === item.photo_id))])};
    if (result.blocked?.length || result.summary?.failed) {
      checked = null;
    }
    sync();
  }
  async function recheck() {
    const token = scope(ui.data());
    await check(true);
    if (same(token, scope(ui.data())) && same(token, checked) && checked.result?.sources?.every(source => source.code === 'available')) {
      ui.toast?.('原片目录已恢复访问。只更新了可用性，没有操作文件。');
    }
  }
  return {sync, availability, prepare:()=>check(false), locate, recheck, record,
    snapshot:data => same(checked, scope(data)) ? checked.result : null,
    locating:()=>!!choice?.busy && same(choice, scope(ui.data())),
    unavailable: data => same(checked, scope(data)) && checked.result?.sources?.length > 0
      && checked.result.sources.every(source => sourceCodes.includes(source.code)), configure(callbacks) {
    ui = callbacks;
    el('btn-ai-rating-source-check').addEventListener('click', () => void check(true));
    el('btn-ai-source-locate').addEventListener('click', () => locate());
    el('btn-ai-source-use').addEventListener('click', () => useLocation());
    el('btn-ai-source-cancel').addEventListener('click', () => { choice = null; ui.update(); });
  }};
})();
