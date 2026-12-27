"""AstrBot 只读配置页。仅展示显式列出的插件字段。"""

import json
import math
import re
from pathlib import Path

if __package__:
    from . import voice_intent
    from .tts_config import SettingsReader
else:
    import voice_intent
    from tts_config import SettingsReader


ROUTE = "/astrbot_plugin_tts_ondemand/settings"
TEST_ROUTE = "/astrbot_plugin_tts_ondemand/intent-test"
TEST_LIMIT = 2000
BASIC = "基础与普通回复"
INTENT = "按需触发"
TRANSLATION = "翻译与合成"
EMOTION = "MiniMax 专属 · 情绪判断"
GROUPS = {
    BASIC: (
        "enabled", "respect_session_tts", "only_llm_result", "skip_platforms",
        "min_chars", "max_chars", "trigger_probability",
    ),
    INTENT: (
        "on_demand", "on_demand_patterns", "on_demand_exclude", "on_demand_max_chars",
        "on_demand_hint", "on_demand_read_quoted", "on_demand_use_decision",
        "on_demand_verify_regex", "on_demand_decision_threshold",
        "on_demand_decision_provider", "on_demand_soft_cues",
    ),
    "朗读文本与标签": (
        "filter_url", "url_action", "skip_if_code", "skip_if_at", "strip_at_text",
        "strip_emoji", "cleanup_markdown", "custom_filter_patterns", "strip_tags_in_text",
        "emotion_prompt_enable", "emotion_prompt",
    ),
    TRANSLATION: ("anchor_language", "anchor_provider", "anchor_timeout", "tts_timeout"),
    EMOTION: (
        "minimax_emotion", "minimax_emotion_judge", "minimax_emotion_judge_first",
        "minimax_emotion_judge_provider", "minimax_emotion_context", "minimax_emotion_auto",
        "disgusted_min_probability", "minimax_emotion_keywords", "disgusted_keywords",
    ),
    "回复方式": ("keep_text", "agent_speech_mode", "dedupe_same_event"),
    "语音记忆": (
        "voice_memory", "memory_persist", "memory_size", "memory_keep_hours",
        "inject_quote", "match_tolerance", "recent_mode", "recent_count",
        "recent_minutes", "recent_keywords", "quote_note_template", "recent_note_template",
    ),
}

_ATTRS = {
    "only_llm_result": "only_llm", "trigger_probability": "prob",
    "on_demand": "od_enable", "custom_filter_patterns": "patterns",
    "strip_tags_in_text": "strip_tags", "dedupe_same_event": "dedupe",
    "minimax_emotion": "emo_enable", "disgusted_min_probability": "disgust_min",
    "disgusted_keywords": "disgust_words", "emotion_prompt_enable": "emo_prompt_enable",
    "emotion_prompt": "emo_prompt", "voice_memory": "memory",
    "quote_note_template": "quote_note", "recent_note_template": "recent_note",
}


def setting_attr(key):
    if key.startswith("on_demand_"):
        return "od_" + key.removeprefix("on_demand_")
    if key.startswith("minimax_emotion_"):
        return "emo_" + key.removeprefix("minimax_emotion_")
    return _ATTRS.get(key, key)


def _effective(settings, key):
    value = getattr(settings, setting_attr(key))
    if key == "minimax_emotion_keywords":
        return [name + "|" + ",".join(words) for name, words in value]
    if isinstance(value, tuple):
        return [item.pattern if isinstance(item, re.Pattern) else item for item in value]
    return value


def _display(value, field):
    # 模板可能含有私聊人设，浏览器只需要长度。
    if field["type"] == "text":
        return f"正文已隐藏（{len(value)} 字）" if isinstance(value, str) else "未设置"
    if value is None or isinstance(value, float) and not math.isfinite(value):
        return "（格式异常）"
    return value


def _safe_value(value, field):
    if field["type"] == "list":
        if isinstance(value, (list, tuple)):
            return [item for item in value if isinstance(item, str)]
        return None
    return value if isinstance(value, (str, int, float)) else None


def _overview(cfg):
    """只解释插件开关，不推测会话选中的 TTS 或判断服务是否可用。"""
    if not cfg.enabled:
        return {BASIC: "插件总开关已关闭，以下配置暂不生效。"}
    if not cfg.od_enable:
        intent = "已关闭点名触发，只按普通回复规则处理。"
    elif not cfg.od_use_decision:
        intent = "只用本地规则识别语音请求，点名时跳过概率。"
    elif cfg.od_verify_regex:
        intent = "模型复核用户是否点名要语音，确认后跳过概率。"
    else:
        intent = "点名时跳过概率。先看本地规则，带语音线索的短消息可交给模型。"

    if not cfg.emo_enable:
        emotion = "沿用提供商的语气设置，插件不指定情绪。"
    elif not cfg.emo_judge:
        emotion = "先看标记，再匹配关键词，不调用情绪判断模型。"
    elif cfg.emo_judge_first:
        emotion = "优先看 [sad] 等标记，跳过关键词。模型可选具体情绪或 auto。"
    else:
        emotion = "先看标记和关键词，未命中再让模型选情绪或 auto。"
    language = cfg.anchor_language
    translation = "按原文朗读。"
    if language in ("日语", "英语"):
        translation = f"合成前将台词翻译成{language}。"
    elif language != "关闭":
        translation = "语音语言配置异常，请检查原生设置。"
    return {
        BASIC: f"符合条件的普通回复按 {cfg.prob * 100:g}% 的概率转语音。",
        INTENT: intent,
        TRANSLATION: translation,
        EMOTION: emotion,
    }


def _inactive_reasons(cfg):
    """保留已保存的值，同时说明哪些选项被当前模式跳过。"""
    reasons = {}
    if not cfg.enabled:
        return reasons  # 总开关由概览统一说明
    if not cfg.od_enable:
        reasons.update({k: "按需触发已关闭" for k in GROUPS[INTENT] if k != "on_demand"})
    elif not cfg.od_use_decision:
        for key in ("on_demand_verify_regex", "on_demand_decision_threshold",
                    "on_demand_decision_provider", "on_demand_soft_cues"):
            reasons[key] = "语音请求的模型判断已关闭"
    if cfg.anchor_language == "关闭":
        reasons["anchor_provider"] = reasons["anchor_timeout"] = "未开启翻译"
    if not cfg.emo_prompt_enable:
        reasons["emotion_prompt"] = "未开启标签提示词"
    if not cfg.emo_enable:
        reasons.update({k: "MiniMax 情绪合成已关闭" for k in GROUPS[EMOTION] if k != "minimax_emotion"})
    elif not cfg.emo_judge:
        for key in ("minimax_emotion_judge_provider", "minimax_emotion_context",
                    "minimax_emotion_judge_first", "disgusted_min_probability"):
            reasons[key] = "未开启情绪判断模型"
    elif cfg.emo_judge_first:
        reasons["minimax_emotion_keywords"] = reasons["disgusted_keywords"] = "模型优先，跳过关键词"
    return reasons


def snapshot(config, schema):
    """按与语音处理相同的规则读取快照，不触碰运行实例的正则缓存。"""
    values = {}
    for keys in GROUPS.values():
        for key in keys:
            spec = schema[key]
            values[key] = _safe_value(config.get(key, spec["default"]), spec)
    settings = SettingsReader(lambda _: None).read(values)
    overview = _overview(settings)
    inactive = _inactive_reasons(settings)
    groups = []
    for name, keys in GROUPS.items():
        rows = []
        for key in keys:
            spec = schema[key]
            current = values[key]
            effective = _effective(settings, key)
            default = spec["default"]
            rows.append({
                "key": key,
                "label": re.sub(r"^【[^】]*】", "", spec["description"]),
                "hint": spec.get("hint", ""),
                "inactive": inactive.get(key, ""),
                "current": _display(current, spec),
                "default": _display(default, spec),
                "changed": current != default,
                "effective": _display(effective, spec),
                "normalized": current != effective or (
                    isinstance(current, bool) != isinstance(effective, bool)
                ),
            })
        groups.append({
            "name": name, "scope": "minimax" if name == EMOTION else "common",
            "summary": overview.get(name, ""), "rows": rows,
        })
    return {"version": 1, "groups": groups}


def preview_intent(text, config):
    """只运行本地规则，不返回待发送给模型的样本，不读取真实引用或会话。"""
    cfg = SettingsReader(lambda _: None).read(config)
    text = text.strip()
    check = voice_intent.analyze(text, cfg)
    plan = check.plan
    candidate = plan.fallback or plan.sample is not None
    return {
        "reason": check.reason if cfg.enabled else "plugin_off",
        "matched": check.matched[:60] + ("…" if len(check.matched) > 60 else ""),
        "would_judge": plan.sample is not None,
        "fallback": plan.fallback,
        "read_quote": candidate and voice_intent.should_read_quote(text, cfg),
        "probability": cfg.prob,
    }


def register(context, config):
    """设置只读，模拟消息仅通过 POST 请求体传入。"""
    register_api = getattr(context, "register_web_api", None)
    routes = getattr(context, "registered_web_apis", None)
    if not callable(register_api) or not isinstance(routes, list):
        return None

    from astrbot.api.web import error_response, json_response, request
    from astrbot.core.workspace import API_KEY_USERNAME_PREFIX

    schema = json.loads(Path(__file__).with_name("_conf_schema.json").read_bytes())

    def dashboard_user():
        # 扩展路由也可接受仅有插件权限的 API key。配置预览仅供已登录的面板用户。
        user = request.username
        return user and not user.startswith(API_KEY_USERNAME_PREFIX)

    def response(data):
        return json_response({"status": "ok", "data": data}, headers={"Cache-Control": "private, no-store"})

    async def settings():
        if not dashboard_user():
            return error_response("请登录 AstrBot 管理面板。", status_code=403)
        return response(snapshot(config, schema))

    async def intent_test():
        if not dashboard_user():
            return error_response("请登录 AstrBot 管理面板。", status_code=403)
        if len(await request.body()) > 32768:
            return error_response("模拟消息过长。", status_code=413)
        payload = await request.json()
        if not isinstance(payload, dict) or set(payload) != {"text"}:
            return error_response("只接受一条模拟消息。", status_code=400)
        text = payload["text"]
        if not isinstance(text, str) or not text.strip() or len(text) > TEST_LIMIT:
            return error_response(f"请输入 1 到 {TEST_LIMIT} 字的模拟消息。", status_code=400)
        return response(preview_intent(text, config))

    def remove():
        # 重载时新实例可能已经替换了同名路由，只移除本实例的回调。
        routes[:] = [entry for entry in routes if entry[1] is not settings and entry[1] is not intent_test]

    try:
        register_api(ROUTE, settings, ["GET"], "查看按需语音配置（只读）")
        register_api(TEST_ROUTE, intent_test, ["POST"], "本地模拟语音请求（不调用模型）")
    except Exception:
        remove()
        raise
    return remove
