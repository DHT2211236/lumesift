import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import test from 'node:test';
import vm from 'node:vm';

const settings = readFileSync(new URL('../static/advanced-settings.js', import.meta.url), 'utf8');
const app = readFileSync(new URL('../static/app.js', import.meta.url), 'utf8');
const selection = app.slice(app.indexOf('function selectionValues('), app.indexOf('function historyChoiceDialog('));

function harness() {
  const nodes = new Map(), radios = [], modeControls = [], storage = new Map();
  let engine = 'fast';
  function node(id, value = '', type = 'text', extra = {}) {
    const el = {id, value, defaultValue:value, type, dataset:{}, hidden:false, checked:false,
      textContent:'', tagName:'INPUT', addEventListener(){}, ...extra};
    nodes.set(id, el); return el;
  }
  function radio(name, value, checked, perMode = false) {
    const el = node('', value, 'radio', {name, defaultChecked:checked});
    let active = checked;
    Object.defineProperty(el, 'checked', {get:()=>active, set(value) {
      if(value) radios.filter(x=>x.name===name && x!==el).forEach(x=>x.checked=false);
      active=value;
    }});
    radios.push(el); if(perMode) modeControls.push(el); return el;
  }
  ['preset','weight-hint','method-hint'].forEach(id=>node('selection-'+id));
  for(const [key,value] of Object.entries({sharpness:75,aesthetic:0,face:0,exposure:25})) {
    node('weight-'+key, value); node('ratio-'+key);
  }
  node('local-selection-settings').dataset.selectionEngine='fast';
  for(const [id,value] of Object.entries({'ordinal-experiment':'baseline','ordinal-references':'[]',
    'star-mapping':'123','original-rating-policy':'preserve_manual','selection-review':'format_only'})) node(id,value);
  node('rated-as-singles','', 'checkbox').checked=true;
  modeControls.push(nodes.get('ordinal-references'));
  modeControls.push(node('burst-segment-limit','12','select-one', {
    tagName:'SELECT',options:['3','5','12'].map(value=>({value, defaultSelected:value==='12'}))}));
  modeControls.push(node('opt-prescreen','', 'checkbox', {checked:true,defaultChecked:true}));
  for(const name of ['runtime','prescreen-strength','score-image-side']) {
    const values = {runtime:['auto','cpu','gpu'], 'prescreen-strength':['standard','advanced'], 'score-image-side':['512','384','256']}[name];
    values.forEach((value,i)=>radio(name,value,i===0,true));
  }
  ['loose','standard','strict'].forEach(value=>radio('group-strictness',value,value==='standard'));
  for(const id of ['reference-settings','dimension-settings','star-mapping-row','image-size-settings',
    'help-action','help-experiment','help-upload']) node(id);
  const modeGroups = ['fast','fast expert','expert','tycoon'].map(modes=>({dataset:{settingsModes:modes},hidden:false}));
  const query = selector => {
    const name = selector.match(/name="([^"]+)"/)?.[1], value = selector.match(/value="([^"]+)"/)?.[1];
    return radios.find(el=>el.name===name && (value ? el.value===value : el.checked));
  };
  const ctx = vm.createContext({document:{getElementById:id=>nodes.get(id), querySelector:query,
    querySelectorAll:selector=>selector.includes('data-mode-setting]')?modeControls:selector.includes('data-settings-modes]')?modeGroups:[]},
    $:id=>nodes.get(id), currentEngine:()=>engine, preferenceKey:el=>el.id||`${el.name}:${el.value}`,
    localStorage:{getItem:key=>storage.get(key)||null,setItem:(key,value)=>storage.set(key,value)},
    syncPrescreenStrength(){}, console});
  ctx.homeControl = query;
  ctx.homeControls = selector => ctx.document.querySelectorAll(selector);
  vm.runInContext(settings + selection,ctx);
  ctx.setSelectionValues({preset:'light'});
  return {ctx,nodes,storage,modeGroups,query, switchMode(value){engine=value;ctx.syncSelectionMode(value);ctx.updateAdvancedSettings();}};
}

test('deep burst limit defaults to 12, is retained across mode changes, and resets correctly', ()=>{
  const h = harness();
  const el = h.nodes.get('burst-segment-limit');
  assert.equal(h.ctx.selectionValues().burst_segment_limit, undefined);
  h.switchMode('tycoon');
  assert.equal(h.ctx.selectionValues().burst_segment_limit, 12);
  for (const limit of [3, 5, 12]) {
    el.value = String(limit);
    h.switchMode('expert');
    assert.equal(h.ctx.selectionValues().burst_segment_limit, undefined);
    h.switchMode('tycoon');
    assert.equal(h.ctx.selectionValues().burst_segment_limit, limit);
  }
  el.value = '3';
  h.ctx.resetCurrentModeSettings();
  assert.equal(h.ctx.selectionValues().burst_segment_limit, 12);
  assert.match(readFileSync(new URL('../static/index.html', import.meta.url), 'utf8'),
    /id="burst-segment-limit"[^>]*>[\s\S]*?<option value="12" selected>/);
});

test('mode visibility matches the actual recommendation and scoring paths',()=>{
  const h=harness(); h.ctx.updateAdvancedSettings();
  assert.deepEqual(h.modeGroups.map(x=>x.hidden),[false,false,true,true]);
  h.switchMode('expert');
  assert.deepEqual(h.modeGroups.map(x=>x.hidden),[true,false,false,true]);
  assert.match(h.nodes.get('selection-method-hint').textContent,/FGAesQ/);
  h.switchMode('tycoon');
  assert.deepEqual(h.modeGroups.map(x=>x.hidden),[true,true,true,false]);
  assert.equal(h.nodes.get('dimension-settings').hidden,true);
  h.nodes.get('ordinal-experiment').value='dimensions';h.ctx.updateAdvancedSettings();
  assert.equal(h.nodes.get('dimension-settings').hidden,false);
  assert.equal(h.nodes.get('star-mapping-row').hidden,true);
});

test('all scoring methods use the selected API size',()=>{
  const h=harness(); h.switchMode('tycoon');
  assert.equal(h.ctx.effectiveScoreImageSide(),512);
  for(const side of [512,384,256]) {
    h.query(`input[name="score-image-side"][value="${side}"]`).checked=true;
    for(const method of ['baseline','bilingual_reason','level_anchors','grid_2x2','references','dimensions']) {
      h.nodes.get('ordinal-experiment').value=method;h.ctx.updateAdvancedSettings();
      assert.equal(h.ctx.effectiveScoreImageSide(),side);
      assert.equal(h.nodes.get('image-size-settings').hidden,false);
    }
  }
});

test('API size survives mode switching and restoring saved controls',()=>{
  const h=harness();h.switchMode('tycoon');
  h.query('input[name="score-image-side"][value="256"]').checked=true;
  h.switchMode('fast');h.switchMode('tycoon');
  assert.equal(h.ctx.effectiveScoreImageSide(),256);
  const saved=JSON.parse(JSON.stringify(h.ctx.selectionPreferences()));
  const reopened=harness();reopened.switchMode('tycoon');
  reopened.ctx.setModeSettings(saved.ui_controls);
  assert.equal(reopened.ctx.effectiveScoreImageSide(),256);
});

test('mode-specific controls restore on switching and UI metadata stays out of task config',()=>{
  const h=harness();
  h.nodes.get('opt-prescreen').checked=false;
  h.query('input[name="runtime"][value="cpu"]').checked=true;
  h.switchMode('expert');
  assert.equal(h.nodes.get('opt-prescreen').checked,true);
  assert.equal(h.query('input[name="runtime"]:checked').value,'auto');
  h.query('input[name="runtime"][value="gpu"]').checked=true;
  h.switchMode('fast');
  assert.equal(h.nodes.get('opt-prescreen').checked,false);
  assert.equal(h.query('input[name="runtime"]:checked').value,'cpu');
  assert.equal('ui_controls' in h.ctx.selectionValues(),false);
  h.switchMode('expert');
  assert.equal(h.query('input[name="runtime"]:checked').value,'gpu');
});

test('reset changes only the current mode and preserves other mode preferences',()=>{
  const h=harness(); h.nodes.get('opt-prescreen').checked=false;
  h.switchMode('tycoon'); h.nodes.get('star-mapping').value='345';
  h.query('input[name="runtime"][value="cpu"]').checked=true;
  const old = h.storage.get('pianke.selection.fast');
  h.ctx.resetCurrentModeSettings();
  assert.equal(h.nodes.get('star-mapping').value,'main_alt');
  assert.equal(h.query('input[name="runtime"]:checked').value,'auto');
  assert.equal(h.storage.get('pianke.selection.fast'),old);
  h.switchMode('fast');assert.equal(h.nodes.get('opt-prescreen').checked,false);
});

test('removed saved templates fall back to baseline without altering the saved task config',()=>{
  const h=harness();
  for(const experiment_id of ['references','dimensions','five_grade','level_anchors','unknown','']) {
    const config={preset:'balanced',experiment_id,references:[{path:'/old.jpg',prediction:1}]};
    h.storage.set('pianke.selection.tycoon',JSON.stringify(config));
    h.switchMode('tycoon');
    assert.equal(h.nodes.get('ordinal-experiment').value,'baseline');
    assert.equal(h.ctx.selectionValues().experiment_id,'baseline');
    assert.equal(config.experiment_id,experiment_id);
    h.switchMode('fast');
  }
  for(const experiment_id of ['baseline','bilingual_reason']) {
    h.ctx.setSelectionValues({preset:'balanced',experiment_id});
    assert.equal(h.ctx.selectionValues().experiment_id,experiment_id);
  }
});

test('new task template select contains exactly the two supported choices',()=>{
  const html=readFileSync(new URL('../static/index.html',import.meta.url),'utf8');
  const select=html.match(/<select id="ordinal-experiment"[^>]*>(.*?)<\/select>/s)[1];
  assert.deepEqual([...select.matchAll(/<option value="([^"]+)">([^<]+)<\/option>/g)].map(m=>[m[1],m[2]]),
    [['baseline','标准三档评级'],['bilingual_reason','英文评级 + 中文说明']]);
});

test('five-grade experiments hide only the three-grade mapping',()=>{
  const h=harness();h.switchMode('tycoon');
  for(const method of ['five_grade','four_gates']) {
    h.nodes.get('ordinal-experiment').value=method;h.ctx.updateAdvancedSettings();
    assert.equal(h.nodes.get('star-mapping-row').hidden,true);
    assert.match(h.nodes.get('help-experiment').textContent,/五档/);
  }
});

test('classic modes retain their own archive workflow',()=>{
  const h=harness();
  assert.equal(h.ctx.selectionValues().archive_layout,undefined);
  h.switchMode('expert');assert.equal(h.ctx.selectionValues().archive_layout,undefined);
  h.switchMode('tycoon');assert.equal(h.ctx.selectionValues().archive_layout,'levels_0123');
});

test('legacy shared device choice cannot override a saved mode choice at startup',()=>{
  const h=harness();h.ctx.RUNTIME_KEY='runtime';
  h.storage.set('runtime','gpu');
  h.query('input[name="runtime"][value="cpu"]').checked=true;
  h.storage.set('pianke.selection.fast',JSON.stringify(h.ctx.selectionPreferences()));
  h.query('input[name="runtime"][value="auto"]').checked=true;
  vm.runInContext(app.slice(app.indexOf('function restoreRuntimeChoice()'), app.indexOf('document.querySelectorAll(\'input[name="runtime"]\')')),h.ctx);
  h.ctx.restoreRuntimeChoice();
  assert.equal(h.query('input[name="runtime"]:checked').value,'cpu');
});

test('file checking is a shared new-task choice across engines and resets',()=>{
  const h=harness();
  assert.equal(h.ctx.selectionValues().file_check_mode,'filename');
  h.nodes.set('file-check-mode',{value:'filename'});
  for(const engine of ['expert','tycoon','fast']) {
    h.switchMode(engine);
    assert.equal(h.ctx.selectionValues().file_check_mode,'filename');
    h.ctx.resetCurrentModeSettings();
    assert.equal(h.ctx.selectionValues().file_check_mode,'filename');
  }
  h.ctx.setSelectionValues({preset:'light',file_check_mode:'content'});
  assert.equal(h.ctx.selectionValues().file_check_mode,'filename');
  h.nodes.get('file-check-mode').value='content';
  h.switchMode('expert');h.ctx.resetCurrentModeSettings();
  assert.equal(h.ctx.selectionValues().file_check_mode,'content');
});

test('check-mode control defaults to filename next to RAW pairing and explains the limits',()=>{
  const html=readFileSync(new URL('../static/index.html',import.meta.url),'utf8');
  const files=html.slice(html.indexOf('<h3 id="settings-files-title"'),html.indexOf('<section class="settings-group" id="local-selection-settings"'));
  const select=files.match(/<select id="file-check-mode"[^>]*>(.*?)<\/select>/s)?.[1];
  assert.ok(select,'the single shared control belongs in Photos and files');
  assert.match(select,/<option value="content">内容检查（更严格，较慢）<\/option>/);
  assert.match(select,/<option value="filename" selected>文件名检查（快速）<\/option>/);
  assert.equal((html.match(/id="file-check-mode"/g)||[]).length,1);
  assert.match(files,/不能确认同名照片画面相同/);
  assert.match(files,/无法识别大小与修改时间均未变的内容替换/);
  assert.match(files,/两档均保留写星及传输操作校验/);
  assert.doesNotMatch(files,/SHA|倍速|即时/);
});
