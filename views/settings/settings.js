"use strict";

const group = document.querySelector("#group");
const query = document.querySelector("#query");
const changed = document.querySelector("#changed");
const refresh = document.querySelector("#refresh");
const statusLine = document.querySelector("#status");
const settings = document.querySelector("#settings");
const overview = document.querySelector("#overview");
const savedHealth = document.querySelector("#savedHealth");
const healthToggle = document.querySelector("#healthToggle");
const tester = document.querySelector("#tester");
const trial = document.querySelector("#trial");
const example = document.querySelector("#example");
const mention = document.querySelector("#mention");
const reply = document.querySelector("#reply");
const runTest = document.querySelector("#test");
const trialModes = document.getElementById("trialModes");
const trialGroup = document.getElementById("trialGroup");
const trialAnswer = document.getElementById("trialAnswer");
const trialTts = document.getElementById("trialTts");
let trialMode = "local";
const result = document.querySelector("#result");
let groups = [];
let testId = 0;

const bridge = window.AstrBotPluginView || window.AstrBotPluginPage;

async function withTimeout(request, ms) {
  let timer;
  try {
    return await Promise.race([
      request,
      new Promise((_, reject) => { timer = setTimeout(reject, ms); }),
    ]);
  } finally {
    clearTimeout(timer);
  }
}

function panelPost(route, payload, ms = 15000) {
  return withTimeout(bridge.apiPost(route, payload), ms);
}

function element(tag, text, className) {
  const el = document.createElement(tag);
  if (text !== undefined) el.textContent = text;
  if (className) el.className = className;
  return el;
}

const optionLabels = {
  agent_speech_mode: {all: "全部朗读", dedupe: "相邻片段去重", final: "只读最终回复"},
  dedupe_same_event: {drop: "移除重复文字", keep_text: "重复时只发文字", off: "不去重"},
};

function optionText(key, value) {
  const labels = optionLabels[key];
  return labels && Object.hasOwn(labels, value) ? labels[value] + " (" + value + ")" : value;
}

function valueNode(value, key) {
  if (Array.isArray(value)) {
    if (!value.length) return element("span", "空列表");
    const details = element("details");
    details.append(element("summary", value.length + " 条，展开查看"));
    const list = element("ul");
    for (const item of value) list.append(element("li", item, "value"));
    details.append(list);
    return details;
  }
  const text = typeof value === "boolean" ? (value ? "开启" : "关闭") : optionText(key, value);
  return element("span", text === "" ? "未指定" : text, "value");
}

const tabs = document.getElementById("tabs");
const jump = document.getElementById("jump");
const findSettings = document.getElementById("findSettings");
const clearFilters = document.getElementById("clearFilters");
const sectionTitle = document.getElementById("sectionTitle");
const compact = window.matchMedia("(max-width: 850px)");

function updateToolbar() {
  const term = query.value.trim();
  const active = !!term || changed.checked;
  sectionTitle.textContent = group.selectedOptions[0]?.textContent || "全部设置";
  clearFilters.hidden = !active;
  clearFilters.textContent = [term && "搜索「" + term + "」", changed.checked && "仅看非默认项"]
    .filter(Boolean).join(" · ");
  statusLine.classList.toggle("count", !!groups.length && !active);
}

function toggleSearch(open) {
  findSettings.setAttribute("aria-expanded", String(open));
  window.scrollTo(0, 0);
  if (open) query.focus();
  else findSettings.focus();
}

findSettings.onclick = () => toggleSearch(findSettings.getAttribute("aria-expanded") !== "true");
query.addEventListener("keydown", e => {
  if (!compact.matches) return;
  if (e.key === "Enter" || (e.key === "Escape" && !query.value)) {
    e.preventDefault();
    toggleSearch(false);
  }
});
clearFilters.onclick = () => {
  query.value = "";
  changed.checked = false;
  render();
  group.focus();
};
const labels = {
  "基础与普通回复": "基础设置",
  "MiniMax 专属 · 情绪与表现": "MiniMax 情绪与表现",
};
const titles = {
  on_demand: "按需语音", on_demand_read_quoted: "引用朗读", on_demand_group_names: "群聊昵称与别名",
  on_demand_use_decision: "模型判断", on_demand_verify_regex: "正则命中后复核",
  on_demand_decision_provider: "判断模型", on_demand_decision_threshold: "置信度阈值",
  on_demand_max_chars: "按需语音字数上限", trigger_probability: "普通回复转语音概率",
};
const hints = {
  on_demand: "明确请求语音时，跳过普通回复概率。",
  on_demand_read_quoted: "请求朗读引用时，附上可读的引用内容。",
  on_demand_group_names: "用于识别群聊中被点名的机器人。",
  anchor_language: "建议在 TTS 提供商中选用对应语言和音色，发音会更自然。混合朗读时可选自动识别。",
  anchor_whitelist: "留空时全部翻译。填写后仅名单内翻译，其他会话照常读原文。",
  on_demand_use_decision: "建议开启，帮助识别含语音线索的口语化请求。",
  on_demand_verify_regex: "建议开启，减少聊到语音功能时的误触发。",
  emotion_prompt_enable: "仅 Speech 2.8。让聊天模型偶尔加入轻笑、叹气或停顿，文字和字幕自动隐藏标签。无需开启情绪判断。",
  minimax_emotion_judge: "建议开启，让模型根据台词选择合适的语气。",
  minimax_emotion_judge_first: "建议开启，直接由模型选择情绪。关闭后先匹配动作和关键词，没匹配到再交给模型。[sad] 等标签始终优先。",
  agent_speech_mode: "去重时，连续相同的片段只读一次。需关闭流式回复并开启中间消息缓冲。",
  dedupe_same_event: "处理同一轮分多次发送的重复回复。",
  on_demand_decision_threshold: "判断语音请求时使用，范围 0.05 到 0.95。",
  on_demand_decision_provider: "留空时使用默认判断模型。",
  recent_count: "也用于限制无法精确匹配引用时列出的候选条数。",
};
const advanced = new Set(["only_llm_result", "skip_platforms", "on_demand_patterns", "on_demand_exclude",
  "on_demand_soft_cues", "on_demand_hint", "on_demand_max_chars", "custom_filter_patterns",
  "anchor_timeout", "tts_timeout",
  "minimax_emotion_keywords", "disgusted_keywords", "disgusted_min_probability", "minimax_emotion_auto",
  "minimax_emotion_context", "dedupe_same_event", "memory_keep_hours", "memory_size", "recent_keywords",
  "recent_count", "recent_minutes", "match_tolerance", "quote_note_template", "recent_note_template"]);
const expanded = new Set();
let initial = true;

function disclosure(key, label, css) {
  const details = element("details", undefined, css);
  details.append(element("summary", label));
  details.open = expanded.has(key);
  details.ontoggle = () => {
    if (details.isConnected) {
      if (details.open) expanded.add(key);
      else expanded.delete(key);
    }
  };
  return details;
}

function renderField(field) {
  const article = element("article");
  const row = element("div", undefined, "item");
  const title = element("div");
  const key = field.key;
  article.dataset.setting = key;
  title.append(element("strong", titles[key] || field.label));
  if (field.changed) title.append(element("mark", "非默认"));
  if (hints[key]) title.append(element("p", hints[key], "note"));
  const values = element("div", undefined, "values");
  const more = disclosure(key, "详情", "info");
  more.firstChild.setAttribute("aria-label", (titles[key] || field.label) + "详情");
  more.append(element("code", key));
  if (field.hint) more.append(element("p", field.hint));
  const control = editor.fieldControl(field, article, more);
  if (control) {
    values.append(control);
    more.append("已保存　", valueNode(field.current, key));
  } else if (typeof field.current === "boolean") {
    values.append(element("span", field.current ? "已开启" : "已关闭", field.current ? "yes" : "no"));
  } else if (key === "on_demand_group_names" && Array.isArray(field.current) && field.current.length) {
    for (const name of field.current) values.append(element("span", name, "tag"));
  } else {
    values.append(valueNode(field.current, key));
  }
  if (field.changed) {
    const base = element("div", "默认　");
    base.append(valueNode(field.default, key));
    more.append(base);
  }
  row.append(title, values);
  article.append(row);
  if (field.normalized) {
    const parsed = element("div", "已保存值解析后　", "note");
    parsed.append(valueNode(field.effective, key));
    article.append(parsed);
  }
  article.append(more);
  return article;
}

// Use parsed values for legacy settings and only overlay fields the user changed.
function effectiveSettings() {
  return new Map(groups.flatMap(g => g.rows.map(r => [r.key, editor.effective(r)])));
}

function dependencyState() {
  const fields = groups.flatMap(section => section.rows);
  const values = effectiveSettings();
  const reasons = new Map();
  for (const field of fields) {
    const rule = field.inactive_when?.find(rule =>
      Object.entries(rule.when).every(([key, value]) => values.get(key) === value));
    const reason = field.inactive_when ? rule?.reason : field.inactive;
    if (reason) reasons.set(field.key, reason);
  }
  document.getElementById("pluginOff").hidden = values.get("enabled") !== false;
  return reasons;
}

const sectionsToUpdate = [];
function refreshDependencies(reasons = dependencyState()) {
  for (const update of sectionsToUpdate) update(reasons);
}

function linkSection(card, section, rows, extra, filtered) {
  const folded = disclosure("inactive:" + section.name, "", "folded");
  if (!filtered) card.append(folded);
  sectionsToUpdate.push(reasons => {
    let count = 0;
    for (const {key, article, slot, note} of rows) {
      const reason = reasons.get(key);
      note.hidden = !reason;
      note.textContent = reason ? "暂不生效 · " + reason : "";
      // 只移动受影响的原节点，保留焦点、草稿和撤销操作。首个子元素是折叠标题。
      if (reason && !filtered) {
        count++;
        const here = folded.children[count];
        if (article !== here) folded.insertBefore(article, here || null);
      } else if (article.parentNode === folded) {
        slot.after(article);
      }
    }
    folded.hidden = count === 0;
    if (!count) folded.open = false;
    folded.firstChild.textContent = "暂不生效的设置（" + count + "）";
    extra.hidden = !extra.querySelector("article");
    const step = card.querySelector(".decision-step");
    if (step) step.hidden = reasons.has("on_demand_use_decision");
  });
}

function choose(name) {
  group.value = name;
  query.value = "";
  changed.checked = false;
  render();
}

function locateSetting(section, key) {
  document.getElementById("review").close();
  choose(section.name);
  const article = Array.from(settings.querySelectorAll("article")).find(a => a.dataset.setting === key);
  if (!article) return;
  const parent = article.closest("details");
  if (parent) parent.open = true;
  article.tabIndex = -1;
  article.focus({preventScroll: true});
  article.scrollIntoView({block: "center"});
}

function toggleHealth(open) {
  savedHealth.hidden = !open;
  healthToggle.setAttribute("aria-expanded", String(open));
}
healthToggle.onclick = () => toggleHealth(savedHealth.hidden);

function healthPanel(issues, draft = false) {
  const panel = element(draft ? "details" : "section", undefined, "health");
  const summary = element(draft ? "summary" : "h2");
  panel.append(summary);
  let count = 0;
  for (const issue of issues || []) {
    const section = groups.find(s => s.rows.some(r => r.key === issue.key));
    if (!section) continue;
    const field = section.rows.find(r => r.key === issue.key);
    const label = titles[field.key] || field.label;
    const line = element("div", undefined, "health-item");
    const message = element("p");
    message.append(element("strong", label + "　"), issue.message);
    const locate = element("button", "定位");
    locate.type = "button";
    locate.setAttribute("aria-label", "定位到" + label);
    locate.onclick = () => {
      toggleHealth(false);
      locateSetting(section, field.key);
    };
    line.append(message, locate);
    panel.append(line);
    count++;
  }
  if (!draft) {
    toggleHealth(false);
    healthToggle.hidden = !count;
    healthToggle.textContent = count + " 项提醒";
    healthToggle.setAttribute("aria-label", "已保存配置有 " + count + " 项提醒");
  }
  if (!count) return document.createDocumentFragment();
  summary.textContent = (draft ? "当前草稿" : "已保存配置") + " · " + count + " 项提醒";
  panel.append(element("p", "仅检查本地配置和已加载的模型，未发起调用。会话设置可能不同。", "note"));
  return panel;
}

function showGroups(sections, health) {
  groups = sections;
  trialModes.hidden = !editor.revision();
  trialTts.replaceChildren(...Array.from(document.getElementById("studioTts").options, o => o.cloneNode(true)));
  trialTts.selectedIndex = 0;
  trialModes.lastElementChild.hidden = !Array.from(trialTts.options).some(o => o.value);
  setTrialMode("local");
  savedHealth.replaceChildren(healthPanel(health));
  const previous = initial ? "按需触发" : group.value;
  initial = false;
  for (const option of group.querySelectorAll("[data-section]")) option.remove();
  overview.replaceChildren();
  tabs.replaceChildren();
  for (const section of groups) {
    const name = labels[section.name] || section.name;
    const option = new Option(name, section.name);
    option.dataset.section = section.scope;
    group.add(option);
    const tab = element("button", name);
    if (section.scope === "minimax") tab.append(element("span", "专属", "exclusive"));
    tab.value = section.name;
    tab.onclick = () => choose(section.name);
    tabs.append(tab);
    if (!section.summary) continue;
    const line = element("p");
    line.dataset.scope = section.scope;
    const button = element("button", name);
    button.type = "button";
    button.onclick = () => { choose(section.name); window.scrollTo(0, 0); };
    line.append(button, element("span", section.summary));
    overview.append(line);
  }
  group.value = previous;
  render();
}

function render() {
  updateToolbar();
  if (!groups.length) return;
  const term = query.value.trim().toLowerCase();
  const commonOnly = group.value === "common";
  const across = term || commonOnly || !group.value;
  for (const tab of tabs.children) tab.setAttribute("aria-pressed", String(!across && tab.value === group.value));
  for (const line of overview.children) line.hidden = commonOnly && line.dataset.scope === "minimax";
  settings.replaceChildren();
  sectionsToUpdate.length = 0;
  const reasons = dependencyState();
  const filtered = !!term || changed.checked;
  let visible = 0;
  for (const section of groups) {
    if (commonOnly ? section.scope === "minimax" : !across && group.value !== section.name) continue;
    const fields = section.rows.filter(field => (!changed.checked || field.changed) &&
      [section.name, labels[section.name], field.label, titles[field.key], hints[field.key], field.key, field.hint, reasons.get(field.key)]
        .some(v => v?.toLowerCase().includes(term)));
    if (!fields.length) continue;
    visible += fields.length;
    const card = element("section", undefined, "card");
    const intent = section.name === "按需触发";
    const mini = section.scope === "minimax";
    const split = (intent || mini) && !filtered;
    const heading = element("h2", split ? (mini ? "情绪判断" : "识别语音请求") : section.name);
    if (split) heading.prepend(element("span", "01", "step"));
    card.append(heading);
    if (mini) card.append(element("p", "仅适用于 MiniMax TTS API。情绪判断控制整句语气，语气标签控制局部表现。", "scope"));
    const extra = disclosure(section.name, intent ? "正则与高级规则" : "高级设置", "advanced");
    const rows = [];
    for (const field of fields) {
      if (split && field.key === (mini ? "emotion_prompt_enable" : "on_demand_use_decision")) {
        if (mini && extra.childElementCount > 1) card.append(extra);
        const h = element("h2", mini ? "语音表现" : "判断是否需要语音", mini ? "" : "decision-step");
        h.prepend(element("span", "02", "step"));
        card.append(h);
      }
      const target = !filtered && advanced.has(field.key) ? extra : card;
      const article = renderField(field);
      const slot = document.createComment(field.key);
      const note = element("p", "", "inactive");
      article.lastChild.before(note);
      target.append(slot, article);
      rows.push({key: field.key, article, slot, note});
    }
    if (!extra.parentNode && extra.childElementCount > 1) card.append(extra);
    linkSection(card, section, rows, extra, filtered);
    settings.append(card);
  }
  refreshDependencies(reasons);
  const amount = visible + " 项" + (term ? "匹配" : "设置");
  statusLine.textContent = visible ? (term ? (commonOnly ? "通用搜索 · " : "全局搜索 · ") : "") + amount : "没有匹配项";
  if (!visible) {
    const clear = element("button", "重置筛选");
    clear.onclick = () => choose("按需触发");
    const empty = element("div", "没有匹配的设置。", "empty card");
    empty.append(clear);
    settings.append(empty);
  }
}

jump.onclick = () => {
  tester.open = true;
  tester.scrollIntoView({block: "start"});
  trial.focus({preventScroll: true});
};
document.getElementById("backToSettings").onclick = () => {
  window.scrollTo(0, 0);
  group.focus({preventScroll: true});
};

function setTrialMode(mode) {
  trialMode = mode;
  for (const button of trialModes.children) button.setAttribute("aria-pressed", String(mode === button.value));
  document.getElementById("trialFull").hidden = mode !== "full";
  document.getElementById("trialBadge").textContent = mode === "local" ? "不调用模型" : "可能计费";
  document.getElementById("trialAction").textContent = {
    local: "本地测试", model: "运行模型测试", full: "模拟至合成前",
  }[mode];
  resetResult();
}
for (const button of trialModes.children) button.onclick = () => setTrialMode(button.value);

function privateTrial() {
  return mention.value === "无" && reply.value === "无" && !trialGroup.checked;
}

function resetResult() {
  testId++;
  result.replaceChildren();
  document.getElementById("trialGroupLabel").hidden = mention.value !== "无" || reply.value !== "无";
  const cost = document.getElementById("trialCost");
  cost.hidden = trialMode === "local";
  if (!cost.hidden) {
    const values = effectiveSettings();
    const judge = values.get("on_demand_decision_provider") || "默认判断模型";
    const enabled = values.get("enabled") && values.get("on_demand") && values.get("on_demand_use_decision");
    cost.textContent = (enabled
      ? "仅在规则需要时，将模拟消息" + (privateTrial() ? "" : "、群聊对象和机器人别名") + "发给「" + judge + "」。"
      : "当前设置不会调用语音请求判断模型。")
      + (trialMode === "full" ? "可能将台词发给翻译模型，台词和模拟上文发给情绪模型。试听另计。"
        + (values.get("anchor_whitelist")?.length ? "完整模拟忽略翻译白名单。" : "") : "");
    if (trialMode === "full" && !trialTts.value) cost.textContent += "请先选择已加载的 TTS。";
  }
  runTest.disabled = !trial.value.trim() || (trialMode === "full" && (!trialAnswer.value.trim() || !trialTts.value));
}

function renderTest(data) {
  const reasons = {
    disabled: "按需触发已关闭",
    plugin_off: "插件总开关已关闭",
    skip: "命令消息跳过按需判断",
    refused: "明确要求文字或拒绝语音",
    excluded: "命中排除规则，跳过按需触发",
    other_member: "只 @ 了其他群成员，未点名助手，跳过按需触发",
    trigger: "命中明确的语音请求",
    ambiguous: "命中触发说法，但可能只是在讨论或复述",
    cue: "只命中短消息中的语音线索",
    none: "未命中触发说法或可用的短消息线索",
  };
  if (!Object.hasOwn(reasons, data?.reason)) throw new Error("invalid result");
  const normal = data.probability > 0
    ? "按普通回复处理，符合条件时仍有 " + Number((data.probability * 100).toPrecision(6)) + "% 概率转语音"
    : "按普通回复处理，普通语音概率为 0%";
  const local = data.reason === "plugin_off" ? "本插件不处理此消息"
    : data.reason === "refused" ? "本轮只发文字，跳过普通概率"
    : data.fallback ? "按需触发，跳过普通概率" : normal;
  const decision = data.decision;
  const preview = data.preview;
  const applied = data.mode ? data.force : data.fallback;
  let heading = data.would_judge ? "实际运行时需由判断模型确认" : local;
  if (decision) heading = applied ? "按需触发，跳过普通概率" : normal;
  if (data.stop) heading = "未进入合成";
  if (preview) heading = !applied && data.probability < 1 ? "普通概率命中时可合成" : "已通过模拟，尚未合成";
  const list = element("dl");
  function item(label, value) {
    list.append(element("dt", label), element("dd", value));
  }
  item("本地规则", reasons[data.reason] + (data.matched ? " · " + data.matched : ""));
  if (decision) {
    const status = {timeout: "判断超时", failed: "判断失败", unavailable: "判断服务不可用"};
    item("判断模型", decision.provider || "默认判断模型");
    if (decision.status === "ok") {
      const score = decision.score == null ? "未提供概率" : "概率 " + Number(decision.score.toPrecision(6));
      item("模型结果", (applied ? "确认" : "否定") + " · " + score + " · 阈值 " + decision.threshold);
    } else {
      item("回退原因", status[decision.status] + "，沿用本地结果");
    }
  } else {
    item("判断模型", data.would_judge
      ? (data.reason === "cue" ? "短消息线索兜底" : "正则命中后复核") + "（本次未调用）"
      : "跳过");
  }
  if (!data.mode && data.would_judge) {
    item("模型确认", "按需触发，跳过普通概率");
    item("模型否定", normal);
    item("超时或服务不可用", local);
  }
  item("引用朗读", data.read_quote ? "若触发成功且有可读引用，将附上引用内容" : "不附加引用内容");
  if (data.mode === "full" && (preview || data.stop)) {
    item("普通概率", applied ? "按需触发，跳过概率" : Number((data.probability * 100).toPrecision(6)) + "%");
    if (data.stop) item("停止原因", data.stop);
    if (preview) {
      item("清理后 " + preview.length + " 字", preview.clean);
      item("翻译", preview.translator ? preview.language + " · " + preview.translator + " · " + preview.spoken : "关闭，朗读原文");
      item("情绪", preview.emotion || (preview.judged ? "判断不可用，沿用提供商设置" : "沿用提供商设置"));
      item("合成目标", trialTts.value);
    }
  }
  const flow = element("ol", undefined, "flow");
  const outcome = data.reason === "plugin_off" ? "不处理" : data.reason === "refused" ? "仅文字"
    : applied ? "按需触发" : "普通回复";
  const phase = decision ? (decision.status === "ok" ? "模型判断" : "本地回退")
    : data.would_judge ? "需模型确认" : "跳过模型";
  flow.append(element("li", "本地识别"), element("li", phase),
    element("li", !data.mode && data.would_judge ? "按结果处理" : outcome));
  result.replaceChildren(flow, element("strong", heading), list);
  if (preview) {
    const listen = element("button", "生成试听（调用 TTS）", "primary");
    listen.onclick = () => studio.listen(preview, trialTts.value, trialAnswer.value, trial.value.trim(),
      privateTrial() ? "私聊" : "群聊");
    result.append(listen);
  }
}

async function testIntent() {
  const text = trial.value.trim();
  if (!text || runTest.disabled) return;
  const id = ++testId;
  runTest.disabled = true;
  result.textContent = trialMode === "local" ? "正在检查本地规则…" : "正在按配置模拟，请稍候…";
  try {
    const payload = privateTrial()
      ? {text} : {text, mention: mention.value, reply: reply.value};
    const draft = editor.draft();
    if (draft) payload.draft = draft;
    if (trialMode !== "local") {
      payload.mode = trialMode;
      payload.draft ||= {revision: editor.revision(), changes: {}};
      if (trialMode === "full") Object.assign(payload, {answer: trialAnswer.value, tts: trialTts.value});
    }
    const data = await panelPost("intent-test", payload, trialMode === "full" ? 90000 : 10000);
    if (id === testId) {
      if (data.error) result.textContent = data.error;
      else renderTest(data);
    }
  } catch {
    if (id === testId) result.textContent = trialMode === "local" ? "测试失败，请刷新配置后重试。"
      : "未收到测试结果。模型请求可能已发出，请勿连续重试。";
  } finally {
    if (id === testId) runTest.disabled = false;
  }
}

example.addEventListener("change", () => {
  trial.value = example.value;
  resetResult();
});
trial.addEventListener("input", () => {
  example.value = "";
  resetResult();
});
runTest.addEventListener("click", testIntent);
mention.addEventListener("change", resetResult);
reply.addEventListener("change", resetResult);
trialGroup.addEventListener("change", resetResult);
trialAnswer.addEventListener("input", resetResult);
trialTts.addEventListener("change", resetResult);
document.querySelector("#clear").addEventListener("click", () => {
  trial.value = example.value = "";
  mention.value = reply.value = "无";
  trialGroup.checked = false;
  trialAnswer.value = "";
  setTrialMode("local");
  trial.focus();
});

async function load() {
  editor.reset(null);
  jump.hidden = tester.hidden = true;
  tabs.replaceChildren();
  resetResult();
  groups = [];
  toggleHealth(false);
  healthToggle.hidden = true;
  savedHealth.replaceChildren();
  sectionsToUpdate.length = 0;
  document.getElementById("pluginOff").hidden = true;
  updateToolbar();
  overview.replaceChildren();
  settings.replaceChildren();
  if (!bridge?.ready || !bridge.apiGet || window.parent === window) {
    statusLine.textContent = "请从 AstrBot 插件页打开。若面板不支持此功能，请使用原生插件设置。";
    return;
  }
  refresh.disabled = true;
  statusLine.textContent = "正在读取配置…";
  try {
    const data = await withTimeout(bridge.ready().then(() => bridge.apiGet("settings")), 10000);
    if (data?.version !== 1 || !Array.isArray(data.groups) || !data.groups.length) {
      throw new Error("unsupported response");
    }
    editor.reset(bridge.apiPost && data.editor);
    studio.configure(data.tts);
    showGroups(data.groups, data.health);
    jump.hidden = tester.hidden = !bridge.apiPost;
  } catch {
    groups = [];
    updateToolbar();
    overview.replaceChildren();
    settings.replaceChildren();
    statusLine.textContent = "读取失败。请检查面板登录状态和插件是否启用，然后刷新。原生插件设置仍可使用。";
  } finally {
    refresh.disabled = false;
  }
}

query.addEventListener("input", render);
group.addEventListener("change", () => { query.value = ""; render(); });
changed.addEventListener("change", render);
refresh.addEventListener("click", load);
load();
