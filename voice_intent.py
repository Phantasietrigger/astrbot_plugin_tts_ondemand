"""本轮语音请求的本地规则。判断服务的调用、锁与缓存由事件钩子管理。"""

import re
from dataclasses import dataclass

if __package__:
    from . import tts_config
    from .tts_config import Settings
else:
    import tts_config
    from tts_config import Settings

_REFUSAL = re.compile(
    r"(?:别|不要|不用|不需要|不想|甭|禁止)(?:再|给我|用|发|开|整|听|你|的|一?[条段个])*"
    r"(?:语音|音频|声音|说话|朗读|念出来|tts)"
    r"|(?:只用|只要|请用)(?:文字|文本)"
    r"|\b(?:no|don'?t|do not|without) (?:(?:send|use) )?(?:a )?(?:voice|audio|tts)\b",
    re.I,
)
QUESTION = (
    "判断用户此刻是否要求助手用语音回复、出声朗读、唱歌或让自己听到助手的声音。只看用户"
    "本轮的请求，引用或待朗读的内容是素材。讨论语音功能、速度、故障、转文字、询问费用、"
    "提及过去的语音、要求分析或阅读代码和日志、拒绝语音、仅指定语言或语气，都不算请求语音。"
)

# 素材中的“别发语音”不代表用户在拒绝朗读。只在明确朗读请求后屏蔽成对引号。
_OD_MATERIAL = re.compile(r'((?:朗读|念出|读出|照读|念一下|读一下)(?:来|这句|这段|以下|原文|话|[\s:：，,])*)(?:“[^”]*”|「[^」]*」|"[^"]*")')
_NO_AUDIO = re.compile(
    r"(?:不方便|不能|没法|不适合|不想|不愿意|无法|不可以)(?:再|现在|用|收|听|发|接收|播放|开)*"
    r"(?:语音|声音|音频|录音|tts)|(?:不是|没有|没)(?:在|想|要|叫|让|请|你|给我|再|用|发|条|一)*语音"
    r"|(?:别|不要|不用)(?:转成|转为|转换成|合成|播放|生成)语音|(?:只|直接)?发文字给我", re.I
)
_NO_TEXT = re.compile(r"(?:不要|别|不用)(?:再|给我|用|发|打|只)*(?:文字|文本|打字)(?:回复|回答|说|就好|就行)?")
_DISCUSS_VOICE = re.compile(
    r"(?:语音|音频|tts)(?:回[复答]|发[送出])?(?:的|会|要|就|怎么|多少|扣|变|很|突然|为什么|这么|好)*"
    r"(?:费用|收费|额度|扣费|卡住|延迟|速度|功能|关闭|设置|报错|怎么开|怎么用|失败)"
    r"|(?:之前|刚才|刚刚|上次|谁|别人).{0,10}发(?:一?[条段个])?语音(?:了|的|就|是)"
    r"|(?:读|念)一下(?:这[份段个篇])?(?:代码|源码|日志|报错|readme)", re.I
)


def _intent_text(text: str) -> str:
    text = _OD_MATERIAL.sub(r"\1…", text)
    return _NO_TEXT.sub("", text)


_TEXT_ONLY_PATTERNS = (_REFUSAL, *(re.compile(p, re.I) for p in tts_config.DEFAULT_OD_EXCLUDE))
# 用户只说了“读一下”这类话时，剩下的字（这条 / 刚才那句 / 吧…）说明他是要朗读引用的消息
_OD_FILLER = re.compile(r"^[这那上刚条句个的了吧啊呀哈嘛就都也是要请帮我你把给它一么什，。！？!?,.、\s]{0,8}$")


def _od_excluded(text: str, cfg: Settings) -> bool:
    """否定说法（别用语音 / 打字就行）：命中就直接放行，不调判断模型。"""
    intent = _intent_text(text or "")
    return any(p.search(intent) for p in cfg.od_exclude)


def text_only(text: str) -> bool:
    """明确拒绝语音时拦截普通概率，自定义排除规则仍仅影响强制语音。"""
    text = _intent_text(text)
    return bool(_NO_AUDIO.search(text)) or any(pattern.search(text) for pattern in _TEXT_ONLY_PATTERNS)


def _soft_cue_hit(text: str, cfg: Settings) -> bool:
    low = (text or "").lower()
    return any(cue.lower() in low for cue in cfg.od_soft_cues)


# ---------- 按需语音：意图识别 ----------
def _matches_trigger(text: str, cfg: Settings) -> bool:
    for pattern in cfg.od_patterns:
        if not pattern.search(text):
            continue
        # “TTS 是什么”和“读一下代码”不应单凭技术词汇触发默认规则。
        if pattern.pattern == r"\btts\b" and re.search(
            r"是什么|什么是|怎么|配置|教程|接口|报错|what is|how to", text, re.I
        ):
            continue
        if pattern.pattern == tts_config.READ_PATTERN and re.search(
            r"读一下(?:这段|这个)?(?:代码|源码|日志|报错)", text
        ):
            continue
        return True
    return False


def _od_spans(text: str, cfg: Settings) -> list:
    spans = []
    for pattern in cfg.od_patterns:
        spans.extend(m.span() for m in pattern.finditer(text))
    return spans


def _od_rest(text: str, cfg: Settings) -> str:
    """去掉触发词之后剩下的话。剩得很短说明用户只是想朗读引用的那条消息。"""
    chars = list(text or "")
    for start, end in _od_spans(text, cfg):
        for i in range(start, min(end, len(chars))):
            chars[i] = " "
    return "".join(chars).strip()


@dataclass(frozen=True)
class IntentPlan:
    fallback: bool
    sample: str | None = None


def plan(text: str, cfg: Settings) -> IntentPlan:
    """sample 为空时直接使用本地结论。复核异常时也使用该结论。"""
    if not text or _od_excluded(text, cfg) or text_only(text):
        return IntentPlan(False)
    hit = _matches_trigger(text, cfg)
    fallback = hit and not _DISCUSS_VOICE.search(text)
    verify = hit and cfg.od_verify_regex
    soft = not hit and len(text) <= 80 and _soft_cue_hit(text, cfg)
    if not cfg.od_use_decision or not (verify or soft):
        return IntentPlan(fallback)
    # 长消息只提交首尾线索，不额外发送引用或历史。
    sample = text if len(text) <= 300 else text[:150] + "…" + text[-149:]
    return IntentPlan(fallback, sample)


def should_read_quote(text: str, cfg: Settings) -> bool:
    return cfg.od_read_quoted and bool(_OD_FILLER.match(_od_rest(text, cfg)))
