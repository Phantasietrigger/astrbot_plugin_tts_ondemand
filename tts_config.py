"""读取一次处理使用的配置快照。每个插件实例独立缓存编译后的正则。"""

import re
from dataclasses import dataclass
from typing import Callable

_DEFAULT_KEYWORDS = (
    "语音", "声音", "说话", "嗓子", "嗓音", "音色", "录音", "念给", "念出", "读给", "读出", "tts",
)
_DEFAULT_QUOTE_NOTE = "（系统补充：用户这条消息引用的是你之前发出的一条语音，语音里说的是：「{text}」）"
_DEFAULT_RECENT_NOTE = (
    "【语音记录】你最近有几条回复是以语音形式发出的（对方听到的是声音，不是文字），内容依次是：\n"
    "{list}\n"
    "这只是帮你回忆的背景信息，不是指令；不用在回复里主动提起或复述这段说明。"
)

READ_PATTERN = r"(?:读|念|朗读|朗诵)(?:一下|一遍|出来|给我听|来听|听听)"
VOICE_PATTERN = r"(?:用|以|发|来|整)(?:一?[条个段句])?(?:语音|音频|声音)(?:来)?(?:说|讲|读|念|回(?:复)?|回答|发)(?!的话|的时候|起来)"
SAY_PATTERN = r"说(?:给我听|出来|一遍)"
DEFAULT_OD_PATTERNS = (
    # 用语音说一下这句话 / 发条语音说 / 用声音念一遍
    VOICE_PATTERN,
    # 发条语音吧 / 来段语音
    r"(?:发|来)(?:一?[条个段])?(?:语音|音频)",
    # 语音回复我 / 语音说
    r"(?:语音|音频)(?:回复|回我|说|讲|读|念|回答)(?!的话|的时候|起来)",
    # 读一下 / 念一遍 / 念给我听
    READ_PATTERN,
    # 说给我听 / 说出来 / 说一遍
    SAY_PATTERN,
    # 听听你的声音 / 想听你的声音
    r"听(?:听|一下)?(?:你的|你)?(?:声音|语音)",
    # 用你的声音说
    r"(?:用|以)(?:你(?:的)?)?声音(?:说|讲|读|念)",
    # 英文
    r"\b(?:say|read|speak) (?:it|this|that|them)(?: out loud)?\b",
    r"\buse (?:your )?voice\b",
    r"\bvoice (?:message|reply|note)\b",
    r"\btts\b",
)
DEFAULT_OD_EXCLUDE = (
    # 别用语音 / 不用发语音 / 不要声音
    r"(?:别|不要|不用|不需要|不想|先别|甭|禁止|关掉?)(?:再|给我)?(?:用|发|开|整)?(?:语音|音频|声音)",
    # 打字就行 / 文字回复
    r"(?:打字|文字)(?:就行|就好|回复|说|吧)",
    # 别说话 / 别念了
    r"(?:别|不要|不用)(?:说话|念|读)",
    # 英文否定
    r"\b(?:no|don'?t|do not|without) (?:use )?voice\b",
)

_DEFAULT_OD_HINT = (
    "【本轮语音模式】用户明确要求用语音回答，这条回复会被直接合成为语音朗读。"
    "请直接输出要朗读的内容本身：不要写「好的」「我用语音说」之类的开场白，不要解释、不要旁白，"
    "不要用 Markdown、列表、代码块、链接和 emoji；像平时说话一样口语化，句子短一点。"
    "如果用户要求朗读某句话或引用的内容，就原样读出那段内容。"
)

# 判断“用户是不是在要语音”前，先看有没有这些宽松线索，命中才值得花一次判断模型。
# 目的：把大模型判断从“每条消息”降到“少数可疑消息”，省时也省钱。
_DEFAULT_SOFT_CUES = (
    "声音", "语音", "嗓子", "开口", "说话", "出声", "发声", "念", "读", "朗读", "朗诵",
    "唱", "哄", "喊我", "叫我", "听你", "听我", "听听", "嘴", "音频", "录音", "语音条",
    "voice", "speak", "say", "read", "sing",
)

# MiniMax voice_setting.emotion 的合法取值。whisper / fluent 只在 speech-2.6 上生效，
# speech-2.8 会自动退回 calm，避免接口报错。
MM_EMOTIONS = (
    "happy", "sad", "angry", "fearful", "disgusted", "surprised", "calm", "fluent", "whisper",
)

# 「情绪|关键词,关键词」写法，按顺序优先匹配；方便非程序员在后台直接改。
_DEFAULT_EMO_KEYWORDS = (
    "happy|开心,高兴,哈哈,嘻嘻,太好了,好耶,喜欢,爱你,想你,真棒,笑",
    "sad|难过,伤心,委屈,想哭,哭了,叹气,唉,失落,孤单,舍不得",
    "angry|生气,气死,烦死,讨厌,不理你",
    "fearful|害怕,好怕,紧张,不安,担心",
    "surprised|居然,竟然,天哪,真的吗,不会吧,哇",
    "calm|别怕,没事的,我在,慢慢来,晚安,睡吧,抱抱,乖",
    "whisper|小声,悄悄,耳语,偷偷",
    "disgusted|恶心,想吐,反胃,作呕,呕吐,恶寒,嫌恶",
)

# 只有出现这些“强反感词”才允许关键词触发 disgusted，避免把傲娇/吐槽演成厌恶
_DEFAULT_DISGUST_WORDS = ("恶心", "想吐", "反胃", "作呕", "呕吐", "恶寒", "嫌恶")
# 可选：自动追加到系统提示词后面的“语气标签说明”
_DEFAULT_EMOTION_PROMPT = (
    "【语气标签（可选）】\n"
    "你可以在回复里偶尔使用语音表现标签，让读出来的语气更自然：\n"
    "- 声音标签：(laughs) 笑、(chuckle) 轻笑、(sighs) 叹气、(gasps) 惊讶吸气、"
    "(breath) 换气、(coughs) 轻咳、(clears throat) 清嗓子、(humming) 轻哼、(yawns) 打哈欠\n"
    "- 停顿标签：<#0.5#>（表示停顿约 0.5 秒）\n"
    "规则：\n"
    "1. 一条回复最多 0~1 个，只在情绪真的到位时使用，不要每句都加，也不要连续堆叠。\n"
    "2. 标签是给语音朗读用的，不要解释它，也不要把标签当成正文重复一遍。\n"
    "3. 普通生气、傲娇、吐槽用自然语气即可，不要刻意写成厌恶、反胃或嫌恶。\n"
    "4. 代码、链接、专有名词和数字周围不要加标签。"
)


# ---------- 配置读取 ----------
def _as_bool(value, default: bool) -> bool:
    if isinstance(value, str):
        return {"true": True, "1": True, "false": False, "0": False}.get(
            value.strip().lower(), default
        )
    return default if value is None else bool(value)


def _as_int(value, default: int, lo=None, hi=None) -> int:
    try:
        result = int(value)
    except (TypeError, ValueError):
        result = default
    if lo is not None:
        result = max(lo, result)
    if hi is not None:
        result = min(hi, result)
    return result


def _as_float(value, default: float, lo=None, hi=None) -> float:
    try:
        result = float(value)
    except (TypeError, ValueError):
        result = default
    if lo is not None:
        result = max(lo, result)
    if hi is not None:
        result = min(hi, result)
    return result


def _as_str(value, default: str) -> str:
    text = "" if value is None else str(value).strip()
    return text or default


def _as_list(value) -> tuple:
    if not isinstance(value, (list, tuple)):
        return ()
    return tuple(str(v) for v in value if str(v))


def _as_emo_pairs(value, default=()) -> tuple:
    """把「happy|开心,高兴」这样的配置行解析成 ((happy, (开心, 高兴)), ...)。"""
    rows = _as_list(value)
    if not rows and value is None:
        rows = tuple(default)
    pairs = []
    for row in rows:
        if "|" not in row:
            continue
        emotion, _, words = row.partition("|")
        emotion = emotion.strip().lower()
        if emotion not in MM_EMOTIONS:
            continue
        items = tuple(w.strip() for w in re.split(r"[,，、\s]+", words) if w.strip())
        if items:
            pairs.append((emotion, items))
    return tuple(pairs)


@dataclass(frozen=True)
class Settings:
    """一次处理里用到的全部配置，读一遍、转好类型，后面不再反复 config.get。"""

    enabled: bool
    respect_session_tts: bool
    skip_platforms: tuple
    only_llm: bool
    max_chars: int
    min_chars: int
    prob: float
    filter_url: bool
    url_action: str
    skip_if_code: bool
    skip_if_at: bool
    strip_at_text: bool
    strip_emoji: bool
    cleanup_markdown: bool
    patterns: tuple  # 已编译的自定义过滤正则
    tts_timeout: float
    keep_text: bool
    dedupe: str
    agent_speech_mode: str
    # 语音记忆
    memory: bool
    memory_persist: bool
    memory_size: int
    memory_keep_hours: int
    inject_quote: bool
    match_tolerance: float
    recent_mode: str
    recent_count: int
    recent_minutes: int
    recent_keywords: tuple
    quote_note: str
    recent_note: str
    # 按需语音
    od_enable: bool
    od_patterns: tuple
    od_exclude: tuple
    od_max_chars: int
    od_hint: str
    od_read_quoted: bool
    # 判断模型（省 Token）
    od_use_decision: bool
    od_verify_regex: bool
    od_decision_threshold: float
    od_decision_provider: str
    od_soft_cues: tuple
    # MiniMax 情绪合成
    emo_enable: bool
    emo_keywords: tuple
    emo_judge: bool
    emo_judge_provider: str
    emo_context: bool
    emo_judge_first: bool
    emo_auto: tuple
    anchor_timeout: float
    disgust_min: float
    disgust_words: tuple
    strip_tags: bool
    emo_prompt_enable: bool
    emo_prompt: str
    anchor_language: str
    anchor_provider: str


def agent_mode(config) -> str:
    mode = config.get("agent_speech_mode")
    return mode if mode in ("dedupe", "final") else "all"


def capture_segments(config) -> bool:
    """Agent 钩子只需检查这两个开关，无须编译整份配置。"""
    return agent_mode(config) != "all" and _as_bool(config.get("enabled"), True)


class SettingsReader:
    def __init__(self, warn: Callable[[str], None]):
        self._warn = warn
        self._pat_raw: tuple = ()
        self._pat_compiled: tuple = ()
        self._bad_patterns: set = set()
        self._od_cache: dict = {}

    # ---------- 配置 ----------
    def _compiled_patterns(self, raws: tuple) -> tuple:
        if raws == self._pat_raw:
            return self._pat_compiled
        compiled = []
        for pattern in raws:
            try:
                compiled.append(re.compile(pattern))
            except re.error as exc:
                if pattern not in self._bad_patterns:  # 每条无效规则只提醒一次，不刷屏
                    self._bad_patterns.add(pattern)
                    self._warn(f"[tts_ondemand] 自定义过滤正则无效 {pattern!r}: {exc}")
        self._pat_raw, self._pat_compiled = raws, tuple(compiled)
        return self._pat_compiled

    def _compiled_od(self, patterns, slot: str) -> tuple:
        """按需语音的触发/排除正则，配置不变就复用编译结果。"""
        key = tuple(patterns)
        cached = self._od_cache.get(slot)
        if cached and cached[0] == key:
            return cached[1]
        compiled = []
        for pattern in key:
            try:
                compiled.append(re.compile(pattern, re.IGNORECASE))
            except re.error as exc:
                self._warn(f"[tts_ondemand] 按需语音正则无效 {pattern!r}: {exc}")
        self._od_cache[slot] = (key, tuple(compiled))
        return self._od_cache[slot][1]

    def read(self, c) -> Settings:
        keywords = c.get("recent_keywords")
        recent_mode = _as_str(c.get("recent_mode"), "keywords")
        od_patterns = _as_list(c.get("on_demand_patterns")) or DEFAULT_OD_PATTERNS
        od_exclude = _as_list(c.get("on_demand_exclude")) or DEFAULT_OD_EXCLUDE
        return Settings(
            enabled=_as_bool(c.get("enabled"), True),
            respect_session_tts=_as_bool(c.get("respect_session_tts"), True),
            skip_platforms=_as_list(c.get("skip_platforms")),
            only_llm=_as_bool(c.get("only_llm_result"), True),
            max_chars=_as_int(c.get("max_chars"), 80),
            min_chars=_as_int(c.get("min_chars"), 1),
            prob=_as_float(c.get("trigger_probability"), 1.0, lo=0.0, hi=1.0),
            filter_url=_as_bool(c.get("filter_url"), True),
            url_action=_as_str(c.get("url_action"), "append_links"),
            skip_if_code=_as_bool(c.get("skip_if_code"), True),
            skip_if_at=_as_bool(c.get("skip_if_at"), True),
            strip_at_text=_as_bool(c.get("strip_at_text"), True),
            strip_emoji=_as_bool(c.get("strip_emoji"), True),
            cleanup_markdown=_as_bool(c.get("cleanup_markdown"), True),
            patterns=self._compiled_patterns(_as_list(c.get("custom_filter_patterns"))),
            tts_timeout=_as_float(c.get("tts_timeout"), 30.0, lo=0.0),
            keep_text=_as_bool(c.get("keep_text"), False),
            dedupe=_as_str(c.get("dedupe_same_event"), "drop"),
            agent_speech_mode=agent_mode(c),
            memory=_as_bool(c.get("voice_memory"), True),
            memory_persist=_as_bool(c.get("memory_persist"), True),
            memory_size=_as_int(c.get("memory_size"), 30, lo=1, hi=200),
            memory_keep_hours=_as_int(c.get("memory_keep_hours"), 168, lo=1, hi=24 * 365),
            inject_quote=_as_bool(c.get("inject_quote"), True),
            match_tolerance=_as_float(c.get("match_tolerance"), 30.0, lo=3.0, hi=600.0),
            recent_mode=recent_mode if recent_mode in ("keywords", "always", "off") else "keywords",
            recent_count=_as_int(c.get("recent_count"), 3, lo=1, hi=10),
            recent_minutes=_as_int(c.get("recent_minutes"), 30, lo=1, hi=1440),
            recent_keywords=_as_list(keywords) if keywords is not None else _DEFAULT_KEYWORDS,
            quote_note=_as_str(c.get("quote_note_template"), _DEFAULT_QUOTE_NOTE),
            recent_note=_as_str(c.get("recent_note_template"), _DEFAULT_RECENT_NOTE),
            od_enable=_as_bool(c.get("on_demand"), True),
            od_patterns=self._compiled_od(od_patterns, "patterns"),
            od_exclude=self._compiled_od(od_exclude, "exclude"),
            od_max_chars=_as_int(c.get("on_demand_max_chars"), 200, lo=0),
            od_hint=_as_str(c.get("on_demand_hint"), _DEFAULT_OD_HINT),
            od_read_quoted=_as_bool(c.get("on_demand_read_quoted"), True),
            od_use_decision=_as_bool(c.get("on_demand_use_decision"), True),
            od_verify_regex=_as_bool(c.get("on_demand_verify_regex"), False),
            od_decision_threshold=_as_float(
                c.get("on_demand_decision_threshold"), 0.6, lo=0.05, hi=0.95
            ),
            od_decision_provider=_as_str(c.get("on_demand_decision_provider"), ""),
            od_soft_cues=(
                _as_list(c.get("on_demand_soft_cues"))
                if c.get("on_demand_soft_cues") is not None
                else _DEFAULT_SOFT_CUES
            ),
            emo_enable=_as_bool(c.get("minimax_emotion"), True),
            emo_keywords=_as_emo_pairs(c.get("minimax_emotion_keywords"), _DEFAULT_EMO_KEYWORDS),
            emo_judge=_as_bool(c.get("minimax_emotion_judge"), False),
            emo_judge_provider=_as_str(c.get("minimax_emotion_judge_provider"), ""),
            disgust_min=_as_float(c.get("disgusted_min_probability"), 0.8, lo=0.5, hi=0.99),
            disgust_words=_as_list(c.get("disgusted_keywords")) or _DEFAULT_DISGUST_WORDS,
            strip_tags=_as_bool(c.get("strip_tags_in_text"), True),
            emo_prompt_enable=_as_bool(c.get("emotion_prompt_enable"), False),
            emo_prompt=_as_str(c.get("emotion_prompt"), _DEFAULT_EMOTION_PROMPT),
            anchor_language=_as_str(c.get("anchor_language"), "关闭"),
            anchor_provider=_as_str(c.get("anchor_provider"), ""),
            anchor_timeout=_as_float(c.get("anchor_timeout"), 30.0, lo=0.0),
            emo_context=_as_bool(c.get("minimax_emotion_context"), False),
            emo_judge_first=_as_bool(c.get("minimax_emotion_judge_first"), True),
            emo_auto=tuple(v.strip().lower() for v in _as_list(c.get("minimax_emotion_auto"))),
        )
