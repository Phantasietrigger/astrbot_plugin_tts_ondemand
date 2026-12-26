"""Agent 片段核对与朗读选择。阶段校验与相邻去重改编自 YukiKaguraA 的 PR #1。"""

import hashlib
import re
from collections.abc import Iterable

if __package__:
    from . import speech_text
else:
    import speech_text

VERBATIM = re.compile(
    r"逐字|原文|照读|照念|一字不|原封不动|原样|朗读|复读|照着念|一字一句|読み上げ|そのまま読|"
    r"verbatim|exactly as (?:written|given)|word.for.word|read (?:it )?aloud",
    re.I,
)
_PROTECTED = re.compile(r"`|~~~|\[.*?\]\(|://|<[^>]+>|^\s*>", re.M)


def segments_for_turn(messages) -> tuple[bytes, ...]:
    """只采纳本轮独立的 assistant 消息，工具结果必须与前一条调用相邻。"""
    segments = []
    after_tool = False
    result_ids = set()
    for message in reversed(messages):
        role = getattr(message, "role", None)
        if role == "user":
            if not after_tool and len(segments) >= 2:
                return tuple(reversed(segments))
            break
        if role == "tool" and segments:
            result_id = getattr(message, "tool_call_id", None)
            if not result_id or result_id in result_ids:
                break
            result_ids.add(result_id)
            after_tool = True
            continue
        if role != "assistant" or bool(segments) != after_tool:
            break
        calls = getattr(message, "tool_calls", None) or ()
        call_ids = {getattr(call, "id", None) for call in calls}
        if len(calls) != len(call_ids) or call_ids != result_ids:
            break
        content = getattr(message, "content", None)
        if content is None and calls:
            content = []
        if not isinstance(content, list):
            break
        parts = [p for p in content if getattr(p, "type", None) != "think"]
        # 纯工具调用没有可见文本，仍须核对调用与返回，不能占用 Plain 的位置。
        if not parts and calls:
            result_ids.clear()
            after_tool = False
            continue
        if len(parts) != 1 or getattr(parts[0], "type", None) != "text":
            break
        text = getattr(parts[0], "text", None)
        if not isinstance(text, str) or not text.strip():
            break
        result_ids.clear()
        segments.append(hashlib.sha256(text.encode()).digest())
        after_tool = False
    return ()


def candidate(parts: Iterable[str | None], segments, mode="dedupe") -> str | None:
    """逐一核对阶段边界后，提取最终回复或合并相邻的重复片段。"""
    if not segments or mode not in ("dedupe", "final"):
        return None
    texts = []
    previous = None
    index = 0
    for text in parts:
        if text is None:
            previous = None
            continue
        if index >= len(segments) or hashlib.sha256(text.encode()).digest() != segments[index]:
            return None
        index += 1
        # 代码块跨组件时，重复行可能有语义。
        if text.count("```") % 2 or text.count("~~~") % 2:
            return None
        if mode == "final":
            if index == len(segments):
                texts.append(text)
            continue
        key = text.strip()
        if not key or _PROTECTED.search(text) or speech_text.URL.search(text) or speech_text.AT_TEXT.search(text):
            previous = None
        else:
            if key == previous:
                continue
            previous = key
        texts.append(text)
    return "".join(texts) if index == len(segments) else None


def confirmed_segments(messages, final: str | None) -> tuple[bytes, ...]:
    """最终输出须与最后一个片段一致，否则仍走完整朗读。"""
    segments = segments_for_turn(messages)
    if segments and isinstance(final, str) and hashlib.sha256(final.encode()).digest() == segments[-1]:
        return segments
    return ()
