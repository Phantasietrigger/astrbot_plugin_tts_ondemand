"use strict";

const group = document.querySelector("#group");
const query = document.querySelector("#query");
const changed = document.querySelector("#changed");
const refresh = document.querySelector("#refresh");
const statusLine = document.querySelector("#status");
const settings = document.querySelector("#settings");
const overview = document.querySelector("#overview");
const tester = document.querySelector("#tester");
const trial = document.querySelector("#trial");
const example = document.querySelector("#example");
const runTest = document.querySelector("#test");
const result = document.querySelector("#result");
let groups = [];
let testId = 0;

function element(tag, text, className) {
  const el = document.createElement(tag);
  if (text !== undefined) el.textContent = text;
  if (className) el.className = className;
  return el;
}

function valueNode(value) {
  if (Array.isArray(value)) {
    if (!value.length) return element("span", "空列表");
    const details = element("details");
    details.append(element("summary", value.length + " 条，展开查看"));
    const list = element("ul");
    for (const item of value) list.append(element("li", item, "value"));
    details.append(list);
    return details;
  }
  const text = typeof value === "boolean" ? (value ? "开启" : "关闭") : value;
  return element("span", text === "" ? "未指定" : text, "value");
}

function renderField(field) {
  const article = element("article");
  const row = element("div", undefined, "row");
  const title = element("div");
  title.append(element("strong", field.label), element("code", field.key));
  const values = element("div");
  if (field.changed) values.append(element("mark", "非默认"), " ");
  values.append(valueNode(field.current));
  if (field.normalized) {
    const parsed = element("div", "解析后 ");
    parsed.append(valueNode(field.effective));
    values.append(parsed);
  }
  if (field.changed) {
    const base = element("div", "默认 ", "note");
    base.append(valueNode(field.default));
    values.append(base);
  }
  row.append(title, values);
  article.append(row);
  if (field.inactive) article.append(element("p", "当前不生效 · " + field.inactive, "inactive"));
  if (field.hint) article.append(element("p", field.hint, "note"));
  return article;
}

function showGroups(sections) {
  groups = sections;
  const previous = group.value;
  for (const option of group.querySelectorAll("[data-section]")) option.remove();
  overview.replaceChildren();
  for (const section of groups) {
    const option = new Option(section.name, section.name);
    option.dataset.section = section.scope;
    group.add(option);
    if (!section.summary) continue;
    const line = element("p");
    line.dataset.scope = section.scope;
    const button = element("button", section.name);
    button.type = "button";
    button.addEventListener("click", () => {
      group.value = section.name;
      query.value = "";
      changed.checked = false;
      render();
      group.focus();
    });
    line.append(button, element("span", section.summary));
    overview.append(line);
  }
  if (previous === "common" || groups.some(s => s.name === previous)) group.value = previous;
  render();
}

function render() {
  if (!groups.length) return;
  const term = query.value.trim().toLowerCase();
  const commonOnly = group.value === "common";
  for (const line of overview.children) {
    line.hidden = commonOnly && line.dataset.scope === "minimax";
  }
  let total = 0, visible = 0, modified = 0;
  settings.replaceChildren();
  for (const section of groups) {
    const fields = section.rows.filter(field => {
      total++;
      if (field.changed) modified++;
      return (!group.value || group.value === section.name || group.value === section.scope) &&
        (!changed.checked || field.changed) &&
        [section.name, field.label, field.key, field.hint, field.inactive || ""]
          .some(v => v.toLowerCase().includes(term));
    });
    if (!fields.length) continue;
    visible += fields.length;
    settings.append(element("h2", section.name + " · " + fields.length));
    for (const field of fields) settings.append(renderField(field));
  }
  statusLine.textContent = visible
    ? `显示 ${visible} / ${total} 项，全局共 ${modified} 项与默认值不同。`
    : "没有匹配项，请调整筛选条件。";
}

function resetResult() {
  testId++;
  result.replaceChildren();
  runTest.disabled = !trial.value.trim();
}

function renderTest(data) {
  const reasons = {
    disabled: "按需触发已关闭",
    plugin_off: "插件总开关已关闭",
    skip: "命令消息跳过按需判断",
    refused: "明确要求文字或拒绝语音",
    excluded: "命中排除规则，跳过按需触发",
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
  const heading = data.would_judge ? "实际运行时需由判断模型确认" : local;
  const list = element("dl");
  function item(label, value) {
    list.append(element("dt", label), element("dd", value));
  }
  item("本地规则", reasons[data.reason] + (data.matched ? " · " + data.matched : ""));
  item("判断模型", data.would_judge
    ? (data.reason === "cue" ? "短消息线索兜底" : "正则命中后复核") + "（本次未调用）"
    : "跳过");
  if (data.would_judge) {
    item("模型确认", "按需触发，跳过普通概率");
    item("模型否定", normal);
    item("超时或服务不可用", local);
  }
  item("引用朗读", data.read_quote ? "若触发成功且有可读引用，将附上引用内容" : "不附加引用内容");
  result.replaceChildren(element("strong", heading), list);
}

async function testIntent() {
  const text = trial.value.trim();
  if (!text) return;
  const id = ++testId;
  runTest.disabled = true;
  result.textContent = "正在检查本地规则…";
  let timer;
  try {
    const bridge = window.AstrBotPluginView || window.AstrBotPluginPage;
    const data = await Promise.race([
      bridge.apiPost("intent-test", {text}),
      new Promise((_, reject) => { timer = setTimeout(reject, 10000); }),
    ]);
    if (id === testId) renderTest(data);
  } catch {
    if (id === testId) result.textContent = "测试失败，请刷新配置后重试。";
  } finally {
    clearTimeout(timer);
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
document.querySelector("#clear").addEventListener("click", () => {
  trial.value = example.value = "";
  resetResult();
  trial.focus();
});

async function load() {
  const bridge = window.AstrBotPluginView || window.AstrBotPluginPage;
  tester.hidden = true;
  resetResult();
  groups = [];
  overview.replaceChildren();
  settings.replaceChildren();
  if (!bridge?.ready || !bridge.apiGet || window.parent === window) {
    statusLine.textContent = "请从 AstrBot 插件页打开。若面板不支持此功能，请使用原生插件设置。";
    return;
  }
  refresh.disabled = true;
  statusLine.textContent = "正在读取配置…";
  let timer;
  try {
    const data = await Promise.race([
      bridge.ready().then(() => bridge.apiGet("settings")),
      new Promise((_, reject) => { timer = setTimeout(reject, 10000); }),
    ]);
    if (data?.version !== 1 || !Array.isArray(data.groups) || !data.groups.length) {
      throw new Error("unsupported response");
    }
    showGroups(data.groups);
    tester.hidden = !bridge.apiPost;
  } catch {
    groups = [];
    overview.replaceChildren();
    settings.replaceChildren();
    statusLine.textContent = "读取失败。请检查面板登录状态和插件是否启用，然后刷新。原生插件设置仍可使用。";
  } finally {
    clearTimeout(timer);
    refresh.disabled = false;
  }
}

query.addEventListener("input", render);
group.addEventListener("change", render);
changed.addEventListener("change", render);
refresh.addEventListener("click", load);
load();
