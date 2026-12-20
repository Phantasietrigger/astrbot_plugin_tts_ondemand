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
from contextlib import nullcontext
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
        api.event.filter = NS(on_llm_request=hook, on_decorating_result=hook, after_message_sent=hook)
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
        await self.g.remember_sent_voice(event)
        return req

    async def test_memory_requires_matching_send_hook(self):
        e = Event()
        await self.g.gate_tts(e)
        self.assertFalse(self.g.memory.dirty)
        e.reply("已替换")
        await self.g.remember_sent_voice(e)
        self.assertFalse(self.g.memory.dirty)
        await self.g.gate_tts(e)
        await self.g.remember_sent_voice(e)
        await self.g.remember_sent_voice(e)
        self.assertEqual(len(self.g.memory.recent(p._chat_key(e), 5, 60)), 1)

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

    async def test_minimax_language_is_local(self):
        self.provider.meta = lambda: NS(type="minimax_tts_api")
        self.provider.lang_boost = "auto"
        self.config.update(anchor_language="英语", anchor_provider="mock")
        self.ctx.llm_generate.return_value = NS(completion_text="Hello!")
        self.g._minimax_direct = AsyncMock(return_value=str(self.audio))
        await self.process(Event(reply="（笑）你好"))
        provider, text, emotion, timeout = self.g._minimax_direct.await_args.args
        self.assertEqual((provider.lang_boost, text, emotion, timeout), ("English", "Hello!", "happy", 30))
        self.assertEqual(self.provider.lang_boost, "auto")
        self.provider.get_audio.assert_not_awaited()

    @unittest.skipUnless(os.getenv("REAL_ASTRBOT"), "requires aiohttp and AstrBot")
    async def test_minimax_loopback(self):
        from aiohttp import web

        requests = []

        async def tts(request):
            requests.append(await request.json())
            return web.json_response({"base_resp": {"status_code": 0}, "data": {"audio": "010203"}})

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
        with patch("astrbot.core.utils.astrbot_path.get_astrbot_temp_path", return_value=self.root):
            e = Event(reply="（笑）你好")
            await self.process(e)
        self.assertEqual(requests[0]["voice_setting"]["emotion"], "happy")
        self.assertEqual(requests[0]["text"], "你好")
        self.assertEqual(Path(e.result.chain[0].path).read_bytes(), b"\x01\x02\x03")
        self.provider.get_audio.assert_not_awaited()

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
        self.assertEqual(p._strip_voice_tags(raw + "(sighs)"), raw)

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
        self.ctx.llm_generate.return_value = NS(completion_text="はい[[T1]]")
        e = Event(reply="好的(laughs)")
        await self.process(e)
        self.provider.get_audio.assert_awaited_once_with("はい(laughs)")
        self.ctx.decision.choose.assert_not_awaited()
        self.assertEqual(e.result.chain[0].text, "好的")
        self.assertEqual(self.g.memory.recent(p._chat_key(e), 1, 60)[0].text, "はい(laughs)")

    async def test_wrong_markers_keep_original(self):
        self.config.update(anchor_language="英语", anchor_provider="mock")
        self.ctx.llm_generate.return_value = NS(completion_text="OK")
        e = Event(reply="好的(laughs)")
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

    async def test_shared_timeout(self):
        self.config.update(tts_timeout=0.15)
        self.provider.meta = lambda: NS(type="minimax_tts_api")

        async def slow(*args):
            await asyncio.sleep(0.1)

        self.g._minimax_direct = AsyncMock(side_effect=slow)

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

    def test_memory_isolation_and_match(self):
        mem = self.g.memory
        now = time.time()
        first = mem.add("a", "A", ts=now - 2)
        mem.add("a", "B", ts=now)
        self.assertEqual(mem.find("a", ts=now - 1).kind, "ambiguous")
        mem.bind(first, "100")
        self.assertEqual(mem.find("a", msg_id="100").record.text, "A")
        self.assertEqual(mem.find("b", msg_id="100").kind, "none")
