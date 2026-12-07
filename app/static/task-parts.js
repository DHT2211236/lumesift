/* Virtual task folders share assets; child results and decisions remain independent. */
window.TaskParts = (() => {
  let plan = null, confirmed = false, project = '', folder = '', selected = 1, jobs = [], generation = 0;
  let preparing = null, signature = '', dialogPending = null, painting = false, activeJob = '';
  let projects = {}, merging = false;
  let cancelDialog = null;
  const coverSources = new Map();
  const cards = new Map();
  const coverQueue = new Set();
  let coverLoads = 0, scanning = 0;
  function pumpCovers() {
    for(const img of coverQueue)if(!cards.has(img._coverKey))coverQueue.delete(img);
    if(scanning)return;
    for(const img of coverQueue){
      if(coverLoads>=2)break;
      coverQueue.delete(img);coverLoads++;img._coverLoading=true;
      const finish=failed=>{
        img.onload=img.onerror=null;img._coverLoading=false;img._coverLoaded=true;
        if(failed)img.remove();
        coverLoads--;pumpCovers();
      };
      img.onload=()=>finish(false);img.onerror=()=>finish(true);img.src=img._previewUrl;
    }
  }
  const box = document.getElementById('task-parts'), carousel = document.getElementById('parts-carousel');
  const track = document.getElementById('parts-track'), sizeControl = document.getElementById('task-part-size');
  const el = id => $(id);
  function scope(path = el('folder-input').value.trim()) {
    const types = collectFileTypes();
    return {folder:path, file_types:types, prefer_preview:el('opt-prefer-preview').checked && types.includes('raw'), recursive:el('opt-recursive').checked,
      selection_config:{file_check_mode:el('file-check-mode')?.value || 'filename'}};
  }
  function children() { return jobs.filter(j=>j.project_id === project).sort((a,b)=>a.part_index-b.part_index); }
  function records() { return project ? children().map(j=>({index:j.part_index,count:j.photo_count,previews:j.previews,job:j})) : plan?.parts || []; }
  function countText(row) { return `${row.count} ${row.job?.preparation_pending || (!row.job && plan?.preparation_pending) ? '个候选文件组' : '张照片'}`; }
  function label(job) {
    if (!job) return '待开始';
    if (taskIsComplete(job)) return taskCompletionLabel(job);
    if (job.status.startsWith('done')) return taskNeedsReview(job) ? TASK_PHASE[taskPhase(job)][0] : '正在核对结果';
    return ({queued:'排队中', 'part-paused':'已暂停', cancelled:'已取消', interrupted:'待继续', error:'需要检查', paused:'等待处理'})[job.status] || job.label || '处理中';
  }
  function paint() {
    painting = false;
    const rows = records(), width = matchMedia('(max-width:600px)').matches ? 192 : 212;
    const start = Math.max(0,Math.floor(carousel.scrollLeft/width)-2);
    const end = Math.min(rows.length,start+Math.ceil((carousel.clientWidth || 600)/width)+5);
    const visible = [];
    const spacer = (key,n)=>{if(n>0){let node=cards.get(key);if(!node){node=document.createElement('div');node.className='part-spacer';cards.set(key,node);}node.style.width=`${Math.max(0,n*width-12)}px`;visible.push(node);}};
    spacer('before',start);
    for (const row of rows.slice(start,end)) {
      const key=row.job?.job_id || `${plan?.plan_id}:${row.index}`;
      let card=cards.get(key);
      if(!card){
      card=document.createElement('button');card.type='button';card.className='part-card';
      let icon=document.createElement('span');icon.className='part-icon';icon.setAttribute('aria-hidden','true');
      icon.innerHTML='<svg width="32" height="26" viewBox="0 0 32 26" fill="none"><path d="M2 7V4a2 2 0 012-2h8l3 4h13a2 2 0 012 2v14a2 2 0 01-2 2H4a2 2 0 01-2-2V7Z" fill="currentColor" opacity=".22"/><path d="M2 8h28v14a2 2 0 01-2 2H4a2 2 0 01-2-2V8Z" stroke="currentColor" stroke-width="1.4"/></svg>';
      const now=Date.now();
      let cover=coverSources.get(key);
      if(!cover || now-cover.at>45*60*1000){cover={at:now,items:row.previews || []};coverSources.delete(key);coverSources.set(key,cover);}
      if(coverSources.size>32)coverSources.delete(coverSources.keys().next().value);
      // Keep bounded cover nodes across status polls so RAW preview requests can finish.
      if(cover.node)icon=cover.node;
      else{
        icon.classList.add('part-cover');
        for(const [i,preview] of cover.items.entries()){
          const img=document.createElement('img');img.alt='';img.title=preview.name;img.decoding='async';
          img.className=`part-cover-photo part-cover-photo-${i}`;img._previewUrl=preview.url;img._coverKey=key;
          icon.append(img);
        }
        cover.node=icon;
      }
      const name=document.createElement('strong');name.textContent=`第 ${String(row.index).padStart(2,'0')} 部分`;
      const count=document.createElement('small');count.textContent=countText(row);
      const state=document.createElement('small');state.textContent=label(row.job);state.title=row.job?.label || state.textContent;
      const progress=document.createElement('progress');progress.max=100;
      progress.setAttribute('aria-label',`第 ${row.index} 部分分析进度`);
      card.append(icon,name,count,state,progress);
      card._parts={name,count,state,progress};
      card.addEventListener('click',async()=>{
        const row=card._row; selected=row.index; paint();
        if(row.job){try{await enterTask(row.job.job_id,{throwOnError:true});}catch(e){toast(e.message);}}
        else openWorkspaceReady({index:row.index,countLabel:countText(row)},folder);
      });
      cards.set(key,card);
      }
      card._row=row;card.dataset.part=row.index;
      for(const img of card.children[0].children)if(img._previewUrl && !img._coverLoading && !img._coverLoaded)coverQueue.add(img);
      card.classList.toggle('is-complete',!!row.job && taskIsComplete(row.job));
      card.setAttribute('aria-current',String(selected===row.index));
      const {count,state,progress}=card._parts;
      const countValue=countText(row),stateText=label(row.job);
      if(count.textContent!==countValue)count.textContent=countValue;
      if(state.textContent!==stateText)state.textContent=stateText;
      state.title=stateText;
      const j=row.job,p=j?.display_progress;
      const value=j ? j.status.startsWith('done')?100:Math.min(99,100*(p?(p.total?p.done/p.total:0):j.ai_total?j.ai_done/j.ai_total:j.total?j.done/j.total:0)) : 0;
      if(progress.value!==value)progress.value=value;
      visible.push(card);
    }
    spacer('after',rows.length-end);
    // Reconcile the visible window without detaching cards on every scroll/poll.
    const keep=new Set(visible);
    for(const [key,node] of cards)if(!keep.has(node)){node.remove();cards.delete(key);}
    let cursor=track.firstElementChild;
    for(const node of visible){if(node===cursor)cursor=cursor.nextElementSibling;else track.insertBefore(node,cursor);}
    pumpCovers();
    const pending=rows.some(row=>row.job?.preparation_pending || (!row.job && plan?.preparation_pending));
    el('parts-summary').textContent=`${rows.length} 个任务文件夹 · ${rows.reduce((n,r)=>n+r.count,0)} ${pending?'组／张（配对后更新）':'张'}`;
    const merge = projects[project];
    el('parts-merge').hidden = !project;
    el('parts-merge').disabled = merging || !merge?.ready;
    el('parts-merge').textContent = merging ? '正在加载结果…' : merge?.merged ? '查看合并任务' : '合并任务';
    el('parts-complete').hidden = !project;
    const written = taskCollectionComplete(children()) && children().every(j=>j.mode==='rate');
    el('parts-complete').textContent = written ? '任务结果已处理' : merge ? `${merge.ready?'全部分析完成':'正在核对结果'} · ${merge.completed}/${merge.total}${merge.summary?.skipped_count?` · 已跳过 ${merge.summary.skipped_count} 个无法读取的文件`:''}` : '正在核对任务结果…';
    el('parts-merge').title = merge?.ready ? '汇总所有部分的已有结果；接受评级、写星与归档同步到原任务' : '所有部分的分析结果完整保存后即可合并，无需先人工选片或写星';
    el('parts-problems').hidden = !project || !merge?.problems?.length;
    el('parts-problems').textContent = merge?.problems?.join('；') || '';
    const problemPart=merge?.problem_parts?.[0];
    el('parts-check').hidden=!project || !problemPart;
    el('parts-check').textContent=problemPart?`查看第 ${problemPart} 部分`:'';
    el('parts-check').dataset.part=problemPart || '';
    el('parts-adjust').hidden=!!project;
    el('parts-pause').hidden=!project || !children().some(j=>j.worker_active || j.status==='queued' || j.part_hold);
    const held=children().some(j=>j.part_hold);
    el('parts-pause').textContent=held?'继续全部':'暂停全部';
    el('parts-hint').textContent=project?'点击文件夹查看或切换；返回后任务继续在后台处理。':'左右滑动浏览，点击部分进入。直接开始时进入第一部分。';
    if(typeof startInFlight==='undefined' || !startInFlight)el('start-btn').textContent=project?(merge?.merged?'进入合并任务':'进入所选任务'):'开始选片';
    sizeControl.disabled=!!project;
  }
  function render(){
    document.body.dataset.homeProject=String(!!project);
    sizeControl.disabled = !!project;
    updateWorkspaceSummary();
    if (!project) {
      box.hidden = true;
      if (typeof startInFlight === 'undefined' || !startInFlight) el('start-btn').textContent = '开始选片';
      renderHomeParts();
      return;
    }
    el('home-parts-preview').hidden = true;
    box.hidden=false;el('snap-samples').style.display='none';el('snap-preview-status').textContent='';paint();
    el('snap-count').textContent=records().reduce((n,r)=>n+r.count,0).toLocaleString();el('snap-cap').textContent=(project?children().some(j=>j.preparation_pending):plan?.preparation_pending)?'组／张 · 配对后更新':'张照片';
    const task=project ? children().find(j=>j.part_index===selected) || children()[0] : plan;
    const checkMode=task?.file_check_mode ?? task?.selection_config?.file_check_mode ?? 'content';
    el('snap-active').textContent=`${project?'任务创建时的文件清单':'新任务文件清单'} · ${checkMode==='filename'?'文件名检查（快速）':'内容检查（更严格，较慢）'}`;
    if(project){
      const summary=projects[project]?.summary;
      el('snap-period').textContent=summary?.earliest?`文件日期 ${summary.earliest}${summary.latest!==summary.earliest?` – ${summary.latest}`:''}`:'日期未记录';
      let size=summary?.size_bytes;
      const units=['B','KB','MB','GB','TB'];let unit=0;
      if(size!=null){while(size>=1024 && unit<units.length-1){size/=1024;unit++;}}
      el('snap-size').textContent=size!=null?`${summary.size_complete?'':'已记录 '}${size.toFixed(unit?1:0)} ${units[unit]}`:'容量未记录';
      el('snap-resume').textContent=summary?`${summary.file_count} 个文件（含配对原片）`:'';
      el('snap-types').textContent=summary?.skipped_count?`其中 ${summary.skipped_count} 个文件无法读取，已记录并跳过`:'';
    }
  }
  function changeFolder(path) {
    if (path === folder) return;
    cancelDialog?.();
    generation++;
    folder = path;
    project = '';
    plan = null;
    preparing = null;
    confirmed = false;
    selected = 1;
    signature = '';
    render();
  }
  function renderHomeParts() {
    const preview = el('home-parts-preview');
    const parts = plan?.parts || [];
    preview.hidden = !parts.length;
    preview.replaceChildren();
    if (!parts.length) return;
    if (parts.length === 1) {
      const note = document.createElement('p');
      note.className = 'note';
      note.textContent = `${plan.count} 张，作为一个任务处理。`;
      preview.append(note);
      return;
    }
    const strip = document.createElement('div'), scroll = document.createElement('div');
    strip.className = 'parts-strip';
    scroll.className = 'parts-scroll';
    function arrow(direction, label) {
      const button = document.createElement('button');
      button.type = 'button';
      button.className = 'iconbtn';
      button.setAttribute('aria-label', label);
      button.dataset.uiAct = 'parts-scroll';
      button.dataset.uiArg = String(direction);
      button.dataset.tip = '浏览分割预览，不执行任何操作';
      const path = direction < 0 ? 'M15 5l-7 7 7 7' : 'M9 5l7 7-7 7';
      button.innerHTML = `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="${path}"/></svg>`;
      button.onclick = () => scroll.scrollBy({left: direction * scroll.clientWidth, behavior: 'smooth'});
      return button;
    }
    const numbers = ['', '一', '二', '三', '四', '五', '六', '七', '八', '九', '十'];
    for (const part of parts) {
      const button = document.createElement('button'), title = document.createElement('b');
      button.type = 'button';
      button.className = 'part-chip part-card';
      button.dataset.uiAct = 'home-part';
      button.dataset.uiArg = String(part.index - 1);
      button.dataset.tip = '选择这一部分；任务尚未创建时只是选中';
      button.setAttribute('aria-pressed', String(selected === part.index));
      title.textContent = `第${numbers[part.index] || part.index}部分`;
      button.append(title, `${part.count} 张`);
      button.onclick = () => {
        selected = part.index;
        const previous = scroll.querySelector('[aria-pressed="true"]');
        previous?.setAttribute('aria-pressed', 'false');
        button.setAttribute('aria-pressed', 'true');
      };
      scroll.append(button);
    }
    strip.append(arrow(-1,'上一部分'), scroll, arrow(1,'下一部分'));
    const row = document.createElement('div'), note = document.createElement('span');
    const spacer = document.createElement('span'), adjust = document.createElement('button');
    row.className = 'row';
    note.className = 'note';
    note.textContent = `${confirmed ? '分割已确认。' : '分割尚未确认。'}分割处可能拆开连拍；RAW 和成片会留在同一部分。`;
    spacer.className = 'spacer';
    adjust.className = 'btn sm';
    adjust.type = 'button';
    adjust.dataset.uiAct = 'split-dialog';
    adjust.dataset.tip = '重新选择分割粒度并确认';
    adjust.textContent = confirmed ? '调整分割' : '确认分割…';
    adjust.onclick = () => choose().catch(error => toast(error.message));
    row.append(note, spacer, adjust);
    preview.append(strip, row);
  }
  async function choose() {
    if(dialogPending) return dialogPending;
    if(!plan) throw new Error('照片清单尚未准备好，请重新点击开始选片');
    const token=generation, originalPlan=plan, originalScope=scope(folder);
    const body = document.createDocumentFragment(), content = document.createElement('template');
    const sizes = [100, 150];
    content.innerHTML = `<p>这个文件夹有 <b class="num">${Number(plan.count)}</b> 张照片。分段处理可以更早开始选片，也便于中途暂停。</p>
      <div class="choice">${sizes.map(size => {
        const count = Math.ceil(plan.count / size);
        const portions = Array.from({length:Math.min(count, 20)}, (_, i) => Math.min(size, plan.count - i * size)).join(' / ');
        return `<label><input type="radio" name="sp" value="${size}" ${(Number(sizeControl.value) || 100) === size ? 'checked' : ''}><span class="t">每部分 ${size} 张</span><span class="d">共 ${count} 个部分：${portions}${count > 20 ? ' / …' : ''} 张</span></label>`;
      }).join('')}</div>
      <p class="note">分割处可能拆开连拍；配对的 RAW 和成片会留在同一部分。创建任务后不能用这里重切已有部分。</p>
      ${plan.preparation_pending ? `<p class="note">${originalScope.selection_config.file_check_mode === "filename" ? "开始后进行文件名配对。同目录同名 RAW 与成片按角色配对，不能确认画面相同。" : "开始后进行配对内容核验，核验不一致的文件单独保留。"}</p>` : ""}`;
    body.append(content.content);
    const dialog = el('dlg');
    dialogPending = openGlobalDialog('确认任务分割',body,{actions:[
      {label:'稍后', className:'btn quiet left', marker:'dlg-close', tip:'稍后再确认；Esc 同样不确认'},
      {label:'确认不分割', className:'btn', marker:'split-ok', arg:'none', value:'0', tip:'作为一个任务处理'},
      {label:'确认分割', className:'btn primary', marker:'split-ok', arg:'split', value:()=>dialog.querySelector('input[name="sp"]:checked').value, focus:true},
    ]}).then(async choice => {
      if (typeof choice !== 'string' || choice === '' || token !== generation) return false;
      const size = Number(choice);
      const value = originalPlan.part_size === size ? originalPlan : await requestPlan(originalScope,size);
      if (!value || token !== generation || JSON.stringify(originalScope) !== JSON.stringify(scope())) return false;
      plan = value;
      selected = 1;
      sizeControl.value = String(size);
      sizeControl.dispatchEvent(new Event('change',{bubbles:true}));
      confirmed = true;
      render();
      toast(size ? '分割已确认。现在可以开始选片。' : '已确认不分割。');
      return true;
    }).finally(() => {dialogPending=null;cancelDialog=null;});
    cancelDialog = () => { if (dialog.open) dialog.close(); };
    return dialogPending;
  }
  async function requestPlan(snapshot,size){
    const token=generation;
    const requestId=(globalThis.crypto?.randomUUID?.() || Array.from({length:32},()=>Math.floor(Math.random()*16).toString(16)).join('')).replaceAll('-','');
    const body=JSON.stringify({...snapshot,part_size:size,background:true,defer_preparation:true,request_id:requestId});
    const status=message=>{
      el('snap-preview-status').textContent=message;
      if(typeof startInFlight!=='undefined' && startInFlight){el('start-btn').textContent=message;setStatus(message,'busy');}
    };
    async function read(url,options={}){
      for(let attempt=0;;attempt++){
        if(token!==generation)return null;
        try{return await fetchJSON(url,{...options,timeoutMs:15000});}
        catch(error){
          if(token!==generation)return null;
          const transient=error.code!=='REQUEST_CANCELLED' && (error.name==='AbortError' || error.name==='TypeError' || error.code==='SERVICE_UNAVAILABLE' || [502,503,504].includes(error.status));
          if(!transient)throw error;
          if(attempt>=3)throw new Error('暂时无法获取照片清单进度，请确认本地服务可用后重试');
          status('服务响应较慢，正在确认清单进度…');
          await new Promise(resolve=>setTimeout(resolve,Math.min(3000,750*2**attempt)));
        }
      }
    }
    scanning++;
    if(typeof folderPreviewAbort!=='undefined')folderPreviewAbort?.abort();
    try{
      let value=await read('/api/task_parts/plan',{method:'POST',body});
      if(token!==generation || !value)return null;
      let lastProgress='',changedAt=Date.now();
      while(value.status==='running'){
        if(token!==generation)return null;
        const current=`${value.done}/${value.total}`;
        if(current!==lastProgress){lastProgress=current;changedAt=Date.now();}
        if(Date.now()-changedAt>120000)throw new Error('照片目录读取长时间没有进展，请检查磁盘连接后重试');
        status(value.total?`正在建立文件清单 ${value.done} / ${value.total}…`:'正在读取照片目录…');
        await new Promise(resolve=>setTimeout(resolve,500));
        if(token!==generation)return null;
        value=await read(`/api/task_parts/plan/${value.scan_id}`);
        if(token!==generation || !value)return null;
      }
      if(value.status==='error')throw new Error(value.error);
      const result=value.result || value;
      const mode=result.file_check_mode ?? result.selection_config?.file_check_mode ?? 'content';
      if(mode!==snapshot.selection_config.file_check_mode)throw new Error('后台未按所选检查方式建立清单，请更新应用后重试');
      return result;
    }
    finally{scanning--;pumpCovers();}
  }
  async function prepare(path, force=false) {
    const snapshot=scope(path),current=JSON.stringify(snapshot);
    if(project && folder===path){render();return;}
    if(!project && !force && signature===current && plan){render();return true;}
    if (!project && !force && signature === current && preparing) return preparing;
    cancelDialog?.();
    const token=++generation;project='';plan=null;confirmed=false;folder=path;selected=1;signature=current;sizeControl.disabled=false;
    box.hidden=true;el('snap-preview-status').textContent='正在建立照片清单…';
    preparing=requestPlan(snapshot,Number(sizeControl.value));
    try{
      const value=await preparing;if(token!==generation)return false;
      if(current!==JSON.stringify(scope()))return false;
      if(!value)return false;
      plan=value;confirmed=value.parts.length<=1;render();return true;
    }finally{if(token===generation)preparing=null;}
  }
  async function startPayload(){
    const path=el('folder-input').value.trim();
    if(preparing)await preparing;
    if((!plan || JSON.stringify(scope(path))!==signature) && await prepare(path)===false)return null;
    if(!confirmed){await choose();return null;}
    if(!plan || JSON.stringify(scope())!==signature)throw new Error('照片范围已变化，请重新点击开始选片');
    return {part_plan_id:plan.plan_id};
  }
  function matchesPlan(payload){return !!plan && confirmed && plan.plan_id===payload?.part_plan_id && JSON.stringify(scope())===signature;}
  function adopt(job){
    if(job?.job_id)activeJob=job.job_id;
    jobs=jobs.map(j=>({...j,active:j.job_id===job?.job_id}));
    if(!job?.project_id)return;
    project=job.project_id;folder=job.folder;selected=job.part_index || 1;
    el('folder-input').value=folder;el('folder-snapshot').classList.remove('hidden');
    render();viewChanged();
  }
  async function started(result){
    if(!result.project_id)return;
    const requestedPart=1;
    try{
      const data=await fetchJSON('/api/jobs',{timeoutMs:5000});jobs=data.jobs;projects=data.projects || {};
      const task=jobs.find(j=>j.project_id===result.project_id && j.part_index===requestedPart) || jobs.find(j=>j.job_id===result.job_id);
      adopt(task);toast(`已建立 ${children().length} 个部分`);
      return task?.job_id;
    }catch(e){toast('任务已建立，列表稍后刷新');}
  }
  function restoreHome(activeId){
    const path=el('folder-input').value.trim();
    const matching=jobs.filter(j=>j.project_id && (!path || j.folder===path));
    const job=matching.find(j=>j.job_id===activeId || `project:${j.project_id}`===activeId) || matching[0];
    if(job){adopt(projects[job.project_id]?.merged ? projects[job.project_id].task || job : activeId===`project:${job.project_id}` ? {...job,job_id:activeId,merged:true,part_index:0} : job);carousel.scrollLeft=(selected-1)*(matchMedia('(max-width:600px)').matches?192:212);paint();}
  }
  function updateJobs(value, projectInfo={}){const owner=globalThis.TaskSwitch?.owner();jobs=owner?value.map(j=>({...j,active:j.job_id===owner})):value;projects=projectInfo;if(!project && document.body.dataset.view!=='landing'){const current=jobs.find(j=>j.active);if(current?.project_id)adopt(current);}if(project){if(!children().length){project='';plan=null;confirmed=false;box.hidden=true;sizeControl.disabled=false;document.body.dataset.homeProject='false';}else render();}viewChanged();}
  function viewChanged(){
    const current=activeJob===`project:${project}` ? {project_id:project,merged:true} : jobs.find(j=>j.active);
    const visible=['prescreen','preview','arena','done','archive-error'].includes(document.body.dataset.view) && current?.project_id;
    el('part-breadcrumb').hidden=!visible;
    if(visible)el('part-location').textContent=current.merged ? `合并结果 · ${children().length} 个部分 · ${children().reduce((n,j)=>n+j.photo_count,0)} 张` : `第 ${current.part_index} / ${current.part_count} 部分 · ${current.photo_count} ${current.preparation_pending?'个候选文件组':'张照片'}`;
  }
  function home(){
    const job=jobs.find(j=>j.active);if(!job?.project_id && activeJob!==`project:${project}`)return false;
    if(job)adopt(job);stopJobPolling();el('grouping-overlay')?.classList.add('hidden');showView('landing');render();
    carousel.scrollLeft=(selected-1)*(matchMedia('(max-width:600px)').matches?192:212);paint();refreshTasks();return true;
  }
  async function enterSelected(){if(!project || folder!==el('folder-input').value.trim())return false;if(projects[project]?.merged){await enterTask(`project:${project}`,{throwOnError:true});return true;}const job=children().find(j=>j.part_index===selected);if(job){await enterTask(job.job_id,{throwOnError:true});return true;}return false;}
  // CP18：「返回任务文件夹」回到首页任务文件夹并定位原分部（与 #grp-parts-back 相同）；不属于分部项目时才退回任务面板
  el('parts-back').onclick=()=>{ if(!home()) openTaskPanel(); };el('parts-adjust').onclick=()=>choose();
  el('parts-check').onclick=async()=>{
    const job=children().find(j=>j.part_index===Number(el('parts-check').dataset.part));
    if(job){try{await enterTask(job.job_id,{throwOnError:true});}catch(e){toast(e.message);}}
  };
  el('grp-parts-back').onclick=home;
  el('parts-prev').onclick=()=>carousel.scrollBy({left:-424,behavior:'smooth'});el('parts-next').onclick=()=>carousel.scrollBy({left:424,behavior:'smooth'});
  carousel.addEventListener('scroll',()=>{if(!painting){painting=true;requestAnimationFrame(paint);}});
  carousel.addEventListener('keydown',e=>{if(e.key==='ArrowRight'||e.key==='ArrowLeft'){e.preventDefault();carousel.scrollBy({left:e.key==='ArrowRight'?212:-212,behavior:'smooth'});}});
  el('parts-pause').onclick=async()=>{try{await fetchJSON('/api/task_parts/control',{method:'POST',body:JSON.stringify({project_id:project,action:children().some(j=>j.part_hold)?'continue':'pause'})});await refreshTasks();}catch(e){toast(e.message);}};
  el('parts-merge').onclick=async()=>{
    if(merging || !projects[project]?.ready)return;
    merging=true;paint();
    try{await enterTask(`project:${project}`,{throwOnError:true});}catch(e){toast(e.message);}finally{merging=false;paint();}
  };
  document.addEventListener('change',e=>{if(e.target===sizeControl && !dialogPending && (plan || preparing) && !project){confirmed=false;el('home-parts-preview').hidden=true;prepare(folder,true).catch(e=>toast(e.message));}
    else if(!project && e.target.matches('#file-check-mode,#opt-recursive,#opt-prefer-preview,input[name="file-type"]')){cancelDialog?.();generation++;preparing=null;plan=null;confirmed=false;box.hidden=true;el('home-parts-preview').hidden=true;el('snap-preview-status').textContent='照片范围或检查方式已变化，开始时重新建立清单';}});
  return {prepare,changeFolder,startPayload,matchesPlan,started,updateJobs,viewChanged,adopt,restoreHome,home,enterSelected,activeId:()=>activeJob,isProject:()=>!!project,projectInfo:()=>projects};
})();
