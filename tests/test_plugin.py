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
        await self.g.gate_tts(event)
        if event.result:
            await event.send(event.result)
        await self.g.remember_sent_voice(event)
        return req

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
        await self.process(Event("静默来一首"))
        await self.process(Event("来一首"))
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

    async def test_minimax_language_is_local(self):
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

    async def _setup_minimax_loopback(self):
        from aiohttp import web

        requests = []

        async def tts(request):
            body = await request.json()
            requests.append(body)
            audio = body["text"].encode().hex()
            return web.json_response({"base_resp": {"status_code": 0}, "data": {"audio": audio}})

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
        self.config.update(tts_timeout=0.15)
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

    async def test_default_local_rules_and_privacy(self):
        self.config.update(trigger_probability=0)
        for text in ["发语音会扣多少额度？", "上次你发条语音就卡住了", "用语音回复的功能怎么关闭？"]:
            await self.process(Event(text))
        self.provider.get_audio.assert_not_awaited()
        await self.process(Event("发条语音，介绍一下这个功能"))
        self.provider.get_audio.assert_awaited_once()
        self.ctx.decision.yes_no.assert_not_awaited()
        self.config.update(minimax_emotion_context="false", on_demand_verify_regex="false")
        self.assertFalse(self.g._settings().emo_context)
        self.assertFalse(self.g._settings().od_verify_regex)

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
