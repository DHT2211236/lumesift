// 模式专属控件与任务参数分开保存，避免界面偏好进入评分配置。
function modeSettingControls() {
  return [...homeControls('#advanced-settings [data-mode-setting]')];
}
function modeSettingValues() {
  return Object.fromEntries(modeSettingControls().map(el => [preferenceKey(el),
    ['checkbox', 'radio'].includes(el.type) ? el.checked : el.value]));
}
function setModeSettings(values = {}, reset = false) {
  for (const el of modeSettingControls()) {
    let value = values[preferenceKey(el)];
    if (value === undefined && reset) {
      value = ['checkbox', 'radio'].includes(el.type) ? el.defaultChecked
        : el.tagName === 'SELECT' ? ([...el.options].find(o => o.defaultSelected) || el.options[0]).value
        : el.defaultValue;
    }
    if (value === undefined) continue;
    if (['checkbox', 'radio'].includes(el.type)) el.checked = value === true;
    else if (el.tagName !== 'SELECT' || [...el.options].some(o => o.value === value)) el.value = value;
  }
}
function selectionPreferences() {
  return {...selectionValues(), ui_controls: modeSettingValues()};
}
function effectiveScoreImageSide() {
  return Number(homeControl('input[name="score-image-side"]:checked')?.value || 512);
}
function updateAdvancedSettings() {
  const engine = currentEngine();
  const experiment = $('ordinal-experiment')?.value || 'baseline';
  const deep = engine === 'tycoon', dimensions = experiment === 'dimensions';
  const five = ['four_gates', 'five_grade'].includes(experiment);
  const show = (id, visible) => { const el = $(id); if (el) el.hidden = !visible; };
  const text = (id, value) => { const el = $(id); if (el) el.textContent = value; };
  homeControls('#advanced-settings [data-settings-modes]').forEach(el => {
    el.hidden = !el.dataset.settingsModes.split(' ').includes(engine);
  });
  show('reference-settings', deep && experiment === 'references');
  show('dimension-settings', deep && dimensions);
  show('star-mapping-row', deep && !five && !dimensions);
  show('image-size-settings', deep);
  text('selection-method-hint', engine === 'fast'
    ? '基础模式使用本地有效测量加权推荐；分数接近时可保留双候选，最终由人工确认。'
    : '使用 DINOv2 与局部特征验证进行保守分组，FGAesQ 负责组内推荐；不使用基础模式的权重滑块。最终由人工确认。');
  text('help-action', deep
    ? (five || dimensions ? '深度模式按所选方法的最终结果归档；配对文件一起处理。打星会修改照片元数据。'
      : '深度模式按本任务确认的评级与目录规则归档；备用另行标记。执行打星后才修改文件星级，配对文件一起处理。')
    : '基础／专家模式按人工选片结果处理；打星时保留照片写4星、淘汰照片写0星，可能覆盖原星级。配对文件一起处理。');
  if (typeof macArchiveFlow === 'function' && macArchiveFlow()) {
    text('help-mapping', '低／中／高保持三档评级；新建复制／移动任务按所选映射归入对应星级目录，人工淘汰归入0星。');
    text('help-rating-policy', '保留原星级仅保护照片元数据；归档目录仍按本次确认评级与星级映射。勾选照片不会修改文件。');
    if (deep && !five && !dimensions) text('help-action', '复制／移动会先选择目标根目录，确认评级后按本次映射归档；保留原星级仅影响元数据。配对文件一起处理。');
    if (typeof renderArchiveDestination === 'function') renderArchiveDestination();
  }
  const descriptions = {
    baseline: '英文单张整体评级，输出低／中／高；默认512px，可调整API图片尺寸，不额外识别题材或自动复核。',
    level_anchors: '三档整体评级中加入更明确的等级标准；仍逐张独立评价。',
    genre: '先由 API 识别题材，再用相应提示词逐张三档评级；增加一次分类阶段。',
    bilingual_reason: '保留原英文三档评级，最后追加中文说明供界面显示；可调整API图片尺寸，中文说明增加输出用量。',
    grid_2x2: '先识别题材，同题材最多4张拼成2×2图片；逐张三档评级，减少评分请求。',
    grid_3x3: '先识别题材，同题材最多9张拼成3×3图片；逐张三档评级，需要留意细节与串图风险。',
    multi_image: '先识别题材，同题材每批最多4张独立图片合并请求；服务商需要支持多图输入。',
    chinese: '用中文任务提示与理由进行整体三档评级；与英文提示的结果可能不同。',
    chinese_reason: '要求三档评级同时返回中文理由；提示策略与“英文评级＋中文说明”不同。',
    references: '上传人工标注的参考样片辅助三档评级；需要有效样片，增加输入用量。',
    review: '首轮置信度低于0.6时独立复核一次；可能增加请求、等待与用量。',
    four_gates: '先判断门槛再分0–4五档；沿用五档星级与归档规则，不使用三档星级映射。',
    five_grade: '直接整体评价为0–4五档；沿用五档星级与归档规则，不使用三档星级映射。',
    dimensions: '本地技术测量结合 API 题材识别与艺术维度评价；按现有公式计算分数，通常耗时与用量更多。'
  };
  text('help-experiment', descriptions[experiment] || descriptions.baseline);
  const classification = ['genre', 'grid_2x2', 'grid_3x3', 'multi_image'].includes(experiment);
  text('help-upload', dimensions ? '由下方“逐维评分上传方式”决定；题材分类与艺术维度按现有流程请求。'
    : classification ? (descriptions[experiment] + ' 分类可在图像不足时放大重试；合批不足时按实际张数发送。')
    : experiment === 'references' ? '每次请求含一张待评照片及所选参考样片；参考样片会增加输入用量。'
    : experiment === 'bilingual_reason' ? '每次请求含一张待评照片；保留英文评级和理由，最后追加中文翻译，不增加照片上传次数。'
    : '每次请求只含一张待评照片；独立复核启用时可能再次上传。');
}
function resetCurrentModeSettings() {
  setSelectionValues({preset: currentEngine() === 'fast' ? 'light' : 'balanced'});
  setModeSettings({}, true);
  syncPrescreenStrength();
  updateAdvancedSettings();
}
