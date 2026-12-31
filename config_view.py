"""AstrBot 实验配置页。展示与编辑分别维护字段范围。"""

import asyncio
import json
import math
import re
import subprocess
import sys
from pathlib import Path

if __package__:
    from . import config_editor, config_health, voice_intent
    from .tts_config import ANCHOR_LANGUAGES, DEFAULT_OD_EXCLUDE, DEFAULT_OD_PATTERNS, SettingsReader
else:
    import config_editor
    import config_health
    import voice_intent
    from tts_config import ANCHOR_LANGUAGES, DEFAULT_OD_EXCLUDE, DEFAULT_OD_PATTERNS, SettingsReader


ROUTE = "/astrbot_plugin_tts_ondemand/settings"
TEST_ROUTE = "/astrbot_plugin_tts_ondemand/intent-test"
EDIT_ROUTE = "/astrbot_plugin_tts_ondemand/settings-edit"
PREVIEW_ROUTE = "/astrbot_plugin_tts_ondemand/voice-preview"
TEST_LIMIT = 2000
BASIC = "基础与普通回复"
INTENT = "按需触发"
TRANSLATION = "翻译与合成"
EMOTION = "MiniMax 专属 · 情绪与表现"
MEMORY = "语音记忆"
GROUPS = {
    BASIC: (
        "enabled", "respect_session_tts", "only_llm_result", "skip_platforms",
        "min_chars", "max_chars", "trigger_probability",
    ),
    INTENT: (
        "on_demand", "on_demand_patterns", "on_demand_exclude", "on_demand_max_chars",
        "on_demand_hint", "on_demand_read_quoted", "on_demand_group_names", "on_demand_use_decision",
        "on_demand_verify_regex", "on_demand_decision_threshold",
        "on_demand_decision_provider", "on_demand_soft_cues",
    ),
    "朗读清理": (
        "filter_url", "url_action", "skip_if_code", "skip_if_at", "strip_at_text",
        "strip_emoji", "cleanup_markdown", "custom_filter_patterns",
    ),
    TRANSLATION: ("anchor_language", "anchor_whitelist", "anchor_provider", "anchor_timeout", "tts_timeout"),
    EMOTION: (
        "minimax_emotion", "minimax_emotion_judge", "minimax_emotion_judge_first",
        "minimax_emotion_judge_provider", "minimax_emotion_context", "minimax_emotion_auto",
        "disgusted_min_probability", "minimax_emotion_keywords", "disgusted_keywords",
        "emotion_prompt_enable",
    ),
    "回复方式": ("keep_text", "agent_speech_mode", "dedupe_same_event"),
    MEMORY: (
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
    # 普通快照和保存前核对均只返回长度。正文需按字段另行请求。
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
        emotion = "已有 [sad] 等标签时按标签朗读。其余台词由模型选择情绪或 auto，跳过关键词。"
    else:
        emotion = "先看情绪标签、动作和关键词，未命中再由模型选择情绪或 auto。"
    language = cfg.anchor_language
    translation = "按原文朗读。"
    if language in ANCHOR_LANGUAGES:
        translation = (f"仅白名单会话翻译成{language}，其他会话朗读原文。" if cfg.anchor_whitelist
                       else f"合成前将台词翻译成{language}。")
    elif language != "关闭":
        translation = "语音语言配置异常，请检查原生设置。"
    return {
        BASIC: f"符合条件的普通回复按 {cfg.prob * 100:g}% 的概率转语音。",
        INTENT: intent,
        TRANSLATION: translation,
        EMOTION: emotion,
    }


def _dependency_rules():
    """同一份条件用于已保存快照、浏览器草稿和保存前核对。先匹配父开关。"""
    rules = {}

    def skip(keys, reason, **when):
        for key in keys:
            rules.setdefault(key, []).append({"when": when, "reason": reason})

    skip(GROUPS[INTENT][1:], "按需触发已关闭", on_demand=False)
    skip(("on_demand_verify_regex", "on_demand_decision_threshold",
          "on_demand_decision_provider", "on_demand_soft_cues"),
         "语音请求的模型判断已关闭", on_demand_use_decision=False)
    skip(("anchor_whitelist", "anchor_provider", "anchor_timeout"), "未开启翻译", anchor_language="关闭")
    skip(("url_action",), "链接过滤已关闭", filter_url=False)

    skip(GROUPS[MEMORY][1:], "语音记忆已关闭", voice_memory=False)
    skip(("match_tolerance", "quote_note_template"), "引用补充已关闭", inject_quote=False)
    skip(("recent_minutes", "recent_keywords", "recent_note_template"),
         "最近语音补充已关闭", recent_mode="off")
    # 即使不主动补充最近语音，引用匹配不明确时仍需限制候选条数。
    skip(("recent_count",), "引用和最近语音补充均已关闭", recent_mode="off", inject_quote=False)
    skip(("recent_keywords",), "每次都补充最近语音，无需匹配关键词", recent_mode="always")

    emotion_options = (k for k in GROUPS[EMOTION] if k not in ("minimax_emotion", "emotion_prompt_enable"))
    skip(emotion_options, "MiniMax 情绪合成已关闭", minimax_emotion=False)
    skip(("minimax_emotion_judge_provider", "minimax_emotion_context",
          "minimax_emotion_judge_first", "disgusted_min_probability"),
         "未开启情绪判断模型", minimax_emotion_judge=False)
    skip(("minimax_emotion_keywords", "disgusted_keywords"),
         "模型优先，跳过关键词", minimax_emotion_judge=True, minimax_emotion_judge_first=True)
    return rules


_DEPENDENCIES = _dependency_rules()


def _inactive_reason(settings, rules):
    for rule in rules:
        if all(_effective(settings, key) == value for key, value in rule["when"].items()):
            return rule["reason"]
    return ""


def snapshot(config, schema, *, context=None, inventory=None):
    """按与语音处理相同的规则读取快照，不触碰运行实例的正则缓存。"""
    values = {}
    for keys in GROUPS.values():
        for key in keys:
            spec = schema[key]
            values[key] = _safe_value(config.get(key, spec["default"]), spec)
    settings = SettingsReader(lambda _: None).read(values)
    overview = _overview(settings)
    groups = []
    for name, keys in GROUPS.items():
        rows = []
        for key in keys:
            spec = schema[key]
            current = values[key]
            effective = _effective(settings, key)
            default = spec["default"]
            rules = _DEPENDENCIES.get(key, [])
            rows.append({
                "key": key,
                "label": re.sub(r"^【[^】]*】", "", spec["description"]),
                "hint": spec.get("hint", ""),
                "inactive": _inactive_reason(settings, rules),
                "inactive_when": rules,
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
    if inventory is None:
        inventory = config_editor.provider_inventory(context)
    return {"version": 1, "groups": groups,
            "health": config_health.check(settings, values, context, inventory)}


def preview_intent(text, config, group=None):
    """只运行本地规则，不返回待发送给模型的样本，不读取真实引用或会话。"""
    cfg = SettingsReader(lambda _: None).read(config)
    text = text.strip()
    check = voice_intent.analyze(text, cfg, group)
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


def _custom_trial(text, source, group):
    """自定义正则可能长时间占用 GIL。用可终止的进程试跑，消息不放在命令行。"""
    if getattr(sys, "frozen", False) or not sys.executable:
        return {"error": "当前运行环境无法隔离测试自定义正则。"}
    keys = ("enabled", "trigger_probability", "on_demand", "on_demand_patterns",
            "on_demand_exclude", "on_demand_group_names", "on_demand_use_decision",
            "on_demand_verify_regex", "on_demand_soft_cues", "on_demand_read_quoted")
    config = {key: source[key] for key in keys if key in source}
    targets = [group.mention, group.reply] if group else None
    try:
        result = subprocess.run(
            [sys.executable, "-E", "-S", "-B", "-X", "utf8", str(Path(__file__).resolve())],
            input=json.dumps([text, config, targets]).encode(), capture_output=True,
            timeout=2, check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return json.loads(result.stdout)
    except subprocess.TimeoutExpired:
        return {"error": "自定义正则测试超时，已停止。请简化触发或否定规则后再试。"}
    except (OSError, subprocess.SubprocessError, ValueError):
        return {"error": "无法运行自定义正则测试，请检查 Python 子进程权限。"}


async def _decision_trial(context, text, cfg, group, fallback):
    """按 AstrBot yes_no 的布尔题和阈值取原始概率。失败后不再次调用。"""
    from astrbot.core.provider.entities import DecisionBooleanAnswer, DecisionBooleanQuestion

    provider = cfg.od_decision_provider or None
    threshold = cfg.od_decision_threshold
    info = {"provider": provider, "threshold": threshold, "accepted": fallback}
    decision = getattr(context, "decision", None)
    if decision is None:
        return dict(info, status="unavailable")
    question, state = voice_intent.decision_request(voice_intent.decision_sample(text), cfg, group)
    try:
        if callable(getattr(decision, "ask", None)):
            call = decision.ask({"answer": DecisionBooleanQuestion(question)}, state, provider_id=provider)
            answers = await asyncio.wait_for(call, voice_intent.DECISION_TIMEOUT)
            answer = answers["answer"]
            if not isinstance(answer, DecisionBooleanAnswer):
                return dict(info, status="failed")
            score = answer.probability
            if type(score) not in (float, int) or not 0 <= score <= 1:
                return dict(info, status="failed")
            return dict(info, status="ok", score=score, accepted=score >= threshold)
        call = decision.yes_no(question, state=state, threshold=threshold, provider_id=provider, default=None)
        accepted = await asyncio.wait_for(call, voice_intent.DECISION_TIMEOUT)
        if type(accepted) is bool:
            return dict(info, status="ok", accepted=accepted)
        return dict(info, status="failed")
    except asyncio.TimeoutError:
        return dict(info, status="timeout")
    except Exception:
        return dict(info, status="failed")


def register(context, config, studio=None):
    """无持久化接口时保留原有只读页。"""
    register_api = getattr(context, "register_web_api", None)
    routes = getattr(context, "registered_web_apis", None)
    if not callable(register_api) or not isinstance(routes, list):
        return None

    from astrbot.api.web import error_response, json_response, request
    from astrbot.core.workspace import API_KEY_USERNAME_PREFIX

    schema = json.loads(Path(__file__).with_name("_conf_schema.json").read_bytes())
    editor = None
    trial_lock = asyncio.Lock()
    model_lock = asyncio.Lock()
    if callable(getattr(config, "save_config_async", None)) and getattr(config, "config_path", None):
        editor = config_editor.Editor(config, schema, context)

    def dashboard_user():
        # 扩展路由也可接受仅有插件权限的 API key。本页仅供已登录的面板用户。
        user = request.username
        return user and not user.startswith(API_KEY_USERNAME_PREFIX)

    def response(data):
        return json_response({"status": "ok", "data": data}, headers={"Cache-Control": "private, no-store"})

    async def current():
        if not editor:
            return snapshot(config, schema, context=context)
        async with editor.lock:
            inventory = config_editor.provider_inventory(context)
            data = snapshot(config, schema, context=context, inventory=inventory)
            data["editor"] = editor.describe(inventory)
            if studio:
                try:
                    data["tts"] = studio.describe()
                except Exception:
                    data["tts"] = []
            return data

    async def settings():
        if not dashboard_user():
            return error_response("请登录 AstrBot 管理面板。", status_code=403)
        return response(await current())

    def post(handler):
        """三个面板操作共用登录检查、请求上限和草稿错误处理。"""
        async def handle():
            if not dashboard_user():
                return error_response("请登录 AstrBot 管理面板。", status_code=403)
            if len(await request.body()) > 32768:
                return error_response("请求内容过长。", status_code=413)
            payload = await request.json()
            if not isinstance(payload, dict):
                return error_response("无效的请求。", status_code=400)
            try:
                return await handler(payload)
            except config_editor.Conflict:
                return response({"error": "配置已发生变化。请重新读取后核对修改。", "conflict": True})
            except config_editor.InvalidEdit as exc:
                return response({"error": str(exc)})
        return handle

    @post
    async def edit(payload):
        revision = payload.get("revision")
        if payload.get("action") == "template" and set(payload) == {"action", "revision", "key"}:
            async with editor.lock:
                return response(editor.template(revision, payload["key"]))
        if (set(payload) != {"action", "revision", "changes"}
                or payload["action"] not in ("preview", "save")):
            return error_response("无效的修改请求。", status_code=400)
        changes = payload["changes"]
        if payload["action"] == "preview":
            patch = editor.draft(revision, changes, include_templates=True)
            preview = snapshot({**config, **patch}, schema, context=context)
            summary = {key: _display(value, schema[key]) for key, value in patch.items()}
            return response({"changes": summary, "preview": preview})
        try:
            await asyncio.shield(editor.save(revision, changes))
        except (config_editor.Conflict, config_editor.InvalidEdit):
            raise
        except Exception:
            return response({"error": "保存失败，请检查插件配置文件是否可写。"})
        return response(await current())

    async def test_source(revision, changes, *, allow_empty=True):
        async with editor.lock:
            patch = editor.draft(revision, changes, allow_empty=allow_empty)
            return {**config, **patch}

    @post
    async def voice_preview(payload):
        revision = payload.pop("revision", None)
        changes = payload.pop("changes", {})
        if not isinstance(changes, dict):
            return error_response("无效的试听草稿。", status_code=400)
        source = await test_source(revision, changes)
        return response(await studio.run(payload, source))

    @post
    async def intent_test(payload):
        mode = payload.pop("mode", "local")
        if mode not in ("local", "model", "full"):
            return error_response("请选择有效的测试方式。", status_code=400)
        if mode != "local" and (not editor or "draft" not in payload):
            return error_response("请刷新后使用当前版本的配置。", status_code=400)
        if mode == "full":
            answer, tts = payload.pop("answer", None), payload.pop("tts", None)
            if (not studio or not isinstance(tts, str) or not tts or not isinstance(answer, str)
                    or not answer.strip() or len(answer) > 300):
                return error_response("请选择 TTS 并填写 1 到 300 字的机器人回复。", status_code=400)
        if "draft" in payload:
            draft = payload.pop("draft")
            if not editor or not isinstance(draft, dict) or set(draft) != {"revision", "changes"}:
                return error_response("无效的草稿。", status_code=400)
            source = await test_source(**draft, allow_empty=mode != "local")
        elif editor:
            async with editor.lock:
                source = dict(config)
        else:
            source = dict(config)
        if set(payload) not in ({"text"}, {"text", "mention", "reply"}):
            return error_response("只接受一条模拟消息。", status_code=400)
        group = None
        if "mention" in payload:
            targets = ("无", "助手", "其他群成员", "未知")
            if payload["mention"] not in (*targets, "助手及其他群成员", "全体成员") or payload["reply"] not in targets:
                return error_response("请选择有效的群聊对象。", status_code=400)
            group = voice_intent.GroupTargets(payload["mention"], payload["reply"])
        text = payload["text"]
        if not isinstance(text, str) or not text.strip() or len(text) > TEST_LIMIT:
            return error_response(f"请输入 1 到 {TEST_LIMIT} 字的模拟消息。", status_code=400)
        text = text.strip()

        async def local_check():
            if any(isinstance(source.get(key), (list, tuple)) and source[key] and tuple(source[key]) != default
                   for key, default in (("on_demand_patterns", DEFAULT_OD_PATTERNS),
                                        ("on_demand_exclude", DEFAULT_OD_EXCLUDE))):
                if trial_lock.locked():
                    return {"error": "已有自定义规则正在测试，请稍后再试。"}
                async with trial_lock:
                    return await asyncio.to_thread(_custom_trial, text, source, group)
            return preview_intent(text, source, group)

        if mode == "local":
            return response(await local_check())
        if model_lock.locked():
            return response({"error": "已有模型测试正在进行，请稍后再试。"})
        async with model_lock:
            data = await local_check()
            if "error" in data:
                return response(data)
            if not editor.is_current(draft["revision"]):
                return response({"error": "配置已变化，请刷新后重试。"})
            if mode == "full":
                try:
                    provider = studio.get_provider(tts)
                except Exception:
                    provider = None
                if provider is None:
                    return response({"error": "所选 TTS 未加载，请刷新后重新选择。"})
            cfg = SettingsReader(lambda _: None).read(source)
            force = data["fallback"]
            if data["would_judge"]:
                data["decision"] = await _decision_trial(context, text, cfg, group, force)
                force = data["decision"]["accepted"]
            data.update(mode=mode, force=force, read_quote=force and data["read_quote"])
            if mode == "full" and data["reason"] not in ("refused", "plugin_off"):
                if not editor.is_current(draft["revision"]):
                    return response({"error": "配置已变化，请刷新后重试。"})
                scene = "群聊" if group else "私聊"
                data.update(await studio.simulate(provider, answer, text, scene, cfg, force))
            return response(data)

    def remove():
        """同步摘除路由，返回已进入 SDK 写入阶段、需要等待的任务。"""
        # 重载时新实例可能已经替换了同名路由，只移除本实例的回调。
        if editor:
            editor.closed = True
        routes[:] = [entry for entry in routes if entry[1] not in (settings, intent_test, edit, voice_preview)]
        return editor.saving if editor else None

    try:
        register_api(ROUTE, settings, ["GET"], "查看按需语音配置")
        register_api(TEST_ROUTE, intent_test, ["POST"], "模拟语音请求（默认本地，可选模型判断）")
        if editor:
            register_api(EDIT_ROUTE, edit, ["POST"], "预览和保存语音设置")
            if studio:
                register_api(PREVIEW_ROUTE, voice_preview, ["POST"], "预览台词与试听语音")
    except Exception:
        remove()
        raise
    return remove


if __name__ == "__main__":
    message, settings, targets = json.load(sys.stdin)
    target = voice_intent.GroupTargets(*targets) if targets else None
    print(json.dumps(preview_intent(message, settings, target)))
