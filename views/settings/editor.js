"use strict";

// 草稿只存在当前页面。通过筛选或切换分组时仍以字段名保留编辑值。
const editor = (() => {
  const get = id => document.getElementById(id);
  const bar = get("editBar"), notice = get("editStatus"), review = get("review");
  const save = get("saveSettings"), check = get("reviewEdit"), savedNotice = get("saveNotice");
  const cancel = get("cancelEdit"), test = get("testDraft");
  const originalNote = get("trialNote").textContent;
  let meta, busy = false, noticeTimer;
  const changes = new Map();
  const fallbackLists = ["on_demand_patterns", "on_demand_exclude", "disgusted_keywords"];
  const lineTypes = ["names", "regex", "lines", "pairs", "emotions"];

  function help(key, spec) {
    if (spec.type === "provider") {
      const kind = spec.kind === "chat" ? "对话" : "判断";
      return spec.options.length ? "只列出已加载的" + kind + "模型 ID。"
        : "未找到已加载的" + kind + "模型。可在 AstrBot 服务提供商中配置后刷新。";
    }
    if (spec.type === "names") return "每行一个，首行为主昵称，最多 32 个。";
    if (key === "anchor_whitelist") return "每行一个。群聊填群号，私聊填「私聊:用户ID」。";
    if (spec.type === "pairs" || spec.type === "emotions") {
      return (spec.type === "pairs" ? "每行一组，按顺序匹配。清空后不匹配关键词。" : "每行一个情绪名。")
        + "可用 " + spec.emotions.join("、");
    }
    if (!lineTypes.includes(spec.type)) return "";
    const format = spec.type === "regex" ? "每行一条 Python 正则，保留空格和反斜杠。" : "每行一项。";
    return format + (fallbackLists.includes(key) ? "清空后使用内置规则。" : "清空后不匹配任何内容。");
  }

  function update(message) {
    const dirty = changes.size > 0;
    const showingBar = dirty && bar.hidden;
    save.hidden = !meta;
    save.disabled = check.disabled = busy || !dirty;
    bar.hidden = !dirty;
    savedNotice.textContent = "";
    const hasTestSettings = Array.from(changes.keys()).some(key => meta.fields[key].type !== "template");
    test.disabled = busy || !hasTestSettings;
    get("refresh").disabled = dirty || busy;
    get("openStudio").disabled = busy;
    cancel.disabled = busy;
    get("trialNote").textContent = hasTestSettings
      ? "使用未保存的草稿，不发送聊天消息。测试不使用提示词和记忆模板正文。"
      : changes.size ? "提示词和记忆模板请在编辑窗口预览。此处仍使用已保存的设置。" : originalNote;
    notice.textContent = message || (dirty ? changes.size + " 项未保存" : "");
    // 首次修改靠近屏幕底部的控件时，只让出操作栏实际遮住的部分。
    if (showingBar && document.activeElement.closest("#settings")) {
      const rect = document.activeElement.getBoundingClientRect();
      const overlap = rect.bottom + 8 - bar.getBoundingClientRect().top;
      if (overlap > 0 && rect.top > 0) window.scrollBy(0, Math.min(overlap, rect.top));
    }
  }

  function reset(info) {
    templateEditor.close();
    meta = info;
    if (!info) studio.configure();
    busy = false;
    changes.clear();
    review.close();
    review.replaceChildren();
    get("editorHint").textContent = info
      ? "保存后对使用本插件的会话生效。提示词和记忆模板仅在点击编辑正文时读取。"
      : "当前仅支持查看，请在 AstrBot 原生插件设置中修改。";
    update();
    resetResult();
  }

  function fieldControl(field, article, more) {
    const spec = meta?.fields?.[field.key];
    if (!spec) return null;
    const box = element("div", undefined, "control");
    const key = field.key;
    if (spec.type === "template") {
      const open = action(changes.has(key) ? "编辑草稿" : "编辑正文", () => {
        templateEditor.open(field, spec.variable, meta.revision, changes.get(key), value => {
          if (value === undefined) changes.delete(key);
          else changes.set(key, value);
          update();
          render();
          get("edit-" + key)?.focus({preventScroll: true});
        });
      });
      open.id = "edit-" + key;
      open.disabled = busy;
      article.classList.toggle("dirty", changes.has(key));
      box.append(open);
      return box;
    }
    const multiline = lineTypes.includes(spec.type);
    if (multiline && Array.isArray(field.current) && field.current.some(s => /[\r\n]/.test(s))) {
      return element("p", "已有条目内部包含换行，请在原生设置中编辑，以免拆分内容。", "note");
    }
    const input = element(multiline ? "textarea" :
      ["select", "provider"].includes(spec.type) ? "select" : "input");
    input.setAttribute("aria-label", field.label);
    input.id = "edit-" + key;
    input.disabled = busy;
    if (spec.type === "bool") {
      input.type = "checkbox";
      input.setAttribute("role", "switch");
    } else if (spec.type === "provider") {
      input.add(new Option(spec.kind === "chat" ? "跟随会话对话模型" : "使用默认判断模型", ""));
      const current = field.current;
      if (current && !spec.options.includes(current)) {
        const old = new Option(current + "（未加载，保留原值）", current);
        old.disabled = true;
        input.add(old);
      }
      for (const id of spec.options) input.add(new Option(id, id));
    } else if (spec.type === "select") {
      for (const opt of spec.options) input.add(new Option(optionText(key, opt), opt));
    } else if (multiline) {
      input.spellcheck = false;
      input.rows = Math.min(8, Math.max(3, field.current?.length || 0));
      if (spec.type === "regex") {
        input.wrap = "off";
        input.className = "regex";
      }
    } else {
      input.type = "number";
      input.step = spec.type === "int" ? "1" : "any";
      input.min = spec.min;
      if (spec.max !== null) input.max = spec.max;
      input.required = true;
    }
    let slider;
    if (input.type === "number" && spec.max !== null && spec.max <= 1) {
      slider = element("input");
      slider.type = "range";
      slider.disabled = busy;
      slider.min = spec.min;
      slider.max = spec.max;
      slider.step = "0.01";
      slider.setAttribute("aria-label", field.label + " 滑杆");
      slider.oninput = () => {
        input.value = Number(slider.value).toFixed(2);
        input.dispatchEvent(new Event("input"));
      };
      box.append(slider);
    }
    function display(value) {
      if (spec.type === "bool") input.checked = !!value;
      else input.value = Array.isArray(value) ? value.join("\n") : value ?? "";
      if (slider) slider.value = input.value;
    }
    const saved = Array.isArray(field.current) || spec.type === "provider" || !field.normalized
      ? field.current : field.effective;
    display(changes.has(key) ? changes.get(key) : saved);
    const undo = element("button", "撤销");
    const defaults = element("button", "用默认值");
    defaults.type = undo.type = "button";
    defaults.disabled = busy;
    function mark() {
      undo.disabled = busy || !changes.has(key);
      article.classList.toggle("dirty", changes.has(key));
    }
    function change(value) {
      if (JSON.stringify(value) === JSON.stringify(field.current)) changes.delete(key);
      else changes.set(key, value);
      mark();
      update();
      resetResult();
      if (spec.type === "bool" || spec.type === "select") refreshDependencies();
    }
    input.addEventListener("input", () => {
      if (slider && input.validity.valid) slider.value = input.value;
      if (spec.type === "bool") change(input.checked);
      else if (multiline) change(input.value ? input.value.split("\n") : []);
      else if (input.type === "number") change(input.value === "" ? null : input.valueAsNumber);
      else change(input.value);
    });
    undo.onclick = () => { display(saved); change(field.current); };
    defaults.onclick = () => { display(field.default); change(field.default); };
    mark();
    box.append(input);
    const actions = element("div", undefined, "tools");
    actions.append(defaults, undo);
    more.append(actions);
    const hint = help(key, spec);
    if (hint) (multiline ? box : more).append(element("small", hint));
    if (input.type === "number" && spec.max !== null) {
      more.append(element("small", "范围 " + spec.min + " – " + spec.max));
    }
    return box;
  }

  // 触发测试与试听不需要聊天提示词。仅核对和保存主动提交正文。
  function draft(includeTemplates = false) {
    if (!changes.size) return null;
    const patch = {};
    for (const [key, value] of changes) {
      if (!includeTemplates && meta.fields[key].type === "template") continue;
      patch[key] = value;
      if (meta.fields[key].type === "names") {
        patch[key] = [...new Set(value.map(s => s.trim()).filter(Boolean))];
      }
    }
    return Object.keys(patch).length ? {revision: meta.revision, changes: patch} : null;
  }

  function action(label, fn, primary = false) {
    const b = element("button", label, primary ? "primary" : undefined);
    b.type = "button";
    b.onclick = fn;
    return b;
  }

  function panel(title, ...children) {
    const heading = element("h2", title);
    heading.id = "reviewTitle";
    heading.tabIndex = -1;
    heading.autofocus = true;
    review.replaceChildren(heading, ...children);
    review.showModal();
    review.scrollTop = 0;
  }

  function reviewChanges(data) {
    const list = element("ul");
    function display(value) {
      if (!Array.isArray(value) || !value.length) return valueNode(value);
      const rows = element("ol", undefined, "review-lines");
      for (const row of value) rows.append(element("li", row, "value"));
      return rows;
    }
    for (const section of data.preview.groups) {
      for (const field of section.rows) {
        if (!Object.hasOwn(data.changes, field.key)) continue;
        const original = groups.find(g => g.name === section.name).rows.find(r => r.key === field.key);
        const item = element("li");
        item.append(element("strong", field.label + "　"));
        if (meta.fields[field.key].type === "template") {
          item.append("正文已修改 · " + Array.from(changes.get(field.key)).length + " 字");
          item.append(action("核对正文", () => {
            locateSetting(section, field.key);
            get("edit-" + field.key).click();
          }));
        } else if (Array.isArray(field.current)) {
          const pair = element("div", undefined, "row");
          const before = element("div", "已保存　"), after = element("div", "修改后　");
          before.append(display(original.current));
          after.append(display(field.current));
          pair.append(before, after);
          item.append(pair);
          if (field.normalized) item.append("实际使用 ", valueNode(field.effective));
          if (meta.fields[field.key].type === "regex" && field.current.length) {
            item.append(element("div", "已检查正则语法。请确认规则在实际消息中匹配及时，避免拖慢聊天。", "note"));
          }
        } else {
          item.append(valueNode(original.current, field.key), " → ", valueNode(field.current, field.key));
        }
        if (["memory_size", "memory_keep_hours"].includes(field.key) && field.current < original.effective) {
          item.append(element("div", "缩小范围可能清理较早的语音记录。"));
        }
        if (["memory_persist", "voice_memory"].includes(field.key) && field.current) {
          item.append(element("div", "只在插件启动时读回磁盘记录。若启动时未读入记录，新写入可能覆盖旧文件。"));
        }
        if (field.inactive) item.append(element("div", "暂不生效 · " + field.inactive, "note"));
        list.append(item);
      }
    }
    if (!list.children.length) {
      update("整理后的草稿与已保存的配置相同。");
      return;
    }
    const buttons = element("div", undefined, "tools");
    buttons.append(action("确认保存", () => submit("save"), true),
      action("继续编辑", () => review.close()));
    panel("核对 " + list.children.length + " 项修改", list, healthPanel(data.preview.health, true),
      element("p", "保存将更新插件配置，后续消息按新设置处理。"), buttons);
  }

  async function submit(kind) {
    if (!changes.size || busy) return;
    const payload = {action: kind, ...draft(true)};
    if (new TextEncoder().encode(JSON.stringify(payload)).length > 32768) {
      update("修改超过 32 KB，请缩短正文或分批保存。");
      return;
    }
    busy = true;
    review.close();
    render();
    update(kind === "save" ? "正在保存…" : "正在检查草稿…");
    try {
      const data = await panelPost("settings-edit", payload);
      busy = false;
      if (data.error) {
        update(data.error);
        if (data.conflict) panel("配置已更新", element("p", "放弃草稿后可重新读取最新设置。"),
          action("放弃草稿并刷新", load, true), action("继续编辑", () => review.close()));
      } else if (kind === "preview") {
        update();
        reviewChanges(data);
      } else {
        reset(data.editor);
        studio.configure(data.tts);
        showGroups(data.groups, data.health);
        savedNotice.textContent = "已保存，后续消息按新设置处理。";
        clearTimeout(noticeTimer);
        noticeTimer = setTimeout(() => { savedNotice.textContent = ""; }, 3000);
      }
    } catch {
      busy = false;
      update(kind === "save" ? "未能确认保存结果。请刷新核对，草稿暂时保留。" : "检查失败，请重试。");
    } finally {
      render();
    }
  }

  save.onclick = check.onclick = () => submit("preview");
  test.onclick = () => jump.click();
  cancel.onclick = () => {
    function discard() { reset(meta); render(); }
    const buttons = element("div", undefined, "tools");
    buttons.append(action("放弃草稿", discard), action("继续编辑", () => review.close()));
    panel("放弃未保存的修改？", buttons);
  };
  window.addEventListener("beforeunload", event => {
    if (changes.size) { event.preventDefault(); event.returnValue = true; }
  });
  function effective(field) {
    return changes.has(field.key) ? changes.get(field.key) : field.effective;
  }
  return {reset, fieldControl, draft, effective, revision: () => meta?.revision,
    options: key => meta?.fields[key]?.options || []};
})();
