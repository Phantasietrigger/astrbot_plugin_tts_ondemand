"""实验配置页的可编辑范围、草稿校验和并发保存。"""

import asyncio
import json
import math
import re
import secrets
from copy import deepcopy
from pathlib import Path

if __package__:
    from . import tts_config
else:
    import tts_config


_SWITCHES = {
    "enabled", "respect_session_tts", "only_llm_result",
    "on_demand", "on_demand_read_quoted", "on_demand_use_decision", "on_demand_verify_regex",
    "filter_url", "skip_if_code", "skip_if_at", "strip_at_text", "strip_emoji",
    "cleanup_markdown", "keep_text",
    "minimax_emotion", "minimax_emotion_judge", "minimax_emotion_judge_first",
    "minimax_emotion_context", "emotion_prompt_enable",
    "voice_memory", "memory_persist", "inject_quote",
}
_CHOICES = {"anchor_language", "url_action", "agent_speech_mode", "dedupe_same_event", "recent_mode"}
_RANGES = {
    "trigger_probability": (0, 1),
    "min_chars": (0, None),
    "max_chars": (0, None),
    "on_demand_max_chars": (0, None),
    "on_demand_decision_threshold": (0.05, 0.95),
    "disgusted_min_probability": (0.5, 0.99),
    "anchor_timeout": (0, 86400),
    "tts_timeout": (0, 86400),
    "memory_size": (1, 200),
    "memory_keep_hours": (1, 8760),
    "match_tolerance": (3, 600),
    "recent_count": (1, 10),
    "recent_minutes": (1, 1440),
}
_NAMES = "on_demand_group_names"
_LISTS = {
    "anchor_whitelist": "lines",
    "on_demand_patterns": "regex", "on_demand_exclude": "regex",
    "custom_filter_patterns": "regex", "minimax_emotion_keywords": "pairs",
    "minimax_emotion_auto": "emotions", "disgusted_keywords": "lines",
    "on_demand_soft_cues": "lines", "recent_keywords": "lines", "skip_platforms": "lines",
}
_PROVIDERS = {
    "anchor_provider": "chat", "on_demand_decision_provider": "decision",
    "minimax_emotion_judge_provider": "decision",
}
# 只允许单独读取这些正文。变量与聊天时的 str.replace 保持一致。
TEMPLATES = {
    "on_demand_hint": None,
    "quote_note_template": "{text}",
    "recent_note_template": "{list}",
}


def _provider_ids(context, kind):
    """同时返回列表是否完整，避免将读取失败误报为模型未加载。"""
    try:
        # 4.29.4 / 4.30.5 的 Context 没有判断模型列表接口。
        instances = tuple(context.get_all_providers() if kind == "chat"
                          else context.provider_manager.decision_provider_insts)
    except Exception:
        return [], False
    ids = set()
    complete = True
    for provider in instances:
        try:
            name = provider.meta().id
        except Exception:
            complete = False
            continue
        if isinstance(name, str) and name.strip():
            ids.add(name)
        else:
            complete = False
    return sorted(ids), complete


def provider_inventory(context):
    return {kind: _provider_ids(context, kind) for kind in set(_PROVIDERS.values())}


def controls(schema, context=None, *, inventory=None, include_templates=False):
    """显式允许编辑，新增 schema 字段不会自动开放写入。"""
    result = {key: {"type": "bool"} for key in _SWITCHES}
    for key in _CHOICES:
        result[key] = {"type": "select", "options": schema[key]["options"]}
    for key, (low, high) in _RANGES.items():
        result[key] = {"type": schema[key]["type"], "min": low, "max": high}
    result[_NAMES] = {"type": "names"}
    for key, kind in _LISTS.items():
        result[key] = {"type": kind, "label": schema[key]["description"].split("】")[-1]}
        if kind in ("emotions", "pairs"):
            result[key]["emotions"] = list(tts_config.MM_EMOTIONS)
    if inventory is None:
        inventory = provider_inventory(context)
    for key, kind in _PROVIDERS.items():
        result[key] = {"type": "provider", "kind": kind, "options": inventory[kind][0]}
    if include_templates:
        for key, variable in TEMPLATES.items():
            result[key] = {"type": "template", "variable": variable,
                           "label": schema[key]["description"].split("】")[-1]}
    return result


class Conflict(Exception):
    """页面或当前插件实例已经过期。"""


class InvalidEdit(ValueError):
    """只将主动构造的校验信息返回给面板。"""


def _lines(key, value, spec):
    label = spec["label"]
    if not isinstance(value, list):
        raise InvalidEdit(f"{label} 需要逐行填写。")
    rows = []
    for index, row in enumerate(value, 1):
        where = f"{label} 第 {index} 行"
        if not isinstance(row, str) or "\n" in row or "\r" in row or "\0" in row:
            raise InvalidEdit(f"{where} 必须是单行文本。")
        if not row:
            continue
        if key == "anchor_whitelist":
            row = row.strip()
            if not tts_config.anchor_target(row):
                raise InvalidEdit(f"{where} 请填写群号、群聊:群ID 或 私聊:用户ID。")
        elif spec["type"] == "regex":
            try:
                re.compile(row, 0 if key == "custom_filter_patterns" else re.IGNORECASE)
            except (re.error, OverflowError, RecursionError, ValueError) as exc:
                pos = getattr(exc, "pos", None)
                column = f"第 {pos + 1} 列" if pos is not None else ""
                raise InvalidEdit(f"{where}{column} 正则无效，请检查括号、转义和重复次数。") from None
        elif spec["type"] == "pairs" and not tts_config._as_emo_pairs([row]):
            raise InvalidEdit(f"{where} 请填写有效情绪和关键词，例如 happy|开心,好耶。")
        elif spec["type"] == "emotions":
            row = row.strip().lower()
            if row not in spec["emotions"]:
                raise InvalidEdit(f"{where} 情绪名无效，请从列表中选择。")
        elif not row.strip():
            raise InvalidEdit(f"{where} 不能只填空格。")
        rows.append(row)
    return rows


def validate(config, changes, fields):
    if not isinstance(changes, dict) or not changes or not changes.keys() <= fields.keys():
        raise InvalidEdit("请选择本页可编辑的设置。")
    patch = {}
    for key, value in changes.items():
        spec = fields[key]
        kind = spec["type"]
        if kind == "bool":
            valid = type(value) is bool
        elif kind == "template":
            label = spec["label"]
            if not isinstance(value, str) or not value.strip():
                raise InvalidEdit(f"{label} 不能为空，请填写正文或使用默认值。")
            if re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff]", value):
                raise InvalidEdit(f"{label} 包含无效字符，请检查粘贴的内容。")
            variable = spec["variable"]
            if variable and variable not in value:
                raise InvalidEdit(f"{label} 需要保留 {variable}。")
            valid = True
        elif kind == "select":
            valid = value in spec["options"]
        elif kind == "provider":
            if not isinstance(value, str) or (value and value not in spec["options"]
                                               and value != config.get(key)):
                label = "翻译" if spec["kind"] == "chat" else "判断"
                raise InvalidEdit(f"所选{label}模型未加载，请刷新后重新选择，或使用默认模型。")
            valid = True
        elif key in _LISTS:
            value = _lines(key, value, spec)
            valid = True
        elif kind == "names":
            if not isinstance(value, list) or len(value) > 32 or any(
                not isinstance(s, str) or len(s) > 64 or not s.isprintable() for s in value
            ):
                raise InvalidEdit("昵称最多 32 个，每个限 64 个可见字符。")
            value = list(dict.fromkeys(s.strip() for s in value if s.strip()))
            valid = True
        else:
            valid = (
                (type(value) is int or (kind == "float" and type(value) is float))
                and 0 <= value <= 2**53 - 1 and math.isfinite(value)
                and value >= spec["min"] and (spec["max"] is None or value <= spec["max"])
            )
        if not valid:
            raise InvalidEdit(f"{key} 的类型、选项或取值范围不正确。")
        if value != config.get(key) or type(value) is not type(config.get(key)):
            patch[key] = value
    if {"max_chars", "min_chars"} & patch.keys():
        high = patch.get("max_chars", config.get("max_chars", 80))
        low = patch.get("min_chars", config.get("min_chars", 1))
        if not isinstance(low, (int, float)) or not isinstance(high, (int, float)):
            raise InvalidEdit("请先在原生设置中检查普通语音字数。")
        if high and low > high:
            raise InvalidEdit("普通语音字数下限不能高于上限，上限设为 0 表示不限。")
    return patch


class Editor:
    def __init__(self, config, schema, context=None):
        self.config = config
        self.schema = schema
        self.context = context
        self.lock = asyncio.Lock()
        self.saving = None
        self.closed = False
        self._renew()

    def _renew(self):
        self.original = deepcopy(dict(self.config))
        self.revision = secrets.token_urlsafe(18)

    def describe(self, inventory=None):
        if self.config != self.original:
            self._renew()
        fields = controls(self.schema, self.context, inventory=inventory, include_templates=True)
        return {"revision": self.revision, "fields": fields}

    def template(self, revision, key):
        if not self.is_current(revision):
            raise Conflict
        if not isinstance(key, str) or key not in TEMPLATES:
            raise InvalidEdit("请选择有效的提示词或记忆模板。")
        default = self.schema[key]["default"]
        current = self.config.get(key, default)
        if not isinstance(current, str):
            raise InvalidEdit("正文格式异常，请先在原生设置中检查。")
        return {"current": current, "default": default}

    def is_current(self, revision):
        return not self.closed and revision == self.revision and self.config == self.original

    def draft(self, revision, changes, *, allow_empty=False, include_templates=False):
        if not self.is_current(revision):
            raise Conflict
        if allow_empty and changes == {}:
            return {}
        fields = controls(self.schema, self.context, include_templates=include_templates)
        return validate(self.config, changes, fields)

    async def save(self, revision, changes):
        """在同一把锁内重验版本和磁盘内容，不接受来自浏览器的整份配置。"""
        async with self.lock:
            patch = self.draft(revision, changes, include_templates=True)
            if not patch:
                return
            path = Path(self.config.config_path)
            disk = json.loads(await asyncio.to_thread(path.read_bytes))
            if disk != self.original or not self.is_current(revision):
                raise Conflict
            # SDK 先改内存再写盘。仅在写入异常且内存仍是本次快照时撤销。
            expected = {**self.original, **patch}
            self.saving = asyncio.current_task()
            try:
                committed = await self.config.save_config_async(patch)
            except Exception:
                if self.config == expected:
                    for key in patch:
                        if key in self.original:
                            self.config[key] = self.original[key]
                        else:
                            self.config.pop(key, None)
                raise
            finally:
                self.saving = None
            # False 表示更新的快照已提交，不能将它包含的同名配置回滚。
            if not committed or self.config != expected:
                raise Conflict
            self._renew()
