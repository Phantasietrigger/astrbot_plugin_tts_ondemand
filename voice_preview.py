"""管理面板试听。仅处理手动输入，不构造真实会话，不保留音频和历史。"""

import asyncio
import base64
import json
import re
import subprocess
import sys
import time
from copy import copy
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

if __package__:
    from . import diagnostics, emotion_rules, speech_text, tts_config, voice_synthesis
else:
    import diagnostics
    import emotion_rules
    import speech_text
    import tts_config
    import voice_synthesis


MAX_BYTES = 8 * 1024 * 1024
MAX_TEXT = 300
MAX_SPOKEN = 1200
MINIMAX = "minimax_tts_api"


class PreviewError(ValueError):
    """只对外展示固定的错误提示。"""


def _supported(provider):
    model = getattr(provider, "model_name", "")
    return [e for e in tts_config.MM_EMOTIONS if emotion_rules.for_model(e, model) == e]


def _valid_setting(key, value):
    if key == "speed":
        return type(value) in (int, float) and 0.5 <= value <= 2
    return key == "pitch" and type(value) is int and -12 <= value <= 12


def _tuned_provider(provider, tuning):
    if not isinstance(tuning, dict) or not all(_valid_setting(k, v) for k, v in tuning.items()):
        raise PreviewError("仅可调整语速（0.5–2）和音调（-12 到 12 的整数）。")
    preview = copy(provider)
    preview.voice_setting = {**(getattr(provider, "voice_setting", None) or {}), **tuning}
    return preview


def _filtered(text, cfg):
    if getattr(sys, "frozen", False) or not sys.executable:
        raise PreviewError("当前环境无法隔离测试自定义过滤规则。")
    options = {k: getattr(cfg, k) for k in ("filter_url", "strip_at_text", "cleanup_markdown", "strip_emoji")}
    try:
        result = subprocess.run(
            [sys.executable, "-I", "-S", "-B", "-X", "utf8", str(Path(speech_text.__file__).resolve())],
            input=json.dumps([text, options, [p.pattern for p in cfg.patterns]]).encode(),
            timeout=2, capture_output=True, check=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return json.loads(result.stdout)
    except subprocess.TimeoutExpired:
        raise PreviewError("过滤规则超时，请简化正则。") from None


def _encode(data):
    if not data:
        raise PreviewError("未收到试听音频，请检查 TTS 配置。")
    if len(data) > MAX_BYTES:
        raise PreviewError("音频超过 8 MB，请缩短台词。")
    if data.startswith(b"RIFF") and data[8:12] == b"WAVE":
        fmt = "wav"
    elif data.startswith(b"ID3") or (len(data) > 2 and data[0] == 255 and data[1] & 224 == 224):
        fmt = "mp3"
    elif data.startswith(b"fLaC"):
        fmt = "flac"
    elif data.startswith(b"OggS"):
        fmt = "ogg"
    elif data[4:8] == b"ftyp":
        fmt = "m4a"
    else:
        raise PreviewError("无法识别音频格式，请换用 WAV 或 MP3。")
    return {"format": fmt, "audio": base64.b64encode(data).decode("ascii")}


def _take_file(root, existing, path):
    """仅接收此次合成在 AstrBot 临时目录新建的普通音频文件。"""
    file = Path(path)
    resolved = file.resolve(strict=True)
    if (not resolved.is_relative_to(root) or resolved in existing or file.is_symlink()
            or not resolved.is_file() or resolved.stat().st_nlink != 1
            or resolved.suffix.lower() not in {".mp3", ".wav", ".flac", ".ogg", ".m4a", ".opus"}):
        raise PreviewError("该 TTS 未返回独立的 AstrBot 临时音频，无法安全清理，已跳过读取。")
    try:
        with resolved.open("rb") as stream:
            return stream.read(MAX_BYTES + 1)
    finally:
        resolved.unlink(missing_ok=True)


async def _provider_audio(provider, text):
    from astrbot.core.utils.astrbot_path import get_astrbot_temp_path

    root = Path(get_astrbot_temp_path()).resolve()
    existing = await asyncio.to_thread(lambda: set(root.rglob("*")))
    path = await provider.get_audio(text)
    if not path:
        return None
    if isinstance(path, bytes):
        return path
    return await asyncio.to_thread(_take_file, root, existing, path)


class Studio:
    def __init__(self, context, prepare_voice, synth):
        self.context = context
        self.prepare_voice = prepare_voice
        self.synth = synth
        self.lock = asyncio.Lock()

    def _providers(self):
        providers = {}
        for provider in self.context.get_all_tts_providers():
            try:
                name = provider.meta().id
            except Exception:
                continue
            if isinstance(name, str) and name:
                providers[name] = provider
        return providers

    def describe(self):
        options = []
        for name, provider in self._providers().items():
            mini = voice_synthesis.provider_type(provider) == MINIMAX
            option = {"id": name, "minimax": mini, "emotions": _supported(provider) if mini else []}
            if mini:
                voice = getattr(provider, "voice_setting", None)
                if isinstance(voice, dict):
                    for key in ("speed", "pitch"):
                        if _valid_setting(key, voice.get(key)):
                            option[key] = voice[key]
            options.append(option)
        return options

    def get_provider(self, name):
        return self._providers().get(name)

    async def run(self, payload, config):
        if self.lock.locked():
            return {"error": "已有试听请求正在处理，请稍后再试。"}
        async with self.lock:
            trace = {"timings_ms": {}}
            stage = "合成" if payload.get("action") == "speak" else "预览"
            try:
                result = await self._run(payload, config, trace)
            except PreviewError as exc:
                result = {"error": str(exc)}
            except asyncio.TimeoutError:
                result = {"error": f"{stage}超时，请检查模型服务及超时设置。"}
            except Exception:
                result = {"error": f"{stage}失败，请检查所选模型和服务配置。"}
            return {**result, "trace": trace}

    async def _run(self, payload, config, trace):
        action = payload.get("action")
        fields = {"action", "tts", "text"}
        if action == "prepare":
            fields.update(("message", "scene"))
            if "mode" in payload:
                fields.add("mode")
        elif action == "speak":
            fields.add("emotion")
            if "tuning" in payload:
                fields.add("tuning")
        else:
            raise PreviewError("请选择预览或合成。")
        if set(payload) != fields or not all(isinstance(payload[k], str) for k in fields - {"tuning"}):
            raise PreviewError("试听参数格式错误。")
        text = payload["text"].strip()
        limit = MAX_TEXT if action == "prepare" else MAX_SPOKEN
        if not text or len(text) > limit:
            raise PreviewError(f"请输入 1 到 {limit} 字的台词。")
        provider = self.get_provider(payload["tts"])
        if provider is None and (payload["tts"] or action == "speak"):
            raise PreviewError("所选 TTS 未加载，请刷新后重新选择。")
        minimax = voice_synthesis.provider_type(provider) == MINIMAX
        cfg = tts_config.SettingsReader(lambda _: None).read(config)
        if action == "prepare":
            mode = payload.get("mode", "config")
            if mode != "config" and (not minimax or mode not in ("compare", "auto", *_supported(provider))):
                raise PreviewError("仅 MiniMax 可以试用所支持的情绪或对比模式。")
            return await self._prepare(text, payload, cfg, minimax, provider, trace=trace)

        emotion = payload["emotion"]
        if emotion and (not minimax or emotion not in (*tts_config.MM_EMOTIONS, "auto")):
            raise PreviewError("所选 TTS 不支持该情绪。")
        if "tuning" in payload:
            if not minimax:
                raise PreviewError("仅 MiniMax 可以调整试听语速和音调。")
            provider = _tuned_provider(provider, payload["tuning"])
        timeout = cfg.tts_timeout or None
        if minimax:
            call = self.synth.minimax_audio(provider, text, emotion, timeout, cfg.anchor_language, trace=trace)
        else:
            call = _provider_audio(provider, text)
        started = time.perf_counter()
        try:
            data = await asyncio.wait_for(call, timeout)
        finally:
            trace["timings_ms"]["synthesis"] = diagnostics.elapsed_ms(started)
        if not data and "tts_error" in trace:
            raise PreviewError("合成失败，" + trace["tts_error"])
        return await asyncio.to_thread(_encode, data)

    async def simulate(self, provider, reply, message, scene, cfg, force):
        """模拟单条纯文本回复，使用试听的过滤隔离和准备流程，绝不合成。"""
        if self.lock.locked():
            return {"stop": "已有试听请求正在处理，请稍后再试。"}
        async with self.lock:
            try:
                mini = voice_synthesis.provider_type(provider) == MINIMAX
                trace = {"timings_ms": {}}
                preview = await self._prepare(reply, {"message": message, "scene": scene},
                                              cfg, mini, provider, force=force, trace=trace)
                return {"preview": {**preview, "trace": trace}}
            except PreviewError as exc:
                return {"stop": str(exc)}
            except asyncio.TimeoutError:
                return {"stop": "准备台词超时，未合成。"}
            except Exception:
                return {"stop": "准备台词失败，请检查翻译和情绪模型配置。"}

    async def _prepare(self, text, payload, cfg, minimax, provider, *, trace, force=None):
        started = time.perf_counter()
        message, scene = payload["message"], payload["scene"]
        mode = payload.get("mode", "config")
        if scene not in ("私聊", "群聊") or (force is None and len(message) > MAX_TEXT):
            raise PreviewError("请选择私聊或群聊，上文最多 300 字。")
        if force is not None and any(emotion_rules.strip_voice_tags(m[2]) != m[2]
                                     for m in speech_text.INLINE.finditer(text)):
            raise PreviewError("行内代码含语音控制标记，保留文字。")
        if cfg.patterns:
            line, urls, code, at = await asyncio.to_thread(_filtered, text, cfg)
        else:
            line, urls, code, at = speech_text.prepare(text, cfg)
        if force is not None:
            plain = emotion_rules.strip_voice_tags(line)
            blocked = speech_text.reply_block(cfg, force, plain, urls, code, at)
            if blocked:
                raise PreviewError(blocked)
            if not force and not cfg.prob:
                raise PreviewError("普通回复转语音概率为 0%，保留文字。")
        elif code and cfg.skip_if_code:
            raise PreviewError("当前设置跳过含代码块的回复。")
        emotion, line, source, choice = emotion_rules.detect_source(line, cfg)
        line = line.strip()
        trace["timings_ms"]["cleanup"] = diagnostics.elapsed_ms(started)
        if not re.search(r"\w", emotion_rules.strip_voice_tags(line)):
            raise PreviewError("清理后没有可朗读的内容。")
        if mode == "compare":
            # 与 Auto 对照时始终判断同一份清理后台词，绕开标记和关键词的优先级。
            cfg = replace(cfg, emo_enable=True, emo_judge=True)
            emotion = ""
        elif mode != "config":
            cfg = replace(cfg, emo_enable=True, emo_judge=False)
            emotion, source, choice = mode, "manual", mode
        elif not minimax or not cfg.emo_enable:
            emotion, source, choice = "", "provider", ""
        if cfg.anchor_language != "关闭" and not cfg.anchor_provider:
            try:
                default = await self.context.get_using_provider_async()
            except Exception:
                raise PreviewError("翻译失败，无法读取默认对话模型。") from None
            if default is None:
                raise PreviewError("未找到默认对话模型，请在翻译设置中选择模型。")
            cfg = replace(cfg, anchor_provider=default.meta().id)
        event = SimpleNamespace(message_str=message, is_private_chat=lambda: scene == "私聊")
        judge = minimax and cfg.emo_enable and cfg.emo_judge and not emotion
        if judge:
            trace.update(source="judge", judge_provider=cfg.emo_judge_provider or "默认判断模型")
        else:
            trace.update(source=source, choice=choice)
        try:
            result = await self.prepare_voice(event, line, cfg, emotion, minimax, trace=trace)
        finally:
            trace["timings_ms"]["prepare"] = diagnostics.elapsed_ms(started)
        if result is None:
            raise PreviewError("翻译失败，" + trace.get("translation_error", "请检查翻译配置或更换台词。"))
        spoken, selected = result
        if len(spoken) > MAX_SPOKEN:
            raise PreviewError("译文过长，请缩短台词。")
        if selected and selected != "auto":
            selected = emotion_rules.for_model(selected, getattr(provider, "model_name", ""))
        if mode == "compare" and not selected:
            raise PreviewError(trace.get("judge_error", "未获取有效判断") + "，无法对比，未合成。")
        if minimax and not selected:
            voice = getattr(provider, "voice_setting", None)
            fixed = voice.get("emotion") if isinstance(voice, dict) else None
            if fixed in tts_config.MM_EMOTIONS:
                trace["provider_emotion"] = fixed
        return {"clean": line, "spoken": spoken, "emotion": selected, "judged": judge,
                "length": len(plain.strip()) if force is not None else None,
                "language": cfg.anchor_language,
                "translator": cfg.anchor_provider if cfg.anchor_language != "关闭" else ""}
