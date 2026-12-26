"""根据提供商与台词要求选择合成路径，单次设置仅修改副本。"""

import asyncio
import json
import os
import tempfile
from copy import copy

import aiohttp

if __package__:
    from . import emotion_rules
else:
    import emotion_rules


def provider_type(provider) -> str:
    """MiniMax 直连前先认清 Provider 类型，避免把别的引擎当成 MiniMax。"""
    try:
        meta = provider.meta()
        return str(getattr(meta, "type", "") or "")
    except Exception:  # noqa: BLE001
        return type(provider).__name__


class Synthesizer:
    def __init__(self, logger):
        self._logger = logger

    async def synthesize(self, provider, text, timeout, emotion, language):
        ptype = provider_type(provider)
        if ptype == "minimax_tts_api" and (language != "关闭" or emotion == "auto"):
            provider = copy(provider)
            if language != "关闭":
                provider.lang_boost = {"日语": "Japanese", "英语": "English"}[language]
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

    async def minimax_direct(
        self, provider, text: str, emotion: str, timeout: float
    ) -> "str | None":
        """直连 MiniMax T2A，带上 emotion 参数。

        AstrBot 自带的 MiniMax Provider 把 emotion 写死在配置里（auto 时直接不传），
        没法按每条回复变化，所以这里复用它的密钥/音色，只把 emotion 换成本条的情绪。
        """
        api_key = str(getattr(provider, "chosen_api_key", "") or "").strip()
        api_base = str(getattr(provider, "api_base", "") or "").strip()
        group_id = str(getattr(provider, "group_id", "") or "").strip()
        model = str(getattr(provider, "model_name", "") or "").strip()
        voice = dict(getattr(provider, "voice_setting", {}) or {})
        audio = dict(getattr(provider, "audio_setting", {}) or {})
        emotion = emotion_rules.for_model(emotion, model)
        if not (api_key and api_base and emotion):
            return None

        voice.pop("emotion", None)
        voice["emotion"] = emotion
        body = {
            "model": model,
            "text": text,
            "stream": False,
            "voice_setting": voice,
            "audio_setting": audio,
        }
        lang = str(getattr(provider, "lang_boost", "") or "")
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
                        self._logger.warning(
                            f"[tts_ondemand] MiniMax 情绪合成 HTTP {resp.status}"
                        )
                        return None
                    data = json.loads(raw)
            status = (data.get("base_resp") or {}).get("status_code", 0)
            if status not in (0, "0", None):
                self._logger.warning(
                    f"[tts_ondemand] MiniMax 情绪合成失败，状态码 {status}"
                )
                return None
            hex_audio = ((data.get("data") or {}).get("audio")) or ""
            if not hex_audio:
                self._logger.warning("[tts_ondemand] MiniMax 返回中没有音频数据")
                return None
            audio_bytes = bytes.fromhex(hex_audio)
        except asyncio.TimeoutError:
            raise
        except Exception as exc:  # noqa: BLE001
            self._logger.warning(f"[tts_ondemand] MiniMax 情绪合成出错: {type(exc).__name__}")
            return None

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
