"""语音处理失败的分类与日志格式，不拼接上游异常正文。"""

import asyncio
import time


def elapsed_ms(started):
    return round((time.perf_counter() - started) * 1000, 1)


def preview_translation_error(exc):
    reason = translation_reason(exc)
    if reason.startswith("http_") and reason[5:].isdigit() and len(reason) == 8:
        return f"提供商返回 HTTP {reason[5:]}，请检查服务配置。"
    return {
        "timeout": "请求超时，请检查翻译模型和翻译时限。",
        "provider_filtered": "提供商过滤了台词。",
        "empty_response": "提供商返回了空内容。",
        "recitation": "提供商限制了本次输出。",
        "rate_or_key": "请检查额度、限流和密钥配置。",
        "empty_or_oversized_translation": "译文为空或过长。",
        "changed_markers": "译文改变了音效或停顿标记。",
        "unexpected_markup": "译文出现了额外标记。",
        "expected_english": "译文未通过英语检查。",
        "expected_japanese": "译文未通过日语检查。",
        "expected_german": "译文未通过德语检查。",
        "expected_korean": "译文未通过韩语检查。",
        "unsupported_target": "请重新选择翻译语言。",
    }.get(reason, "请检查所选翻译模型和服务配置。")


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
