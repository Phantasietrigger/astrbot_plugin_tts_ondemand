"""配置草稿、保存与原生面板兼容测试。"""

import asyncio
import copy
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import config_editor as editor
import config_view as view
from tts_config import SettingsReader

SCHEMA = json.loads((Path(__file__).resolve().parents[1] / "_conf_schema.json").read_bytes())


VISIBLE = {k for k, spec in SCHEMA.items() if not spec.get("invisible")}


class EditTests(unittest.TestCase):
    def setUp(self):
        self.config = {k: spec["default"] for k, spec in SCHEMA.items()}
        self.fields = editor.controls(SCHEMA)

    def test_translation_whitelist_validation(self):
        rows = ["123456", "群聊：room-1", "私聊:789"]
        patch = editor.validate(self.config, {"anchor_whitelist": [" 123456 ", "", *rows[1:]]}, self.fields)
        self.assertEqual(patch, {"anchor_whitelist": rows})
        for bad in ("*", "私聊:", "用户:123", "群聊:0", "私聊:*", "1,2", "123 456", 123):
            with self.assertRaisesRegex(editor.InvalidEdit, "第 2 行"):
                editor.validate(self.config, {"anchor_whitelist": ["123", bad]}, self.fields)
        self.assertEqual(SettingsReader(lambda _: None).read({}).anchor_whitelist, ())

    def test_only_supported_fields_and_defaults(self):
        self.assertEqual(set(SCHEMA) - self.fields.keys(), {
            "on_demand_hint", "emotion_prompt", "strip_tags_in_text", "quote_note_template", "recent_note_template",
        })
        for key, control in self.fields.items():
            self.assertIn(key, SCHEMA)
            self.assertNotEqual(SCHEMA[key]["type"], "text")
            self.assertEqual(editor.validate(self.config, {key: self.config[key]}, self.fields), {})
            if control["type"] == "select":
                self.assertEqual(control["options"], SCHEMA[key]["options"])

    def test_rejects_bad_values_and_mixed_patches(self):
        before = copy.deepcopy(self.config)
        for key, value in (
            ("unknown", True), ("emotion_prompt", "secret"), ("on_demand_patterns", ["("]),
            ("custom_filter_patterns", ["x{999999999999}"]), ("on_demand_exclude", ["["]),
            ("recent_keywords", [True]), ("on_demand_soft_cues", ["a\nb"]),
            ("skip_platforms", "webchat"), ("recent_mode", "unknown"), ("match_tolerance", 2),
            ("recent_count", 11), ("recent_minutes", 0), ("memory_size", 201),
            ("memory_keep_hours", 8761), ("minimax_emotion_keywords", ["sad|, "]),
            ("minimax_emotion_keywords", ["fake|哼"]), ("minimax_emotion_auto", ["auto"]),
            ("anchor_provider", "private"), ("min_chars", -1), ("min_chars", 2.5),
            ("min_chars", True), ("min_chars", 81), ("anchor_timeout", float("nan")),
            ("trigger_probability", 1.1), ("trigger_probability", "0.1"),
            ("disgusted_min_probability", 1), ("on_demand_decision_threshold", 0),
            ("on_demand", 1), ("on_demand", "false"), ("anchor_language", "bad"),
            ("on_demand_group_names", ["a\nb"]), ("on_demand_group_names", ["a"] * 33),
            ("on_demand_group_names", [None]), ("on_demand_group_names", "abc"),
        ):
            with self.subTest(key=key, value=value), self.assertRaises(editor.InvalidEdit):
                editor.validate(self.config, {"keep_text": True, key: value}, self.fields)
        self.assertEqual(before, self.config)

    def test_templates_are_opt_in_and_keep_literal_content(self):
        fields = editor.controls(SCHEMA, include_templates=True)
        self.assertEqual(set(fields), VISIBLE)
        for key, variable in editor.TEMPLATES.items():
            self.assertEqual(fields[key]["variable"], variable)
            text = "  示例 🙂\n<#0.5#> <b>{literal}</b>\n" + (variable or "原样") * 2
            self.assertEqual(editor.validate(self.config, {key: text}, fields), {key: text})
            self.assertEqual(editor.validate(self.config, {key: self.config[key]}, fields), {})
            for bad in [True, [], None, "", " \n", "\x00", "\ud800"] + (["错误变量"] if variable else []):
                with self.subTest(key=key, bad=bad), self.assertRaises(editor.InvalidEdit):
                    editor.validate(self.config, {key: bad}, fields)
        # 未修改的旧模板即使缺少变量，也不能阻止修改其他字段。
        old = dict(self.config, quote_note_template="旧版纯文本", recent_note_template="")
        self.assertEqual(editor.validate(old, {"enabled": False}, fields), {"enabled": False})

    def test_regex_syntax_and_exact_content(self):
        rules = [r" foo \d{1,3} ", "", r"(?P<name>\w+),[A-Z]"]
        patch = editor.validate(self.config, {"on_demand_patterns": rules}, self.fields)
        self.assertEqual(patch["on_demand_patterns"], [rules[0], rules[2]])
        cfg = SettingsReader(self.fail).read(patch)
        self.assertTrue(cfg.od_patterns[0].search(" FOO 123 "))
        self.assertFalse(cfg.od_patterns[0].search("foo 123"))
        with self.assertRaisesRegex(editor.InvalidEdit, "否定说法.*第 3 行"):
            editor.validate(self.config, {"on_demand_exclude": ["ok", "", "("]}, self.fields)

    def test_list_fallback_and_memory_dependencies(self):
        changes = {"on_demand_patterns": [], "on_demand_exclude": [], "disgusted_keywords": [],
                   "on_demand_soft_cues": [], "minimax_emotion_keywords": [], "recent_keywords": [],
                   "minimax_emotion_auto": [" Angry "], "recent_mode": "always", "inject_quote": False}
        patch = editor.validate(self.config, changes, self.fields)
        self.assertEqual(patch["minimax_emotion_auto"], ["angry"])
        def rows(**extra):
            result = view.snapshot({**self.config, **patch, **extra}, SCHEMA)
            return {r["key"]: r for g in result["groups"] for r in g["rows"]}
        current = rows()
        for key in ("on_demand_patterns", "on_demand_exclude", "disgusted_keywords"):
            self.assertTrue(current[key]["effective"])
        for key in ("on_demand_soft_cues", "minimax_emotion_keywords", "recent_keywords"):
            self.assertEqual(current[key]["effective"], [])
        self.assertTrue(current["match_tolerance"]["inactive"])
        self.assertTrue(current["recent_keywords"]["inactive"])
        self.assertFalse(current["recent_minutes"]["inactive"])
        self.assertTrue(rows(recent_mode="off")["recent_minutes"]["inactive"])
        self.assertTrue(rows(voice_memory=False)["memory_size"]["inactive"])

    def test_legacy_broken_rules_can_still_be_viewed(self):
        huge = "x{9999999999999}"
        result = view.snapshot({"on_demand_patterns": [huge, "ok"],
                                "custom_filter_patterns": [huge]}, SCHEMA)
        rows = {r["key"]: r for g in result["groups"] for r in g["rows"]}
        self.assertEqual(rows["on_demand_patterns"]["effective"], ["ok"])
        self.assertEqual(rows["custom_filter_patterns"]["effective"], [])

    def test_custom_trial_is_scoped_and_matches_group_logic(self):
        source = {**self.config, "on_demand_patterns": ["请出声"], "on_demand_group_names": ["小白"],
                  "on_demand_hint": "private text", "emotion_prompt": "private text"}
        group = view.voice_intent.GroupTargets("其他群成员", "无")
        with patch.object(view.subprocess, "run", wraps=view.subprocess.run) as run:
            for text in ("请出声", "小白，请出声"):
                self.assertEqual(view._custom_trial(text, source, group), view.preview_intent(text, source, group))
                self.assertNotIn(text, " ".join(run.call_args.args[0]))
                self.assertNotIn("private text", json.loads(run.call_args.kwargs["input"])[1].values())

    def test_zero_limit_and_names(self):
        draft = {"min_chars": 81, "max_chars": 0, "on_demand_group_names": [" 白 ", "Bai", "白", ""]}
        patch = editor.validate(self.config, draft, self.fields)
        self.assertEqual(patch["on_demand_group_names"], ["白", "Bai"])
        self.assertEqual(patch["max_chars"], 0)
        self.assertEqual(patch["min_chars"], 81)
        self.assertEqual(self.config["on_demand_group_names"], [])


@unittest.skipUnless(os.getenv("REAL_ASTRBOT"), "requires AstrBot dashboard")
class EditorIntegrationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        from astrbot.api.star import Context
        from astrbot.core.config.astrbot_config import AstrBotConfig

        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.path = Path(root.name) / "settings.json"
        self.config = AstrBotConfig(config_path=str(self.path), schema=SCHEMA)
        self.config.save_config({"emotion_prompt": "private text", "anchor_provider": "untouched",
                                 "on_demand_verify_regex": False})
        self.before = self.path.read_bytes()
        self.context = SimpleNamespace(registered_web_apis=[])
        self.context.register_web_api = Context.register_web_api.__get__(self.context)
        self.remove = view.register(self.context, self.config)
        self.addCleanup(self.remove)
        self.handlers = {r[0]: r[1] for r in self.context.registered_web_apis}
        self.assertEqual(set(self.handlers), {view.ROUTE, view.EDIT_ROUTE, view.TEST_ROUTE})

    async def request(self, route, body=None, user="admin", status=200, *, reveal=False):
        from astrbot.api.web import PluginRequest, bind_request_context
        from starlette.requests import Request

        async def receive():
            return {"type": "http.request", "body": json.dumps(body).encode()}

        req = Request({"type": "http", "path": route, "method": "GET" if body is None else "POST",
                       "headers": [], "query_string": b""}, receive)
        with bind_request_context(PluginRequest(req, username=user)):
            result = await self.handlers[route]()
        self.assertEqual(result.status_code, status)
        if not reveal:
            self.assertNotIn(b"private text", result.body)
        if status == 200:
            self.assertIn("no-store", result.headers["cache-control"])
            return json.loads(result.body)["data"]

    async def draft(self):
        current = await self.request(view.ROUTE)
        return {"revision": current["editor"]["revision"],
                "changes": {"on_demand_verify_regex": True, "on_demand_group_names": ["小白", "Bai"],
                            "trigger_probability": 0.26}}

    async def test_template_one_field_only_and_revision(self):
        from astrbot.core.workspace import API_KEY_USERNAME_PREFIX
        current = await self.request(view.ROUTE)
        info = current["editor"]
        self.assertEqual(set(info["fields"]), VISIBLE)
        body = dict(action="template", revision=info["revision"], key="on_demand_hint")
        for user in (None, "", API_KEY_USERNAME_PREFIX + "test"):
            await self.request(view.EDIT_ROUTE, body, user, 403)
        for key in ("anchor_provider", "unknown", "api_key", "emotion_prompt", "strip_tags_in_text", ["on_demand_hint"], None):
            self.assertIn("error", await self.request(view.EDIT_ROUTE, dict(body, key=key)))
        await self.request(view.EDIT_ROUTE, dict(body, changes={}), status=400)
        for key in editor.TEMPLATES:
            data = await self.request(view.EDIT_ROUTE, dict(body, key=key))
            self.assertEqual(data, {"current": self.config[key], "default": SCHEMA[key]["default"]})
        self.config["on_demand_hint"] = "changed"
        self.assertTrue((await self.request(view.EDIT_ROUTE, body))["conflict"])
        self.assertEqual(self.path.read_bytes(), self.before)

    async def test_template_mixed_save_preview_redaction_and_rollback(self):
        original = json.loads(self.before)
        edits = {"on_demand_hint": "private text\n🙂", "emotion_prompt_enable": True,
                 "quote_note_template": "private text {text}", "recent_note_template": "{list}\nprivate text",
                 "recent_count": 4}
        body = dict(await self.draft(), changes=edits)
        self.assertIn("error", await self.request(view.TEST_ROUTE, dict(text="朗读", draft=body)))
        for key, wrong in (("quote_note_template", "{list}"), ("recent_note_template", "{text}")):
            invalid = dict(body, action="save", changes={**edits, key: "private text " + wrong})
            self.assertIn(editor.TEMPLATES[key], (await self.request(view.EDIT_ROUTE, invalid))["error"])
        preview = await self.request(view.EDIT_ROUTE, dict(body, action="preview"))
        self.assertEqual(set(preview["changes"]), set(edits))
        with patch("os.replace", side_effect=OSError("private text")):
            self.assertIn("error", await self.request(view.EDIT_ROUTE, dict(body, action="save")))
        self.assertEqual(self.path.read_bytes(), self.before)
        self.assertEqual(self.config, original)
        saved = await self.request(view.EDIT_ROUTE, dict(body, action="save"))
        self.assertEqual(json.loads(self.path.read_bytes()), {**original, **edits})
        self.assertTrue((await self.request(view.EDIT_ROUTE, dict(body, action="save")))["conflict"])
        defaults = {k: SCHEMA[k]["default"] for k in editor.TEMPLATES}
        await self.request(view.EDIT_ROUTE, dict(action="save", revision=saved["editor"]["revision"], changes=defaults))
        self.assertEqual(json.loads(self.path.read_bytes()), {**original, **edits, **defaults})

    async def test_model_trial_threshold_group_and_isolated_rules(self):
        from astrbot.core.provider.entities import DecisionBooleanAnswer, DecisionBooleanQuestion

        ask = AsyncMock(return_value={"answer": DecisionBooleanAnswer(.72)})
        self.context.decision = SimpleNamespace(ask=ask)
        draft = await self.draft()
        draft["changes"].update(on_demand_decision_threshold=.72, on_demand_patterns=["读一下"])
        query = dict(text="读一下这条", draft=draft, mention="无", reply="无")
        local = await self.request(view.TEST_ROUTE, query)
        self.assertTrue(local["would_judge"])
        ask.assert_not_awaited()
        data = await self.request(view.TEST_ROUTE, dict(query, mode="model"))
        self.assertEqual(data["decision"], dict(status="ok", score=.72, threshold=.72,
                                                provider=None, accepted=True))
        self.assertTrue(data["force"])
        ask.assert_awaited_once()
        questions, state = ask.await_args.args
        self.assertIsInstance(questions["answer"], DecisionBooleanQuestion)
        self.assertEqual(state["scene"], "群聊")
        self.assertEqual(state["assistant_aliases"], "Bai")
        self.assertNotIn("state", data)
        draft["changes"]["on_demand_decision_threshold"] = .73
        data = await self.request(view.TEST_ROUTE, dict(query, mode="model"))
        self.assertFalse(data["force"])
        self.assertFalse(data["read_quote"])
        self.assertEqual(self.path.read_bytes(), self.before)

    async def test_model_trial_guardrails_and_no_unintended_calls(self):
        from astrbot.core.workspace import API_KEY_USERNAME_PREFIX

        ask = AsyncMock()
        self.context.decision = SimpleNamespace(ask=ask)
        body = dict(mode="model", text="读一下这条", draft=await self.draft())
        for user in (None, "", API_KEY_USERNAME_PREFIX + "test"):
            await self.request(view.TEST_ROUTE, body, user=user, status=403)
        for invalid in (dict(mode="model", text="你好"), dict(body, mode="other"),
                        dict(body, mode="full"), dict(body, tts="unexpected")):
            await self.request(view.TEST_ROUTE, invalid, status=400)
        stale = dict(body, draft={"revision": "old", "changes": {}})
        self.assertIn("error", await self.request(view.TEST_ROUTE, stale))
        for custom in (dict(text="只回文字"), dict(text="/读一下"), dict(text="今天的天气很好"),
                       dict(mention="其他群成员", reply="无")):
            result = await self.request(view.TEST_ROUTE, dict(body, **custom))
            self.assertNotIn("decision", result)
            self.assertFalse(result["force"])
        body["draft"]["changes"]["on_demand_use_decision"] = False
        self.assertTrue((await self.request(view.TEST_ROUTE, body))["force"])
        ask.assert_not_awaited()

    async def test_model_trial_errors_fallback_no_retry(self):
        from astrbot.core.provider.entities import DecisionBooleanAnswer

        draft = await self.draft()
        body = dict(mode="model", text="读一下这条", draft=draft)
        ask = AsyncMock(side_effect=[asyncio.TimeoutError(), RuntimeError("private text"),
                                     {"answer": DecisionBooleanAnswer(float("nan"))}])
        retry = AsyncMock()
        self.context.decision = SimpleNamespace(ask=ask, yes_no=retry)
        for status in ("timeout", "failed", "failed"):
            result = await self.request(view.TEST_ROUTE, body)
            self.assertEqual(result["decision"]["status"], status)
            self.assertTrue(result["force"])
        self.assertEqual(ask.await_count, 3)
        retry.assert_not_awaited()
        self.context.decision = SimpleNamespace(yes_no=AsyncMock(return_value=False))
        result = await self.request(view.TEST_ROUTE, body)
        self.assertNotIn("score", result["decision"])
        self.assertFalse(result["force"])

    async def test_concurrent_trial_does_not_block_local_or_double_charge(self):
        waiting = asyncio.Event()
        release = asyncio.Event()

        async def judge(*args, **kwargs):
            waiting.set()
            await release.wait()
            return True

        self.context.decision = SimpleNamespace(yes_no=AsyncMock(side_effect=judge))
        body = dict(mode="model", text="读一下这条", draft=await self.draft())
        first = asyncio.create_task(self.request(view.TEST_ROUTE, body))
        try:
            await asyncio.wait_for(waiting.wait(), 2)
            self.assertIn("error", await self.request(view.TEST_ROUTE, body))
            self.assertIn("reason", await self.request(view.TEST_ROUTE, {"text": "你好"}))
        finally:
            release.set()
            await first
        self.context.decision.yes_no.assert_awaited_once()

    async def test_full_trial_stops_before_tts_or_on_refusal(self):
        self.remove()
        studio = SimpleNamespace(get_provider=lambda name: "provider" if name == "voice" else None,
                                 simulate=AsyncMock(return_value={"preview": {"spoken": "hello"}}),
                                 describe=lambda: [], run=AsyncMock())
        self.addCleanup(view.register(self.context, self.config, studio))
        self.handlers = {r[0]: r[1] for r in self.context.registered_web_apis}
        self.context.decision = SimpleNamespace(yes_no=AsyncMock(return_value=True))
        body = dict(mode="full", text="读一下这条", draft=await self.draft(), answer="你好", tts="voice")
        await self.request(view.TEST_ROUTE, dict(body, answer="a" * 301), status=400)
        self.assertIn("error", await self.request(view.TEST_ROUTE, dict(body, tts="gone")))
        self.assertNotIn("preview", await self.request(view.TEST_ROUTE, dict(body, text="只回文字")))
        studio.simulate.assert_not_awaited()
        self.context.decision.yes_no.assert_not_awaited()
        result = await self.request(view.TEST_ROUTE, body)
        self.assertEqual(result["preview"]["spoken"], "hello")
        studio.simulate.assert_awaited_once()
        self.assertEqual(studio.simulate.await_args.args[:4], ("provider", "你好", "读一下这条", "私聊"))
        self.assertTrue(studio.simulate.await_args.args[-1])
        studio.run.assert_not_awaited()
        self.assertEqual(self.path.read_bytes(), self.before)

    async def test_preview_and_simulation_then_persist(self):
        draft = await self.draft()
        preview = await self.request(view.EDIT_ROUTE, dict(draft, action="preview"))
        self.assertEqual(preview["changes"], draft["changes"])
        msg = {"text": "Bai 发条语音", "mention": "其他群成员", "reply": "无"}
        self.assertFalse((await self.request(view.TEST_ROUTE, msg))["would_judge"])
        trial = await self.request(view.TEST_ROUTE, dict(msg, draft=draft))
        self.assertTrue(trial["would_judge"])
        self.assertEqual(trial["probability"], .26)
        self.assertEqual(self.path.read_bytes(), self.before)
        self.assertEqual(self.config, json.loads(self.before))
        saved = await self.request(view.EDIT_ROUTE, dict(draft, action="save"))
        self.assertNotEqual(saved["editor"]["revision"], draft["revision"])
        self.assertEqual(json.loads(self.path.read_bytes()), {**json.loads(self.before), **draft["changes"]})
        self.assertEqual(SettingsReader(self.fail).read(self.config).prob, .26)
        self.assertEqual(trial, await self.request(view.TEST_ROUTE, msg))

    async def test_health_follows_preview_save_and_refresh_without_changing_revision(self):
        self.context.get_all_providers = lambda: []
        current = await self.request(view.ROUTE)
        self.assertFalse(current["health"])
        revision = current["editor"]["revision"]
        changes = {"anchor_language": "英语", "custom_filter_patterns": ["(a+)+$"]}
        body = dict(revision=revision, changes=changes)
        preview = await self.request(view.EDIT_ROUTE, dict(body, action="preview"))
        issues = preview["preview"]["health"]
        self.assertEqual({i["code"] for i in issues}, {"model_missing", "regex_risk"})
        self.assertEqual(self.path.read_bytes(), self.before)
        self.assertFalse((await self.request(view.ROUTE))["health"])
        saved = await self.request(view.EDIT_ROUTE, dict(body, action="save"))
        self.assertEqual(saved["health"], issues)
        self.assertEqual(json.loads(self.path.read_bytes()), {**json.loads(self.before), **changes})
        self.context.get_all_providers = lambda: [SimpleNamespace(meta=lambda: SimpleNamespace(id="untouched"))]
        updated = await self.request(view.ROUTE)
        self.assertEqual(updated["editor"]["revision"], saved["editor"]["revision"])
        self.assertEqual([i["code"] for i in updated["health"]], ["regex_risk"])

    async def test_hidden_fields_survive_preview_save_and_reenable(self):
        original = json.loads(self.before)
        current = await self.request(view.ROUTE)
        edits = {"on_demand": False, "on_demand_decision_threshold": .73,
                 "on_demand_max_chars": 0, "on_demand_patterns": ["请朗读"],
                 "minimax_emotion_judge": True, "minimax_emotion_judge_first": True}
        body = dict(revision=current["editor"]["revision"], changes=edits)
        preview = await self.request(view.EDIT_ROUTE, dict(body, action="preview"))
        self.assertEqual(self.path.read_bytes(), self.before)
        rows = {r["key"]: r for group in preview["preview"]["groups"] for r in group["rows"]}
        for key in ("on_demand_decision_threshold", "on_demand_patterns", "minimax_emotion_keywords"):
            self.assertTrue(rows[key]["inactive"], key)
        saved = await self.request(view.EDIT_ROUTE, dict(body, action="save"))
        self.assertEqual(json.loads(self.path.read_bytes()), {**original, **edits})
        enable = {"on_demand": True, "minimax_emotion_judge": False}
        restored = await self.request(view.EDIT_ROUTE, dict(
            action="save", revision=saved["editor"]["revision"], changes=enable))
        self.assertEqual(json.loads(self.path.read_bytes()), {**original, **edits, **enable})
        rows = {r["key"]: r for group in restored["groups"] for r in group["rows"]}
        self.assertFalse(rows["on_demand_decision_threshold"]["inactive"])
        self.assertFalse(rows["minimax_emotion_keywords"]["inactive"])
        self.assertEqual(rows["anchor_provider"]["current"], "untouched")

    async def test_studio_auth_draft_revision_and_unload(self):
        from astrbot.core.workspace import API_KEY_USERNAME_PREFIX
        self.remove()
        studio = SimpleNamespace(describe=lambda: [{"id": "tts", "minimax": True}],
                                 run=AsyncMock(return_value={"spoken": "hello"}))
        chats = [SimpleNamespace(meta=lambda: SimpleNamespace(id="test/translator"))]
        self.context.get_all_providers = lambda: chats
        cleanup = view.register(self.context, self.config, studio)
        self.addCleanup(cleanup)
        self.handlers = {r[0]: r[1] for r in self.context.registered_web_apis}
        info = await self.request(view.ROUTE)
        self.assertEqual(info["tts"], studio.describe())
        payload = dict(action="prepare", tts="tts", text="你好", message="", scene="私聊")
        body = dict(payload, revision=info["editor"]["revision"], changes={"anchor_language": "英语"})
        for user in (None, "", API_KEY_USERNAME_PREFIX + "test"):
            await self.request(view.PREVIEW_ROUTE, body, user, 403)
        await self.request(view.PREVIEW_ROUTE, dict(body, text="x"*33000), status=413)
        for invalid in (dict(body, changes={"emotion_prompt":"secret"}), dict(body, revision="stale")):
            self.assertIn("error", await self.request(view.PREVIEW_ROUTE, invalid))
        studio.run.assert_not_awaited()
        self.assertEqual(await self.request(view.PREVIEW_ROUTE, body), {"spoken": "hello"})
        self.assertEqual(studio.run.await_args.args[0], payload)
        self.assertEqual(studio.run.await_args.args[1]["anchor_language"], "英语")
        changes = {"anchor_language": "日语", "anchor_provider": "test/translator"}
        for action in ("prepare", "speak"):
            trial = dict(body, changes=changes, action=action)
            self.assertEqual(await self.request(view.PREVIEW_ROUTE, trial), {"spoken": "hello"})
            config = studio.run.await_args.args[1]
            self.assertEqual((config["anchor_language"], config["anchor_provider"]),
                             ("日语", "test/translator"))
        chats.clear()
        studio.run.reset_mock()
        self.assertIn("error", await self.request(view.PREVIEW_ROUTE, dict(body, changes=changes)))
        studio.run.assert_not_awaited()
        self.assertEqual(self.config["anchor_provider"], "untouched")
        self.assertEqual(self.path.read_bytes(), self.before)
        cleanup()
        self.assertFalse(self.context.registered_web_apis)
        self.assertIn("error", await self.request(view.PREVIEW_ROUTE, body))

    async def test_model_options_are_scoped_and_rechecked_on_save(self):
        def provider(name):
            return SimpleNamespace(meta=lambda: SimpleNamespace(id=name, api_key="private text"))
        chats = [provider("Vertex/fast"), provider("Vertex/fast"), SimpleNamespace()]
        decisions = [provider("JEV/local")]
        self.context.get_all_providers = lambda: chats
        self.context.provider_manager = SimpleNamespace(decision_provider_insts=decisions)
        current = (await self.request(view.ROUTE))["editor"]
        options = current["fields"]
        self.assertEqual(options["anchor_provider"]["options"], ["Vertex/fast"])
        for key in ("on_demand_decision_provider", "minimax_emotion_judge_provider"):
            self.assertEqual(options[key]["options"], ["JEV/local"])
        body = {"revision": current["revision"], "action": "save"}
        for key, value in (("anchor_provider", "JEV/local"), ("on_demand_decision_provider", "Vertex/fast")):
            bad = await self.request(view.EDIT_ROUTE, dict(body, changes={key: value}))
            self.assertIn("error", bad)
        body["changes"] = {"anchor_provider": "Vertex/fast", "on_demand_decision_provider": "JEV/local"}
        self.assertIn("preview", await self.request(view.EDIT_ROUTE, dict(body, action="preview")))
        chats.clear()
        self.assertIn("error", await self.request(view.EDIT_ROUTE, body))
        self.assertEqual(self.path.read_bytes(), self.before)
        body["changes"].pop("anchor_provider")
        saved = await self.request(view.EDIT_ROUTE, body)
        self.assertEqual(self.config["anchor_provider"], "untouched")
        self.assertEqual(self.config["on_demand_decision_provider"], "JEV/local")
        body.update(revision=saved["editor"]["revision"], changes={"anchor_provider": ""})
        self.assertIn("editor", await self.request(view.EDIT_ROUTE, body))
        self.assertEqual(self.config["anchor_provider"], "")

    async def test_regex_draft_simulation_and_invalid_line(self):
        draft = await self.draft()
        msg = {"text": "试音42"}
        changes = {"on_demand_patterns": [r"试音\d{2}", "("], "memory_size": 18}
        draft["changes"] = changes
        test = await self.request(view.TEST_ROUTE, dict(msg, draft=draft))
        self.assertIn("第 2 行", test["error"])
        self.assertIn("error", await self.request(view.EDIT_ROUTE, dict(draft, action="save")))
        changes["on_demand_patterns"].pop()
        trial = await self.request(view.TEST_ROUTE, dict(msg, draft=draft))
        self.assertEqual(trial["matched"], "试音42")
        self.assertNotEqual(trial, await self.request(view.TEST_ROUTE, msg))
        self.assertEqual(self.path.read_bytes(), self.before)
        self.assertIn("editor", await self.request(view.EDIT_ROUTE, dict(draft, action="save")))
        self.assertEqual(json.loads(self.path.read_bytes()), {**json.loads(self.before), **changes})

    async def test_runaway_regex_is_stopped_without_saving(self):
        draft = await self.draft()
        draft["changes"] = {"on_demand_patterns": ["(a+)+$"]}
        result = await self.request(view.TEST_ROUTE, {"text": "a" * 40 + "!", "draft": draft})
        self.assertIn("超时", result["error"])
        self.assertEqual(self.path.read_bytes(), self.before)
        self.assertIn("reason", await self.request(view.TEST_ROUTE, {"text": "发条语音"}))

    async def test_auth_shape_and_invalid_values(self):
        from astrbot.core.workspace import API_KEY_USERNAME_PREFIX
        body = dict(await self.draft(), action="save")
        for user in (None, "", API_KEY_USERNAME_PREFIX + "test"):
            await self.request(view.EDIT_ROUTE, body, user, 403)
        for bad in (None, {}, dict(body, action="set"), dict(body, extra=True)):
            await self.request(view.EDIT_ROUTE, bad, status=400)
        await self.request(view.EDIT_ROUTE, dict(body, extra="x" * 33000), status=413)
        for changes in (None, [], {}, {"enabled": False, "emotion_prompt": ["private text"]},
                        {"emotion_prompt": "new text"}, {"strip_tags_in_text": False}):
            self.assertIn("error", await self.request(view.EDIT_ROUTE, dict(body, changes=changes)))
        self.assertEqual(self.path.read_bytes(), self.before)
        self.assertEqual(self.config, json.loads(self.before))

    async def test_superseded_save_keeps_newer_sdk_snapshot(self):
        # 模拟 SDK 正在写入时，原生面板又提交了另一项修改。
        body = dict(await self.draft(), action="save", changes={"enabled": False})
        config_type = type(self.config)
        write = config_type._write_config_snapshot
        started, release = asyncio.Event(), asyncio.Event()
        loop = asyncio.get_running_loop()

        def block_first(config, snapshot, revision, indent):
            if not started.is_set():
                loop.call_soon_threadsafe(started.set)
                asyncio.run_coroutine_threadsafe(release.wait(), loop).result(timeout=5)
            return write(config, snapshot, revision, indent)

        with patch.object(config_type, "_write_config_snapshot", block_first):
            pending = asyncio.create_task(self.request(view.EDIT_ROUTE, body))
            try:
                await asyncio.wait_for(started.wait(), 2)
                self.assertTrue(await self.config.save_config_async({"memory_size": 21}))
            finally:
                release.set()
                result = await pending
        self.assertTrue(result["conflict"])
        self.assertFalse(self.config["enabled"])
        self.assertEqual(self.config["memory_size"], 21)
        self.assertEqual(json.loads(self.path.read_bytes()), self.config)

    async def test_unregister_exposes_pending_write_after_client_disconnect(self):
        body = dict(await self.draft(), action="save")
        started, release = asyncio.Event(), asyncio.Event()
        config_type = type(self.config)
        save = config_type.save_config_async

        async def delayed(config, changes):
            started.set()
            await release.wait()
            return await save(config, changes)

        with patch.object(config_type, "save_config_async", delayed):
            client = asyncio.create_task(self.request(view.EDIT_ROUTE, body))
            try:
                await asyncio.wait_for(started.wait(), 2)
                client.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await client
                pending = self.remove()
                self.assertFalse(self.context.registered_web_apis)
                self.assertFalse(pending.done())
            finally:
                release.set()
            await pending
        self.assertEqual(json.loads(self.path.read_bytes())["trigger_probability"], .26)
        self.assertIsNone(self.remove())

    async def test_competing_windows_and_reload(self):
        first = dict(await self.draft(), action="save")
        second = dict(first, changes={"trigger_probability": .34})
        results = await asyncio.gather(*(self.request(view.EDIT_ROUTE, body) for body in (first, second)))
        self.assertEqual(sum(bool(r.get("conflict")) for r in results), 1)
        self.assertEqual(json.loads(self.path.read_bytes()), self.config)
        self.assertIn(self.config["trigger_probability"], (.26, .34))
        new = dict(await self.draft(), action="save")
        replacement = view.register(self.context, self.config)
        self.addCleanup(replacement)
        self.remove()
        self.assertEqual(len(self.context.registered_web_apis), 3)
        self.assertTrue((await self.request(view.EDIT_ROUTE, new))["conflict"])

    async def test_external_changes_do_not_get_overwritten(self):
        body = dict(await self.draft(), action="save")
        native = {**json.loads(self.before), "min_chars": 19}
        self.path.write_text(json.dumps(native), encoding="utf-8-sig")
        self.assertTrue((await self.request(view.EDIT_ROUTE, body))["conflict"])
        self.assertEqual(json.loads(self.path.read_bytes()), native)
        self.config.update(native)
        self.assertTrue((await self.request(view.EDIT_ROUTE, body))["conflict"])

    async def test_storage_failure_reverts_changes(self):
        body = dict(await self.draft(), action="save")
        with patch("os.replace", side_effect=OSError("private text")):
            self.assertIn("error", await self.request(view.EDIT_ROUTE, body))
        self.assertEqual(self.path.read_bytes(), self.before)
        self.assertEqual(self.config, json.loads(self.before))
        self.assertIn("editor", await self.request(view.EDIT_ROUTE, body))
