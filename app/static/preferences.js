// 参数修改即保存；浏览器副本补偿关窗时尚未完成的本机请求。
let uiPreferencesReady = false, uiPreferencesTimer, uiPreferencesSaving = Promise.resolve();
let uiPreferences = {}, uiPreferencesErrorShown = false;
const UI_PREFERENCES_KEY = "pianke.2.3.ui-preferences.v1";

function preferenceControls() {
  return [...new Set([...homeControls('#start-form input, #start-form select, #start-form textarea'),
    $("file-check-mode"), $("ai-rating-policy")])]
    .filter(Boolean)
    .filter(el => el.type !== "password" && !/api-key|llm-(provider|discovered|base|manual)|token/i.test(el.id));
}
function preferenceKey(el) { return el.id || (el.name ? `${el.name}:${el.type === "radio" ? el.value : "value"}` : ""); }
function remembersDisclosure(el) {
  return !el.closest?.("details.menu, dialog, #layer, #tour-host");
}
function captureUiPreferences() {
  const controls = {};
  for (const el of preferenceControls()) {
    const key = preferenceKey(el);
    if (key) controls[key] = ["checkbox", "radio"].includes(el.type) ? el.checked : el.value;
  }
  const modes = {...uiPreferences.modes};
  for (const engine of ["fast", "expert", "tycoon"]) {
    try { const saved = JSON.parse(localStorage.getItem("pianke.selection." + engine)); if (saved) modes[engine] = saved; } catch {}
  }
  try { modes[currentEngine()] = typeof selectionPreferences === 'function' ? selectionPreferences() : selectionValues(); } catch {}
  const details = {...uiPreferences.details};
  for (const detail of homeControls("details[id]")) {
    if (remembersDisclosure(detail)) details[detail.id] = detail.open;
  }
  document.querySelectorAll("details").forEach((el, i) => {
    if (remembersDisclosure(el)) details[el.id || `details:${i}`] = el.open;
  });
  return {controls, modes, details, filter:typeof aiResultFilter === "string" ? aiResultFilter : "all", updated_at:Date.now()};
}
function persistUiPreferences() {
  if (!uiPreferencesReady) return;
  uiPreferences = captureUiPreferences();
  try { localStorage.setItem(UI_PREFERENCES_KEY, JSON.stringify(uiPreferences)); } catch {}
  clearTimeout(uiPreferencesTimer);
  const snapshot = uiPreferences;
  uiPreferencesSaving = uiPreferencesSaving.catch(()=>{}).then(async()=>{
    try {
      await fetchJSON("/api/preferences", {method:"POST",body:JSON.stringify(snapshot)});
      uiPreferencesErrorShown = false;
    } catch (error) {
      if (!uiPreferencesErrorShown) toast("设置未保存到本机：" + error.message);
      uiPreferencesErrorShown = true;
    }
  });
}
async function restoreUiPreferences() {
  try {
    const saved = await fetchJSON("/api/preferences");
    let local = {};
    try { local = JSON.parse(localStorage.getItem(UI_PREFERENCES_KEY) || "{}"); } catch {}
    uiPreferences = (local.updated_at || 0) > (saved.updated_at || 0) ? local : saved;
    for (const [engine, value] of Object.entries(uiPreferences.modes || {})) {
      try { localStorage.setItem("pianke.selection." + engine, JSON.stringify(value)); } catch {}
    }
    for (const el of preferenceControls()) {
      const value = uiPreferences.controls?.[preferenceKey(el)];
      if (value === undefined) continue;
      if (["checkbox", "radio"].includes(el.type)) el.checked = value === true;
      else if (el.tagName !== "SELECT" || [...el.options].some(option=>option.value === value)) el.value = value;
    }
    const engine = currentEngine();
    if (uiPreferences.modes?.[engine]) setSelectionValues(uiPreferences.modes[engine]);
    if (typeof setModeSettings === 'function') setModeSettings(uiPreferences.modes?.[engine]?.ui_controls);
    const box = document.getElementById("local-selection-settings");
    if (box) box.dataset.selectionEngine = engine;
    syncEngineSwitch(); syncFileTypeUI(); syncPrescreenStrength(); selectionRatios();
    document.querySelectorAll('input[type="range"]').forEach(el=>{
      if (!el.id.startsWith("weight-") && !el.dataset?.control?.startsWith("weight-")) el.dispatchEvent(new Event("input",{bubbles:true}));
    });
    document.querySelectorAll("details").forEach((el,i)=>{
      if (!remembersDisclosure(el)) return;
      // 固定 ID，迁移旧匿名 details 的位置，避免设置区整理后串用展开状态。
      const legacy = {'advanced-settings': 'details:0', 'ai-group-actions': 'details:3', 'preview-controls': 'details:4'};
      const value = uiPreferences.details?.[el.id || `details:${i}`]
        ?? uiPreferences.details?.[legacy[el.id]];
      if (typeof value === "boolean") el.open = value;
    });
    if (["all","boutique","best","disputed"].includes(uiPreferences.filter)) aiResultFilter = uiPreferences.filter;
  } catch (error) { toast("上次设置读取失败：" + error.message); }
  uiPreferencesReady = true;
  document.addEventListener("change", event=>{
    if (preferenceControls().includes(event.target)) persistUiPreferences();
  });
  document.addEventListener("input", event=>{
    if (preferenceControls().includes(event.target)) {
      clearTimeout(uiPreferencesTimer); uiPreferencesTimer = setTimeout(persistUiPreferences, 250);
    }
  });
  document.addEventListener("toggle", event=>{
    if (event.target.matches?.("details") && remembersDisclosure(event.target)) persistUiPreferences();
  }, true);
  document.addEventListener("click", event=>{
    if (event.target.closest(".engine-opt, #ai-result-filters [data-filter], #selection-reset")) persistUiPreferences();
  });
  window.addEventListener("pagehide", ()=>{
    if (!uiPreferencesReady) return;
    const snapshot = captureUiPreferences();
    try { localStorage.setItem(UI_PREFERENCES_KEY, JSON.stringify(snapshot)); } catch {}
    navigator.sendBeacon("/api/preferences", new Blob([JSON.stringify(snapshot)],{type:"application/json"}));
  });
}
