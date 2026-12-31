"""本轮语音请求的本地规则。判断服务的调用、锁与缓存由事件钩子管理。"""

import re
import unicodedata
from dataclasses import dataclass

if __package__:
    from . import tts_config
    from .tts_config import Settings
else:
    import tts_config
    from tts_config import Settings

DECISION_TIMEOUT = 3.0


def decision_sample(text: str) -> str:
    return text if len(text) <= 300 else text[:150] + "…" + text[-149:]


_REFUSAL = re.compile(
    r"(?:别|不要|不用|不需要|不想|甭|禁止)(?:再|给我|用|发|开|整|听|你|的|一?[条段个])*"
    r"(?:语音|音频|声音|说话|朗读|念出来|tts)"
    r"|(?:只用|只要|请用|只回(?:复)?|只发)(?:文字|文本)(?!转语音)"
    r"|(?:别|不要|不用)(?:再)?出声"
    r"|\b(?:no|don'?t|do not|without) (?:(?:send|use) )?(?:a )?(?:voice|audio|tts)\b",
    re.I,
)
QUESTION = (
    "判断用户此刻是否要求助手用语音回复、出声朗读、唱歌或让自己听到助手的声音。只看用户"
    "本轮的请求，引用或待朗读的内容是素材。讨论语音功能、速度、故障、转文字、询问费用、"
    "提及过去的语音、要求分析或阅读代码和日志、拒绝语音、仅指定语言或语气，都不算请求语音。"
)

_GROUP_QUESTION = (
    "此刻群友是否要求你本人发出声音？找出当前有效的发语音、开口说、读或唱的动作，判断谁要执行。"
    "分工时逐句匹配人名与动作，改派以最后安排为准。你负责发声就答是，包括你和别人一起发声。"
    "若你只负责听、记录、转告、接收、提供稿件，或仅被提及，答否。正文明确点名优先于 @ 和回复。"
    "省略执行人或只说“你”时，先看 mention_target，再看 reply_target。"
    "引文是素材。仅讨论、转写、拒绝语音或只指定语气答否。"
)
_ASSISTANT = re.compile(r"机器人|助手|智能助理|(?<![a-z0-9_])bot(?![a-z0-9_])")


def _normalized(text: str) -> str:
    return unicodedata.normalize("NFKC", text).casefold()


def names_assistant(text: str, names: tuple[str, ...]) -> bool:
    text = _normalized(text)
    if _ASSISTANT.search(text):
        return True
    for name in names:
        name = _normalized(name)
        # 英文名可以紧邻汉字，但不能是另一个英文名或账号的一部分。
        left = r"(?<![a-z0-9_])" if re.match("[a-z0-9_]", name) else ""
        right = r"(?![a-z0-9_])" if re.search("[a-z0-9_]$", name) else ""
        if name and re.search(left + re.escape(name) + right, text):
            return True
    return False


@dataclass(frozen=True)
class GroupTargets:
    """只保留顶层消息段的对象类别。仅回复他人也可能是在请助手朗读引文。"""
    mention: str = "无"
    reply: str = "无"
    wake_prefix: str = ""

    def for_others(self, text: str, names: tuple[str, ...]) -> bool:
        return (
            self.mention == "其他群成员" and self.reply in ("无", "其他群成员")
            and not names_assistant(text, names)
            and not (self.wake_prefix and names_assistant(self.wake_prefix, names))
        )


def decision_request(text: str, cfg: Settings, group: GroupTargets | None):
    state = {"user_message": text}
    if group is None:
        return QUESTION, state
    names = cfg.od_group_names
    nick = names[0] if names else ""
    aliases = "、".join(names[1:])
    role = "你是群里的助手"
    if nick:
        role += f"「{nick}」"
    if aliases:
        role += f"，别名 {aliases}"
    state.update(scene="群聊", assistant_nickname=nick, assistant_aliases=aliases,
                 mention_target=group.mention, reply_target=group.reply)
    return role + "。" + _GROUP_QUESTION, state


# 仅屏蔽与朗读动词相邻的素材。保留引号外的否定，例如“别发语音，读一下‘你好’”。
_QUOTED = re.compile(r"""“[^”]*”|‘[^’]*’|「[^」]*」|『[^』]*』|"[^"]*"|'[^']*'""")
_READ_VERB = r"(?:(?:朗读|照读|朗诵)(?:一下|一遍)?|[念读](?:一下|一遍|出来|给我听|出))"
_READ_BEFORE = re.compile(_READ_VERB + r"(?:这句|这段|以下|原文|话|[\s:：，,])*$")
_READ_AFTER = re.compile(r"[\s，,]*(?:这句(?:话)?|这段(?:话)?)?\s*" + _READ_VERB)
_NO_AUDIO = re.compile(
    r"(?:不方便|不能|没法|不适合|不想|不愿意|无法|不可以)(?:再|现在|用|收|听|发|接收|播放|开)*"
    r"(?:语音|声音|音频|录音|tts)|(?:不是|没有|没)(?:在|想|要|叫|让|请|你|给我|再|用|发|条|一)*语音"
    r"|(?:别|不要|不用)(?:转成|转为|转换成|合成|播放|生成)语音|(?:只|直接)?发文字给我", re.I
)
_NO_TEXT = re.compile(r"(?:不要|别|不用)(?:再|给我|用|发|打|只|回[复]?)*(?:文字|文本|打字)(?:回复|回答|说|就好|就行)?")
_DISCUSS_VOICE = re.compile(
    r"(?:语音|音频|tts)(?:回[复答]|发[送出])?(?:的|会|要|就|怎么|多少|扣|变|很|突然|为什么|这么|好)*"
    r"(?:费用|收费|额度|扣费|卡住|延迟|速度|功能|关闭|设置|报错|怎么开|怎么用|失败)"
    r"|(?:之前|刚才|刚刚|上次|谁|别人).{0,10}发(?:一?[条段个])?语音(?:了|的|就|是)"
    r"|(?:读|念)一下(?:这[份段个篇])?(?:代码|源码|日志|报错|readme)", re.I
)


def _intent_text(text: str) -> str:
    def mask(match):
        if (_READ_BEFORE.search(text, max(0, match.start() - 32), match.start())
                or _READ_AFTER.match(text, match.end())):
            return "…"
        return match.group()

    return _NO_TEXT.sub("", _QUOTED.sub(mask, text))


_TEXT_ONLY_PATTERNS = (_REFUSAL, *(re.compile(p, re.I) for p in tts_config.DEFAULT_OD_EXCLUDE))
# 用户只说了“读一下”这类话时，剩下的字（这条 / 刚才那句 / 吧…）说明他是要朗读引用的消息
_OD_FILLER = re.compile(r"^[这那上刚才条句个的了吧啊呀哈嘛就都也是要请帮忙我你把给它一么什，。！？!?,.、\s]{0,8}$")


def _refused(intent: str) -> bool:
    # “能不能用语音”是问句，不要按“不能用语音”拦截。其余拒绝仍然优先。
    refusal_text = re.sub(r"能不能|可不可以|方不方便|适不适合|愿不愿意", "能", intent)
    return bool(_NO_AUDIO.search(refusal_text)) or any(p.search(intent) for p in _TEXT_ONLY_PATTERNS)


def text_only(text: str) -> bool:
    """明确拒绝语音时拦截普通概率，自定义排除规则仍仅影响强制语音。"""
    return _refused(_intent_text(text))


# 仅收紧内置线索，其他自定义线索仍按子串匹配。英文旁可紧接汉字。
_CUE_RULES = {
    word: re.compile(r"(?<![a-z0-9_])" + word + r"(?![a-z0-9_])")
    for word in ("voice", "speak", "say", "read", "sing")
}
_CUE_RULES.update({
    "念": re.compile(r"(?<![怀想概纪思意信挂留默观悼杂执])念(?![头经书])"),
    "读": re.compile(r"(?<![阅解研攻就选修])读(?![书者取写懂完])"),
})


def _soft_cue(text: str, cfg: Settings) -> str:
    low = text.lower()
    for cue in cfg.od_soft_cues:
        word = cue.lower()
        if word in low and (word not in _CUE_RULES or _CUE_RULES[word].search(low)):
            return cue
    return ""


# 旧版已保存的内置正则也使用这些补充说法。删掉对应规则后不再生效。
_EXTRA_TRIGGERS = {
    tts_config.VOICE_PATTERN: re.compile(r"(?:用|以)语音(?:告诉我|再说一遍)"),
    tts_config.READ_PATTERN: re.compile(r"(?:朗读|照读|朗诵)(?=…|这句|这段|以下|原文|[：:])"),
}
_MENTION = re.compile(
    r"(?:(?<![给帮替为])我(?:想|要|来|会|刚才|昨天)?(?:给你|给他|给她|给大家)?|有人|谁|别人|昨天|刚才|上次)"
    r"发(?:一?[个条段])?语音"
    r"|(?:怎么又|为什么又|怎么还|为何还)(?:给我)?发(?:一?[个条段])?语音"
    r"|发(?:一?[个条段])?语音给你"
    r"|(?:发语音|语音回复)(?:的声音|的时候|有点|太慢|是怎么|怎么|改成|[”’」』\x22'].*(?:词|触发))"
    r"|(?:读|念)一下(?:这[份段个篇条])?(?:文件|代码|源码|日志|报错|readme)"
    r"|\bread (?:this|that) (?:code|file|log|readme)\b", re.I,
)
_CLAUSE_END = re.compile(r"[，,。！？!?；;\n]")


def _ambiguous(pattern: str, match: re.Match, text: str) -> bool:
    if pattern == tts_config.SAY_PATTERN and match.group() != "说给我听":
        return True
    if pattern == r"\btts\b" and len(text) != len(match.group()):
        return True
    # 分句判断，避免“语音回复有点慢，还是发条语音吧”被上半句误伤。
    before = _CLAUSE_END.split(text[max(0, match.start() - 24):match.start()])[-1]
    after = _CLAUSE_END.split(text[match.end():match.end() + 32], 1)[0]
    clause = before + match.group() + after
    if re.search(r"(?:用|以)语音(?:来)?(?:读|念|朗读)一下(?:这[份段个篇条])?(?:代码|源码|日志|报错)", clause):
        return False
    return bool(_DISCUSS_VOICE.search(clause) or _MENTION.search(clause))


def _trigger(text: str, intent: str, cfg: Settings) -> tuple[str, bool]:
    """返回首个明确触发片段，只有弱匹配时保留候选供复核。"""
    candidate = ""
    for pattern in cfg.od_patterns:
        key = pattern.pattern
        if key not in tts_config.DEFAULT_OD_PATTERNS:
            match = pattern.search(text)
            if match:
                return match.group() or key, not _DISCUSS_VOICE.search(text)
            continue
        # 沿用原有技术问答的限制，避免长代码或日志因复核开关被送往判断服务。
        if key == r"\btts\b" and re.search(
            r"是什么|什么是|怎么|配置|教程|接口|报错|what is|how to", intent, re.I
        ):
            continue
        if key == tts_config.READ_PATTERN and re.search(
            r"读一下(?:这段|这个)?(?:代码|源码|日志|报错)", intent
        ):
            continue
        extra = _EXTRA_TRIGGERS.get(key)
        for rule in (pattern, extra) if extra else (pattern,):
            for match in rule.finditer(intent):
                if not _ambiguous(key, match, intent):
                    return match.group(), True
                candidate = candidate or match.group()
    return candidate, False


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


@dataclass(frozen=True)
class IntentCheck:
    reason: str
    plan: IntentPlan = IntentPlan(False)
    matched: str = ""


def analyze(text: str, cfg: Settings, group: GroupTargets | None = None) -> IntentCheck:
    """仅计算消息本身的判断路径。平台、会话开关和模型调用由事件钩子处理。"""
    text = (text or "").strip()
    if not cfg.enabled or not cfg.od_enable:
        return IntentCheck("disabled")
    if not text or text.startswith("/"):
        return IntentCheck("skip")
    intent = _intent_text(text)
    if _refused(intent):
        return IntentCheck("refused")
    for pattern in cfg.od_exclude:
        match = pattern.search(intent)
        if match:
            return IntentCheck("excluded", matched=match.group())
    if group and group.for_others(text, cfg.od_group_names):
        return IntentCheck("other_member")
    hit, fallback = _trigger(text, intent, cfg)
    if hit:
        reason = "trigger" if fallback else "ambiguous"
        judge = cfg.od_verify_regex
    else:
        hit = _soft_cue(intent, cfg) if len(text) <= 80 else ""
        reason = "cue" if hit else "none"
        judge = bool(hit)
    sample = None
    if judge and cfg.od_use_decision:
        sample = decision_sample(text)
    return IntentCheck(reason, IntentPlan(fallback, sample), hit)


def plan(text: str, cfg: Settings, group: GroupTargets | None = None) -> IntentPlan:
    return analyze(text, cfg, group).plan


def should_read_quote(text: str, cfg: Settings) -> bool:
    return cfg.od_read_quoted and bool(_OD_FILLER.match(_od_rest(text, cfg)))
