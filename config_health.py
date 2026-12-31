"""面板静态检查。只读已加载的模型元数据和默认配置，不执行正则或调用模型。"""

from collections.abc import Mapping

if __package__:
    from . import tts_config
else:
    import tts_config


def _backtracking_risk(pattern):
    """只提示常见的高风险结构，不把静态判断当成超时实测或保存限制。"""
    try:
        from re import _parser as parser
    except ImportError:  # Python 3.10
        try:
            import sre_parse as parser
        except ImportError:
            return False

    def visit(nodes, repeated=False):
        for op, arg in nodes:
            if op in (parser.MAX_REPEAT, parser.MIN_REPEAT):
                lo, hi, body = arg
                unbounded = hi == parser.MAXREPEAT
                if repeated and unbounded and len(nodes) == 1:
                    return True
                if visit(body, unbounded or (repeated and lo == hi == 1)):
                    return True
            elif op == parser.SUBPATTERN:
                if visit(arg[-1], repeated and len(nodes) == 1):
                    return True
            elif op == parser.BRANCH:
                branches = arg[1]
                # (a|aa)+ 会被解析为 a 后接空分支或另一个 a。
                if repeated and any(not b for b in branches):
                    return True
                if any(visit(branch) for branch in branches):
                    return True
        return False

    try:
        return visit(parser.parse(pattern.pattern, pattern.flags))
    except Exception:
        # 部分 Python 实现没有兼容的内部语法树。语法检查仍使用运行时编译结果。
        return False


def _regex_issues(cfg, values, warn):
    rules = {"custom_filter_patterns": cfg.patterns}
    if cfg.od_enable:
        rules.update(on_demand_patterns=cfg.od_patterns, on_demand_exclude=cfg.od_exclude)
    for key, compiled in rules.items():
        valid = {p.pattern: p for p in compiled}
        invalid, risky = [], []
        for line, source in enumerate(values[key] or (), 1):
            if not source:
                continue
            if source not in valid:
                invalid.append(line)
            elif _backtracking_risk(valid[source]):
                risky.append(line)
        for lines, code, tip in (
            (invalid, "regex_invalid", "正则无效，运行时会跳过。请检查括号、转义和重复次数。"),
            (risky, "regex_risk", "存在重复嵌套或重叠分支，长消息可能匹配很慢。建议简化重复部分。"),
        ):
            if lines:
                nums = "、".join(map(str, lines[:5]))
                count = f"等 {len(lines)} 条" if len(lines) > 5 else ""
                warn(key, code, f"第 {nums} 行{count}{tip}")


def _tts_models(context):
    try:
        return [(p.meta().type, getattr(p, "model_name", None)) for p in context.get_all_tts_providers()]
    except Exception:
        return None  # 无法确认时不推断提供商缺失


def _profile_issues(cfg, context, warn):
    try:
        profile = context.get_config()
    except Exception:
        return
    if not isinstance(profile, Mapping):
        return
    agent = profile.get("provider_settings")
    if cfg.agent_speech_mode != "all" and isinstance(agent, Mapping):
        needed = []
        if agent.get("streaming_response") is not False:
            needed.append("关闭流式回复")
        if agent.get("buffer_intermediate_messages") is not True:
            needed.append("开启中间消息缓冲")
        if needed:
            warn("agent_speech_mode", "agent_mode",
                 "默认配置下会按全部内容朗读。要按 Agent 阶段处理，请" + "并".join(needed) + "。")

    tts = profile.get("provider_tts_settings")
    if not isinstance(tts, Mapping):
        return
    if tts.get("enable") is False and cfg.respect_session_tts:
        warn("respect_session_tts", "tts_off",
             "默认配置关闭了 TTS。跟随会话开关时，请在需要语音的会话启用 TTS。")
    if tts.get("enable"):
        try:
            probability = float(tts.get("trigger_probability", 0))
        except (ValueError, TypeError, OverflowError):
            return
        if probability > 0:
            warn("trigger_probability", "native_tts",
                 "默认配置的内置 TTS 也会触发，可能重复朗读。建议将 AstrBot 内置 TTS 触发概率设为 0。")


def check(cfg, values, context, inventory):
    """只检查已启用的路径。返回稳定的字段键和提示，不回传模型凭据或用户文本。"""
    issues = []

    def warn(key, code, message):
        issues.append({"key": key, "code": code, "message": message})

    if not cfg.enabled:
        return issues

    def model(key, selected, kind, name):
        ids, complete = inventory[kind]
        if not complete:
            return
        if selected and selected not in ids:
            warn(key, "model_missing", f"指定的{name}未加载。请在 AstrBot 启用该模型或重新选择。")
        elif not selected and not ids:
            warn(key, "model_empty", f"没有可用的{name}。请先在 AstrBot 添加并启用对应的提供商。")

    voices = _tts_models(context)
    minimax = [name for kind, name in voices or () if kind == "minimax_tts_api"]
    if voices == []:
        warn("enabled", "tts_missing", "未加载语音合成提供商。请先在 AstrBot 启用一个 TTS 模型。")
    if cfg.od_enable and cfg.od_use_decision:
        if cfg.od_verify_regex or cfg.od_soft_cues:
            model("on_demand_decision_provider", cfg.od_decision_provider, "decision", "语音请求判断模型")
        else:
            warn("on_demand_use_decision", "decision_unused",
                 "未开启正则复核，短消息线索也为空。模型判断不会触发，请启用复核或添加线索。")
    if cfg.anchor_language in tts_config.ANCHOR_LANGUAGES:
        model("anchor_provider", cfg.anchor_provider, "chat", "翻译用对话模型")
        if any(not tts_config.anchor_target(row) for row in cfg.anchor_whitelist):
            warn("anchor_whitelist", "invalid_target", "无效的白名单条目不会匹配。请逐行填写群号、群聊:群ID 或 私聊:用户ID。")
    elif cfg.anchor_language != "关闭":
        warn("anchor_language", "language", "无法识别当前翻译语言，请重新选择。")
    if voices is not None and not minimax:
        if voices and (cfg.emo_enable or cfg.emo_prompt_enable):
            key = "minimax_emotion" if cfg.emo_enable else "emotion_prompt_enable"
            warn(key, "minimax_missing", "未加载 MiniMax TTS API。仍可朗读，但情绪判断和自动语气标签不生效。")
    else:
        if cfg.emo_enable and cfg.emo_judge:
            model("minimax_emotion_judge_provider", cfg.emo_judge_provider, "decision", "情绪判断模型")
        if cfg.emo_prompt_enable and minimax and all(
            name and name not in tts_config.VOICE_TAG_MODELS for name in minimax
        ):
            warn("emotion_prompt_enable", "tags_model", "自动添加语气标签需要 MiniMax Speech 2.8 HD 或 Turbo。")
    if not cfg.od_enable and cfg.prob == 0:
        warn("on_demand", "no_trigger", "按需语音已关闭，普通回复概率也为 0。插件不会生成语音。")
    if cfg.prob > 0 and cfg.max_chars > 0 and cfg.min_chars > cfg.max_chars:
        warn("min_chars", "length_range", "字数下限高于上限，普通回复无法转语音。请调整范围或将上限设为 0。")
    if cfg.memory and cfg.recent_mode == "keywords" and not cfg.recent_keywords:
        warn("recent_keywords", "no_keywords", "关键词列表为空，无法按关键词补充最近语音。请添加关键词或更换补充方式。")
    _profile_issues(cfg, context, warn)
    _regex_issues(cfg, values, warn)
    return issues
