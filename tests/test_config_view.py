import copy
import json
import os
import unittest
from dataclasses import fields
from pathlib import Path
from types import SimpleNamespace

import config_view as view
from tts_config import Settings


ROOT = Path(__file__).resolve().parents[1]
SCHEMA = json.loads((ROOT / "_conf_schema.json").read_bytes())


def flatten(config):
    groups = view.snapshot(config, SCHEMA)["groups"]
    return {row["key"]: row for group in groups for row in group["rows"]}


class ConfigViewTests(unittest.TestCase):
    def test_schema_and_runtime_fields_are_covered_once(self):
        keys = [key for group in view.GROUPS.values() for key in group]
        self.assertCountEqual(keys, SCHEMA.keys())
        self.assertCountEqual(map(view.setting_attr, keys), [f.name for f in fields(Settings)])
        defaults = {key: spec["default"] for key, spec in SCHEMA.items()}
        rows = flatten({})
        self.assertEqual(rows, flatten(defaults))
        for key, row in rows.items():
            self.assertFalse(row["changed"] or row["normalized"], key)
            self.assertEqual(row["current"], row["default"])

    def test_only_emotion_controls_require_minimax(self):
        groups = view.snapshot({}, SCHEMA)["groups"]
        exclusive, = [g for g in groups if g["scope"] == "minimax"]
        self.assertIn("MiniMax 专属", exclusive["name"])
        self.assertEqual(
            {r["key"] for r in exclusive["rows"]},
            {k for k in SCHEMA if k.startswith(("minimax_emotion", "disgusted_"))},
        )
        for g in groups:
            for row in g["rows"]:
                self.assertEqual("【MiniMax 专属】" in SCHEMA[row["key"]]["description"],
                                 g["scope"] == "minimax", row["key"])
        common = {r["key"] for g in groups if g["scope"] == "common" for r in g["rows"]}
        self.assertTrue({"on_demand_use_decision", "anchor_provider", "emotion_prompt",
                         "emotion_prompt_enable", "strip_tags_in_text"} <= common)

    def test_emotion_modes_preserve_values_and_explain_dependencies(self):
        for enabled, judge, first, expected in (
            (False, True, True, "沿用提供商"),
            (True, False, True, "不调用情绪判断模型"),
            (True, True, True, "跳过关键词"),
            (True, True, False, "未命中再"),
        ):
            with self.subTest(enabled=enabled, judge=judge, first=first):
                cfg = dict(minimax_emotion=enabled, minimax_emotion_judge=judge,
                           minimax_emotion_judge_first=first, minimax_emotion_context=True)
                groups = view.snapshot(cfg, SCHEMA)["groups"]
                emotion, = [g for g in groups if g["scope"] == "minimax"]
                self.assertIn(expected, emotion["summary"])
                rows = flatten(cfg)
                self.assertTrue(rows["minimax_emotion_context"]["current"])
                self.assertFalse(rows["minimax_emotion"]["inactive"])
                self.assertFalse(rows["on_demand_decision_provider"]["inactive"])
                self.assertEqual(bool(rows["minimax_emotion_auto"]["inactive"]), not enabled)
                self.assertEqual(bool(rows["minimax_emotion_judge"]["inactive"]), not enabled)
                for key in ("minimax_emotion_judge_provider", "minimax_emotion_context",
                            "minimax_emotion_judge_first", "disgusted_min_probability"):
                    self.assertEqual(bool(rows[key]["inactive"]), not (enabled and judge))
                for key in ("minimax_emotion_keywords", "disgusted_keywords"):
                    self.assertEqual(bool(rows[key]["inactive"]), not enabled or (judge and first))

    def test_overview_and_dependencies_use_parsed_settings(self):
        cfg = dict(trigger_probability=3, on_demand_use_decision="false",
                   on_demand_verify_regex=True, minimax_emotion_judge=True)
        rows = flatten(cfg)
        self.assertTrue(rows["on_demand_verify_regex"]["inactive"])
        self.assertFalse(rows["on_demand_patterns"]["inactive"])
        self.assertFalse(rows["minimax_emotion_context"]["inactive"])
        self.assertTrue(rows["anchor_provider"]["inactive"])
        self.assertFalse(rows["tts_timeout"]["inactive"])
        summary = [g["summary"] for g in view.snapshot(cfg, SCHEMA)["groups"]]
        self.assertIn("100%", summary[0])
        self.assertIn("只用本地规则", summary[1])
        cfg.update(on_demand=False, anchor_language="日语")
        rows = flatten(cfg)
        self.assertTrue(rows["on_demand_patterns"]["inactive"])
        self.assertFalse(rows["anchor_provider"]["inactive"])
        self.assertFalse(rows["anchor_timeout"]["inactive"])
        groups = view.snapshot({"enabled": False}, SCHEMA)["groups"]
        message, = [g["summary"] for g in groups if g["summary"]]
        self.assertIn("总开关已关闭", message)

    def test_normalization_and_read_only_projection(self):
        config = {
            "trigger_probability": 3, "on_demand_patterns": [],
            "custom_filter_patterns": ["[", "abc"], "minimax_emotion_auto": [" SAD "],
            "agent_speech_mode": "old", "emotion_prompt": "private-template",
            "anchor_timeout": "inf",
            "api_key": "private-key", "anchor_provider": {"secret": "private-value"},
            "skip_platforms": ["webchat", {"name": "private-nested"}],
        }
        before = copy.deepcopy(config)
        rows = flatten(config)
        self.assertEqual(config, before)
        self.assertNotIn("private-", json.dumps(rows, allow_nan=False))
        self.assertEqual(rows["trigger_probability"]["current"], 3)
        self.assertEqual(rows["trigger_probability"]["effective"], 1.0)
        self.assertTrue(rows["on_demand_patterns"]["effective"])
        self.assertEqual(rows["custom_filter_patterns"]["effective"], ["abc"])
        self.assertEqual(rows["minimax_emotion_auto"]["effective"], ["sad"])
        self.assertEqual(rows["agent_speech_mode"]["effective"], "all")
        self.assertEqual(rows["anchor_timeout"]["effective"], "（格式异常）")
        self.assertTrue(rows["emotion_prompt"]["changed"])


@unittest.skipUnless(os.getenv("REAL_ASTRBOT"), "requires AstrBot dashboard")
class DashboardTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        from astrbot.api.star import Context
        self.context = SimpleNamespace(registered_web_apis=[])
        self.context.register_web_api = Context.register_web_api.__get__(self.context)

    async def test_route_is_read_only_and_scoped_to_dashboard(self):
        from astrbot.api.web import PluginRequest, bind_request_context
        from astrbot.core.workspace import API_KEY_USERNAME_PREFIX
        from starlette.requests import Request

        config = {}
        remove = view.register(self.context, config)
        self.addCleanup(remove)
        (route, handler, methods, _), = self.context.registered_web_apis
        self.assertEqual(route, view.ROUTE)
        self.assertEqual(methods, ["GET"])
        request = Request({"type": "http", "path": route, "method": "GET",
                           "headers": [], "query_string": b""})
        for username in (None, "", API_KEY_USERNAME_PREFIX + "test"):
            with bind_request_context(PluginRequest(request, username=username)):
                self.assertEqual((await handler()).status_code, 403)
        with bind_request_context(PluginRequest(request, username="admin")):
            for enabled in (True, False):
                config["enabled"] = enabled
                response = await handler()
                self.assertEqual(response.status_code, 200)
                self.assertIn("no-store", response.headers["cache-control"])
                self.assertEqual(json.loads(response.body)["data"], view.snapshot(config, SCHEMA))

    async def test_replacement_and_cleanup_preserve_other_routes(self):
        self.assertIsNone(view.register(object(), {}))
        self.context.register_web_api("/other", None, ["GET"], "other")
        routes = self.context.registered_web_apis
        for _ in range(3):
            old = view.register(self.context, {})
            current = view.register(self.context, {})
            old()
            self.assertEqual([r[0] for r in routes], ["/other", view.ROUTE])
            current()
            self.assertEqual([r[0] for r in routes], ["/other"])
