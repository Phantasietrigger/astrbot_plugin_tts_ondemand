"""AstrBot 只读配置页。仅展示显式列出的插件字段。"""

import json
import math
import re
from pathlib import Path

if __package__:
    from .tts_config import SettingsReader
else:
    from tts_config import SettingsReader


ROUTE = "/astrbot_plugin_tts_ondemand/settings"
GROUPS = {
    "基础与范围": (
        "enabled", "respect_session_tts", "only_llm_result", "skip_platforms",
        "min_chars", "max_chars", "trigger_probability",
    ),
    "按需触发": (
        "on_demand", "on_demand_patterns", "on_demand_exclude", "on_demand_max_chars",
        "on_demand_hint", "on_demand_read_quoted", "on_demand_use_decision",
        "on_demand_verify_regex", "on_demand_decision_threshold",
        "on_demand_decision_provider", "on_demand_soft_cues",
    ),
    "文本清理": (
        "filter_url", "url_action", "skip_if_code", "skip_if_at", "strip_at_text",
        "strip_emoji", "cleanup_markdown", "custom_filter_patterns", "strip_tags_in_text",
    ),
    "回复方式": ("keep_text", "agent_speech_mode", "dedupe_same_event"),
    "翻译与合成": ("anchor_language", "anchor_provider", "anchor_timeout", "tts_timeout"),
    "情绪与标签": (
        "minimax_emotion", "minimax_emotion_keywords", "minimax_emotion_judge",
        "minimax_emotion_judge_provider", "minimax_emotion_context",
        "minimax_emotion_judge_first", "minimax_emotion_auto",
        "disgusted_min_probability", "disgusted_keywords", "emotion_prompt_enable",
        "emotion_prompt",
    ),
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


def snapshot(config, schema):
    """按与语音处理相同的规则读取快照，不触碰运行实例的正则缓存。"""
    values = {}
    for keys in GROUPS.values():
        for key in keys:
            spec = schema[key]
            values[key] = _safe_value(config.get(key, spec["default"]), spec)
    settings = SettingsReader(lambda _: None).read(values)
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
                "label": "插件总开关" if key == "enabled" else re.sub(
                    r"^【[^】]*】", "", spec["description"]
                ),
                "hint": spec.get("hint", ""),
                "current": _display(current, spec),
                "default": _display(default, spec),
                "changed": current != default,
                "effective": _display(effective, spec),
                "normalized": current != effective or (
                    isinstance(current, bool) != isinstance(effective, bool)
                ),
            })
        groups.append({"name": name, "rows": rows})
    return {"version": 1, "groups": groups}


def register(context, config):
    """只注册 GET。缺少页面 API 的宿主继续使用原生设置。"""
    register_api = getattr(context, "register_web_api", None)
    routes = getattr(context, "registered_web_apis", None)
    if not callable(register_api) or not isinstance(routes, list):
        return None

    from astrbot.api.web import error_response, json_response, request
    from astrbot.core.workspace import API_KEY_USERNAME_PREFIX

    schema = json.loads(Path(__file__).with_name("_conf_schema.json").read_bytes())

    async def settings():
        # 扩展路由也可接受仅有插件权限的 API key。配置预览仅供已登录的面板用户。
        user = request.username
        if not user or user.startswith(API_KEY_USERNAME_PREFIX):
            return error_response("请登录 AstrBot 管理面板。", status_code=403)
        return json_response(
            {"status": "ok", "data": snapshot(config, schema)},
            headers={"Cache-Control": "private, no-store"},
        )

    register_api(ROUTE, settings, ["GET"], "查看按需语音配置（只读）")

    def remove():
        # 重载时新实例可能已经替换了同名路由，只移除本实例的回调。
        routes[:] = [entry for entry in routes if entry[1] is not settings]

    return remove
