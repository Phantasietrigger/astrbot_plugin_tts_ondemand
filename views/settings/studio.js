"use strict";

const studio = (() => {
  const el = id => document.getElementById(id);
  const modal = el("studio"), open = el("openStudio"), tts = el("studioTts");
  const text = el("studioText"), scene = el("studioScene"), message = el("studioMessage");
  const status = el("studioStatus"), result = el("studioResult");
  const prepare = el("studioPrepare"), speak = el("studioSpeak");
  const mode = el("studioMode"), tracks = el("studioTracks"), timing = el("studioTiming");
  const language = el("studioLanguage"), translator = el("studioTranslator"), restore = el("studioRestore");
  const other = el("studioCompare"), voice = el("studioVoice"), judgeModel = el("studioJudge");
  const speed = el("studioSpeed"), pitch = el("studioPitch"), voiceReset = el("studioVoiceReset");
  const names = {happy:"开心", sad:"悲伤", angry:"生气", fearful:"害怕", disgusted:"反感",
    surprised:"惊讶", calm:"平静", fluent:"流畅", whisper:"耳语", auto:"Auto"};
  const clips = [];
  const audio = el("studioAudio"), download = el("studioDownload"), player = el("studioPlayer");
  const waveform = el("waveform"), canvas = el("peaks"), seek = el("seek");
  let peaks = null;
  let url = null, prepared = null, second = null, generation = 0, busy = false;

  function draw() {
    if (!peaks) return;
    const progress = Number.isFinite(audio.duration) && audio.duration > 0
      ? audio.currentTime / audio.duration : 0;
    seek.value = Math.round(progress * 1000);
    seek.setAttribute("aria-valuetext", Math.round(progress * 100) + "%");
    const ctx = canvas.getContext("2d");
    ctx.clearRect(0, 0, canvas.width, canvas.height);
    const width = canvas.width / peaks.length;
    peaks.forEach((peak, i) => {
      const height = Math.max(3, peak * canvas.height);
      ctx.fillStyle = i < progress * peaks.length ? "#76efdb" : "#409891";
      ctx.fillRect(i * width, (canvas.height - height) / 2, width - 3, height);
    });
  }

  async function decodePeaks(bytes, source) {
    // Web Audio codec support varies. Playback and download work independently.
    try {
      const decoder = new OfflineAudioContext(1, 1, 16000);
      const buffer = await decoder.decodeAudioData(bytes.buffer);
      if (source !== url || !modal.open) return;
      const bars = new Float32Array(105);
      for (let channel = 0; channel < buffer.numberOfChannels; channel++) {
        const samples = buffer.getChannelData(channel);
        for (let i = 0; i < samples.length; i++) {
          const bin = Math.floor(i * bars.length / samples.length);
          bars[bin] = Math.max(bars[bin], Math.abs(samples[i]));
        }
      }
      const max = Math.max(0.001, ...bars);
      peaks = bars.map(value => value / max);
      draw();
      waveform.hidden = false;
      player.scrollIntoView({block: "nearest"});
    } catch {
      if (source === url) peaks = null;
    }
  }

  audio.ontimeupdate = audio.onloadedmetadata = audio.onseeked = draw;
  seek.oninput = () => {
    if (Number.isFinite(audio.duration)) audio.currentTime = audio.duration * seek.value / 1000;
    draw();
  };

  function configure(providers) {
    if (modal.open) close();
    open.hidden = !Array.isArray(providers);
    tts.replaceChildren();
    if (open.hidden) return;
    for (const p of providers) {
      const option = new Option(p.id + (p.minimax ? " · MiniMax" : ""), p.id);
      option.dataset.minimax = String(p.minimax);
      option.dataset.emotions = (p.emotions || []).join(",");
      option.dataset.speed = p.speed ?? 1;
      option.dataset.pitch = p.pitch ?? 0;
      tts.add(option);
    }
    if (!providers.length) tts.add(new Option("未加载 TTS，仅预览台词", ""));
    if (providers.length > 1) tts.add(new Option("请先选择 TTS", ""), 0);
    tts.selectedIndex = 0;
  }

  function initTranslation() {
    const values = effectiveSettings();
    const languages = editor.options("anchor_language");
    const providers = editor.options("anchor_provider");
    const current = values.get("anchor_provider") || "";
    language.replaceChildren(...languages.map(id => new Option(id === "关闭" ? "原文朗读" : id, id)));
    language.value = values.get("anchor_language");
    translator.replaceChildren(new Option("全局默认对话模型", ""));
    if (current && !providers.includes(current)) {
      translator.add(new Option(current + "（未加载）", current));
    }
    for (const id of providers) translator.add(new Option(id, id));
    translator.value = current;
    other.replaceChildren(new Option("不对比", ""));
    for (const id of providers) other.add(new Option(id, id));
  }

  function initVoice() {
    const settings = tts.selectedOptions[0]?.dataset;
    voice.hidden = settings?.minimax !== "true";
    speed.value = settings?.speed ?? 1;
    pitch.value = settings?.pitch ?? 0;
    // 按滑块实际显示的精度比较，未调节时保留提供商的原始精度。
    speed.defaultValue = speed.value;
    pitch.defaultValue = pitch.value;
    const current = effectiveSettings().get("minimax_emotion_judge_provider") || "默认判断模型";
    judgeModel.replaceChildren(new Option("跟随设置 · " + current, ""), new Option("使用默认判断模型", ""));
    for (const id of editor.options("minimax_emotion_judge_provider")) judgeModel.add(new Option(id, id));
  }

  function tuning() {
    const values = {};
    if (!voice.hidden) {
      if (+speed.value !== +speed.defaultValue) values.speed = +speed.value;
      if (+pitch.value !== +pitch.defaultValue) values.pitch = +pitch.value;
    }
    return values;
  }

  function useJudge() {
    return !voice.hidden && !el("studioJudgeLabel").hidden && judgeModel.selectedIndex > 0;
  }

  function showVoice() {
    const rate = Number(speed.value).toFixed(2) + "×";
    const tone = (+pitch.value > 0 ? "+" : "") + pitch.value;
    el("speedValue").textContent = rate;
    el("pitchValue").textContent = tone;
    voiceReset.hidden = !useJudge() && !Object.keys(tuning()).length;
    el("studioVoicePlan").textContent = rate + " · 音调 " + tone + (voiceReset.hidden ? "" : "（临时）");
  }

  function retune() {
    showVoice();
    dropAudio();
    showTiming();
    status.textContent = prepared ? "已保留预览，生成试听即可听到调整效果。" : "";
    update();
  }

  // 只叠加到试听请求。预览和合成必须使用同一目标语言。
  function translationChanges() {
    const values = effectiveSettings();
    const changes = {};
    if (language.value && language.value !== values.get("anchor_language")) {
      changes.anchor_language = language.value;
    }
    if (language.value !== "关闭" && translator.value !== (values.get("anchor_provider") || "")) {
      changes.anchor_provider = translator.value;
    }
    return changes;
  }

  function selectMode() {
    const option = tts.selectedOptions[0];
    initVoice();
    el("studioModeLabel").hidden = option?.dataset.minimax !== "true";
    mode.replaceChildren(new Option("跟随插件配置", "config"));
    if (!el("studioModeLabel").hidden) {
      mode.add(new Option("对比 · Auto 与判断模型", "compare"));
      mode.add(new Option("Auto · 由 MiniMax 自行演绎", "auto"));
      for (const key of (option.dataset.emotions || "").split(",")) {
        if (Object.hasOwn(names, key)) mode.add(new Option(names[key] + " · " + key, key));
      }
    }
    plan();
  }

  function dropAudio(clear = true) {
    peaks = null;
    waveform.hidden = true;
    canvas.getContext("2d")?.clearRect(0, 0, canvas.width, canvas.height);
    seek.value = 0;
    if (url) {
      audio.pause();
      audio.removeAttribute("src");
      audio.load();
      download.removeAttribute("href");
      URL.revokeObjectURL(url);
      url = null;
    }
    player.hidden = true;
    el("studioSize").textContent = "";
    if (clear) {
      clips.length = 0;
      tracks.replaceChildren();
      tracks.hidden = true;
    }
  }

  function variants() {
    const first = {text: prepared?.spoken, emotion: prepared?.emotion || ""};
    if (other.value && (!second || first.text !== second.spoken))
      return [first, {...first, text: second?.spoken}];
    if (mode.value === "compare" && first.emotion !== "auto")
      return [{...first, emotion: "auto"}, first];
    return [first];
  }

  function update() {
    const missing = !text.value.trim() || (!tts.value && tts.options.length > 1);
    prepare.disabled = busy || missing;
    speak.disabled = busy || missing || !tts.value;
    speak.textContent = variants().length === 2
      ? (clips.length === 1 ? "补生成 B" : clips.length ? "重新合成两版" : "生成对比 · 最多两次")
      : url ? "重新合成" : "生成试听";
    for (const field of [tts, mode, language, translator, other, restore, judgeModel, speed, pitch,
      voiceReset, scene, text, message, ...el("samples").children]) field.disabled = busy;
  }

  function reset() {
    ++generation;
    busy = false;
    prepared = second = null;
    status.textContent = "";
    dropAudio();
    timing.hidden = true;
    timing.replaceChildren();
    result.hidden = true;
    result.replaceChildren();
    update();
  }

  function close() {
    text.value = message.value = "";
    scene.selectedIndex = 0;
    el("studioTranslation").open = false;
    voice.open = false;
    language.replaceChildren();
    translator.replaceChildren();
    other.replaceChildren();
    judgeModel.replaceChildren();
    reset();
    modal.close();
  }

  function plan() {
    reset();
    const values = effectiveSettings();
    const value = key => values.get(key);
    const mini = tts.selectedOptions[0]?.dataset.minimax === "true";
    const compare = mode.value === "compare";
    el("studioJudgeLabel").hidden = !compare && mode.value !== "config";
    const emotion = mini && (useJudge() || value("minimax_emotion"));
    const judge = compare || (mode.value === "config" && emotion && (useJudge() || value("minimax_emotion_judge")));
    showVoice();
    el("studioContext").hidden = !(judge && value("minimax_emotion_context"));
    if (el("studioContext").hidden) message.value = "";
    el("studioSource").textContent = (editor.draft() ? "沿用当前草稿" : "沿用已保存的设置")
      + "，本次调整不会保存。"
      + (value("anchor_whitelist")?.length && language.value !== "关闭" ? "试听忽略翻译白名单。" : "");
    const original = language.value === "关闭";
    el("studioTranslatorLabel").hidden = original;
    for (const option of other.options) option.disabled = !!option.value && option.value === translator.value;
    if (original || compare || other.value === translator.value) other.selectedIndex = 0;
    el("studioModelTitle").textContent = other.value ? "翻译模型 A" : "翻译模型";
    const canCompare = Array.from(other.options).some(o => o.value && !o.disabled);
    el("studioCompareLabel").hidden = original || compare || !canCompare;
    const note = el("studioCompareNote");
    note.hidden = original || (!compare && !other.value && canCompare);
    note.textContent = compare ? "正在对比情绪，切回单一情绪后可对比翻译。"
      : other.value ? "两版共用情绪设置，译文相同只合成一条。"
      : "加载另一款对话模型后可对比翻译。";
    restore.hidden = !other.value && !Object.keys(translationChanges()).length;
    el("studioTranslationPlan").textContent = (original ? "原文朗读"
      : language.value + " · " + (other.value ? "A/B" : translator.selectedOptions[0].text)) + (restore.hidden ? "" : "（临时）");
    const judgeName = (useJudge() ? judgeModel.value : value("minimax_emotion_judge_provider")) || "默认判断模型";
    const description = compare ? "仅本次跳过标记和关键词，调用「" + judgeName + "」判断。同一台词最多合成两次，判断为 Auto 时只合成一次"
      : mode.value !== "config" ? "本次指定 " + names[mode.value] + "，跳过情绪判断模型"
      : !emotion ? "沿用提供商语气" : judge ? "情绪判断 · " + judgeName : "标记与关键词判断情绪";
    el("studioPlan").textContent = (other.value ? "分别发送台词给 A · " + translator.selectedOptions[0].text + " / B · " + other.value + "。 " : "")
      + (tts.value ? description + "。" : "");
  }

  async function request(payload, id, isB = false) {
    const draft = editor.draft() || {revision: editor.revision(), changes: {}};
    const changes = {...draft.changes, ...translationChanges()};
    if (useJudge()) Object.assign(changes, {minimax_emotion: true, minimax_emotion_judge: true,
      minimax_emotion_judge_first: true, minimax_emotion_judge_provider: judgeModel.value});
    if (isB) changes.anchor_provider = other.value;
    const data = await panelPost("voice-preview", {...draft, changes, tts: tts.value, ...payload}, 90000);
    if (id !== generation || !modal.open) return null;
    if (data.error) {
      status.textContent = (isB ? "B · " : "") + data.error;
      showTiming(data.trace?.timings_ms);
      return null;
    }
    return data;
  }

  function showTiming(failed = {}) {
    const times = prepared?.trace?.timings_ms || failed;
    timing.replaceChildren();
    function measure(label, ms) {
      if (Number.isFinite(ms)) timing.append(element("span", label + " " +
        (ms >= 1000 ? (ms / 1000).toFixed(2) + " s" : ms === 0 ? "<0.1 ms" : ms.toLocaleString() + " ms")));
    }
    measure("清理", times.cleanup);
    measure(other.value ? "A 翻译" : "翻译", times.translation);
    measure("B 翻译", second?.trace?.timings_ms?.translation);
    measure("情绪判断", times.emotion);
    measure(other.value ? "A 准备总计" : "准备总计", times.prepare);
    clips.forEach((c, i) => measure(variants().length === 2 ? (i ? "B 合成" : "A 合成") : "合成", c.ms));
    measure("合成失败", failed.synthesis);
    if (times.translation != null && times.emotion != null) {
      timing.append(element("small", "翻译和情绪判断并行，准备总计按实际耗时计算。"));
    }
    timing.hidden = !timing.childElementCount;
  }

  function showPreview(data) {
    result.replaceChildren();
    function line(label, value) {
      result.append(element("dt", label), element("dd", value));
    }
    line("清理后台词", data.clean);
    if (data.translator) line((other.value ? "A · " : "") + data.language + " · " + data.translator, data.spoken);
    if (second) {
      line("B · " + second.language + " · " + second.translator, second.spoken);
      if (second.spoken === data.spoken) line("对比方案", "两版译文相同，只合成一条。");
    }
    if (tts.value) {
      const trace = data.trace || {};
      const source = {marker:"显式标记", keyword:"关键词", manual:"本次指定",
        judge:trace.judge_provider || "判断模型", provider:"提供商"}[trace.source] || "配置";
      const applied = data.emotion || (trace.provider_emotion ? "沿用提供商的 " + trace.provider_emotion : "沿用提供商设置");
      const detail = trace.choice && trace.choice !== data.emotion ? trace.choice + " → " + applied : applied;
      line("情绪 · " + source, trace.judge_error ? trace.judge_error + "，" + applied : detail);
      const scores = [];
      if (Number.isFinite(trace.probability)) scores.push("选项概率 " + Number(trace.probability.toPrecision(6)));
      if (Number.isFinite(trace.confidence)) scores.push("置信度 " + Number(trace.confidence.toPrecision(6)));
      if (scores.length) line("模型返回", scores.join(" · "));
      if (trace.low_threshold != null) line("回退原因", "反感概率未达到阈值 " + trace.low_threshold);
      if (trace.invalid_probability) line("回退原因", "判断模型未返回有效的反感概率");
      if (mode.value === "compare") line("对比方案", applied === "auto"
        ? "两版均为 Auto，只合成一条。" : "A · Auto　 /　 B · " + applied);
    }
    result.hidden = false;
    showTiming();
  }

  function makeClip(data) {
    const types = {wav: "audio/wav", mp3: "audio/mpeg", flac: "audio/flac", ogg: "audio/ogg", m4a: "audio/mp4"};
    if (!Object.hasOwn(types, data.format)) throw new Error();
    const bytes = Uint8Array.from(atob(data.audio), c => c.charCodeAt(0));
    const blob = new Blob([bytes], {type: types[data.format]});
    return {blob, format:data.format, ms:data.trace?.timings_ms?.synthesis};
  }

  async function selectClip(index) {
    const {blob, format} = clips[index];
    const resume = !audio.paused;
    dropAudio(false);
    const pair = variants().length === 2;
    const label = pair ? (other.value ? (index ? "B-translation" : "A-translation")
      : (index ? "B-" + prepared.emotion : "A-auto")) : prepared.emotion || "default";
    url = URL.createObjectURL(blob);
    audio.src = download.href = url;
    download.download = "tts-preview-" + label + "-" + Date.now() + "." + format;
    el("studioSize").textContent = format.toUpperCase() + " · " + Math.ceil(blob.size / 1024) + " KB";
    tracks.hidden = !pair;
    tracks.replaceChildren();
    if (pair) clips.forEach((clip, i) => {
      const tab = element("button", other.value ? (i ? "译文 B" : "译文 A")
        : i ? "B · " + names[prepared.emotion] : "A · Auto");
      tab.setAttribute("aria-pressed", String(i === index));
      tab.onclick = () => { if (i !== index) selectClip(i); };
      tracks.append(tab);
    });
    player.hidden = false;
    const source = url;
    if (resume) audio.play().catch(() => {});
    const bytes = new Uint8Array(await blob.arrayBuffer());
    if (source !== url) return;
    decodePeaks(bytes, source);
    player.scrollIntoView({block: "nearest"});
  }

  async function run(synthesize) {
    if (busy) return;
    if (!synthesize) reset();
    const id = ++generation;
    busy = true;
    update();
    try {
      if (!prepared) {
        status.textContent = "正在准备台词…";
        const data = await request({action: "prepare", text: text.value, mode: mode.value,
          scene: scene.value, message: message.value}, id);
        if (!data || id !== generation) return;
        prepared = data;
        showPreview(data);
      }
      if (other.value && !second) {
        if (prepared.translator === other.value) {
          status.textContent = "A 和 B 使用同一模型，请更换对比模型。";
          return;
        }
        status.textContent = "正在翻译 B…";
        // B 使用纯台词预览路径，复用 A 的情绪判断，不再发送上文。
        const data = await request({action: "prepare", tts: "", text: text.value, mode: "config",
          scene: scene.value, message: ""}, id, true);
        if (!data || id !== generation) return;
        second = data;
        showPreview(prepared);
      }
      if (!synthesize) status.textContent = "预览完成，尚未合成。";
      if (synthesize && id === generation) {
        const choices = variants();
        if (clips.length === choices.length) dropAudio();
        showTiming();
        while (clips.length < choices.length && id === generation) {
          const i = clips.length;
          status.textContent = choices.length === 1 ? "正在合成试听…" : "正在合成 " + (i ? "B" : "A") + "…";
          const settings = tuning();
          const data = await request({action: "speak", ...choices[i],
            ...(Object.keys(settings).length ? {tuning: settings} : {})}, id);
          if (!data || id !== generation) return;
          clips.push(makeClip(data));
          showTiming();
        }
        if (id !== generation) return;
        selectClip(0);
        status.textContent = choices.length === 2 ? "试听已生成，切换 A / B 可回听和下载。" : "试听已生成，可播放或下载。";
      }
    } catch {
      if (id === generation) status.textContent = "请求未完成，请检查面板连接和服务状态。";
    } finally {
      if (id === generation) {
        if (clips.length === 1 && variants().length === 2) {
          selectClip(0);
          status.textContent += " 已保留 A，可单独补生成 B。";
        }
        busy = false;
        update();
      }
    }
  }

  open.onclick = () => { initTranslation(); selectMode(); modal.showModal(); modal.scrollTop = 0; text.focus(); };
  prepare.onclick = () => run(false);
  speak.onclick = () => run(true);
  el("closeStudio").onclick = close;
  modal.oncancel = e => { e.preventDefault(); close(); };
  window.addEventListener("pagehide", close);
  tts.onchange = selectMode;
  mode.onchange = plan;
  language.onchange = translator.onchange = other.onchange = judgeModel.onchange = plan;
  speed.oninput = pitch.oninput = retune;
  voiceReset.onclick = () => {
    const changed = useJudge();
    initVoice();
    if (changed) plan();
    else retune();
  };
  restore.onclick = () => { initTranslation(); plan(); };
  for (const sample of el("samples").children) sample.onclick = () => {
    text.value = sample.value;
    reset();
  };
  text.oninput = message.oninput = scene.onchange = reset;
  audio.onerror = () => {
    if (url && audio.error) status.textContent = "浏览器无法播放，请下载后用本地播放器打开。";
  };
  function listen(data, provider, reply, context, target) {
    if (busy || modal.open) return;
    tts.value = provider;
    if (!tts.value) return;
    text.value = reply;
    scene.value = target;
    message.value = context.slice(0, 300);
    initTranslation();
    selectMode();
    prepared = data;
    showPreview(data);
    modal.showModal();
    modal.scrollTop = 0;
    run(true);
  }
  return {configure, listen};
})();
