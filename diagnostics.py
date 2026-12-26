"""语音处理失败的分类与日志格式，不拼接上游异常正文。"""

import asyncio


def translation_reason(exc: Exception) -> str:
    """仅输出预定义分类。服务商异常可能含完整原文、凭据或响应体。"""
    if isinstance(exc, asyncio.TimeoutError):
        return "timeout"
    if isinstance(exc, TranslationRejected):
        return exc.reason
    status = getattr(exc, "status_code", None) or getattr(exc, "code", None)
    if isinstance(status, int) and 400 <= status < 600:
        return f"http_{status}"
    message = str(exc).lower()
    if "gemini platform" in message and ("safety" in message or "policy" in message):
        return "provider_filtered"
    if "candidates is empty" in message or type(exc).__name__ == "EmptyModelOutputError":
        return "empty_response"
    if "recitation" in message:
        return "recitation"
    if "rate limit" in message:
        return "rate_or_key"
    return "provider_error"


class TranslationRejected(ValueError):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def translation_failure(exc: Exception, language: str, provider: str, elapsed: float, timeout: float) -> str:
    return (
        f"[tts_ondemand] {language}翻译失败，保留原文：{type(exc).__name__}，"
        f"阶段原因 {translation_reason(exc)}，提供商 {provider or '当前会话'}，"
        f"耗时 {elapsed:.3f}s，时限 {timeout:g}s（0 不限）"
    )


def synthesis_failure(exc: Exception, provider: str, elapsed: float, timeout: float) -> str:
    return (
        f"[tts_ondemand] TTS 合成失败，保留原文：{type(exc).__name__}，"
        f"提供商 {provider}，耗时 {elapsed:.3f}s，时限 {timeout:g}s（0 不限）"
    )


def emotion_failure(exc: Exception, elapsed: float, timeout: float) -> str:
    return (
        f"[tts_ondemand] 情绪判断失败，沿用提供商配置：{type(exc).__name__}，"
        f"耗时 {elapsed:.3f}s，时限 {timeout:g}s"
    )
