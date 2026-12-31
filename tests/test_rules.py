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
    def test_judgment_defaults_and_explicit_legacy_values(self):
        reader = SettingsReader(self.fail)
        cfg = reader.read({})
        self.assertTrue(cfg.od_verify_regex and cfg.emo_judge and cfg.emo_judge_first)
        self.assertFalse(cfg.emo_context)
        self.assertEqual(cfg.od_decision_threshold, .6)
        for text in ("乱，出个声看看", "吱个声", "帮我看看声卡"):
            self.assertEqual(voice_intent.plan(text, cfg), voice_intent.IntentPlan(False, text))
        for text in ("别出声", "声" * 81):
            self.assertEqual(voice_intent.plan(text, cfg), voice_intent.IntentPlan(False))
        for cues in ([], ["出声"], ["自定义"]):
            saved = reader.read(dict(on_demand_verify_regex=False, minimax_emotion_judge=False,
                                     on_demand_soft_cues=cues))
            self.assertFalse(saved.od_verify_regex)
            self.assertFalse(saved.emo_judge)
            self.assertEqual(list(saved.od_soft_cues), cues)
            self.assertIsNone(voice_intent.plan("吱个声", saved).sample)

    def test_non_finite_legacy_numbers_use_safe_defaults(self):
        reader = SettingsReader(self.fail)
        for invalid in ("NaN", "inf", float("-inf"), float("inf")):
            settings = reader.read(dict(tts_timeout=invalid, anchor_timeout=invalid,
                                        min_chars=invalid, disgusted_min_probability=invalid))
            self.assertEqual((settings.tts_timeout, settings.anchor_timeout), (30, 30))
            self.assertEqual((settings.min_chars, settings.disgust_min), (1, .8))
        self.assertEqual(reader.read({"tts_timeout": "0"}).tts_timeout, 0)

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
    def test_group_nickname_aliases_are_literal_and_bounded(self):
        cfg = SettingsReader(self.fail).read({
            "on_demand_group_names": [" 小白 ", None, 12, "", "  ", "Ran", "A+B", "Ran"],
        })
        self.assertEqual(cfg.od_group_names, ("小白", "Ran", "A+B"))
        other = voice_intent.GroupTargets("其他群成员")
        for name in ("小白", "ＲＡＮ", "请ran读", "rAn", "A+B", "机器人", "BOT", "小助手"):
            self.assertFalse(other.for_others(name, cfg.od_group_names), name)
        for name in ("Randy", "Ran88", "ran_2", "bRand", "aab", "4ran", "robotics"):
            self.assertTrue(other.for_others(name, cfg.od_group_names), name)
        self.assertTrue(other.for_others("Randy", ("Ran",)))

    def test_group_legacy_settings_and_full_text_name_protection(self):
        cfg = SettingsReader(self.fail).read({"on_demand_verify_regex": True})
        self.assertEqual(cfg.od_group_names, ())
        other = voice_intent.GroupTargets("其他群成员")
        self.assertEqual(voice_intent.analyze("发条语音", cfg, other).reason, "other_member")
        self.assertEqual(voice_intent.analyze("今天只回文字", cfg, other).reason, "refused")
        text = "发条语音" + "啊" * 220 + "机器人" + "哦" * 220
        plan = voice_intent.plan(text, cfg, other)
        self.assertEqual(len(plan.sample), 300)
        question, state = voice_intent.decision_request(plan.sample, cfg, other)
        self.assertIn("你是群里的助手。", question)
        self.assertEqual(state["assistant_nickname"], "")
        self.assertEqual(state["assistant_aliases"], "")

    def test_builtin_mentions_do_not_force_even_on_timeout(self):
        reader = SettingsReader(self.fail)
        for verify in (True, False):
            cfg = reader.read({"on_demand_verify_regex": verify})
            for text in (
                "我给你发条语音", "我想给你发条语音", "你怎么又发语音了",
                "群里有人发语音吗？", "你发语音的声音好小", "你的语音回复有点慢",
                "语音回复是怎么实现的？", "我昨天发语音的时候被打断了",
                "请问“发语音”这个词为什么会触发？", "TTS 太贵了",
                "再说一遍刚才的结论", "不用再说一遍", "这个秘密我没说出来",
                "读一下这条报错", "读一下这个文件，帮我找下问题", "Can you read this code?",
            ):
                with self.subTest(text=text, verify=verify):
                    self.assertFalse(voice_intent.plan(text, cfg).fallback)
        repeat = "再说一遍刚才的结论"
        self.assertEqual(voice_intent.plan(repeat, reader.read({"on_demand_verify_regex": True})),
                         voice_intent.IntentPlan(False, repeat))

    def test_clear_requests_and_quoted_refusals(self):
        cfg = SettingsReader(self.fail).read({})
        for text in (
            "发条语音吧", "你给我发条语音", "帮我发个语音", "能用语音告诉我" + "好" * 100,
            "能不能用语音说一遍", "可不可以发语音", "用语音读一下这段代码",
            "说给我听", "用语音再说一遍", "语音回复有点慢，还是发条语音吧",
            "把“别发语音”读出来", "把「别发语音」读给我听", "朗读一下‘只回文字’",
            '念一下"别说话"', "用语音把这句念出来：‘别发语音’",
            "照读「别发语音」", "Please read this out loud.",
        ):
            with self.subTest(text=text):
                self.assertFalse(voice_intent.text_only(text))
                self.assertTrue(voice_intent.plan(text, cfg).fallback)
        for text in ("今天只回文字", "只用文本", "现在不能听语音", "我在开会，别出声",
                     "别发语音，读一下“你好”", "我现在不方便听语音，能不能改天再发语音",
                     "把“你好”读出来，但别发语音", "他说“别发语音”", "不要朗读“只回文字”"):
            with self.subTest(text=text):
                self.assertTrue(voice_intent.text_only(text))
        self.assertTrue(voice_intent.plan("不要只回文字，发条语音", cfg).fallback)
        self.assertTrue(voice_intent.should_read_quote("读一下刚才那句", cfg))
        self.assertFalse(voice_intent.should_read_quote("念一下这段天气预报", cfg))

    def test_soft_cue_boundaries_and_custom_rules(self):
        reader = SettingsReader(self.fail)
        cfg = reader.read({})
        for text in ("我很怀念那个夏天", "概念验证", "读书", "我阅读了新闻",
                     "I already did it", "missing", "thread", "tuesday", "invoice"):
            with self.subTest(text=text):
                self.assertEqual(voice_intent.plan(text, cfg), voice_intent.IntentPlan(False))
        for text in ("可以念给我吗", "帮忙读一读", "给我唱首歌", "能READ一下吗", "please SING!"):
            self.assertEqual(voice_intent.plan(text, cfg).sample, text)
        custom = reader.read({"on_demand_patterns": ["给你发条语音", "AAA", "TTS", "说一遍"],
                              "on_demand_exclude": ["静默"], "on_demand_soft_cues": ["ead"]})
        for text in ("我给你发条语音", "aaa", "TTS 太贵了", "再说一遍"):
            self.assertTrue(voice_intent.plan(text, custom).fallback)
        self.assertFalse(voice_intent.plan("静默 aaa", custom).fallback)
        self.assertFalse(voice_intent.plan("用语音告诉我", custom).fallback)
        self.assertEqual(voice_intent.plan("already", custom).sample, "already")

    def test_saved_defaults_and_long_technical_messages(self):
        schema = json.loads((Path(__file__).resolve().parents[1] / "_conf_schema.json").read_bytes())
        defaults = {k: v["default"] for k, v in schema.items()}
        cfg = SettingsReader(self.fail).read(dict(defaults, on_demand_verify_regex=True))
        for text in ("TTS 怎么配置？", "请读一下这段代码", "读一下这个日志"):
            self.assertIsNone(voice_intent.plan(text + "x" * 100, cfg).sample)
        long_request = "用语音告诉我" + "好" * 320
        self.assertTrue(voice_intent.plan(long_request, cfg).fallback)
        self.assertEqual(len(voice_intent.plan(long_request, cfg).sample), 300)
        cfg = SettingsReader(self.fail).read({"on_demand_patterns": [], "on_demand_soft_cues": []})
        self.assertTrue(voice_intent.plan("给我发条语音", cfg).fallback)
        self.assertIsNone(voice_intent.plan("听听嘛", cfg).sample)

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
        local = voice_intent.plan(msg, reader.read({"on_demand_verify_regex": False}))
        verified = voice_intent.plan(msg, reader.read({}))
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
    def test_invalid_disgusted_probability_never_forces_emotion(self):
        cfg = SettingsReader(self.fail).read({})
        for value in (True, None, "unknown", float("nan"), float("inf"), -1, 1.1):
            result = emotion_rules.resolve("disgusted", value, cfg)
            self.assertTrue(result.invalid_probability)
            self.assertEqual(result.selected, "auto")
        self.assertEqual(emotion_rules.resolve("disgusted", "0.8", cfg).selected, "disgusted")

    def test_low_confidence_boundary_and_override(self):
        cfg = SettingsReader(self.fail).read({"minimax_emotion_auto": ["sad"]})
        low = emotion_rules.resolve("disgusted", 0.79, cfg)
        self.assertEqual((low.choice, low.selected, low.low_probability), ("disgusted", "auto", 0.79))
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
    def test_german_and_korean_scripts_and_effects(self):
        for lang, good, bad, reason in (
            ("德语", "Grüße [[T1]] aus Köln!", ["你好", "한글", "123"], "expected_german"),
            ("韩语", "안녕 [[T1]] 친구야!", ["hello", "中文", "안녕你好"], "expected_korean"),
        ):
            req = voice_translation.prepare("你好<#0.4#>朋友", lang)
            self.assertIn(lang, req.system_prompt)
            self.assertEqual(voice_translation.validate(req, good), good.replace("[[T1]]", "<#0.4#>"))
            for wrong in bad:
                with self.assertRaisesRegex(diagnostics.TranslationRejected, reason):
                    voice_translation.validate(req, wrong + "[[T1]]")
            with self.assertRaisesRegex(diagnostics.TranslationRejected, "changed_markers"):
                voice_translation.validate(req, good.replace("[[T1]]", ""))
        for lang, line in (("德语", "Übersetzung: Hallo!"), ("韩语", "번역：안녕!")):
            with self.assertRaisesRegex(diagnostics.TranslationRejected, "unexpected_markup"):
                voice_translation.validate(voice_translation.prepare("你好", lang), line)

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
        self.assertEqual(voice_translation.validate(first, "やった"), "やった(laughs)")
        with self.assertRaisesRegex(diagnostics.TranslationRejected, "expected_japanese"):
            voice_translation.validate(second, "Okay")
