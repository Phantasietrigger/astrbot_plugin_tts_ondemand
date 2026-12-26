"""无需启动 AstrBot，直接验证配置与决策规则。"""

import json
import unittest
from pathlib import Path

import diagnostics
import emotion_rules
import voice_intent
import voice_translation
from tts_config import SettingsReader, capture_segments


class ConfigTests(unittest.TestCase):
    def test_missing_config_matches_schema_defaults(self):
        path = Path(__file__).resolve().parents[1] / "_conf_schema.json"
        schema = json.loads(path.read_text("utf-8-sig"))
        cfg = SettingsReader(self.fail)
        self.assertEqual(cfg.read({}), cfg.read({k: v.get("default") for k, v in schema.items()}))

    def test_regex_cache_tracks_edits_and_is_scoped_to_instance(self):
        warnings = []
        reader = SettingsReader(warnings.append)
        options = {"custom_filter_patterns": ["[", "abc"], "on_demand_patterns": ["SAY"]}
        first = reader.read(options)
        self.assertIs(first.od_patterns, reader.read(options).od_patterns)
        self.assertTrue(first.od_patterns[0].search("say"))
        self.assertFalse(first.patterns[0].search("ABC"))
        options["on_demand_patterns"][0] = "READ"
        updated = reader.read(options)
        self.assertTrue(updated.od_patterns[0].search("read"))
        self.assertFalse(first.od_patterns[0].search("read"))
        self.assertEqual(len(warnings), 1)
        SettingsReader(warnings.append).read(options)
        self.assertEqual(len(warnings), 2)

    def test_agent_hook_uses_same_options_as_settings(self):
        reader = SettingsReader(self.fail)
        for mode in (None, "all", "dedupe", "final", "unknown"):
            for enabled in (None, "false", "1", False):
                raw = {"agent_speech_mode": mode, "enabled": enabled}
                cfg = reader.read(raw)
                self.assertEqual(capture_segments(raw), cfg.enabled and cfg.agent_speech_mode != "all")


class IntentTests(unittest.TestCase):
    def test_refusal_exclusion_and_quoted_material(self):
        cfg = SettingsReader(self.fail).read({
            "on_demand_verify_regex": True, "on_demand_exclude": ["暂停模式"]
        })
        for text in ("不方便听语音", "暂停模式，发条语音吧"):
            self.assertEqual(voice_intent.plan(text, cfg), voice_intent.IntentPlan(False))
        self.assertTrue(voice_intent.text_only("不方便听语音"))
        self.assertFalse(voice_intent.text_only("暂停模式，发条语音吧"))
        read = "读一下“别发语音”"
        self.assertEqual(voice_intent.plan(read, cfg), voice_intent.IntentPlan(True, read))

    def test_verification_only_sends_bounded_sample(self):
        reader = SettingsReader(self.fail)
        msg = "发条语音吧" + "好" * 200 + "中间内容" + "啊" * 200
        local = voice_intent.plan(msg, reader.read({}))
        verified = voice_intent.plan(msg, reader.read({"on_demand_verify_regex": True}))
        self.assertTrue(local.fallback and verified.fallback)
        self.assertIsNone(local.sample)
        self.assertEqual(verified.sample, msg[:150] + "…" + msg[-149:])
        self.assertNotIn("中间内容", verified.sample)

    def test_discussion_versus_actual_request(self):
        cfg = SettingsReader(self.fail).read({"on_demand_verify_regex": True})
        msg = "发语音会扣费吗"
        self.assertEqual(voice_intent.plan(msg, cfg), voice_intent.IntentPlan(False, msg))
        self.assertTrue(voice_intent.should_read_quote("读一下这条", cfg))
        self.assertFalse(voice_intent.should_read_quote("读一下这段天气预报", cfg))


class EmotionTests(unittest.TestCase):
    def test_low_confidence_boundary_and_override(self):
        cfg = SettingsReader(self.fail).read({"minimax_emotion_auto": ["sad"]})
        low = emotion_rules.resolve("disgusted", 0.79, cfg)
        self.assertEqual((low.selected, low.low_probability), ("auto", 0.79))
        self.assertEqual(emotion_rules.resolve("disgusted", 0.8, cfg).selected, "disgusted")
        self.assertEqual(emotion_rules.resolve("sad", None, cfg).selected, "auto")
        self.assertEqual(emotion_rules.resolve("auto", None, cfg).selected, "auto")
        with self.assertRaises(ValueError):
            emotion_rules.resolve("unknown", None, cfg)

    def test_control_tags_and_natural_reactions(self):
        cfg = SettingsReader(self.fail).read({"minimax_emotion_judge": True})
        self.assertEqual(emotion_rules.detect("（笑）好耶", cfg), ("", "好耶"))
        self.assertEqual(emotion_rules.detect("[sad]好耶", cfg), ("sad", "好耶"))
        self.assertEqual(emotion_rules.for_model("whisper", "speech-2.8-hd"), "calm")
        self.assertEqual(emotion_rules.for_model("whisper", "speech-2.6-hd"), "whisper")

    def test_no_context_and_bounded_current_message(self):
        question, _, state = emotion_rules.decision_request("好" * 510)
        self.assertEqual(question, emotion_rules.QUESTION)
        self.assertEqual(state, {"text": "好" * 500})
        question, _, state = emotion_rules.decision_request("好", "  今晚   " + "啊" * 350, "群聊")
        self.assertNotEqual(question, emotion_rules.QUESTION)
        self.assertEqual(state, {"text": "好", "scene": "群聊", "user_message": "今晚 " + "啊" * 297})


class DiagnosticsTests(unittest.TestCase):
    def test_failures_do_not_echo_provider_payload(self):
        exc = ValueError("SECRET rate limit")
        logs = (
            diagnostics.translation_failure(exc, "英语", "tts-only", 1.23, 30),
            diagnostics.synthesis_failure(exc, "provider", 1.23, 10),
            diagnostics.emotion_failure(exc, 1.23, 3),
        )
        self.assertIn("rate_or_key", logs[0])
        for log in logs:
            self.assertNotIn("SECRET", log)
            self.assertIn("1.230s", log)
            self.assertIn("ValueError", log)

    def test_provider_status_and_rejected_translation(self):
        exc = RuntimeError("SECRET")
        exc.status_code = 429
        self.assertEqual(diagnostics.translation_reason(exc), "http_429")
        invalid = diagnostics.TranslationRejected("changed_markers")
        self.assertEqual(diagnostics.translation_reason(invalid), "changed_markers")


class TranslationTests(unittest.TestCase):
    def test_preserve_effect_order_and_reject_extra_tags(self):
        request = voice_translation.prepare("嘿(laughs)<#0.4#>你好", "英语")
        self.assertEqual(request.prompt, "嘿[[T1]][[T2]]你好")
        line = voice_translation.validate(request, "Hey [[T1]][[T2]]  hi!")
        self.assertEqual(line, "Hey (laughs)<#0.4#> hi!")
        for response in ("Hello [[T2]][[T1]]", "Hello [[T1]][[T1]]", "Hello [[T1]][[T2]] (sighs)"):
            with self.assertRaises(diagnostics.TranslationRejected):
                voice_translation.validate(request, response)

    def test_japanese_validation_uses_independent_requests(self):
        first = voice_translation.prepare("好耶(laughs)", "日语")
        second = voice_translation.prepare("好", "日语")
        self.assertEqual(voice_translation.validate(second, "いいよ"), "いいよ")
        self.assertEqual(voice_translation.validate(first, "やった[[T1]]"), "やった(laughs)")
        with self.assertRaisesRegex(diagnostics.TranslationRejected, "expected_japanese"):
            voice_translation.validate(second, "Okay")
