import copy
import json
import os
import unittest
from dataclasses import fields
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import config_view as view
from tts_config import Settings


ROOT = Path(__file__).resolve().parents[1]
SCHEMA = json.loads((ROOT / "_conf_schema.json").read_bytes())


def flatten(config):
    groups = view.snapshot(config, SCHEMA)["groups"]
    return {row["key"]: row for group in groups for row in group["rows"]}


class HealthTests(unittest.TestCase):
    def setUp(self):
        def provider(name, kind):
            return SimpleNamespace(meta=lambda: SimpleNamespace(id=name, type=kind))

        self.agent = {"streaming_response": False, "buffer_intermediate_messages": True}
        self.tts = {"enable": True, "trigger_probability": 0}
        self.profile = {"provider_settings": self.agent, "provider_tts_settings": self.tts}
        self.decisions = [provider("judge", "decision")]
        self.chats = [provider("chat", "chat")]
        self.voices = [provider("voice", "minimax_tts_api")]
        self.context = SimpleNamespace(
            get_config=lambda: self.profile,
            provider_manager=SimpleNamespace(decision_provider_insts=self.decisions),
            get_all_providers=lambda: self.chats,
            get_all_tts_providers=lambda: self.voices,
            decision=Mock(), llm_generate=Mock(),
        )

    def issues(self, **config):
        before = copy.deepcopy(config)
        result = view.snapshot(config, SCHEMA, context=self.context)["health"]
        self.assertEqual(before, config)
        self.assertFalse(self.context.decision.mock_calls)
        self.assertFalse(self.context.llm_generate.mock_calls)
        for issue in result:
            self.assertIn(issue["key"], SCHEMA)
        return {(i["key"], i["code"]): i["message"] for i in result}

    def test_healthy_and_inactive_settings_are_silent(self):
        self.assertFalse(self.issues())
        for language in ("德语", "韩语"):
            self.assertFalse(self.issues(anchor_language=language, anchor_provider="chat",
                                         anchor_whitelist=["123", "私聊:456"]))
        self.assertIn(("anchor_whitelist", "invalid_target"), self.issues(
            anchor_language="德语", anchor_provider="chat", anchor_whitelist=["私聊:"]))
        self.assertFalse(self.issues(anchor_language="英语", anchor_provider=" chat ",
                                     minimax_emotion_judge=True, agent_speech_mode="dedupe"))
        self.assertFalse(self.issues(on_demand="false", on_demand_patterns=["("],
                                     on_demand_decision_provider="gone", anchor_provider="gone",
                                     minimax_emotion_judge_provider="gone", minimax_emotion_judge=False,
                                     voice_memory=False, recent_keywords=[]))
        self.voices.clear()
        self.decisions.clear()
        self.assertFalse(self.issues(enabled="false", custom_filter_patterns=["["]))

    def test_model_kinds_and_loaded_providers_refresh(self):
        problems = self.issues(anchor_language="日语", anchor_provider="judge",
                               on_demand_decision_provider="chat", minimax_emotion_judge=True,
                               minimax_emotion_judge_provider="private-model-id")
        self.assertEqual(set(problems), {
            (key, "model_missing") for key in ("anchor_provider", "on_demand_decision_provider",
                                               "minimax_emotion_judge_provider")
        })
        self.assertNotIn("private-model-id", str(problems))
        self.chats.clear()
        self.decisions.clear()
        self.assertEqual(set(self.issues(anchor_language="英语")), {
            ("anchor_provider", "model_empty"), ("on_demand_decision_provider", "model_empty"),
            ("minimax_emotion_judge_provider", "model_empty")})

    def test_minimax_and_missing_tts_do_not_cascade(self):
        self.voices[:] = self.chats
        params = dict(minimax_emotion_judge=True, minimax_emotion_judge_provider="gone")
        self.assertEqual(set(self.issues(**params)), {("minimax_emotion", "minimax_missing")})
        self.assertFalse(self.issues(**params, minimax_emotion=False))
        self.voices.clear()
        self.assertEqual(set(self.issues(**params)), {("enabled", "tts_missing")})

    def test_tags_without_judge_check_loaded_models_once(self):
        cfg = dict(minimax_emotion=False, emotion_prompt_enable=True)
        self.assertFalse(self.issues(**cfg))  # 未提供模型名时不猜测
        self.voices[0].model_name = "speech-2.6-hd"
        self.assertEqual(set(self.issues(**cfg)), {("emotion_prompt_enable", "tags_model")})
        self.voices[0].model_name = "speech-2.8-turbo"
        self.assertFalse(self.issues(**cfg))
        self.voices[:] = self.chats
        self.assertEqual(set(self.issues(**cfg)), {("emotion_prompt_enable", "minimax_missing")})

    def test_unavailable_metadata_is_not_evidence_of_missing_models(self):
        broken = Mock()
        broken.meta.side_effect = RuntimeError("private error")
        self.chats.append(broken)
        self.voices.append(broken)
        self.context.get_config = Mock(side_effect=RuntimeError("private error"))
        self.context.provider_manager = None
        self.assertFalse(self.issues(anchor_language="英语", anchor_provider="other",
                                     agent_speech_mode="final"))
        fields = view.config_editor.controls(SCHEMA, self.context)
        self.assertEqual(fields["anchor_provider"]["options"], ["chat"])

    def test_agent_and_default_profile_scope(self):
        for streaming, buffer in ((True, False), (True, True), (False, False)):
            self.agent.update(streaming_response=streaming, buffer_intermediate_messages=buffer)
            self.assertFalse(self.issues(agent_speech_mode="all"))
            for mode in ("dedupe", "final"):
                message = self.issues(agent_speech_mode=mode)["agent_speech_mode", "agent_mode"]
                self.assertIn("默认配置", message)
                self.assertEqual("流式" in message, streaming)
                self.assertEqual("缓冲" in message, not buffer)
        self.tts.update(trigger_probability="0.4")
        self.assertIn(("trigger_probability", "native_tts"), self.issues())
        self.tts.update(enable=False)
        self.assertEqual(set(self.issues(respect_session_tts=True)), {("respect_session_tts", "tts_off")})
        self.assertFalse(self.issues(respect_session_tts=False))

    def test_conflicts_respect_zero_limit_and_deliberate_on_demand_only(self):
        self.assertFalse(self.issues(max_chars=0, min_chars=200, trigger_probability=0))
        self.assertIn(("min_chars", "length_range"), self.issues(min_chars=20, max_chars=10))
        self.assertIn(("on_demand", "no_trigger"), self.issues(on_demand=False, trigger_probability=0))
        self.assertIn(("on_demand_use_decision", "decision_unused"),
                      self.issues(on_demand_verify_regex=False, on_demand_soft_cues=[]))
        self.assertIn(("recent_keywords", "no_keywords"), self.issues(recent_keywords=[], recent_mode="keywords"))
        self.assertFalse(self.issues(recent_keywords=[], recent_mode="always"))

    def test_regex_line_numbers_static_risk_and_no_raw_text(self):
        problems = self.issues(on_demand_patterns=["", "ok", "private-pattern(", "(a+)+$"],
                               on_demand_exclude=["[", "(a|aa)+$"],
                               custom_filter_patterns=[r"\(", "(ab)+", "(?:a+b)+", "(.*)*", "x{999999999999}"])
        self.assertNotIn("private-pattern", str(problems))
        for key, invalid, risky in (("on_demand_patterns", 3, 4), ("on_demand_exclude", 1, 2),
                                    ("custom_filter_patterns", 5, 4)):
            self.assertIn(f"第 {invalid} 行", problems[key, "regex_invalid"])
            self.assertIn(f"第 {risky} 行", problems[key, "regex_risk"])
        self.assertFalse(self.issues(on_demand_patterns=[], on_demand_exclude=[]))


class ConfigViewTests(unittest.TestCase):
    def test_browser_rules_use_only_public_switches_and_parsed_values(self):
        config = {"on_demand": "false", "on_demand_use_decision": "false",
                  "minimax_emotion_judge": "true", "minimax_emotion_judge_first": "false",
                  "voice_memory": "true", "recent_mode": "always", "filter_url": False,
                  "emotion_prompt": "private-template", "unknown_option": "private-key"}
        before = copy.deepcopy(config)
        rows = flatten(config)
        self.assertEqual(config, before)
        self.assertNotIn("private-", json.dumps(rows))
        for key, row in rows.items():
            first = ""
            for rule in row["inactive_when"]:
                self.assertTrue(rule["when"])
                for parent, value in rule["when"].items():
                    self.assertNotEqual(key, parent)
                    self.assertIn(SCHEMA[parent]["type"], ("bool", "string"))
                    self.assertIn(value, SCHEMA[parent].get("options", [False, True]))
                if not first and all(rows[k]["effective"] == v for k, v in rule["when"].items()):
                    first = rule["reason"]
            self.assertEqual(row["inactive"], first, key)
        self.assertEqual(rows["on_demand_verify_regex"]["inactive"], "按需触发已关闭")
        self.assertFalse(rows["minimax_emotion_keywords"]["inactive"])
        self.assertTrue(rows["url_action"]["inactive"])
        self.assertNotIn("emotion_prompt", rows)
        self.assertNotIn("strip_tags_in_text", rows)

    def test_memory_dependencies_keep_quote_fallback_limit(self):
        for memory in (False, True):
            for quote in (False, True):
                for mode in ("keywords", "always", "off"):
                    with self.subTest(memory=memory, quote=quote, mode=mode):
                        rows = flatten(dict(voice_memory=memory, inject_quote=quote, recent_mode=mode))
                        recent = mode != "off"
                        for key, active in {
                            "recent_count": recent or quote, "match_tolerance": quote,
                            "quote_note_template": quote, "recent_minutes": recent,
                            "recent_note_template": recent, "recent_keywords": mode == "keywords",
                            "memory_persist": True, "recent_mode": True,
                        }.items():
                            self.assertEqual(not rows[key]["inactive"], memory and active, key)
                        self.assertFalse(rows["voice_memory"]["inactive"])

    def test_group_names_are_opt_in_and_visible_without_a_model(self):
        key = "on_demand_group_names"
        self.assertEqual(flatten({})[key]["effective"], [])
        row = flatten({key: [" 小白 ", "Bai", "", "Bai"], "on_demand_use_decision": False})[key]
        self.assertEqual(row["effective"], ["小白", "Bai"])
        self.assertFalse(row["inactive"])

    def test_local_tester_tracks_current_rules_and_never_returns_model_input(self):
        cfg = {"on_demand_verify_regex": True, "trigger_probability": 0.45,
               "on_demand_exclude": ["暂时停用"], "emotion_prompt": "private-template"}
        for text, reason, judge, fallback, quote in (
            ("给我发条语音吧", "trigger", True, True, True),
            ("我给你发条语音，等我一下", "ambiguous", True, False, False),
            ("只回文字", "refused", False, False, False),
            ("读一下刚才那句", "trigger", True, True, True),
            ("今天怀念当年", "none", False, False, False),
            ("开口哄哄我", "cue", True, False, False),
            ("暂时停用，发条语音", "excluded", False, False, False),
            ("/发条语音", "skip", False, False, False),
        ):
            with self.subTest(text=text):
                before = copy.deepcopy(cfg)
                result = view.preview_intent(text, cfg)
                self.assertEqual(cfg, before)
                self.assertEqual(result["reason"], reason)
                self.assertEqual(result["probability"], .45)
                self.assertEqual(result["would_judge"], judge)
                self.assertEqual(result["fallback"], fallback)
                self.assertEqual(result["read_quote"], quote)
        cfg.update(on_demand_patterns=["speak now"], on_demand_verify_regex=False)
        info = view.preview_intent("  SPEAK NOW private-message  ", cfg)
        self.assertEqual(info["matched"], "SPEAK NOW")
        self.assertNotIn("private-", json.dumps(info))
        self.assertTrue(info["fallback"])
        self.assertFalse(info["would_judge"])
        self.assertEqual(view.preview_intent("发条语音", {"enabled": False})["reason"], "plugin_off")
        self.assertEqual(view.preview_intent("发条语音", {"on_demand": False})["reason"], "disabled")

    def test_schema_and_runtime_fields_are_covered_once(self):
        keys = [key for group in view.GROUPS.values() for key in group]
        hidden = [k for k, spec in SCHEMA.items() if spec.get("invisible")]
        self.assertCountEqual(hidden, ["emotion_prompt", "strip_tags_in_text"])
        self.assertCountEqual(keys + hidden, SCHEMA.keys())
        self.assertCountEqual(map(view.setting_attr, keys + hidden), [f.name for f in fields(Settings)])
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
            {k for k in SCHEMA if k.startswith(("minimax_emotion", "disgusted_"))} | {"emotion_prompt_enable"},
        )
        for g in groups:
            for row in g["rows"]:
                self.assertEqual("【MiniMax 专属】" in SCHEMA[row["key"]]["description"],
                                 g["scope"] == "minimax", row["key"])
        common = {r["key"] for g in groups if g["scope"] == "common" for r in g["rows"]}
        self.assertTrue({"on_demand_use_decision", "anchor_provider"} <= common)
        self.assertTrue({"emotion_prompt_enable", "strip_tags_in_text", "emotion_prompt"}.isdisjoint(common))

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
                self.assertFalse(rows["emotion_prompt_enable"]["inactive"])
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
        self.assertTrue(rows["anchor_whitelist"]["inactive"])
        self.assertFalse(rows["tts_timeout"]["inactive"])
        summary = [g["summary"] for g in view.snapshot(cfg, SCHEMA)["groups"]]
        self.assertIn("100%", summary[0])
        self.assertIn("只用本地规则", summary[1])
        cfg.update(on_demand=False, anchor_language="日语")
        rows = flatten(cfg)
        self.assertTrue(rows["on_demand_patterns"]["inactive"])
        self.assertFalse(rows["anchor_provider"]["inactive"])
        self.assertFalse(rows["anchor_whitelist"]["inactive"])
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
        self.assertEqual(rows["anchor_timeout"]["current"], "inf")
        self.assertTrue(rows["anchor_timeout"]["normalized"])
        self.assertEqual(rows["anchor_timeout"]["effective"], SCHEMA["anchor_timeout"]["default"])
        self.assertEqual(flatten({"anchor_timeout": 0})["anchor_timeout"]["effective"], 0)
        self.assertNotIn("emotion_prompt", rows)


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
        (route, handler, methods, _), (test_route, test_handler, test_methods, _) = self.context.registered_web_apis
        self.assertEqual((test_route, test_methods), (view.TEST_ROUTE, ["POST"]))
        self.assertEqual(route, view.ROUTE)
        self.assertEqual(methods, ["GET"])
        request = Request({"type": "http", "path": route, "method": "GET",
                           "headers": [], "query_string": b""})
        for username in (None, "", API_KEY_USERNAME_PREFIX + "test"):
            with bind_request_context(PluginRequest(request, username=username)):
                self.assertEqual((await handler()).status_code, 403)
                self.assertEqual((await test_handler()).status_code, 403)
        with bind_request_context(PluginRequest(request, username="admin")):
            for enabled in (True, False):
                config["enabled"] = enabled
                response = await handler()
                self.assertEqual(response.status_code, 200)
                self.assertIn("no-store", response.headers["cache-control"])
                self.assertEqual(json.loads(response.body)["data"], view.snapshot(config, SCHEMA))

    async def test_simulation_validates_input_and_never_writes(self):
        from astrbot.api.web import PluginRequest, bind_request_context
        from starlette.requests import Request

        config = {"on_demand_verify_regex": True}
        self.addCleanup(view.register(self.context, config))
        handler = self.context.registered_web_apis[1][1]

        async def post(body):
            async def receive():
                return {"type": "http.request", "body": body}

            request = Request({"type": "http", "path": view.TEST_ROUTE, "method": "POST",
                               "headers": [], "query_string": b""}, receive)
            with bind_request_context(PluginRequest(request, username="admin")):
                return await handler()

        for bad in (None, [], {}, {"text": 1}, {"text": " "}, {"text": "a" * 2001},
                    {"text": "发条语音", "mention": "助手"},
                    {"text": "发条语音", "mention": "123456", "reply": "无"},
                    {"text": "发条语音", "mention": "无", "reply": []},
                    {"text": "发条语音", "config": {}}):
            self.assertEqual((await post(json.dumps(bad).encode())).status_code, 400)
        self.assertEqual((await post(b"not json")).status_code, 400)
        self.assertEqual((await post(b"x" * 33000)).status_code, 413)
        body = json.dumps({"text": "发条语音 private-test"}).encode()
        for verify in (True, False):
            config["on_demand_verify_regex"] = verify
            response = await post(body)
            self.assertEqual(response.status_code, 200)
            self.assertIn("no-store", response.headers["cache-control"])
            self.assertNotIn(b"private-test", response.body)
            self.assertEqual(json.loads(response.body)["data"]["would_judge"], verify)
            self.assertEqual(config, {"on_demand_verify_regex": verify})

        config.update(on_demand_verify_regex=True, on_demand_group_names=["小白", "Bai"])
        for text, reply, blocked in (("发条语音", "无", True), ("发条语音", "助手", False),
                                     ("Bai，发条语音", "无", False)):
            data = {"text": text, "mention": "其他群成员", "reply": reply}
            response = await post(json.dumps(data).encode())
            self.assertEqual(response.status_code, 200)
            preview = json.loads(response.body)["data"]
            self.assertEqual(preview["reason"] == "other_member", blocked)
            self.assertEqual(preview["would_judge"], not blocked)
            self.assertEqual(preview["fallback"], not blocked)
            if blocked:
                self.assertFalse(preview["read_quote"])

    async def test_replacement_and_cleanup_preserve_other_routes(self):
        self.assertIsNone(view.register(object(), {}))
        self.context.register_web_api("/other", None, ["GET"], "other")
        routes = self.context.registered_web_apis
        for _ in range(3):
            old = view.register(self.context, {})
            current = view.register(self.context, {})
            old()
            self.assertEqual([r[0] for r in routes], ["/other", view.ROUTE, view.TEST_ROUTE])
            current()
            self.assertEqual([r[0] for r in routes], ["/other"])
