"""Run with python -m unittest discover -s tests. Set REAL_ASTRBOT=1 for SDK tests."""
import asyncio
import importlib.util
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from contextlib import contextmanager, nullcontext
from pathlib import Path
from types import ModuleType, SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

ROOT = Path(__file__).resolve().parents[1]


def load_plugin():
    # Keep the offline doubles local to this import.
    modules = {}
    if not os.getenv("REAL_ASTRBOT"):
        for name in (
            "aiohttp", "astrbot", "astrbot.api", "astrbot.api.event", "astrbot.api.star",
            "astrbot.api.message_components", "astrbot.core", "astrbot.core.star",
            "astrbot.core.star.session_llm_manager",
        ):
            modules[name] = ModuleType(name)
            parent, _, child = name.rpartition(".")
            if parent:
                setattr(modules[parent], child, modules[name])
        api = modules["astrbot.api"]
        api.logger = Mock()
        api.AstrBotConfig = dict
        api.star.Context = api.event.AstrMessageEvent = object

        class Star:
            def __init__(self, context):
                self.context = context

        def hook(**kwargs):
            return lambda f: f

        api.star.Star = Star
        api.event.filter = NS(on_llm_request=hook, on_agent_done=hook, on_decorating_result=hook, after_message_sent=hook)
        comp = api.message_components
        for name in ("Plain", "Record", "Reply", "At", "AtAll"):
            setattr(comp, name, type(name, (NS,), {}))
        comp.Record.fromFileSystem = lambda path: comp.Record(file=path)
        modules["astrbot.core.star.session_llm_manager"].SessionServiceManager = NS(
            should_process_tts_request=None
        )
    with patch.dict(sys.modules, modules) if modules else nullcontext():
        spec = importlib.util.spec_from_file_location("plugin_under_test", ROOT / "main.py")
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        return module


p = load_plugin()
Comp = p.Comp


class Event:
    unified_msg_origin = "test:FriendMessage:42"

    def __init__(self, text="你好", reply="好的"):
        self.message_str = text
        self.get_platform_name = lambda: "test"
        self.get_sender_id = lambda: "42"
        extra = {}
        self.get_extra = extra.get
        self.set_extra = extra.__setitem__
        self.reply(reply)

    async def send(self, message):
        pass

    def reply(self, text):
        if os.getenv("REAL_ASTRBOT"):
            from astrbot.core.message.message_event_result import MessageEventResult, ResultContentType
            self.result = MessageEventResult().message(text).set_result_content_type(
                ResultContentType.LLM_RESULT
            )
            return
        self.result = NS(chain=[Comp.Plain(text=text)], is_llm_result=lambda: True)

    def get_result(self):
        return self.result

    def clear_result(self):
        self.result = None


class PluginTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.audio = self.root / "audio.wav"
        self.audio.write_bytes(b"fake audio")
        self.provider = NS(meta=lambda: NS(type="other"), get_audio=AsyncMock(return_value=str(self.audio)))
        self.ctx = NS(
            get_using_tts_provider_async=AsyncMock(return_value=self.provider),
            llm_generate=AsyncMock(),
            decision=NS(choose=AsyncMock(), yes_no=AsyncMock(return_value=False)),
        )
        schema = json.loads((ROOT / "_conf_schema.json").read_bytes())
        self.config = {k: v["default"] for k, v in schema.items()}
        with patch.object(p, "_resolve_data_dir", return_value=self.root):
            self.g = p.TTSLengthGate(self.ctx, self.config)
        self.addAsyncCleanup(self.g.terminate)
        self.session = AsyncMock(return_value=True)
        self.enterContext(patch.object(p, "SessionServiceManager", NS(should_process_tts_request=self.session)))

    def tags_setup(self, model="speech-2.8-hd"):
        self.config.update(emotion_prompt_enable=True, strip_tags_in_text=False, minimax_emotion=False)
        self.ctx.get_config = Mock(return_value={"provider_settings": {"streaming_response": False}})
        self.provider.meta = lambda: NS(type="minimax_tts_api")
        self.provider.model_name = model

    async def test_tag_prompt_is_independent_and_cleaned_in_caption(self):
        self.tags_setup()
        self.config.update(keep_text=True, minimax_emotion_judge=False)
        for model in ("speech-2.8-hd", "speech-2.8-turbo"):
            self.provider.model_name = model
            event = Event(reply="好啦(clear-throat)交给我吧<#0.5#>放心")
            req = await self.process(event)
            await self.g.inject_emotion_prompt(event, req)
            self.assertEqual(req.system_prompt.count("(clear-throat)"), 1)
            self.assertNotIn("(yawns)", req.system_prompt)
            self.assertEqual(event.result.chain[0].text, "好啦交给我吧放心")
            self.provider.get_audio.assert_awaited_with("好啦(clear-throat)交给我吧<#0.5#>放心")
        self.ctx.decision.choose.assert_not_awaited()
        self.ctx.llm_generate.assert_not_awaited()
        self.assertFalse(self.config["strip_tags_in_text"])

    async def test_tags_with_translation_and_judge_do_not_add_requests(self):
        self.tags_setup()
        self.config.update(anchor_language="英语", anchor_provider="mock", minimax_emotion=True,
                           minimax_emotion_judge=True, minimax_emotion_judge_first=True, minimax_emotion_auto=[])
        self.provider.lang_boost = "auto"
        self.ctx.llm_generate.return_value = NS(completion_text="Got it!")
        self.ctx.decision.choose.return_value = NS(choice="happy", probability=.99)
        self.g._synth.minimax_direct = AsyncMock(return_value=str(self.audio))
        req = await self.process(Event(reply="(chuckle)知道啦"))
        self.assertIn("(chuckle)", req.system_prompt)
        self.ctx.llm_generate.assert_awaited_once()
        self.ctx.decision.choose.assert_awaited_once()
        self.g._synth.minimax_direct.assert_awaited_once()
        self.assertEqual(self.g._synth.minimax_direct.await_args.args[1:3], ("(chuckle)Got it!", "happy"))

    async def test_tag_prompt_skip_conditions_and_override(self):
        self.tags_setup()
        async def prompt(event):
            req = NS(system_prompt="system")
            await self.g.inject_emotion_prompt(event, req)
            return req.system_prompt
        self.config.update(emotion_prompt_enable=False)
        self.assertEqual(await prompt(Event()), "system")
        self.config.update(emotion_prompt_enable=True)
        for text in ("只回文字", "请原样朗读这句话"):
            self.assertEqual(await prompt(Event(text)), "system")
        self.config["skip_platforms"] = ["test"]
        self.assertEqual(await prompt(Event()), "system")
        self.config["skip_platforms"] = []
        self.session.return_value = False
        self.assertEqual(await prompt(Event()), "system")
        self.session.return_value = True
        for k, v in (("enable_streaming", True), ("action_type", "live")):
            event = Event()
            event.set_extra(k, v)
            self.assertEqual(await prompt(event), "system")
        self.ctx.get_config.return_value["provider_settings"]["streaming_response"] = True
        self.assertEqual(await prompt(Event()), "system")
        self.ctx.get_using_tts_provider_async.assert_not_awaited()
        event = Event()
        event.set_extra("enable_streaming", False)
        self.assertIn("(chuckle)", await prompt(event))
        self.ctx.get_using_tts_provider_async.return_value = None
        self.assertEqual(await prompt(event), "system")

    async def test_tag_prompt_only_on_compatible_minimax_and_provider_change(self):
        self.tags_setup()
        for kind, model in (("other", "speech-2.8-hd"), ("minimax_tts_api", "speech-2.6-hd"),
                            ("minimax_tts_api", ""), ("minimax_tts_api", "speech-2.8-unknown")):
            self.provider.meta = lambda: NS(type=kind)
            self.provider.model_name = model
            req = await self.process(Event(reply="(chuckle)好的"))
            self.assertEqual(req.system_prompt, "system")
            self.provider.get_audio.assert_awaited_with("好的")
        self.tags_setup()
        other = NS(meta=lambda: NS(type="other"), get_audio=AsyncMock(return_value=str(self.audio)))
        self.ctx.get_using_tts_provider_async.side_effect = [self.provider, other]
        req = await self.process(Event(reply="(sighs)好吧"))
        self.assertIn("(sighs)", req.system_prompt)
        other.get_audio.assert_awaited_with("好吧")

    async def test_legacy_tag_prompt_and_text_fallback(self):
        self.tags_setup()
        self.config.update(emotion_prompt=p.tts_config._LEGACY_EMOTION_PROMPT, trigger_probability=0)
        self.assertNotIn("(yawns)", self.g._settings().emo_prompt)
        event = Event(reply="(laughs)好呀")
        self.assertEqual((await self.process(event)).system_prompt, "system")
        self.assertEqual(event.result.chain[0].text, "好呀")
        self.ctx.get_using_tts_provider_async.assert_not_awaited()
        self.config.update(emotion_prompt="old custom prompt", on_demand_use_decision=False)
        self.provider.get_audio.side_effect = TimeoutError()
        event = Event("发条语音", reply="(laughs)好呀")
        self.assertIn("old custom prompt", (await self.process(event)).system_prompt)
        self.assertEqual(event.result.chain[0].text, "好呀")
        self.provider.get_audio.assert_awaited_once()
        self.config["emotion_prompt_enable"] = False
        event = Event(reply="(laughs)好呀")
        await self.process(event)
        self.assertEqual(event.result.chain[0].text, "(laughs)好呀")

    async def test_effective_session_config(self):
        self.ctx.get_config = Mock(return_value={"provider_tts_settings": {"enable": False}})
        with patch.object(p, "SessionServiceManager", None):
            await self.process(Event("发条语音"))
            self.ctx.get_config.assert_called_with(umo=Event.unified_msg_origin)
            self.provider.get_audio.assert_not_awaited()
            self.ctx.get_config.return_value["provider_tts_settings"]["enable"] = True
            await self.process(Event("发条语音"))
            self.provider.get_audio.assert_awaited_once()

    async def process(self, event):
        req = NS(prompt=event.message_str, system_prompt="system")
        await self.g.detect_on_demand(event, req)
        await self.g.inject_emotion_prompt(event, req)
        await self.g.gate_tts(event)
        if event.result:
            await event.send(event.result)
        await self.g.remember_sent_voice(event)
        return req

    @staticmethod
    def group_event(text, *parts):
        e = Event(text)
        e.unified_msg_origin = "test:GroupMessage:456"
        e.is_private_chat = lambda: False
        e.get_group_id = lambda: "456"
        e.get_self_id = lambda: "101"
        e.message_obj = NS(message=[*parts, Comp.Plain(text=text)])
        return e

    async def test_group_d0_runs_before_local_and_model_routes(self):
        self.config.update(trigger_probability=0, on_demand_group_names=["乱", "Ran"])
        other = Comp.At(qq=202)
        for enabled, verify in ((False, False), (True, False), (True, True)):
            self.config.update(on_demand_use_decision=enabled, on_demand_verify_regex=verify)
            for text in ("发条语音", "开口哄哄我", "Randy，发条语音"):
                e = self.group_event(text, other, Comp.Reply(id=55, sender_id=303))
                req = await self.process(e)
                self.assertFalse(self.g._on_demand_flag(e))
                self.assertEqual(req.system_prompt, "system")
        self.ctx.decision.yes_no.assert_not_awaited()
        self.provider.get_audio.assert_not_awaited()
        self.config["trigger_probability"] = 1
        await self.process(self.group_event("发条语音", other))
        self.provider.get_audio.assert_awaited_once()
        await self.process(self.group_event("不要发语音", other))
        self.provider.get_audio.assert_awaited_once()

    async def test_group_decision_payload_uses_roles_without_ids_or_quote(self):
        self.config.update(on_demand_verify_regex=True, trigger_probability=0,
                           on_demand_decision_threshold=.73, on_demand_decision_provider="custom",
                           on_demand_group_names=["乱", "Ran"])
        quote = Comp.Reply(id=789, sender_id="303", chain=[Comp.At(qq=101), Comp.Plain(text="引用秘密")])
        e = self.group_event("@组员(202) 请ＲＡＮ发条语音", Comp.At(qq="202", name="组员"), quote)
        original = e.message_str
        reqs = [NS(prompt=original, system_prompt="") for _ in range(3)]
        await asyncio.gather(*(self.g.detect_on_demand(e, req) for req in reqs))
        ask = self.ctx.decision.yes_no
        ask.assert_awaited_once()
        args = ask.await_args
        self.assertEqual(args.kwargs["threshold"], .73)
        self.assertEqual(args.kwargs["provider_id"], "custom")
        self.assertEqual(args.kwargs["state"], {
            "user_message": "请ＲＡＮ发条语音", "scene": "群聊", "assistant_nickname": "乱",
            "assistant_aliases": "Ran", "mention_target": "其他群成员", "reply_target": "其他群成员",
        })
        self.assertIn("你是群里的助手「乱」，别名 Ran。", args.args[0])
        self.assertIn("分工时逐句匹配人名与动作", args.args[0])
        self.assertEqual(e.message_str, original)
        self.assertFalse(self.g._on_demand_flag(e))
        self.assertTrue(all(not r.system_prompt for r in reqs))

    async def test_group_without_review_uses_local_rules_and_respects_session(self):
        self.config.update(trigger_probability=0, on_demand_group_names=["小白", "Bai"],
                           on_demand_patterns=["来个报幕"], on_demand_verify_regex=False)
        other = Comp.At(qq="202")
        e = self.group_event("Bai 来个报幕", other)
        await self.process(e)
        self.assertTrue(self.g._on_demand_flag(e))
        self.config.update(on_demand_verify_regex=True)
        self.session.return_value = False
        await self.process(self.group_event("Bai 来个报幕", other))
        self.ctx.decision.yes_no.assert_not_awaited()
        self.provider.get_audio.assert_awaited_once()

    async def test_group_conflicts_and_unknown_targets_are_not_vetoed(self):
        self.config.update(on_demand_verify_regex=True, trigger_probability=0)
        other, bot = Comp.At(qq="202"), Comp.At(qq=101)
        for parts, mention, reply in (
            ([other, bot], "助手及其他群成员", "无"),
            ([other, Comp.AtAll()], "全体成员", "无"),
            ([Comp.At(qq="all")], "全体成员", "无"),
            ([other, Comp.At(qq=0)], "未知", "无"),
            ([other, Comp.Reply(id=71)], "其他群成员", "未知"),
            ([other, Comp.Reply(id=72, sender_id=101)], "其他群成员", "助手"),
            ([bot, Comp.Reply(id=73, sender_id="202")], "助手", "其他群成员"),
            ([], "无", "无"),
        ):
            with self.subTest(mention=mention, reply=reply):
                e = self.group_event("发条语音", *parts)
                await self.process(e)
                state = self.ctx.decision.yes_no.await_args.kwargs["state"]
                self.assertEqual((state["mention_target"], state["reply_target"]), (mention, reply))
                self.ctx.decision.yes_no.reset_mock()
        e = self.group_event("发条语音", other)
        e.get_self_id = lambda: ""
        await self.process(e)
        self.assertEqual(self.ctx.decision.yes_no.await_args.kwargs["state"]["mention_target"], "未知")

    async def test_group_quote_is_material_and_only_top_level_mentions_count(self):
        self.config.update(on_demand_verify_regex=True, trigger_probability=0)
        self.ctx.decision.yes_no.return_value = True
        quote = Comp.Reply(id=7, sender_id=202, chain=[Comp.At(qq=101), Comp.Plain(text="门口见")])
        req = await self.process(self.group_event("读一下刚才那句", Comp.At(qq=202), quote))
        self.ctx.decision.yes_no.assert_not_awaited()
        self.assertNotIn("门口见", req.prompt)
        req = await self.process(self.group_event("读一下刚才那句", quote))
        self.assertIn("门口见", req.prompt)
        self.provider.get_audio.assert_awaited_once()
        state = self.ctx.decision.yes_no.await_args.kwargs["state"]
        self.assertEqual(state["mention_target"], "无")
        self.assertNotIn("门口见", str(state))

    async def test_group_aliases_follow_config_wake_prefix_and_fallback(self):
        self.config.update(on_demand_verify_regex=True, trigger_probability=0,
                           on_demand_group_names=["小白", "Bai"])
        self.ctx.decision.yes_no.side_effect = asyncio.TimeoutError
        other = Comp.At(qq="202")
        for text in ("发条语音", "请bAi发条语音", "小白发条语音", "机器人发条语音"):
            e = self.group_event(text, other)
            if text == "发条语音":
                e.set_extra("_consumed_wake_prefix", "小白")
            await self.process(e)
            self.assertTrue(self.g._on_demand_flag(e))
        self.config["on_demand_group_names"][1] = "Snow"
        e = self.group_event("请Bai发条语音", other)
        await self.process(e)
        self.assertFalse(self.g._on_demand_flag(e))
        e = self.group_event("Snow，开口哄哄我", other)
        await self.process(e)
        self.assertFalse(self.g._on_demand_flag(e))
        self.assertEqual(self.ctx.decision.yes_no.await_count, 5)
        self.assertEqual(self.provider.get_audio.await_count, 4)

    async def test_private_chat_keeps_original_question_and_state(self):
        self.config.update(on_demand_verify_regex=True, on_demand_group_names=["小白", "Bai"])
        e = self.group_event("发条语音", Comp.At(qq=202))
        e.is_private_chat = lambda: True
        await self.process(e)
        self.ctx.decision.yes_no.assert_awaited_once_with(
            p.voice_intent.QUESTION, state={"user_message": "发条语音"},
            threshold=.6, provider_id=None, default=None,
        )

    async def agent_event(self, mode, parts, *, user="帮我查一下", final=None, broken=False):
        self.config.update(agent_speech_mode=mode)
        settings = {"streaming_response": False, "buffer_intermediate_messages": True}
        self.ctx.get_config = Mock(return_value={"provider_settings": settings})
        if broken:
            self.ctx.get_config.side_effect = RuntimeError()
        e = Event(user)
        e.result.chain = [Comp.Plain(text=t) for t in parts]
        messages = [NS(role="user")]
        for i, t in enumerate(parts):
            calls = [NS(id=str(i))] if i < len(parts) - 1 else []
            messages.append(NS(role="assistant", tool_calls=calls, content=[NS(type="text", text=t)]))
            if calls:
                messages.append(NS(role="tool", tool_call_id=str(i)))
        await self.g.remember_merged_segments(
            e, NS(messages=messages, run_end_reason="completed"),
            NS(completion_text=parts[-1] if final is None else final),
        )
        return e

    async def test_agent_modes_and_fallback(self):
        parts = ["我查查。", "我查查。", "找到了！"]
        raw = "".join(parts)
        for mode, opts, expected in [
            ("all", {}, raw), ("dedupe", {}, parts[0] + parts[2]),
            ("final", {}, parts[2]), ("invalid", {}, raw),
            ("final", {"user": "逐字朗读"}, raw), ("final", {"final": "不同"}, raw),
            ("final", {"broken": True}, raw),
        ]:
            with self.subTest(mode=mode, opts=opts):
                e = await self.agent_event(mode, parts, **opts)
                self.provider.get_audio.reset_mock()
                await self.g.gate_tts(e)
                self.provider.get_audio.assert_awaited_once_with(expected)

    async def test_agent_final_translation_judge_subtitles_and_memory(self):
        self.enable_judge(anchor_language="英语", anchor_provider="mock", keep_text=True,
                          minimax_emotion_judge_first=True)
        self.ctx.llm_generate.return_value = NS(completion_text="Found it!")
        e = await self.agent_event("final", ["我先搜搜。", "换个地方查。", "找到了！"])
        await self.process(e)
        self.assertEqual(self.ctx.llm_generate.await_args.kwargs["prompt"], "找到了！")
        self.assertEqual(self.ctx.decision.choose.await_args.kwargs["state"]["text"], "找到了！")
        self.provider.get_audio.assert_awaited_once_with("Found it!")
        self.assertEqual(e.result.chain[0].text, "我先搜搜。换个地方查。找到了！")
        self.assertEqual(self.g.memory.recent(p._chat_key(e), 1, 60)[0].text, "Found it!")

    async def test_agent_final_failure_and_limits(self):
        self.config.update(max_chars=4)
        e = await self.agent_event("final", ["我再去搜索一次。", "已找到"])
        self.provider.get_audio.return_value = None
        await self.g.gate_tts(e)
        self.provider.get_audio.assert_awaited_once_with("已找到")
        self.assertEqual(p._plain_text(e.result.chain), "我再去搜索一次。已找到")
        self.provider.get_audio.reset_mock()
        e = await self.agent_event("final", ["过渡", "这条超过了上限"])
        await self.g.gate_tts(e)
        self.provider.get_audio.assert_not_awaited()

    async def test_memory_requires_matching_send_hook(self):
        e = Event()
        await self.g.gate_tts(e)
        self.assertFalse(self.g.memory.dirty)
        await e.send(e.result)
        e.reply("已替换")
        await self.g.remember_sent_voice(e)
        self.assertFalse(self.g.memory.dirty)
        await self.g.gate_tts(e)
        await e.send(message=e.result)
        await self.g.remember_sent_voice(e)
        await self.g.remember_sent_voice(e)
        self.assertEqual(len(self.g.memory.recent(p._chat_key(e), 5, 60)), 1)

    async def test_memory_requires_observed_record_even_without_caption(self):
        for case in ("no_send", "removed", "unobservable", "false", "cancelled"):
            with self.subTest(case=case):
                e = Event()
                if case == "unobservable":
                    e.send = None
                elif case == "false":
                    e.send = AsyncMock(return_value=False)
                elif case == "cancelled":
                    e.send = AsyncMock(side_effect=asyncio.CancelledError)
                original = e.send
                await self.g.gate_tts(e)
                if case == "removed":
                    e.result.chain = [Comp.Plain(text="替代文字")]
                    await e.send(e.result)
                elif case == "false":
                    self.assertIs(await e.send(e.result), False)
                elif case == "cancelled":
                    with self.assertRaises(asyncio.CancelledError):
                        await e.send(e.result)
                    self.assertIs(e.send, original)
                    self.assertIsNone(e.get_extra(p._PENDING_VOICE))
                await self.g.remember_sent_voice(e)
                self.assertEqual(e.send, original)
                self.assertFalse(self.g.memory.dirty)

    def test_defaults_and_old_config(self):
        defaults = self.g._settings()
        self.config.clear()
        self.assertEqual(defaults, self.g._settings())
        self.config.update(on_demand_max_chars=0, trigger_probability=0, minimax_emotion_keywords=[])
        cfg = self.g._settings()
        self.assertEqual((cfg.od_max_chars, cfg.prob, cfg.emo_keywords), (0, 0, ()))

    async def test_refusals(self):
        for text in ["不要再给我发语音", "别发语音，打字就行", "文字回复我", "don't send a voice message"]:
            await self.process(Event(text))
        self.ctx.get_using_tts_provider_async.assert_not_awaited()
        self.ctx.decision.yes_no.assert_not_awaited()

    async def test_text_only_without_request_hook(self):
        await self.g.gate_tts(Event("别用语音"))
        self.provider.get_audio.assert_not_awaited()

    async def test_legacy_modes(self):
        self.config.update(on_demand=False, dedupe_same_event="keep_text")
        e = Event("文字回复", "好的")
        await self.process(e)
        e.reply("好的")
        await self.g.gate_tts(e)
        self.assertEqual(e.result.chain[0].text, "好的")
        self.config.update(dedupe_same_event="off")
        await self.g.gate_tts(e)
        self.assertEqual(self.provider.get_audio.await_count, 2)

    async def test_memory_disabled(self):
        self.config.update(voice_memory=False)
        await self.process(Event())
        await self.g.terminate()
        self.assertFalse(self.g.memory.path.exists())

    async def test_memory_in_memory_only(self):
        self.config.update(memory_persist=False)
        await self.process(Event())
        await self.g.terminate()
        self.assertTrue(self.g.memory.dirty)
        self.assertFalse(self.g.memory.path.exists())

    async def test_force_and_limit(self):
        self.config.update(trigger_probability=0, max_chars=1)
        for message in ["你好", "TTS 是什么", "帮我读一下代码"]:
            await self.process(Event(message))
        self.ctx.decision.yes_no.return_value = True
        await self.process(Event("发条语音", "字" * 201))
        await self.process(Event("发条语音", "可以"))
        self.provider.get_audio.assert_awaited_once_with("可以")

    async def test_session(self):
        self.session.return_value = False
        await self.process(Event("发条语音"))
        self.session.assert_awaited_once()
        self.ctx.get_using_tts_provider_async.assert_not_awaited()
        self.config.update(respect_session_tts=False)
        await self.process(Event("发条语音"))
        self.provider.get_audio.assert_awaited_once()

    async def test_session_error_keeps_text(self):
        self.session.side_effect = RuntimeError
        await self.process(Event())
        self.provider.get_audio.assert_not_awaited()

    async def test_custom_patterns_and_exclusions(self):
        self.config.update(on_demand_patterns=["来一首"], on_demand_exclude=["静默"],
                           trigger_probability=0)
        self.ctx.decision.yes_no.return_value = True
        await self.process(Event("静默来一首"))
        await self.process(Event("来一首"))
        self.ctx.decision.yes_no.assert_awaited_once()
        self.provider.get_audio.assert_awaited_once()

    async def test_platform_and_filters(self):
        self.config.update(skip_platforms=["test"])
        e = Event("发语音", "原文(laughs)")
        await self.process(e)
        self.assertEqual(e.result.chain[0].text, "原文")
        self.config.update(skip_platforms=[], url_action="send_text")
        for reply in ["```python\npass\n```说明", "@123456 你好", "说明 https://example.org", "长" * 81]:
            await self.process(Event(reply=reply))
        self.provider.get_audio.assert_not_awaited()

    async def test_decision_only_once(self):
        self.config.update(trigger_probability=0)
        self.ctx.decision.yes_no.return_value = True
        e = Event("开口哄哄我")
        req = NS(prompt=e.message_str, system_prompt="")
        for _ in range(2):
            await self.g.detect_on_demand(e, req)
        await self.g.gate_tts(e)
        self.ctx.decision.yes_no.assert_awaited_once()
        self.provider.get_audio.assert_awaited_once()
        self.assertEqual(req.system_prompt.count("【本轮语音模式】"), 1)

    async def test_cancelled_synthesis_can_retry(self):
        e = Event()
        self.provider.get_audio.side_effect = asyncio.CancelledError
        with self.assertRaises(asyncio.CancelledError):
            await self.g.gate_tts(e)
        self.provider.get_audio.side_effect = None
        await self.g.gate_tts(e)
        self.assertIsInstance(e.result.chain[0], Comp.Record)

    async def test_cancel_one_synthesis_while_another_finishes(self):
        entered, released = asyncio.Event(), asyncio.Event()

        async def synthesize(text):
            if text == "第一条":
                entered.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    released.set()
            return str(self.audio)

        self.provider.get_audio.side_effect = synthesize
        first, second = Event(reply="第一条"), Event(reply="第二条")
        task = asyncio.create_task(self.g.gate_tts(first))
        try:
            await asyncio.wait_for(entered.wait(), 2)
            await self.process(second)
        finally:
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertTrue(released.is_set())
        self.assertFalse(getattr(first.result, p._CLAIM_ATTR, False))
        self.assertIsNone(first.get_extra(p._PENDING_VOICE))
        chat = p._chat_key(first)
        self.assertEqual([r.text for r in self.g.memory.recent(chat, 3, 60)], ["第二条"])
        self.provider.get_audio.side_effect = None
        await self.process(first)
        self.assertEqual([r.text for r in self.g.memory.recent(chat, 3, 60)], ["第二条", "第一条"])

    async def test_translation_whitelist_scopes_real_requests(self):
        self.config.update(anchor_language="德语", anchor_provider="mock", trigger_probability=1,
                           anchor_whitelist=["123", "私聊：42", "群聊:room-1"])
        self.ctx.llm_generate.return_value = NS(completion_text="Grüße!")
        for group, sender, private, expected in (
            ("123", "7", False, True), ("room-1", "7", False, True),
            ("1234", "42", False, False), ("42", "7", False, False),
            ("", "42", True, True), ("", "123", True, False),
            ("", "42", False, False), ("", "", True, False),
        ):
            for message in ("你好", "请发语音"):
                with self.subTest(group=group, sender=sender, message=message):
                    event = Event(message, "早上好")
                    event.get_group_id = lambda: group
                    event.get_sender_id = lambda: sender
                    event.is_private_chat = lambda: private
                    event.unified_msg_origin = f"test:GroupMessage:{group}_{sender}"
                    self.provider.get_audio.reset_mock()
                    self.ctx.llm_generate.reset_mock()
                    await self.process(event)
                    self.provider.get_audio.assert_awaited_once_with("Grüße!" if expected else "早上好")
                    self.assertEqual(self.ctx.llm_generate.await_count, int(expected))
        self.assertEqual(self.g._settings().anchor_language, "德语")

    async def test_whitelist_unmatched_preserves_minimax_voice_and_judge(self):
        self.provider.meta = lambda: NS(type="minimax_tts_api")
        self.provider.lang_boost = "auto"
        self.g._synth.minimax_direct = AsyncMock(return_value=str(self.audio))
        self.ctx.decision.choose.return_value = NS(choice="happy", probability=.99)
        self.config.update(anchor_language="韩语", anchor_provider="mock", minimax_emotion_judge=True,
                           minimax_emotion_auto=[], minimax_emotion_judge_first=True)
        for rows in (["123"], ["无效"], [" "], "123", None):
            self.config["anchor_whitelist"] = rows
            await self.process(Event(reply="你好"))
            provider, text, emotion, _ = self.g._synth.minimax_direct.await_args.args
            self.assertEqual((provider.lang_boost, text, emotion), ("auto", "你好", "happy"))
            self.g._synth.minimax_direct.reset_mock()
        self.ctx.llm_generate.assert_not_awaited()
        self.config.pop("anchor_whitelist")
        for lang, output, boost in (("德语", "Guten Tag!", "German"), ("韩语", "안녕하세요!", "Korean")):
            self.config["anchor_language"] = lang
            self.ctx.llm_generate.return_value = NS(completion_text=output)
            await self.process(Event(reply="你好"))
            provider, text, _, _ = self.g._synth.minimax_direct.await_args.args
            self.assertEqual((provider.lang_boost, text), (boost, output))
            self.assertEqual(self.provider.lang_boost, "auto")

    async def test_minimax_language_is_local(self):
        self.config.update(minimax_emotion_judge=False)
        self.provider.meta = lambda: NS(type="minimax_tts_api")
        self.provider.lang_boost = "auto"
        self.config.update(anchor_language="英语", anchor_provider="mock")
        self.ctx.llm_generate.return_value = NS(completion_text="Hello!")
        self.g._synth.minimax_direct = AsyncMock(return_value=str(self.audio))
        await self.process(Event(reply="（笑）你好"))
        provider, text, emotion, timeout = self.g._synth.minimax_direct.await_args.args
        self.assertEqual((provider.lang_boost, text, emotion, timeout), ("English", "Hello!", "happy", 30))
        self.assertEqual(self.provider.lang_boost, "auto")
        self.provider.get_audio.assert_not_awaited()

    def studio(self, kind="minimax_tts_api"):
        self.provider.meta = lambda: NS(id="voice", type=kind)
        self.ctx.get_all_tts_providers = lambda: [self.provider]
        return p.voice_preview.Studio(self.ctx, self.g._prepare_voice, self.g._synth)

    async def test_full_simulation_text_gates_match_chat(self):
        studio = self.studio()
        self.config.update(trigger_probability=1, skip_if_at=True, skip_if_code=True, filter_url=True,
                           url_action="send_text", min_chars=3, max_chars=6, on_demand_max_chars=9)
        cfg = self.g._settings()
        for raw in ("**今天**很开心。", "@123456 你好呀", "你好呀 https://example.org", "你好",
                    "一二三四五六七", "一二三四五六七八九十", "代码" + chr(96)*3 + "test",
                    chr(96) + "[sad]" + chr(96) + "示例", "……"):
            for force in (True, False):
                expected = self.g._decide([Comp.Plain(text=raw)], cfg, force)
                result = await studio.simulate(self.provider, raw, "读一下", "私聊", cfg, force)
                self.assertEqual("preview" in result, expected is not None, (raw, force, result))
        self.provider.get_audio.assert_not_awaited()
        self.ctx.llm_generate.assert_not_awaited()
        self.assertFalse(self.g.memory.dirty)

    async def test_full_simulation_probability_translation_emotion_no_synthesis(self):
        studio = self.studio()
        self.config.update(trigger_probability=0, anchor_language="英语", anchor_provider="chat",
                           minimax_emotion_judge=True, minimax_emotion_context=True, custom_filter_patterns=["隐藏"])
        self.ctx.decision.choose.return_value = NS(choice="auto", probability=.9)
        self.ctx.llm_generate.return_value = NS(completion_text="Good morning!")
        args = (self.provider, "隐藏**早上**好！", "请念出来", "群聊", self.g._settings())
        self.assertIn("0%", (await studio.simulate(*args, False))["stop"])
        self.ctx.llm_generate.assert_not_awaited()
        self.ctx.decision.choose.assert_not_awaited()
        preview = (await studio.simulate(*args, True))["preview"]
        self.assertEqual((preview["length"], preview["clean"]), (4, "早上好！"))
        self.assertEqual((preview["spoken"], preview["emotion"]), ("Good morning!", "auto"))
        self.ctx.llm_generate.assert_awaited_once()
        self.ctx.decision.choose.assert_awaited_once()
        self.assertEqual(self.ctx.decision.choose.await_args.kwargs["state"]["scene"], "群聊")
        self.provider.get_audio.assert_not_awaited()
        self.assertFalse(self.g.memory.dirty)

    async def test_studio_emotion_sources_and_manual_isolation(self):
        studio = self.studio()
        self.provider.model_name = "speech-2.8-hd"
        self.assertNotIn("whisper", studio.describe()[0]["emotions"])
        cfg = dict(self.config, minimax_emotion=True, minimax_emotion_judge=False,
                   minimax_emotion_keywords=["happy|开心"], minimax_emotion_auto=[])
        original = json.dumps(cfg)
        request = dict(action="prepare", tts="voice", scene="私聊", message="")
        for text, mode, source, actual in (
            ("[sad]开心", "config", "marker", "sad"),
            ("好开心", "config", "keyword", "happy"),
            ("普通一句", "config", "provider", ""),
            ("[sad]开心", "auto", "manual", "auto"),
            ("[happy]开心", "angry", "manual", "angry"),
        ):
            data = await studio.run(dict(request, text=text, mode=mode), cfg)
            self.assertEqual((data["trace"]["source"], data["emotion"]), (source, actual))
            self.assertNotIn("[", data["clean"])
            self.assertNotIn("confidence", data["trace"])
            self.assertEqual(set(data["trace"]["timings_ms"]), {"cleanup", "prepare"})
        self.assertEqual(original, json.dumps(cfg))
        mapped = await studio.run(dict(request, text="[whisper]悄悄说"), cfg)
        self.assertEqual((mapped["trace"]["choice"], mapped["emotion"]), ("whisper", "calm"))
        disabled = dict(cfg, minimax_emotion=False, minimax_emotion_judge=True)
        self.assertEqual((await studio.run(dict(request, text="你好", mode="happy"), disabled))["emotion"], "happy")
        self.provider.voice_setting = {"emotion": "sad", "voice_id": "hidden-id"}
        default = await studio.run(dict(request, text="你好"), disabled)
        self.assertEqual(default["trace"]["provider_emotion"], "sad")
        self.assertNotIn("hidden-id", str(default))
        for mode in ("bad", "whisper", 1):
            self.assertIn("error", await studio.run(dict(request, text="你好", mode=mode), cfg))
        other = self.studio("other")
        for mode in ("happy", "compare", "auto"):
            self.assertIn("error", await other.run(dict(request, text="你好", mode=mode), cfg))
        self.ctx.decision.choose.assert_not_awaited()
        self.provider.get_audio.assert_not_awaited()

    async def test_compare_shares_translation_and_reports_actual_choice(self):
        studio = self.studio()
        self.provider.model_name = "speech-2.8-hd"
        cfg = dict(self.config, minimax_emotion=False, minimax_emotion_judge=False,
                   minimax_emotion_context=True, minimax_emotion_auto=[], anchor_provider="mock",
                   anchor_language="英语", disgusted_min_probability=.85)
        original = json.dumps(cfg)
        self.ctx.llm_generate.return_value = NS(completion_text="Hi there!")
        request = dict(action="prepare", tts="voice", text="[angry]你好呀！", scene="群聊",
                       message="来啦", mode="compare")
        for choice, score, applied in (("happy", .8, "happy"), ("disgusted", .71, "auto"),
                                       ("angry", .88, "angry"), ("auto", .9, "auto")):
            self.ctx.decision.choose.return_value = NS(choice=choice, probability=score, confidence=.61)
            data = await studio.run(request, cfg)
            trace = data["trace"]
            self.assertEqual(data["clean"], "你好呀！")
            self.assertEqual((data["emotion"], data["spoken"]), (applied, "Hi there!"))
            self.assertEqual((trace["source"], trace["choice"]), ("judge", choice))
            self.assertEqual((trace["probability"], trace["confidence"]), (score, .61))
            self.assertEqual(trace.get("low_threshold"), .85 if choice == "disgusted" else None)
            self.assertEqual(set(trace["timings_ms"]), {"cleanup", "prepare", "emotion", "translation"})
            self.assertTrue(all(v >= 0 for v in trace["timings_ms"].values()))
            self.assertEqual(self.ctx.decision.choose.await_args.kwargs["state"]["user_message"], "来啦")
        self.assertEqual(self.ctx.decision.choose.await_count, 4)
        self.assertEqual(self.ctx.llm_generate.await_count, 4)
        self.provider.get_audio.assert_not_awaited()
        self.assertEqual(json.dumps(cfg), original)

    async def test_studio_diagnostics_failures_and_safe_fallback(self):
        studio = self.studio()
        cfg = dict(self.config, minimax_emotion=True, minimax_emotion_judge=True,
                   minimax_emotion_judge_first=True)
        request = dict(action="prepare", tts="voice", text="你好", scene="私聊", message="")
        self.ctx.decision.choose.side_effect = asyncio.TimeoutError("private-key")
        compare = await studio.run(dict(request, mode="compare"), cfg)
        self.assertIn("判断超时", compare["error"])
        fallback = await studio.run(request, cfg)
        self.assertEqual(fallback["emotion"], "")
        self.assertIn("判断超时", fallback["trace"]["judge_error"])
        self.ctx.decision.choose.side_effect = None
        self.ctx.decision.choose.return_value = NS(choice="happy", probability=.91, confidence=float("nan"))
        info = (await studio.run(request, cfg))["trace"]
        self.assertEqual(info["probability"], .91)
        self.assertNotIn("confidence", info)
        cfg.update(anchor_provider="test", anchor_language="英语")
        self.ctx.llm_generate.side_effect = asyncio.TimeoutError("private-key")
        failed = await studio.run(request, cfg)
        self.assertIn("超时", failed["error"])
        self.assertIn("translation", failed["trace"]["timings_ms"])
        self.ctx.llm_generate.side_effect = p.diagnostics.TranslationRejected("changed_markers")
        self.assertIn("标记", (await studio.run(request, cfg))["error"])
        self.ctx.llm_generate.side_effect = p.diagnostics.TranslationRejected("private-key")
        rejected = await studio.run(request, cfg)
        self.assertIn("翻译失败", rejected["error"])
        self.g._synth.minimax_audio = AsyncMock(side_effect=asyncio.TimeoutError("private-key"))
        speech = await studio.run(dict(action="speak", text="Hi", tts="voice", emotion="auto"), cfg)
        self.assertIn("合成超时", speech["error"])
        self.assertIn("synthesis", speech["trace"]["timings_ms"])
        self.assertNotIn("private-key", str((failed, rejected, speech, compare, fallback)))

    async def test_studio_preview_uses_context_translation_and_never_sends(self):
        studio = self.studio()
        cfg = dict(self.config, minimax_emotion_judge=True, minimax_emotion_judge_first=True,
                   minimax_emotion_context=True, anchor_provider="test-chat", anchor_language="英语",
                   custom_filter_patterns=["不读"])
        self.ctx.decision.choose.return_value = NS(choice="auto", probability=.95)
        self.ctx.llm_generate.return_value = NS(completion_text="What a lovely day!")
        request = dict(action="prepare", tts="voice", text="不读**今天真好！**", scene="群聊", message="出太阳了")
        result = await studio.run(request, cfg)
        self.assertEqual(result["clean"], "今天真好！")
        self.assertEqual(result["spoken"], "What a lovely day!")
        self.assertEqual(result["emotion"], "auto")
        self.assertTrue(result["judged"])
        self.assertEqual(self.ctx.decision.choose.await_args.kwargs["state"], {
            "text": "今天真好！", "scene": "群聊", "user_message": "出太阳了",
        })
        args = self.ctx.llm_generate.await_args.kwargs
        self.assertEqual(args["chat_provider_id"], "test-chat")
        self.assertEqual(args["contexts"], [])
        self.assertNotIn("出太阳了", args["prompt"])
        self.provider.get_audio.assert_not_awaited()
        self.assertFalse(self.g.memory.dirty)
        self.ctx.llm_generate.return_value = NS(completion_text="没有翻译")
        self.assertIn("翻译失败", (await studio.run(request, cfg))["error"])

    async def test_studio_default_chat_and_non_minimax(self):
        studio = self.studio("other")
        cfg = dict(self.config, minimax_emotion_judge=True, anchor_provider="", anchor_language="日语")
        request = dict(action="prepare", tts="voice", text="[happy]你好", message="", scene="私聊")
        self.ctx.get_using_provider_async = AsyncMock(return_value=NS(meta=lambda: NS(id="global")))
        self.ctx.llm_generate.return_value = NS(completion_text="こんにちは")
        result = await studio.run(request, cfg)
        self.assertEqual(result["translator"], "global")
        self.assertEqual(result["emotion"], "")
        self.assertEqual(result["spoken"], "こんにちは")
        self.ctx.decision.choose.assert_not_awaited()
        self.provider.get_audio.assert_not_awaited()

    async def test_studio_translation_pair_shares_judgement(self):
        studio = self.studio()
        cfg = dict(self.config, anchor_language="英语", anchor_provider="chat-a",
                   minimax_emotion=True, minimax_emotion_context=True, minimax_emotion_judge=True,
                   minimax_emotion_judge_first=True, minimax_emotion_judge_provider="judge-b")
        self.ctx.decision.choose.return_value = NS(choice="happy", probability=.94)
        self.ctx.llm_generate.side_effect = [NS(completion_text="Great!"), NS(completion_text="Cool!")]
        request = dict(action="prepare", tts="voice", mode="config", text="**好耶！**",
                       scene="群聊", message="过关了")
        a = await studio.run(request, cfg)
        b = await studio.run(dict(request, tts="", message=""), dict(cfg, anchor_provider="chat-b"))
        self.assertEqual((a["spoken"], a["emotion"], b["spoken"]), ("Great!", "happy", "Cool!"))
        self.assertEqual(a["clean"], b["clean"])
        self.assertFalse(b["judged"])
        self.ctx.decision.choose.assert_awaited_once()
        self.assertEqual(self.ctx.decision.choose.await_args.kwargs["provider_id"], "judge-b")
        self.assertEqual([call.kwargs["chat_provider_id"] for call in self.ctx.llm_generate.await_args_list],
                         ["chat-a", "chat-b"])
        self.assertNotIn("过关了", self.ctx.llm_generate.await_args.kwargs["prompt"])
        self.provider.get_audio.assert_not_awaited()

    async def test_studio_tuning_rejects_invalid_or_unrelated_options(self):
        studio = self.studio()
        self.g._synth.minimax_audio = AsyncMock()
        request = dict(action="speak", tts="voice", text="hello", emotion="auto")
        for tuning in (None, [], {"speed": True}, {"pitch": False}, {"pitch": 1.5},
                       {"speed": .49}, {"speed": 2.01}, {"speed": float("nan")},
                       {"pitch": -13}, {"pitch": 13}, {"speed": "1.1"}, {"voice_id": "other"}):
            with self.subTest(tuning=tuning):
                self.assertIn("error", await studio.run(dict(request, tuning=tuning), self.config))
        self.g._synth.minimax_audio.assert_not_awaited()
        other = self.studio("other")
        self.assertNotIn("speed", other.describe()[0])
        self.assertIn("error", await other.run(dict(request, emotion="", tuning={"pitch": 0}), self.config))
        self.provider.get_audio.assert_not_awaited()

    async def test_studio_rejects_invalid_requests_and_serializes(self):
        studio = self.studio()
        request = dict(action="speak", tts="voice", text="hello", emotion="")
        self.g._synth.minimax_audio = AsyncMock(return_value=b"RIFFxxxxWAVEdata")
        for patch in ({"action": "other"}, {"text": " "}, {"text": True}, {"text": "x"*1201},
                      {"tts": "unknown"}, {"emotion": "invalid"}, {"path": "test.wav"}):
            self.assertIn("error", await studio.run({**request, **patch}, self.config))
        async with studio.lock:
            self.assertIn("error", await studio.run(request, self.config))
        self.g._synth.minimax_audio.assert_not_awaited()
        self.g._synth.minimax_audio.side_effect = ValueError("secret")
        self.assertNotIn("secret", (await studio.run(request, self.config))["error"])
        self.assertFalse(studio.lock.locked())

    @unittest.skipUnless(os.getenv("REAL_ASTRBOT"), "requires AstrBot")
    async def test_studio_removes_only_new_temp_audio(self):
        studio = self.studio("other")
        request = dict(action="speak", tts="voice", text="hello", emotion="")
        temp = self.root / "temp"
        temp.mkdir()
        self.enterContext(patch("astrbot.core.utils.astrbot_path.get_astrbot_temp_path", return_value=temp))
        old = temp / "cache.wav"
        old.write_bytes(b"RIFFxxxxWAVEdata")
        for path in (old, self.audio):
            self.provider.get_audio.return_value = str(path)
            self.assertIn("error", await studio.run(request, self.config))
            self.assertTrue(path.exists())
        new = temp / "preview.wav"
        for data in (b"RIFFxxxxWAVEdata", b"invalid", b"", b"x"*(8*1024*1024+1)):
            async def generate(text):
                new.write_bytes(data)
                return str(new)
            self.provider.get_audio.side_effect = generate
            result = await studio.run(request, self.config)
            self.assertEqual("audio" in result, data.startswith(b"RIFF"))
            self.assertFalse(new.exists())
            self.assertTrue(old.exists())

    @unittest.skipUnless(os.getenv("REAL_ASTRBOT"), "requires aiohttp and AstrBot")
    async def test_studio_language_boost_ignores_chat_whitelist(self):
        requests = await self._setup_minimax_loopback(b"RIFFxxxxWAVEdata")
        studio = self.studio()
        for lang, output, boost in (("德语", "Hallo!", "German"), ("韩语", "안녕!", "Korean")):
            self.ctx.llm_generate.return_value = NS(completion_text=output)
            cfg = dict(self.config, anchor_provider="mock", anchor_language=lang, anchor_whitelist=["123"])
            line = await studio.run(dict(action="prepare", tts="voice", text="你好", mode="auto",
                                         message="", scene="私聊"), cfg)
            self.assertEqual(line["spoken"], output)
            await studio.run(dict(action="speak", tts="voice", text=output, emotion="auto"), cfg)
            self.assertEqual(requests[-1]["language_boost"], boost)
            self.assertEqual(requests[-1]["text"], output)

    @unittest.skipUnless(os.getenv("REAL_ASTRBOT"), "requires aiohttp and AstrBot")
    async def test_studio_tuning_is_scoped_to_minimax_speak(self):
        requests = await self._setup_minimax_loopback(b"RIFFxxxxWAVEdata")
        studio = self.studio()
        self.provider.voice_setting.update(speed=1.2, pitch=-2, vol=.9, emotion="sad")
        original = self.provider.voice_setting.copy()
        option = studio.describe()[0]
        self.assertEqual((option["speed"], option["pitch"]), (1.2, -2))
        self.assertFalse({"voice_id", "vol", "api_key"} & option.keys())
        for tuning in ({"speed": .5, "pitch": 12}, {"speed": 2, "pitch": -12}, {"pitch": 0}, {}):
            payload = dict(action="speak", tts="voice", text="Hello!", emotion="auto")
            if tuning:
                payload["tuning"] = tuning
            result = await studio.run(payload, self.config)
            self.assertEqual(result["format"], "wav")
            settings = {**original, **tuning}
            settings.pop("emotion")
            self.assertEqual(requests[-1]["voice_setting"], settings)
            self.assertEqual(self.provider.voice_setting, original)

    @unittest.skipUnless(os.getenv("REAL_ASTRBOT"), "requires aiohttp and AstrBot")
    async def test_studio_minimax_returns_memory_audio_without_mutation(self):
        requests = await self._setup_minimax_loopback(b"RIFFxxxxWAVEdata")
        studio = self.studio()
        self.provider.voice_setting["emotion"] = "sad"
        original = set(self.root.iterdir())
        for emotion, actual in (("auto", None), ("", "sad"), ("happy", "happy"), ("whisper", "calm")):
            result = await studio.run(dict(action="speak", tts="voice", text="hello", emotion=emotion),
                                      dict(self.config, anchor_language="英语"))
            self.assertEqual(result["format"], "wav")
            self.assertIn("synthesis", result["trace"]["timings_ms"])
            self.assertEqual(requests[-1]["voice_setting"].get("emotion"), actual)
            self.assertEqual(requests[-1]["language_boost"], "English")
            self.assertEqual(self.provider.voice_setting["emotion"], "sad")
            self.assertEqual(set(self.root.iterdir()), original)
        self.assertEqual(len(requests), 4)
        self.provider.get_audio.assert_not_awaited()

    @unittest.skipUnless(os.getenv("REAL_ASTRBOT"), "requires aiohttp and AstrBot")
    async def test_minimax_status_is_sanitized_in_logs_and_preview(self):
        await self._setup_minimax_loopback(status="private-payload\n123")
        trace = {}
        logger = Mock()
        audio = await p.voice_synthesis.Synthesizer(logger).minimax_audio(
            self.provider, "hello", "happy", 3, trace=trace
        )
        self.assertIsNone(audio)
        self.assertIn("拒绝合成", trace["tts_error"])
        self.assertNotIn("private-payload", str(trace))
        logger.warning.assert_called_once()
        self.assertNotIn("private-payload", str(logger.warning.call_args))

    async def _setup_minimax_loopback(self, sample=None, *, status=0):
        from aiohttp import web

        requests = []

        async def tts(request):
            body = await request.json()
            requests.append(body)
            audio = (sample or body["text"].encode()).hex()
            return web.json_response({"base_resp": {"status_code": status}, "data": {"audio": audio}})

        app = web.Application()
        app.router.add_post("/speak", tts)
        runner = web.AppRunner(app)
        await runner.setup()
        self.addAsyncCleanup(runner.cleanup)
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        port = runner.addresses[0][1]
        self.provider.meta = lambda: NS(type="minimax_tts_api")
        self.provider.api_base = f"http://127.0.0.1:{port}/speak"
        self.provider.chosen_api_key = "local-test"
        self.provider.model_name = "speech-2.8-hd"
        self.provider.audio_setting = {"format": "wav"}
        self.provider.voice_setting = {"voice_id": "local"}
        self.enterContext(patch("astrbot.core.utils.astrbot_path.get_astrbot_temp_path", return_value=self.root))
        return requests

    @unittest.skipUnless(os.getenv("REAL_ASTRBOT"), "requires aiohttp and AstrBot")
    async def test_minimax_loopback_isolates_concurrent_files(self):
        self.config.update(minimax_emotion_judge_first=False)
        requests = await self._setup_minimax_loopback()
        # 即使在同一毫秒且旧的随机后缀相同，也不能复用尚在等待发送的文件。
        with (
            patch("time.time", return_value=1700000000.0),
            patch("random.randint", return_value=200),
        ):
            e = Event(reply="（笑）你好")
            await self.process(e)
            first = Path(e.result.chain[0].path)
            others = await asyncio.gather(*(
                self.g._synth.minimax_direct(self.provider, text, "happy", 3)
                for text in ("第二条", "第三条")
            ))
        self.assertEqual(requests[0]["voice_setting"]["emotion"], "happy")
        self.assertEqual(requests[0]["text"], "你好")
        paths = [first, *map(Path, others)]
        self.assertEqual(len(set(paths)), 3)
        for path, text in zip(paths, ("你好", "第二条", "第三条")):
            self.assertEqual(path.suffix, ".wav")
            self.assertEqual(path.read_bytes(), text.encode())
        self.provider.get_audio.assert_not_awaited()

    @unittest.skipUnless(os.getenv("REAL_ASTRBOT"), "requires aiohttp and AstrBot")
    async def test_minimax_partial_write_cleanup_and_fallback(self):
        await self._setup_minimax_loopback()
        create = tempfile.NamedTemporaryFile
        created = []

        @contextmanager
        def fail_after_first_byte(**kwargs):
            with create(**kwargs) as partial:
                created.append(Path(partial.name))
                partial.write(b"x")
                yield NS(name=partial.name, write=Mock(side_effect=OSError("disk full")))

        with patch.object(tempfile, "NamedTemporaryFile", fail_after_first_byte):
            path = await self.g._synth.synthesize(self.provider, "测试", 3, "happy", "关闭")
        self.assertEqual(len(created), 1)
        self.assertFalse(created[0].exists())
        self.provider.get_audio.assert_awaited_once_with("测试")
        self.assertEqual(Path(path).read_bytes(), b"fake audio")

    async def test_distinct_urls_and_numbers(self):
        e = Event()
        for text in ["价格1.5元", "价格15元", "看 https://a.cn", "看 https://b.cn"]:
            e.reply(text)
            await self.g.gate_tts(e)
            self.assertIsInstance(e.result.chain[0], Comp.Record)
        self.assertEqual(e.result.chain[1].text, "https://b.cn")
        e.reply("看 https://b.cn")
        await self.g.gate_tts(e)
        self.assertIsNone(e.result)
        self.assertEqual(self.provider.get_audio.await_count, 4)

    async def test_no_empty_messages(self):
        for tag in ["（笑）", "[sad]", "<#0.5#>", "(laughs)"]:
            e = Event(reply=tag)
            await self.process(e)
            self.assertEqual(e.result.chain, [])
        self.provider.get_audio.assert_not_awaited()

    def test_preserve_formatting(self):
        raw = "  a   b  \n    [happy](https://x.cn) `(laughs)`\n```\n[sad]\n```  "
        self.assertEqual(p.emotion_rules.strip_voice_tags(raw + "(sighs)"), raw)

    async def test_quote_and_history_stay_out_of_system(self):
        self.ctx.decision.yes_no.return_value = True
        e = Event("读一下")
        quoted = Comp.Reply(id="7", chain=[Comp.Plain(text="引用素材")])
        e.message_obj = NS(message=[quoted])
        req = await self.process(e)
        self.assertIn("引用素材", req.prompt)
        self.assertNotIn("引用素材", req.system_prompt)
        await self.g.inject_voice_context(Event("刚才的语音"), req)
        self.assertIn("好的", req.prompt)
        self.assertNotIn("好的", req.system_prompt.replace(self.g._settings().od_hint, ""))

    async def test_provider_before_translation(self):
        self.config.update(anchor_language="日语", anchor_provider="mock")
        self.ctx.get_using_tts_provider_async.return_value = None
        await self.process(Event())
        self.ctx.llm_generate.assert_not_awaited()

    async def test_translation_and_subtitles(self):
        self.config.update(anchor_language="日语", anchor_provider="mock", keep_text=True,
                           minimax_emotion_judge=True)
        self.ctx.llm_generate.return_value = NS(completion_text="はい")
        e = Event(reply="好的(laughs)")
        await self.process(e)
        self.provider.get_audio.assert_awaited_once_with("はい(laughs)")
        self.ctx.decision.choose.assert_not_awaited()
        self.assertEqual(e.result.chain[0].text, "好的")
        self.assertEqual(self.g.memory.recent(p._chat_key(e), 1, 60)[0].text, "はい(laughs)")

    async def test_chuckle_stays_local_during_translation(self):
        self.enable_judge(anchor_language="英语", anchor_provider="mock", keep_text=True)
        self.ctx.llm_generate.return_value = NS(completion_text="Did you believe that?")
        e = Event(reply="(chuckle)你真信了？")
        await self.process(e)
        self.ctx.llm_generate.assert_awaited_once()
        call = self.ctx.llm_generate.await_args.kwargs
        self.assertEqual(call["prompt"], "你真信了？")
        self.assertNotIn("[[T1]]", call["system_prompt"])
        spoken = "(chuckle)Did you believe that?"
        self.provider.get_audio.assert_awaited_once_with(spoken)
        self.assertEqual(e.result.chain[0].text, "你真信了？")
        self.assertEqual(self.g.memory.recent(p._chat_key(e), 1, 60)[0].text, spoken)

    async def test_edge_tags_do_not_change_inner_marker_order(self):
        self.config.update(anchor_language="英语", anchor_provider="mock")
        self.ctx.llm_generate.return_value = NS(completion_text="Hey[[T1]]you[[T2]]!")
        text = "(chuckle) <#0.2#> 嘿(laughs)你<#0.3#>啊 (sighs)<#1#>"
        spoken = await self.g._translate_line("mock", text, self.g._settings())
        call = self.ctx.llm_generate.await_args.kwargs
        self.assertEqual(call["prompt"], "嘿[[T1]]你[[T2]]啊")
        self.assertIn("[[T1]]", call["system_prompt"])
        self.assertEqual(spoken, "(chuckle) <#0.2#> Hey(laughs)you<#0.3#>! (sighs)<#1#>")

    async def test_invented_tags_rejected_even_with_local_prefix(self):
        self.config.update(anchor_language="英语", anchor_provider="mock")
        for line in ("[[T1]]Hey", "(chuckle)Hey", "Hey<#1#>", "[sad]Hey"):
            with self.subTest(line=line):
                self.ctx.llm_generate.return_value = NS(completion_text=line)
                with self.assertRaises(ValueError):
                    await self.g._translate_line("mock", "(chuckle)嘿", self.g._settings())

    async def test_wrong_markers_keep_original(self):
        self.config.update(anchor_language="英语", anchor_provider="mock")
        self.ctx.llm_generate.return_value = NS(completion_text="OK")
        e = Event(reply="好(laughs)的")
        await self.process(e)
        self.provider.get_audio.assert_not_awaited()
        self.assertEqual(e.result.chain[0].text, "好的")

    async def test_missing_and_empty_audio_retry(self):
        e = Event()
        self.audio.unlink()
        await self.process(e)
        self.audio.touch()
        await self.g.gate_tts(e)
        self.assertFalse(self.g.memory.dirty)
        self.assertEqual(e.result.chain[0].text, "好的")
        self.audio.write_bytes(b"audio")
        await self.g.gate_tts(e)
        self.assertIsInstance(e.result.chain[0], Comp.Record)

    def enable_judge(self, **options):
        self.provider.meta = lambda: NS(type="minimax_tts_api")
        self.provider.voice_setting = {"emotion": "happy", "voice_id": "test"}
        self.provider.lang_boost = "auto"
        self.config.update(minimax_emotion_judge=True, **options)
        self.ctx.decision.choose.return_value = NS(choice="auto", probability=0.99)
        self.g._synth.minimax_direct = AsyncMock(return_value=str(self.audio))

    async def test_upgrade_defaults_and_priority(self):
        self.enable_judge()
        for key in ("minimax_emotion_context", "minimax_emotion_judge_first",
                    "minimax_emotion_auto", "anchor_timeout"):
            self.config.pop(key)
        self.assertEqual(self.g._settings().anchor_timeout, 30)
        self.assertTrue(self.g._settings().emo_judge_first)
        self.config["minimax_emotion_judge_first"] = False
        await self.process(Event(reply="居然赢了"))
        self.assertEqual(self.g._synth.minimax_direct.await_args.args[2], "surprised")
        self.ctx.decision.choose.assert_not_awaited()
        await self.process(Event("私密消息", "好的"))
        args = self.ctx.decision.choose.await_args
        self.assertIn("auto", args.args[1])
        self.assertEqual(args.kwargs["state"], {"text": "好的"})
        self.config.update(minimax_emotion_judge_first=True, minimax_emotion_auto=["sad"])
        await self.process(Event(reply="[sad]居然赢了"))
        self.assertEqual(self.g._synth.minimax_direct.await_args.args[2], "sad")
        self.ctx.decision.choose.assert_awaited_once()

    async def test_judge_first_switch_respects_disabled_features(self):
        self.enable_judge(minimax_emotion_judge_first=True, minimax_emotion_context=True)
        self.config["minimax_emotion"] = False
        await self.process(Event(reply="好耶"))
        self.provider.get_audio.assert_awaited_once()
        self.config.update(minimax_emotion=True, trigger_probability=0)
        await self.process(Event())
        self.config.update(minimax_emotion_judge=False, trigger_probability=1)
        await self.process(Event(reply="好耶"))
        self.assertEqual(self.g._synth.minimax_direct.await_args.args[2], "happy")
        self.ctx.decision.choose.assert_not_awaited()

    async def test_only_emotion_judgment_depends_on_the_session_tts(self):
        self.enable_judge(trigger_probability=0, on_demand_verify_regex=True,
                          minimax_emotion_context=True, anchor_language="英语",
                          anchor_provider="translator")
        self.ctx.decision.yes_no.return_value = True
        self.ctx.llm_generate.return_value = NS(completion_text="Hello!")
        other = NS(meta=lambda: NS(type="other"), get_audio=AsyncMock(return_value=str(self.audio)))
        self.ctx.get_using_tts_provider_async.side_effect = [other, self.provider]
        for count in (1, 2):
            await self.process(Event("用语音回复我，今天过得怎么样？", "你好！"))
            self.assertEqual(self.ctx.decision.yes_no.await_count, count)
            self.assertEqual(self.ctx.llm_generate.await_count, count)
            self.assertEqual(self.ctx.decision.choose.await_count, count - 1)
        other.get_audio.assert_awaited_once_with("Hello!")
        self.provider.get_audio.assert_awaited_once_with("Hello!")
        self.assertEqual(self.ctx.decision.choose.await_args.kwargs["state"]["text"], "你好！")
        self.g._synth.minimax_direct.assert_not_awaited()

    async def test_context_prompt_only_with_user_text(self):
        self.enable_judge(minimax_emotion_context=True)
        e = Event("我又忘了你的生日")
        e.is_private_chat = lambda: True
        await self.g._judge_emotion(e, "我以为你会记得。", self.g._settings())
        call = self.ctx.decision.choose.await_args
        self.assertIn("不要仅凭感叹号", call.args[0])
        self.assertIn("期待落空", call.args[1]["sad"])
        self.assertNotIn(e.message_str, call.args[0])
        self.assertEqual(call.kwargs["state"]["user_message"], e.message_str)
        self.assertEqual(list(call.args[1]), list(p.emotion_rules.CRITERIA))
        for enabled, message in [(False, "保密"), (True, "  ")]:
            self.config["minimax_emotion_context"] = enabled
            e.message_str = message
            await self.g._judge_emotion(e, "好的", self.g._settings())
            fallback = self.ctx.decision.choose.await_args
            self.assertEqual(fallback.args, (p.emotion_rules.QUESTION, p.emotion_rules.CRITERIA))
            self.assertNotIn("user_message", fallback.kwargs["state"])

    async def test_legacy_agent_without_end_reason_uses_full_reply(self):
        e = await self.agent_event("final", ["先查查。", "找到了。"])
        self.assertTrue(e.get_extra(p._SEGMENTS_KEY))
        await self.g.remember_merged_segments(e, NS(messages=[]), NS(completion_text="找到了。"))
        await self.g.gate_tts(e)
        self.provider.get_audio.assert_awaited_once_with("先查查。找到了。")

    async def test_context_is_event_local(self):
        self.enable_judge(minimax_emotion_context=True, minimax_emotion_judge_first=True,
                          minimax_emotion_judge_provider="decision-test")
        events = [Event("刚才摔倒了", "居然赢了"), Event("哈" * 400, "居然赢了")]
        events[0].is_private_chat = lambda: True
        events[1].is_private_chat = lambda: False
        await asyncio.gather(*(self.process(e) for e in events))
        calls = self.ctx.decision.choose.await_args_list
        self.assertEqual(len(calls), 2)
        self.assertTrue(all(c.kwargs["provider_id"] == "decision-test" for c in calls))
        self.assertCountEqual([c.kwargs["state"] for c in calls], [
            {"text": "居然赢了", "scene": "私聊", "user_message": "刚才摔倒了"},
            {"text": "居然赢了", "scene": "群聊", "user_message": "哈" * 300},
        ])
        self.g._synth.minimax_direct.assert_not_awaited()

    @unittest.skipUnless(os.getenv("REAL_ASTRBOT"), "requires AstrBot decision and TTS adapters")
    async def test_sdk_auto_choice_and_minimax_body(self):
        from astrbot.core.provider.decision import DecisionService
        from astrbot.core.provider.entities import DecisionChoiceAnswer
        from astrbot.core.provider.sources.minimax_tts_api_source import ProviderMiniMaxTTSAPI

        self.enable_judge(minimax_emotion_context=True)
        self.ctx.decision = DecisionService(NS())

        async def ask(questions, state, **kwargs):
            criteria = questions["answer"].criteria
            selected, = [k for k, v in criteria.items() if "auto" in v]
            probabilities = {k: float(k == selected) for k in criteria}
            return {"answer": DecisionChoiceAnswer(selected, 1.0, probabilities, 1.0)}

        self.ctx.decision.ask = ask
        provider = ProviderMiniMaxTTSAPI({
            "id": "test", "type": "minimax_tts_api", "model": "speech-2.8-hd",
            "minimax-voice-emotion": "sad",
        }, {})
        self.ctx.get_using_tts_provider_async.return_value = provider
        bodies = []

        async def capture(instance, text):
            bodies.append(json.loads(instance._build_tts_stream_body(text)))
            return str(self.audio)

        with patch.object(ProviderMiniMaxTTSAPI, "get_audio", capture):
            await self.g.gate_tts(Event())
            self.config.update(anchor_language="英语", anchor_provider="mock")
            self.ctx.llm_generate.return_value = NS(completion_text="All done!")
            await self.g.gate_tts(Event(reply="搞定了"))
            self.config["anchor_language"] = "关闭"
            self.config["minimax_emotion_judge"] = False
            await self.g.gate_tts(Event())
        self.assertNotIn("emotion", bodies[0]["voice_setting"])
        self.assertNotIn("emotion", bodies[1]["voice_setting"])
        self.assertEqual(bodies[1]["language_boost"], "English")
        self.assertEqual(bodies[1]["text"], "All done!")
        self.assertEqual(bodies[2]["voice_setting"]["emotion"], "sad")
        self.assertEqual(bodies[2]["language_boost"], bodies[0]["language_boost"])
        self.g._synth.minimax_direct.assert_not_awaited()

    async def test_concurrent_synthesis_keeps_provider_settings_local(self):
        class Provider:
            lang_boost = "auto"
            voice_setting = {"voice_id": "demo", "emotion": "sad"}

            def meta(self):
                return NS(type="minimax_tts_api")

            async def get_audio(self, text):
                await asyncio.sleep(0)
                return self.lang_boost, self.voice_setting.get("emotion")

        provider = Provider()
        synth = self.g._synth
        synth.minimax_direct = AsyncMock(return_value=None)
        results = await asyncio.gather(
            synth.synthesize(provider, "こんにちは", 3, "auto", "日语"),
            synth.synthesize(provider, "Hello", 3, "happy", "英语"),
            synth.synthesize(provider, "你好", 3, "", "关闭"),
        )
        self.assertEqual(results, [("Japanese", None), ("English", "sad"), ("auto", "sad")])
        synth.minimax_direct.assert_awaited_once()
        self.assertEqual(provider.voice_setting, {"voice_id": "demo", "emotion": "sad"})
        self.assertEqual(provider.lang_boost, "auto")

    async def test_auto_per_request_and_error_fallback(self):
        self.enable_judge()
        seen = []
        audio = str(self.audio)

        class Provider:
            voice_setting = {"emotion": "angry", "voice_id": "test"}
            lang_boost = "auto"
            def meta(self):
                return NS(type="minimax_tts_api")

            async def get_audio(self, text):
                seen.append((dict(self.voice_setting), self.lang_boost))
                return audio

        provider = Provider()
        self.ctx.get_using_tts_provider_async.return_value = provider
        self.config.update(anchor_language="英语", anchor_provider="translator")
        self.ctx.llm_generate.return_value = NS(completion_text="Okay.")
        self.ctx.decision.choose.side_effect = [
            NS(choice="AUTO"), asyncio.TimeoutError(), NS(choice="invalid"), NS(choice="neutral")
        ]
        for _ in range(4):
            await self.process(Event())
        self.assertEqual(seen[0], ({"voice_id": "test"}, "English"))
        self.assertEqual(seen[1:], [(provider.voice_setting, "English")] * 3)
        self.assertEqual(provider.voice_setting["emotion"], "angry")
        self.assertEqual(provider.lang_boost, "auto")
        self.g._synth.minimax_direct.assert_not_awaited()

    async def test_disgust_fallback_is_explicit_auto(self):
        self.enable_judge()
        cfg = self.g._settings()
        for prob, expected in [(0.0, "auto"), (0.799, "auto"), (0.8, "disgusted"),
                               (0.99, "disgusted")]:
            with self.subTest(prob=prob):
                self.ctx.decision.choose.return_value = NS(
                    choice="disgusted", probability=prob, confidence=1 - prob
                )
                self.assertEqual(await self.g._judge_emotion(Event(), "什么味道？", cfg), expected)
        self.ctx.decision.choose.return_value = NS(choice="angry", probability=0.45)
        self.assertEqual(await self.g._judge_emotion(Event(), "请停下", cfg), "angry")

    async def test_auto_overrides_and_disgust_threshold(self):
        self.enable_judge(minimax_emotion_auto=[" CALM "], minimax_emotion_judge_first=False)
        self.ctx.decision.choose.return_value = NS(choice="disgusted", probability=0.5)
        await self.process(Event(reply="晚安"))
        self.ctx.decision.choose.assert_not_awaited()
        await self.process(Event())
        self.g._synth.minimax_direct.assert_not_awaited()
        self.assertEqual(self.provider.get_audio.await_count, 2)
        self.ctx.decision.choose.return_value = NS(choice="disgusted", probability=0.8)
        await self.process(Event())
        self.assertEqual(self.g._synth.minimax_direct.await_args.args[2], "disgusted")

    async def test_parallel_judge_and_translation(self):
        self.enable_judge(anchor_language="英语", anchor_provider="translator",
                          anchor_timeout=0, minimax_emotion_context=True)
        translating, deciding = asyncio.Event(), asyncio.Event()

        async def translate(**kwargs):
            translating.set()
            await deciding.wait()
            return NS(completion_text="Who is there?")

        async def choose(*args, **kwargs):
            deciding.set()
            await translating.wait()
            return NS(choice="fearful")

        self.ctx.llm_generate.side_effect = translate
        self.ctx.decision.choose.side_effect = choose
        await asyncio.wait_for(self.process(Event("门响了", "是谁呀")), 1)
        self.assertEqual(self.ctx.decision.choose.await_args.kwargs["state"],
                         {"text": "是谁呀", "user_message": "门响了"})
        self.assertEqual(self.ctx.llm_generate.await_args.kwargs["contexts"], [])
        self.assertEqual(self.ctx.llm_generate.await_args.kwargs["prompt"], "是谁呀")
        self.assertEqual(self.g._synth.minimax_direct.await_args.args[1:3], ("Who is there?", "fearful"))

    async def test_translation_timeout_cancels_judge_and_allows_retry(self):
        self.enable_judge(anchor_language="英语", anchor_timeout=0.05)
        self.ctx.get_current_chat_provider_id = AsyncMock(return_value="vertex-test")
        stopped = asyncio.Event()

        async def block(*args, **kwargs):
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()

        self.ctx.decision.choose.side_effect = block

        async def slow(**kwargs):
            await asyncio.Event().wait()

        self.ctx.llm_generate.side_effect = slow
        e = Event("用户上文", "原文内容")
        with patch.object(p, "logger") as log:
            await self.process(e)
        self.assertTrue(stopped.is_set())
        self.assertEqual(e.result.chain[0].text, "原文内容")
        self.provider.get_audio.assert_not_awaited()
        warnings = str(log.warning.call_args_list)
        for word in ("翻译", "vertex-test", "TimeoutError", "0.05s"):
            self.assertIn(word, warnings)
        self.assertNotIn("原文内容", warnings)
        self.assertNotIn("用户上文", warnings)
        self.ctx.llm_generate.side_effect = self.ctx.decision.choose.side_effect = None
        self.ctx.llm_generate.return_value = NS(completion_text="Okay.")
        await self.g.gate_tts(e)
        self.assertIsInstance(e.result.chain[0], Comp.Record)

    async def test_external_cancellation_drains_both_tasks(self):
        self.enable_judge(anchor_language="英语", anchor_provider="mock")
        entered = [asyncio.Event(), asyncio.Event()]
        exited = set()

        async def block(*args, **kwargs):
            index = int("prompt" in kwargs)
            entered[index].set()
            try:
                await asyncio.Event().wait()
            finally:
                exited.add(index)

        self.ctx.llm_generate.side_effect = self.ctx.decision.choose.side_effect = block
        task = asyncio.create_task(self.g.gate_tts(Event()))
        await asyncio.wait_for(asyncio.gather(*(e.wait() for e in entered)), 1)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertEqual(exited, {0, 1})
        self.provider.get_audio.assert_not_awaited()

    async def test_shared_timeout(self):
        self.config.update(tts_timeout=0.15, minimax_emotion_judge=False)
        self.provider.meta = lambda: NS(type="minimax_tts_api")

        async def slow(*args):
            await asyncio.sleep(0.1)

        self.g._synth.minimax_direct = AsyncMock(side_effect=slow)

        async def fallback(text):
            await slow()
            return str(self.audio)

        self.provider.get_audio.side_effect = fallback
        e = Event(reply="开心")
        await self.process(e)
        self.provider.get_audio.assert_awaited_once()
        self.assertEqual(e.result.chain[0].text, "开心")
        self.config.update(tts_timeout=0)
        await self.g.gate_tts(e)
        self.assertIsInstance(e.result.chain[0], Comp.Record)

    async def test_repeated_initialize_and_shutdown_waits_for_panel_save(self):
        await self.g.initialize()
        maintenance = self.g._maintenance
        await self.g.initialize()
        self.assertIs(self.g._maintenance, maintenance)
        finish = asyncio.Event()
        saving = asyncio.create_task(finish.wait())
        self.g._remove_view = Mock(return_value=saving)
        shutdown = asyncio.create_task(self.g.terminate())
        try:
            await asyncio.sleep(0)
            self.assertIsNone(self.g._remove_view)
            self.assertFalse(shutdown.done())
        finally:
            finish.set()
            await shutdown
        self.assertTrue(maintenance.done())

    async def test_expiry_and_disk_cleanup(self):
        mem = self.g.memory
        old = time.time() - 8 * 86400
        mem.bind(mem.add("a", "旧", ts=old), "1")
        mem.add("b", "新")
        mem.save()
        self.assertEqual(mem.find("a", msg_id="1").kind, "none")
        self.assertEqual(mem.find("a", ts=old).kind, "none")
        self.assertEqual(mem.recent("a", 1, float("inf")), [])
        await self.g.initialize()
        await asyncio.sleep(0)
        self.assertTrue(mem.dirty)
        await self.g.terminate()
        self.assertEqual(list(json.loads(mem.path.read_bytes())["chats"]), ["b"])

    async def test_reload_waits_for_write(self):
        mem = self.g.memory
        mem.add("chat", "old")
        started, release = threading.Event(), threading.Event()
        write = p.VoiceMemory.write

        def blocked(path, snapshot):
            started.set()
            if not release.wait(4):
                raise TimeoutError
            write(path, snapshot)

        with patch.object(p.VoiceMemory, "write", blocked), patch.object(p, "_SAVE_DELAY", 0):
            self.g._schedule_save(self.g._settings())
            try:
                self.assertTrue(await asyncio.to_thread(started.wait, 2))
                mem.add("chat", "new")
                shutdown = asyncio.create_task(self.g.terminate())
                await asyncio.sleep(0.02)
                self.assertFalse(shutdown.done())
            finally:
                release.set()
            await shutdown
        loaded = p.VoiceMemory(mem.path)
        self.assertEqual(loaded.load(), 2)
        self.assertEqual([r.text for r in loaded.recent("chat", 2, 60)], ["old", "new"])
        self.assertFalse(list(self.root.glob("*.tmp")))

    async def test_failed_save_preserves_previous_file(self):
        mem = self.g.memory
        mem.add("a", "旧记录")
        mem.save()
        mem.add("a", "新记录")
        with patch("os.replace", side_effect=OSError("busy")):
            with self.assertRaises(OSError):
                mem.save()
        self.assertTrue(mem.dirty)
        self.assertFalse(list(self.root.glob("*.tmp")))
        self.assertEqual(p.VoiceMemory(mem.path).load(), 1)

    async def test_refusal_and_discussion_never_force(self):
        self.config.update(on_demand_verify_regex=True)
        self.ctx.decision.yes_no.return_value = True
        for text in ["我现在不方便听语音，发文字给我", "我不是让你发语音",
                     "这条消息不要转成语音", "打字就行", "别发语音"]:
            await self.process(Event(text))
        self.ctx.decision.yes_no.assert_not_awaited()
        self.provider.get_audio.assert_not_awaited()
        self.config.update(trigger_probability=0)
        self.ctx.decision.yes_no.return_value = False
        for text in ["发语音会扣多少额度？", "你的语音回复速度怎么变慢了？",
                     "上次你发条语音就卡住了", "用语音回复的功能怎么关闭？"]:
            with self.subTest(text=text):
                e = Event(text)
                self.ctx.decision.yes_no.reset_mock()
                await self.process(e)
                await self.process(e)
                self.ctx.decision.yes_no.assert_awaited_once()
                self.assertFalse(self.g._on_demand_flag(e))
        self.provider.get_audio.assert_not_awaited()

    async def test_explicit_text_only_overrides_probability_and_quoted_refusal_is_material(self):
        self.config.update(trigger_probability=1, on_demand_verify_regex=True)
        self.ctx.decision.yes_no.return_value = True
        for message in ("今天只回文字", "现在不能听语音", "别出声，发文字给我"):
            await self.process(Event(message))
        self.ctx.decision.yes_no.assert_not_awaited()
        self.provider.get_audio.assert_not_awaited()
        self.config.update(trigger_probability=0)
        await self.process(Event("把「别发语音」读出来", "别发语音"))
        self.ctx.decision.yes_no.assert_awaited_once()
        self.provider.get_audio.assert_awaited_once_with("别发语音")

    async def test_ambiguous_timeout_and_irrelevant_soft_cues(self):
        self.config.update(trigger_probability=0, on_demand_verify_regex=True)
        self.ctx.decision.yes_no.side_effect = asyncio.TimeoutError
        for text in ("怀念过去", "I already did it"):
            await self.process(Event(text))
        self.ctx.decision.yes_no.assert_not_awaited()
        for text in ("我给你发条语音", "你怎么又发语音了", "TTS 太贵了", "再说一遍"):
            await self.process(Event(text))
        self.assertEqual(self.ctx.decision.yes_no.await_count, 4)
        self.provider.get_audio.assert_not_awaited()
        await self.process(Event("能不能用语音说一遍", "好的"))
        self.provider.get_audio.assert_awaited_once_with("好的")

    async def test_verified_requests_and_limits(self):
        self.config.update(on_demand_verify_regex=True, trigger_probability=0)
        self.ctx.decision.yes_no.return_value = True
        for text in ["别用文字回复，请发条语音", "用语音告诉我今天吃什么",
                     "发条语音，朗读这句「别发语音」", "发条语音" + "小" * 500]:
            self.ctx.decision.yes_no.reset_mock()
            e = Event(text)
            await self.process(e)
            self.ctx.decision.yes_no.assert_awaited_once()
            state = self.ctx.decision.yes_no.await_args.kwargs["state"]
            self.assertEqual(list(state), ["user_message"])
            self.assertLessEqual(len(state["user_message"]), 300)
            self.assertTrue(self.g._on_demand_flag(e))
        self.assertEqual(self.provider.get_audio.await_count, 4)

    async def test_concurrent_verification_shares_result(self):
        self.config.update(on_demand_verify_regex=True)
        e = Event("发条语音")
        self.ctx.decision.yes_no.return_value = True
        reqs = [NS(prompt=e.message_str, system_prompt="") for _ in range(3)]
        await asyncio.gather(*(self.g.detect_on_demand(e, r) for r in reqs))
        self.ctx.decision.yes_no.assert_awaited_once()
        self.assertTrue(all("【本轮语音模式】" in r.system_prompt for r in reqs))

    async def test_default_verification_and_minimax_judgment(self):
        self.config.update(trigger_probability=0)
        self.provider.meta = lambda: NS(type="minimax_tts_api")
        self.g._synth.minimax_direct = AsyncMock(return_value=str(self.audio))
        self.ctx.decision.choose.return_value = NS(choice="sad", probability=.9)
        await self.process(Event("发条语音", "我不开心"))
        self.ctx.decision.yes_no.assert_awaited_once()
        self.ctx.decision.choose.assert_not_awaited()
        self.g._synth.minimax_direct.assert_not_awaited()
        self.ctx.decision.yes_no.reset_mock()
        self.ctx.decision.yes_no.return_value = True
        await self.process(self.group_event("乱，出个声看看"))
        self.ctx.decision.yes_no.assert_awaited_once()
        self.ctx.decision.choose.assert_awaited_once()
        self.assertEqual(self.g._synth.minimax_direct.await_args.args[2], "sad")

    async def test_explicit_local_rules_and_privacy(self):
        self.config.update(trigger_probability=0, on_demand_verify_regex=False)
        for text in ["发语音会扣多少额度？", "上次你发条语音就卡住了", "用语音回复的功能怎么关闭？"]:
            await self.process(Event(text))
        self.provider.get_audio.assert_not_awaited()
        await self.process(Event("发条语音，介绍一下这个功能"))
        self.provider.get_audio.assert_awaited_once()
        self.ctx.decision.yes_no.assert_not_awaited()
        self.config.update(minimax_emotion_context="false", on_demand_verify_regex="false")
        self.assertFalse(self.g._settings().emo_context)
        self.assertFalse(self.g._settings().od_verify_regex)

    async def test_invalid_intent_answer_keeps_local_decision(self):
        for answer, fallback in ((None, True), ("false", False), (False, True)):
            self.ctx.decision.yes_no.return_value = answer
            result = await self.g._ask_intent("发条语音", self.g._settings(), fallback)
            self.assertEqual(result, answer if type(answer) is bool else fallback)

    async def test_verification_timeout_and_no_decision(self):
        self.config.update(on_demand_verify_regex=True, trigger_probability=0)
        self.ctx.decision.yes_no.side_effect = asyncio.TimeoutError
        req = NS(prompt="", system_prompt="")
        e = Event("发条语音")
        await self.g.detect_on_demand(e, req)
        await self.g.detect_on_demand(e, req)
        self.ctx.decision.yes_no.assert_awaited_once()
        self.assertTrue(self.g._on_demand_flag(e))
        for text in ["发语音会扣多少额度？", "你的语音回复速度怎么变慢了？"]:
            await self.process(Event(text))
        self.provider.get_audio.assert_not_awaited()
        self.config.update(on_demand_use_decision=False)
        self.ctx.decision.yes_no.reset_mock()
        await self.process(Event("发条语音"))
        self.ctx.decision.yes_no.assert_not_awaited()
        self.provider.get_audio.assert_awaited_once()
        self.config["on_demand_use_decision"] = True
        self.ctx.decision = None
        await self.process(Event("请用语音回复"))
        self.assertEqual(self.provider.get_audio.await_count, 2)

    async def test_emotion_keywords_no_longer_override_judge(self):
        self.enable_judge()
        for text in ["我一点也不开心。", "我没生气。", "别担心，我在。", "（哼）我才没有等你呢。"]:
            self.ctx.decision.choose.reset_mock()
            await self.process(Event(reply=text))
            self.ctx.decision.choose.assert_awaited_once()
        self.g._synth.minimax_direct.assert_not_awaited()
        await self.process(Event(reply="[sad]我没事"))
        self.assertEqual(self.g._synth.minimax_direct.await_args.args[2], "sad")
        self.ctx.decision.choose.reset_mock()
        self.config.update(trigger_probability=0)
        await self.process(Event(reply="我没生气"))
        await self.process(Event("别发语音", "我没生气"))
        self.ctx.decision.choose.assert_not_awaited()

    def test_markdown_keeps_meaning_and_links(self):
        cfg = self.g._settings()
        for raw in ["C# 比 C++ 好学吗？", "1~2 小时，约 2~3 个人", "5 > 3，2*3=6",
                    "Python >= 3.10", "2*3*4", "你好<#0.5#>呀"]:
            self.assertEqual(p._prepare(raw, cfg)[0], raw)
        self.assertEqual(p._prepare("## 这是**重点**，~~删去~~", cfg)[0], "这是重点，删去")
        self.assertEqual(p._prepare("**今天**和**明天**都行", cfg)[0], "今天和明天都行")
        self.assertEqual(p._prepare("2**3**4", cfg)[0], "2**3**4")
        self.config["cleanup_markdown"] = False
        self.assertEqual(p._prepare("**今天**很开心", self.g._settings())[0], "**今天**很开心")
        text = "看 [页面](https://site.com/Page_(v1)) 和 https://site.com/测试?x=1。"
        spoken, links, *_ = p._prepare(text, cfg)
        self.assertEqual(links, ["https://site.com/Page_(v1)", "https://site.com/测试?x=1"])
        self.assertNotIn("https", spoken)
        self.assertNotIn(")", spoken)
        self.assertEqual(p._prepare("看 (https://site.com/Foo_(bar))。", cfg)[1],
                         ["https://site.com/Foo_(bar)"])

    async def test_code_and_control_tags(self):
        for raw in ["~~~python\nprint(1)\n~~~", "看这里\n```py\nprint(3)", "用 `[sad]` 控制"]:
            e = Event(reply=raw)
            await self.process(e)
            self.assertEqual(e.result.chain[0].text, raw)
        self.provider.get_audio.assert_not_awaited()
        self.config.update(max_chars=2)
        for text in ["好呀", "[sad]好呀", "(laughs) 好呀"]:
            await self.process(Event(reply=text))
        self.assertEqual(self.provider.get_audio.await_count, 3)

    async def test_memory_skip_missing_identity_and_wrong_sender(self):
        e = Event()
        e.get_sender_id = lambda: ""
        await self.process(e)
        self.assertFalse(self.g.memory.dirty)
        e.get_sender_id = lambda: "42"
        e.is_private_chat = lambda: False
        self.assertEqual(p._chat_key(e), "")
        e.get_group_id = lambda: "7"
        e.get_self_id = lambda: "1"
        e.message_obj = NS(message=[Comp.Reply(id="17", sender_id="2")])
        rec = self.g.memory.add(p._chat_key(e), "本群记录")
        self.g.memory.bind(rec, "17")
        self.assertIsNone(await self.g._quote_note(e, NS(), p._chat_key(e), self.g._settings()))

    def quoted_event(self, group, sender, ts, message_id="17"):
        e = Event()
        e.get_platform_name = lambda: "aiocqhttp"
        e.get_group_id = lambda: group
        e.get_sender_id = lambda: sender
        e.get_self_id = lambda: "1"
        e.message_obj = NS(message=[Comp.Reply(id=message_id, sender_id="1")])
        e.bot = NS(call_action=AsyncMock(return_value={
            "sender": {"user_id": 1}, "time": ts, "message": [{"type": "record"}],
        }))
        return e

    async def test_onebot_quote_binds_once_and_is_scoped_to_chat(self):
        self.config.update(recent_mode="off", quote_note_template="引用={text}")
        ts = int(time.time()) - 5
        first = self.quoted_event("7", "42", ts)
        record = self.g.memory.add(p._chat_key(first), "本群语音", ts=ts)
        req = NS(prompt="")
        await self.g.inject_voice_context(first, req)
        first.bot.call_action.assert_awaited_once_with("get_msg", message_id=17)
        self.assertEqual(record.msg_id, "17")
        self.assertEqual(req.prompt, "引用=本群语音")

        # 同群另一人引用同一条消息，按已绑定的 ID 直接命中。
        same_group = self.quoted_event("7", "43", ts + 300)
        req = NS(prompt="")
        await self.g.inject_voice_context(same_group, req)
        same_group.bot.call_action.assert_not_awaited()
        self.assertEqual(req.prompt, "引用=本群语音")
        for group, expected in (("8", "引用=另一个群"), ("", p._NOTE_QUOTE_UNKNOWN)):
            with self.subTest(group=group):
                other = self.quoted_event(group, "42", ts)
                if group:
                    self.g.memory.add(p._chat_key(other), "另一个群", ts=ts)
                req = NS(prompt="")
                await self.g.inject_voice_context(other, req)
                self.assertEqual(req.prompt, expected)
                other.bot.call_action.assert_awaited_once()

    async def test_onebot_ambiguous_quote_never_binds_a_guess(self):
        self.config.update(recent_mode="off", quote_note_template="精确={text}")
        ts = int(time.time()) - 5
        event = self.quoted_event("7", "42", ts)
        chat = p._chat_key(event)
        a = self.g.memory.add(chat, "候选甲", ts=ts - 1)
        b = self.g.memory.add(chat, "候选乙", ts=ts + 1)
        self.g.memory.add(p._chat_key(self.quoted_event("8", "42", ts)), "其他群", ts=ts)
        req = NS(prompt="")
        await self.g.inject_voice_context(event, req)
        self.assertIn("候选甲", req.prompt)
        self.assertIn("候选乙", req.prompt)
        self.assertNotIn("其他群", req.prompt)
        self.assertNotIn("精确=", req.prompt)
        self.assertEqual((a.msg_id, b.msg_id), ("", ""))

    async def test_memory_mixed_send_and_cleanup(self):
        self.config.update(keep_text=True)
        for success in (False, True):
            e = Event(reply="发给你")
            send = AsyncMock(side_effect=None if success else OSError("failed"))
            e.send = send
            await self.g.gate_tts(e)
            record = e.result.chain[-1]
            if success:
                await e.send(NS(chain=[record]))
            else:
                with self.assertRaises(OSError):
                    await e.send(NS(chain=[record]))
            self.assertIs(e.send, send)
            send.side_effect = None
            await e.send(NS(chain=[e.result.chain[0]]))
            await self.g.remember_sent_voice(e)
            self.assertEqual(len(self.g.memory.recent(p._chat_key(e), 5, 60)), int(success))

    @unittest.skipUnless(os.getenv("REAL_ASTRBOT"), "requires AstrBot RespondStage")
    async def test_actual_respond_stage_mixed_partial_failure(self):
        from astrbot.core.pipeline.respond import stage
        r = object.__new__(stage.RespondStage)
        r.platform_settings = {}
        r.is_seg_reply_required = lambda event: False
        for late, success in ((False, False), (True, False), (True, True), (False, True)):
            self.config.update(keep_text=not late)
            e = Event(reply="明天十点见")
            e.get_sender_id = lambda: f"test-{late}-{success}"
            e.get_sender_name = lambda: "test"
            e._outline_chain = lambda chain: "test"
            sent = []
            async def send(chain):
                if any(isinstance(c, Comp.Record) for c in chain.chain):
                    if not success:
                        raise OSError("voice rejected")
                    sent.append("voice")
                else:
                    sent.append("caption")
            async def hook(event, typ):
                await self.g.remember_sent_voice(event)
                return False
            e.send = send
            await self.g.gate_tts(e)
            if late:
                # 框架或后续插件可以在装饰钩子之后再加入文字。
                self.assertEqual(len(e.result.chain), 1)
                e.result.chain.insert(0, Comp.Plain(text="后加的文字"))
            with patch.object(stage, "call_event_hook", new=hook), patch.object(stage, "logger", Mock()):
                await r.process(e)
            self.assertIn("caption", sent)
            self.assertEqual("voice" in sent, success)
            self.assertIs(e.send, send)
            self.assertEqual(len(self.g.memory.recent(p._chat_key(e), 5, 60)), int(success))

    async def test_translation_failure_logs_only_reason(self):
        self.config.update(anchor_language="英语", anchor_provider="mock")
        self.ctx.llm_generate.side_effect = Exception("The model output violates Gemini platform policy. PRIVATE")
        with patch.object(p, "logger") as log:
            await self.process(Event(reply="PRIVATE"))
        self.assertIn("provider_filtered", str(log.warning.call_args_list))
        self.assertNotIn("PRIVATE", str(log.warning.call_args_list))
        self.assertEqual(p.diagnostics.translation_reason(Exception("SECRET")), "provider_error")
        self.provider.get_audio.assert_not_awaited()

    def test_memory_isolation_and_match(self):
        mem = self.g.memory
        now = time.time()
        first = mem.add("a", "A", ts=now - 2)
        mem.add("a", "B", ts=now)
        self.assertEqual(mem.find("a", ts=now - 1).kind, "ambiguous")
        mem.bind(first, "100")
        self.assertEqual(mem.find("a", msg_id="100").record.text, "A")
        self.assertEqual(mem.find("b", msg_id="100").kind, "none")
