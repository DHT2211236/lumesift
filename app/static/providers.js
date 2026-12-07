/* Settings API supplier management. The API never returns a saved key. */
(() => {
  const panel = document.getElementById('provider-manager');
  if (!panel) return;
  const get = id => panel.querySelector(`#${id}`) || document.getElementById(id);
  const legacyModel = document.getElementById('llm-model-select');
  let rows = [], requestVersion = 0;
  const $ = (selector, root = panel) => root.querySelector(selector);

  async function api(path, method = 'GET', data) {
    const options = {method};
    if (data !== undefined) {
      options.headers = {'Content-Type':'application/json'};
      options.body = JSON.stringify(data);
    }
    const response = await fetch(path, options);
    const value = await response.json();
    if (!response.ok) throw new Error(value.error || '操作失败');
    return value;
  }

  const rowPath = row => '/api/providers/' + encodeURIComponent(row.id);
  function setRows(next) {
    ++requestVersion;
    if (JSON.stringify(rows) === JSON.stringify(next) && $('.pv, .empty')) {
      get('provider-summary').hidden = true;
      return;
    }
    rows = next;
    render();
  }
  async function refresh() {
    const version = ++requestVersion;
    try {
      const result = await api('/api/providers');
      if (version === requestVersion) setRows(result.connections);
      return result;
    } catch (error) {
      if (version === requestVersion) {
        const status = get('provider-summary');
        status.textContent = '读取失败：' + error.message;
        status.hidden = false;
      }
      return null;
    }
  }
  async function mutate(row, method, data) {
    // Re-read the authoritative list after a write, including concurrent edits.
    ++requestVersion;
    await api(row ? rowPath(row) : '/api/providers', method, data);
    await refresh();
  }
  function modelOption(model, select) {
    const item = document.createElement('option');
    item.value = item.textContent = model;
    select.append(item);
  }

  function render() {
    const parent = get('provider-cards');
    const focus = parent.contains(document.activeElement) ? document.activeElement : null;
    for (const existing of parent.querySelectorAll(':scope > .pv, :scope > .empty')) existing.remove();
    if (!rows.length) parent.insertAdjacentHTML('beforeend', '<div class="empty"><h2>还没有供应商</h2><p>深度模式需要至少一个可用的视觉模型接口。</p></div>');
    for (const row of rows) {
      const card = document.createElement('div');
      card.className = 'pv';
      card.setAttribute('data-ui', 'provider-row');
      card.innerHTML = '<div><div class="row"><span class="n"></span><span class="pill"><span class="d"></span><span data-status></span></span></div><div class="m"></div>' +
        '<div class="row" style="margin-top:6px"><label class="check" data-tip="直接更新调度配置；已发出的请求不会因此立即失效"><input type="checkbox" data-ui-change="prov-enable" aria-label="启用并参与任务分配">启用并参与任务分配</label>' +
        '<label class="small muted" style="display:inline-flex;gap:6px;align-items:center">模型<select class="input" style="height:28px" data-ui-change="prov-model" data-tip="直接更新已保存配置；进行中的请求不受影响"></select></label></div></div>' +
        '<div class="row"><button type="button" class="btn sm" data-ui-act="prov-edit" data-tip="编辑现有配置；密钥留空则保留原密钥">编辑</button><details class="menu"><summary class="btn sm" data-tip="复制、测试、重试、删除">更多</summary><div class="pop down">' +
        '<button type="button" data-ui-act="prov-copy" data-tip="新建一份待填写的配置；不复制密钥，默认不启用">复制配置</button><button type="button" data-ui-act="prov-test" data-tip="获取模型列表检查连接；不等于图片探测">测试连接</button><button type="button" data-ui-act="prov-retry" data-tip="安排下一次待办探测">重试接口</button><div class="sep"></div><button type="button" data-ui-act="prov-del" style="color:var(--danger)" data-tip="删除需确认；历史结果保留">删除</button></div></details></div>';
      $('.n', card).textContent = row.name;
      $('.m', card).textContent = row.base_url;
      const verified = (row.models || []).some(model => model.id === row.model && model.image_verified);
      const status = row.blocked ? '失败' : !row.configured ? '未验证' : !row.enabled ? '未启用' :
        row.active ? '正在处理' : row.cooldown_seconds > 0 ? '等待限流恢复' :
        row.probing || row.recovering ? '正在检查接口恢复' : row.error ? '后台重试中' : verified ? '可用' : '未验证';
      $('[data-status]', card).textContent = status;
      $('.pill', card).classList.add(status === '可用' ? 'ok' : status === '失败' ? 'danger' : 'warn');
      $('.pill', card).title = row.error || row.quota_warning || status;
      if (row.error || row.quota_warning) {
        const issue = document.createElement('p');
        issue.className = 'note';
        issue.textContent = [row.error, row.quota_warning].filter(Boolean).join(' · ');
        card.firstElementChild.append(issue);
      }
      const enabled = $('input', card);
      const model = $('select', card);
      enabled.checked = row.enabled;
      model.setAttribute('aria-label', row.name + '：工作模型');
      const models = new Set([row.model, ...(row.models || []).filter(item => item.vision !== 'unsupported').map(item => item.id)]);
      for (const name of models) if (name) modelOption(name, model);
      model.value = row.model;
      for (const target of card.querySelectorAll('[data-ui-act],[data-ui-change]')) target.dataset.uiArg = row.id;
      enabled.onchange = async () => {
        const value = enabled.checked;
        enabled.disabled = true;
        try {
          await mutate(row, 'PATCH', {enabled:value});
          toast('「' + row.name + '」已' + (value ? '启用' : '停用') + '。已发出的请求不受影响。');
        } catch (error) {
          enabled.checked = row.enabled;
          toast(error.message);
        } finally { enabled.disabled = false; }
      };
      model.onchange = async () => {
        model.disabled = true;
        try {
          await mutate(row, 'PATCH', {model:model.value});
          toast('模型已更新，只影响之后的请求。');
        } catch (error) {
          model.value = row.model;
          toast(error.message);
        } finally { model.disabled = false; }
      };
      const events = {
        'prov-edit': () => edit(row),
        'prov-copy': async () => {
          await mutate(row, 'PATCH', {action:'copy'});
          toast('已复制配置，密钥未复制，默认未启用。');
        },
        'prov-test': async () => {
          toast('正在获取「' + row.name + '」的模型列表…');
          const result = await api('/api/llm_discover', 'POST', {
            provider:'auto', connection_id:row.id, base_url:row.base_url, model:row.model
          });
          toast(result.models.length ? '连接正常，已获取 ' + result.models.length + ' 个模型。这不等于图片探测。' :
            '接口未返回模型列表。可手动填写模型 ID。');
        },
        'prov-retry': async () => {
          await mutate(row, 'PATCH', {action:'retry'});
          toast('已安排下一次待办探测。');
        },
        'prov-del': async () => {
          if (await confirmDialog('删除「' + row.name + '」？', '历史结果保留，已发出的请求正常收尾。', {ok:'删除', danger:true})) {
            await mutate(row, 'DELETE');
          }
        }
      };
      for (const [marker, handler] of Object.entries(events)) {
        $('[data-ui-act="' + marker + '"]', card).onclick = async event => {
          const trigger = event.currentTarget;
          const menu = trigger.closest('details');
          if (menu) {
            menu.open = false;
            $('summary', menu).focus();
          }
          trigger.disabled = true;
          try { await handler(); }
          catch (error) { toast(error.message); }
          finally { trigger.disabled = false; }
        };
      }
      parent.append(card);
      if (focus?.dataset.uiArg === row.id) {
        const marker = focus.dataset.uiAct || focus.dataset.uiChange;
        if (marker) $('[data-ui-act="' + marker + '"], [data-ui-change="' + marker + '"]', card)?.focus({preventScroll:true});
      }
    }
    const active = rows.filter(row => row.enabled && row.configured && row.model);
    get('provider-summary').hidden = true;
    arkKeyConfigured = active.length > 0;
    const legacy = legacyModel;
    if (legacy) {
      legacy.replaceChildren();
      modelOption(active[0]?.model || '请勾选供应商', legacy);
      if (!active.length) legacy.options[0].value = '';
    }
    syncHomeProviderWarning();
  }

  function showHelp(privacy) {
    const content = document.createDocumentFragment();
    const template = document.createElement('template');
    template.innerHTML = privacy
      ? '<p>多个已启用的供应商会并发承接待办请求。共用额度的供应商填写相同的「共享额度分组」，按较小的限制执行。</p><p>深度模式会把压缩后的照片预览（默认 512 px）发送到你填写的地址，不发送原片。密钥只存在本机。</p>'
      : '<ol style="margin:0;padding-left:20px;display:grid;gap:6px"><li>在服务商控制台创建 API 密钥。</li><li>点「添加供应商」，填写名称、接口网址和密钥。</li><li>点「获取模型列表」，选一个支持图片输入的模型；目录没有时手动填写模型 ID。</li><li>点「测试图片支持」，成功后保存并启用。</li></ol>';
    content.append(template.content);
    return openGlobalDialog(privacy ? '并发、状态与隐私' : '配置教程', content, {ok:'知道了'});
  }

  function edit(row) {
    const dialog = get('dlg');
    if (dialog.open) return;
    const form = document.createElement('form');
    form.id = 'provider-form';
    form.noValidate = true;
    form.className = 'dlg-b';
    form.innerHTML = '<details class="disc"><summary class="small" id="provider-filling-help" data-tip="展开填写说明">如何填写 API？</summary><p class="note" style="margin-top:4px">填写服务商提供的接口网址（通常以 /v1 结尾）和密钥，然后获取模型列表，选一个支持图片输入的模型。请求会发送到你填写的地址，先确认服务商可信。</p></details>' +
      '<div class="field"><label for="provider-name">供应商名称</label><input class="input" id="provider-name" data-ui-change="pe" data-ui-arg="name" placeholder="例如：我的视觉接口" maxlength="120" data-autofocus aria-describedby="provider-name-error"><span class="errtext" id="provider-name-error" hidden></span></div>' +
      '<div class="field"><label for="provider-url">接口网址</label><input class="input" id="provider-url" data-ui-change="pe" data-ui-arg="url" placeholder="填写服务商提供的 API 地址" inputmode="url" aria-describedby="provider-url-error"><span class="errtext" id="provider-url-error" hidden></span></div>' +
      '<div class="field"><label for="provider-key">API 密钥</label><div class="row"><input class="input" style="flex:1" id="provider-key" type="password" data-ui-change="pe" data-ui-arg="key" autocomplete="off" aria-describedby="provider-key-error"><button type="button" class="btn sm" data-ui-act="pe-showkey" data-tip="显示或隐藏密钥">显示</button></div><span class="errtext" id="provider-key-error" hidden></span></div>' +
      '<div class="field"><span class="label">工作模型</span><div class="row"><button type="button" class="btn sm" id="provider-discover" data-ui-act="pe-discover" data-tip="联网获取模型目录；列出来不代表支持照片">获取模型列表</button><span class="note" id="provider-current-model"></span></div>' +
      '<input class="input" type="search" id="provider-search" placeholder="搜索模型" aria-label="搜索模型" data-ui-change="pe" data-ui-arg="q" data-tip="只筛选列表" hidden><div class="modellist" id="provider-model" role="radiogroup" aria-label="工作模型" hidden></div>' +
      '<div class="row"><input class="input" style="flex:1" id="provider-manual" placeholder="目录没列出时，手动填写模型 ID" aria-label="手动填写模型 ID" maxlength="250" data-ui-change="pe" data-ui-arg="manual"><button type="button" class="btn sm" id="provider-probe" data-ui-act="pe-probe" data-tip="发送内置色块测试图，可能计费；成功只代表这次请求可用">测试图片支持</button></div><p role="status" id="provider-message" hidden></p><p class="small" style="color:var(--ok)" role="status" id="provider-verified" hidden>图片输入可用。这只说明本次测试请求成功，不保证评级效果。</p></div>' +
      '<details class="disc"><summary data-tip="调度和请求设置">供应商高级设置</summary><div class="grid2" style="margin-top:8px">' +
      '<label class="field"><span class="small">并发上限（0 为自动）</span><input id="provider-concurrency" class="input" type="number" min="0" max="32" data-ui-change="pe" data-ui-arg="conc"></label>' +
      '<label class="field"><span class="small">每分钟请求（0 为自动）</span><input id="provider-rpm" class="input" type="number" min="0" max="1000000" data-ui-change="pe" data-ui-arg="rpm"></label>' +
      '<label class="field"><span class="small">每分钟 Token（0 为自动）</span><input id="provider-tpm" class="input" type="number" min="0" max="1000000000" data-ui-change="pe" data-ui-arg="tpm"></label>' +
      '<label class="field"><span class="small">共享额度分组</span><input id="provider-quota" class="input" placeholder="同组按较小限制执行" maxlength="120" data-ui-change="pe" data-ui-arg="group"></label>' +
      '<label class="field"><span class="small">思考强度</span><select id="provider-effort" class="input" data-ui-change="pe" data-ui-arg="think"><option value="auto">自动</option><option value="off">关闭</option><option value="low">低</option><option value="medium">中</option><option value="high">高</option></select></label></div><p class="note">是否生效取决于接口和模型。</p></details>' +
      '<label class="check" data-tip="保存后生效"><input type="checkbox" id="provider-enabled" data-ui-change="pe-bool" data-ui-arg="enabled">启用并参与任务分配</label>';

    const field = suffix => $('#provider-' + suffix, form);
    const value = suffix => field(suffix).value.trim();
    let selected = row?.model || '', catalog = row?.models || [], generation = 0;
    let discoveryTimer, saving = false, discovering = false, probing = false, showCatalog = false;
    for (const [key, initial] of Object.entries({name:row?.name || '', url:row?.base_url || '', concurrency:row?.concurrency || 0,
      rpm:row?.rpm || 0, tpm:row?.tpm || 0, quota:row?.quota_group || '', effort:row?.reasoning_effort || 'auto'})) {
      field(key).value = initial;
    }
    field('enabled').checked = row?.enabled ?? true;
    field('key').placeholder = row?.configured ? '留空则保留原密钥' : '填写服务商提供的 API 密钥';

    function renderModels() {
      field('current-model').textContent = '当前：' + (value('manual') || selected || '未选择');
      const modelList = field('model');
      field('search').hidden = modelList.hidden = !showCatalog;
      modelList.replaceChildren();
      const query = value('search').toLowerCase();
      for (const item of catalog.filter(item => item.id.toLowerCase().includes(query))) {
        const label = document.createElement('label');
        const radio = document.createElement('input');
        radio.type = 'radio';
        radio.name = 'pm';
        radio.value = item.id;
        radio.dataset.uiChange = 'pe-model';
        radio.checked = selected === item.id;
        radio.disabled = item.vision === 'unsupported';
        radio.onchange = () => {
          selected = item.id;
          field('manual').value = '';
          field('current-model').textContent = '当前：' + selected;
        };
        label.append(radio, item.id);
        modelList.append(label);
      }
      if (showCatalog && !modelList.children.length) {
        modelList.innerHTML = '<p class="note" style="padding:8px">没有匹配的模型，可以手动填写模型 ID。</p>';
      }
    }
    function errorAt(name, message) {
      const error = field(name + '-error');
      error.textContent = message;
      error.hidden = !message;
      field(name).classList.toggle('err', !!message);
      field(name).setAttribute('aria-invalid', String(!!message));
    }
    function status(message, kind = 'note') {
      field('message').textContent = message;
      field('message').hidden = !message;
      field('message').className = kind;
      field('verified').hidden = true;
    }
    function validUrl() {
      try {
        const url = new URL(value('url'));
        return ['http:', 'https:'].includes(url.protocol) && url.hostname && !url.username && !url.password && !url.search && !url.hash;
      } catch { return false; }
    }
    const hasKey = () => value('key') || row?.configured;
    const draft = () => ({provider:'auto', connection_id:row?.id, base_url:value('url'), key:value('key'), model:value('manual') || selected});

    async function discover(automatic = false) {
      if (discovering || probing || saving) return;
      if (!validUrl()) {
        if (!automatic) errorAt('url', value('url') ? '请填写有效的 HTTP 或 HTTPS 接口网址。' : '先填写接口网址。');
        return;
      }
      if (!hasKey()) {
        if (!automatic) errorAt('key', '请填写 API 密钥。');
        return;
      }
      clearTimeout(discoveryTimer);
      discovering = true;
      const version = generation;
      const button = field('discover');
      button.textContent = '正在获取…';
      button.disabled = true;
      status('');
      try {
        const result = await api('/api/llm_discover', 'POST', draft());
        if (version !== generation || !dialog.open) return;
        catalog = result.models || [];
        selected = selected || result.model || catalog.find(item => item.vision !== 'unsupported')?.id || '';
        showCatalog = catalog.length > 0;
        if (!showCatalog) status('接口未返回模型列表，请手动填写模型 ID。');
        renderModels();
      } catch (error) {
        if (version === generation && dialog.open) status('获取失败：' + error.message, 'errtext');
      } finally {
        discovering = false;
        button.textContent = '获取模型列表';
        button.disabled = false;
        if (version !== generation && dialog.open && form.isConnected) scheduleDiscovery();
      }
    }

    function scheduleDiscovery() {
      clearTimeout(discoveryTimer);
      discoveryTimer = setTimeout(() => { if (form.isConnected && dialog.open) void discover(true); }, 700);
    }
    const result = openGlobalDialog(row ? '编辑供应商' : '添加供应商', form, {actions:[
      {label:'取消', className:'btn', marker:'dlg-close', tip:'不保存未提交的编辑'},
      {label:'保存供应商', className:'btn primary', marker:'pe-save'}
    ]});
    form.parentElement.replaceWith(form);
    field('name').focus();
    const save = $('[data-ui-act="pe-save"]', dialog);
    save.id = 'provider-save';
    save.type = 'submit';
    save.setAttribute('form', form.id);
    $('[data-ui-act="pe-showkey"]', form).onclick = event => {
      const key = field('key');
      key.type = key.type === 'password' ? 'text' : 'password';
      event.currentTarget.textContent = key.type === 'password' ? '显示' : '隐藏';
    };
    field('name').oninput = () => errorAt('name', '');
    for (const name of ['url', 'key']) field(name).oninput = () => {
      ++generation;
      errorAt(name, '');
      status('');
      scheduleDiscovery();
    };
    field('search').oninput = renderModels;
    field('manual').oninput = () => { field('current-model').textContent = '当前：' + (value('manual') || selected || '未选择'); };
    field('discover').onclick = () => discover();
    field('probe').onclick = async () => {
      if (probing || saving) return;
      const data = draft();
      if (!validUrl() || !data.model) { status('测试失败：先填写接口网址和模型。', 'errtext'); return; }
      if (!hasKey()) { errorAt('key', '请填写 API 密钥。'); return; }
      const version = generation;
      const button = field('probe');
      probing = true;
      button.disabled = true;
      button.textContent = '测试中…';
      status('');
      try {
        await api('/api/llm_probe', 'POST', data);
        if (version === generation && dialog.open) field('verified').hidden = false;
      } catch (error) {
        if (version === generation && dialog.open) status('测试失败：' + error.message, 'errtext');
      } finally {
        probing = false;
        button.disabled = false;
        button.textContent = '测试图片支持';
      }
    };
    form.onsubmit = async event => {
      event.preventDefault();
      if (saving) return;
      const name = value('name');
      errorAt('name', name ? '' : '填写一个便于识别的名称。');
      const goodUrl = validUrl();
      errorAt('url', goodUrl ? '' : '接口网址需要以 https:// 开头。');
      if (!name || !goodUrl) { field(name ? 'url' : 'name').focus(); return; }
      if (!hasKey()) { errorAt('key', '请填写 API 密钥。'); field('key').focus(); return; }
      const data = draft();
      if (!data.model) { status('请选择模型或手动填写模型 ID。', 'errtext'); field('manual').focus(); return; }
      if (!form.reportValidity()) return;
      Object.assign(data, {id:row?.id, name, enabled:field('enabled').checked,
        quota_group:value('quota'), reasoning_effort:value('effort')});
      for (const limit of ['concurrency', 'rpm', 'tpm']) data[limit] = Number(value(limit));
      clearTimeout(discoveryTimer);
      saving = true;
      save.disabled = true;
      status('正在验证并保存…');
      try {
        await mutate(null, 'POST', data);
        if (dialog.open && form.isConnected) dialog.close();
        toast('已保存「' + name + '」。');
      } catch (error) {
        if (dialog.open && form.isConnected) status('保存失败：' + error.message, 'errtext');
      } finally { saving = false; save.disabled = false; }
    };

    renderModels();
    void result.then(() => {
      ++generation;
      clearTimeout(discoveryTimer);
      field('key').value = '';
      field('key').type = 'password';
    });
  }

  get('provider-add').onclick = () => edit();
  get('provider-help').onclick = () => showHelp(false);
  get('provider-privacy').onclick = () => showHelp(true);
  get('tycoon-key-btn')?.addEventListener('click', () => edit(rows.find(row => row.enabled)));
  refreshArkKeyStatus = refresh;
  window.refreshProviders = refresh;
  void refresh();
  setInterval(() => {
    if (!document.hidden && panel.getClientRects().length && !get('dlg').open &&
      !(get('provider-cards').contains(document.activeElement)) && !$('.menu[open]')) void refresh();
  }, 2500);
})();
