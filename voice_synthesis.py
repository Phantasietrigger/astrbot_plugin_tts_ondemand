"""根据提供商与台词要求选择合成路径，单次设置仅修改副本。"""

import asyncio
import json
import os
import tempfile
from copy import copy

import aiohttp

if __package__:
    from . import emotion_rules
    from .tts_config import ANCHOR_LANGUAGES, VOICE_TAG_MODELS
else:
    import emotion_rules
    from tts_config import ANCHOR_LANGUAGES, VOICE_TAG_MODELS


def provider_type(provider) -> str:
    """MiniMax 直连前先认清 Provider 类型，避免把别的引擎当成 MiniMax。"""
    try:
        meta = provider.meta()
        return str(getattr(meta, "type", "") or "")
    except Exception:  # noqa: BLE001
        return type(provider).__name__


def supports_voice_tags(provider) -> bool:
    return (provider_type(provider) == "minimax_tts_api"
            and getattr(provider, "model_name", "") in VOICE_TAG_MODELS)


class Synthesizer:
    def __init__(self, logger):
        self._logger = logger

    async def synthesize(self, provider, text, timeout, emotion, language):
        ptype = provider_type(provider)
        if ptype == "minimax_tts_api" and (language != "关闭" or emotion == "auto"):
            provider = copy(provider)
            if language != "关闭":
                provider.lang_boost = ANCHOR_LANGUAGES[language]
            if emotion == "auto":
                # MiniMax 的自动模式要求省略该字段，不能传字符串 "auto"。
                provider.voice_setting = dict(getattr(provider, "voice_setting", None) or {})
                provider.voice_setting.pop("emotion", None)
                emotion = ""

        # 有情绪 + 是 MiniMax：直连接口，把 emotion 传进去；
        # 没情绪时走 TTS 模型自己的 emotion 配置（例如 auto）。
        if emotion and ptype == "minimax_tts_api":
            path = await self.minimax_direct(provider, text, emotion, timeout)
            if path:
                return path
            self._logger.warning("[tts_ondemand] 情绪合成未成功，退回提供商原配置合成")

        return await provider.get_audio(text) or None

    async def minimax_audio(
        self, provider, text: str, emotion: str, timeout: float, language="关闭", *, trace=None
    ) -> bytes | None:
        """只返回音频。空情绪沿用提供商，auto 明确移除固定情绪。"""
        api_key = str(getattr(provider, "chosen_api_key", "") or "").strip()
        api_base = str(getattr(provider, "api_base", "") or "").strip()
        group_id = str(getattr(provider, "group_id", "") or "").strip()
        model = str(getattr(provider, "model_name", "") or "").strip()
        voice = dict(getattr(provider, "voice_setting", {}) or {})
        audio = dict(getattr(provider, "audio_setting", {}) or {})
        if not (api_key and api_base):
            if trace is not None:
                trace["tts_error"] = "请检查 MiniMax 密钥和接口地址。"
            return None

        if emotion == "auto":
            voice.pop("emotion", None)
        elif emotion:
            selected = emotion_rules.for_model(emotion, model)
            if not selected:
                return None
            voice["emotion"] = selected
        body = {
            "model": model,
            "text": text,
            "stream": False,
            "voice_setting": voice,
            "audio_setting": audio,
        }
        lang = ANCHOR_LANGUAGES.get(language, getattr(provider, "lang_boost", ""))
        if lang:
            body["language_boost"] = lang
        if getattr(provider, "is_timber_weight", False):
            body["timber_weights"] = getattr(provider, "timber_weight", []) or []

        url = api_base
        if group_id and "GroupId=" not in url:
            url = f"{url}{'&' if '?' in url else '?'}GroupId={group_id}"
        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/plain, */*",
        }

        try:
            total = timeout or None
            async with aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=total)
            ) as session:
                async with session.post(url, headers=headers, json=body) as resp:
                    raw = await resp.text()
                    if resp.status != 200:
                        if trace is not None:
                            trace["tts_error"] = f"MiniMax 返回 HTTP {resp.status}，请检查服务配置。"
                        self._logger.warning(
                            f"[tts_ondemand] MiniMax 情绪合成 HTTP {resp.status}"
                        )
                        return None
                    data = json.loads(raw)
            status = (data.get("base_resp") or {}).get("status_code", 0)
            if status not in (0, "0", None):
                code = str(status)
                suffix = f"（状态码 {code}）" if code.isascii() and code.isdigit() and len(code) <= 8 else ""
                if trace is not None:
                    trace["tts_error"] = f"MiniMax 拒绝合成{suffix}，请检查额度、音色和模型。"
                self._logger.warning(f"[tts_ondemand] MiniMax 情绪合成失败{suffix}")
                return None
            hex_audio = ((data.get("data") or {}).get("audio")) or ""
            if not hex_audio:
                self._logger.warning("[tts_ondemand] MiniMax 返回中没有音频数据")
                return None
            return bytes.fromhex(hex_audio)
        except asyncio.TimeoutError:
            raise
        except Exception as exc:  # noqa: BLE001
            if trace is not None:
                trace["tts_error"] = "MiniMax 连接或音频解析失败，请检查服务状态。"
            self._logger.warning(f"[tts_ondemand] MiniMax 情绪合成出错: {type(exc).__name__}")
            return None

    async def minimax_direct(
        self, provider, text: str, emotion: str, timeout: float
    ) -> "str | None":
        """实际发消息时才把 MiniMax 音频写入适配器可读取的临时文件。"""
        emotion = emotion_rules.for_model(emotion, getattr(provider, "model_name", ""))
        if not emotion:
            return None
        audio_bytes = await self.minimax_audio(provider, text, emotion, timeout)
        if not audio_bytes:
            return None
        audio = getattr(provider, "audio_setting", None) or {}
        fmt = str(audio.get("format") or "mp3").lower()
        if fmt not in ("mp3", "wav", "flac", "pcm"):
            fmt = "mp3"
        try:
            from astrbot.core.utils.astrbot_path import get_astrbot_temp_path

            temp_dir = str(get_astrbot_temp_path())
        except Exception:  # noqa: BLE001
            temp_dir = tempfile.gettempdir()
        # 独占创建，避免并发请求覆盖尚未被适配器读取的音频。
        path = None
        try:
            os.makedirs(temp_dir, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                dir=temp_dir, prefix="minimax_tts_emo_", suffix=f".{fmt}", delete=False
            ) as fh:
                path = fh.name
                fh.write(audio_bytes)
        except OSError as exc:
            if path is not None:
                try:
                    os.unlink(path)
                except FileNotFoundError:
                    pass
                except OSError as cleanup_error:
                    self._logger.warning(f"[tts_ondemand] 清理未写完的语音文件失败: {type(cleanup_error).__name__}")
            self._logger.warning(f"[tts_ondemand] 写入语音文件失败: {type(exc).__name__}")
            return None
        self._logger.info(f"[tts_ondemand] MiniMax 情绪合成成功：{emotion}，{len(text)} 字")
        return path
