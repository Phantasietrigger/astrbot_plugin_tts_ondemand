"use strict";

// 正文只在主动打开的窗口和用户保留的草稿中使用，绝不加入设置快照。
const templateEditor = (() => {
  const get = id => document.getElementById("template" + id);
  const dialog = get("Editor"), input = get("Text"), apply = get("Apply");
  const examples = {
    "{text}": "雨停啦，出门记得带伞。",
    "{list}": "- 5 分钟前：「我快到了。」\n- 1 分钟前：「在门口等你。」",
  };
  const help = {
    on_demand_hint: "确认需要语音回复时，追加到聊天模型的系统提示词。没有替换变量。",
    quote_note_template: "匹配到引用的语音时，追加到用户消息。{text} 代表这条语音的内容。",
    recent_note_template: "需要补充最近语音时，追加到用户消息。{list} 代表带时间的语音列表。",
  };
  let session;

  function refresh() {
    const {variable, saved, initial, defaults} = session;
    const value = input.value;
    const missing = variable && !value.includes(variable);
    const issue = !value.trim() ? "正文不能为空，可使用默认值。"
      : /[\x00-\x08\x0b\x0c\x0e-\x1f\uD800-\uDFFF]/u.test(value) ? "请移除无效字符。"
      : missing ? "请保留 " + variable + "，否则语音内容无法填入。" : "";
    const check = get("Check");
    check.textContent = issue || Array.from(value).length + " 字 · " +
      (value !== value.trim() ? "生效时会去掉首尾空白" : "格式检查通过");
    check.classList.toggle("invalid", !!issue);
    input.setAttribute("aria-invalid", String(!!issue));
    apply.disabled = value === initial || (!!issue && value !== saved);
    apply.textContent = value === saved && initial !== saved ? "撤销此项草稿" : "加入草稿";
    get("Restore").disabled = value === saved;
    get("Default").disabled = value === defaults;
    get("Insert").hidden = !missing;
    const text = value.trim() || defaults;
    get("Preview").textContent = variable ? text.replaceAll(variable, examples[variable]) : text;
    get("Discard").hidden = true;
  }

  function close() {
    session = null;
    input.value = "";
    get("Preview").textContent = get("Check").textContent = get("Status").textContent = "";
    get("Form").hidden = get("Footer").hidden = get("Discard").hidden = true;
    get("Example").open = false;
    dialog.close();
  }

  function cancel() {
    if (!session?.ready || input.value === session.initial) return close();
    get("Discard").hidden = false;
    get("Keep").focus();
  }
  dialog.oncancel = event => { event.preventDefault(); cancel(); };
  get("Close").onclick = cancel;
  get("Keep").onclick = () => { get("Discard").hidden = true; input.focus(); };
  get("Leave").onclick = close;
  get("Insert").onclick = () => {
    input.setRangeText(session.variable, input.selectionStart, input.selectionEnd, "end");
    input.focus();
    refresh();
  };
  get("Default").onclick = () => { input.value = session.defaults; refresh(); };
  get("Restore").onclick = () => { input.value = session.saved; refresh(); };
  input.oninput = refresh;
  apply.onclick = () => {
    const {update, saved} = session;
    const value = input.value;
    close();
    update(value === saved ? undefined : value);
  };

  async function open(field, variable, revision, draft, update) {
    const current = session = {variable, update};
    get("Title").textContent = field.label;
    get("Status").textContent = "正在读取这一项正文…";
    dialog.showModal();
    dialog.scrollTop = 0;
    try {
      const data = await panelPost("settings-edit", {action: "template", revision, key: field.key});
      if (session !== current) return;
      if (data.error) {
        get("Status").textContent = data.error;
        return;
      }
      // textarea 将旧配置的 CRLF 统一为 LF。只查看、还原或取消都不应改写磁盘。
      current.saved = data.current.replace(/\r\n?/g, "\n");
      current.defaults = data.default;
      input.value = draft ?? current.saved;
      current.initial = input.value;
      current.ready = true;
      get("Status").textContent = "";
      get("Help").textContent = help[field.key];
      get("Insert").textContent = variable ? "插入 " + variable : "";
      get("Form").hidden = get("Footer").hidden = false;
      refresh();
    } catch {
      if (session === current) get("Status").textContent = "读取失败，请关闭后重试。";
    }
  }
  return {open, close};
})();
