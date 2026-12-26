"""Adapted from YukiKaguraA PR #1. Offline regression tests with AstrBot's Agent presenter and an in-memory TTS spy."""

import asyncio
import importlib
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import pytest

pytest.importorskip("astrbot.core.agent_output", reason="Requires the AstrBot 4.30 Agent presenter")
import astrbot.api.message_components as C
from astrbot.core.agent.events import (
    MessageCompleted,
    ToolStarted,
    ToolFinished,
    TurnFinished,
    TurnResult,
)
from astrbot.core.agent.message import Message, TextPart, ToolCall
from astrbot.core.agent.output import PlainOutput
from astrbot.core.agent.runtime import TurnStatus
from astrbot.core.agent_output import present_turn
from astrbot.core.message.message_event_result import (
    MessageEventResult,
    ResultContentType,
)

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT.parent))
try:
    voice = importlib.import_module(ROOT.name + ".main")
finally:
    sys.path.pop(0)
assert Path(voice.__file__).resolve() == ROOT / "main.py"

A = "我先查查"
B = "找到结果"
PARTS = [A, A, B]
OPTION = "agent_speech_mode"


def agent_context(parts):
    messages = [Message(role="user", content="test")]
    for i, text in enumerate(parts):
        tool = i < len(parts) - 1
        call = ToolCall(
            id=str(i), function=ToolCall.FunctionBody(name="search", arguments="{}")
        )
        messages.append(
            Message(
                role="assistant",
                content=[TextPart(text=text)],
                tool_calls=[call] if tool else None,
            )
        )
        if tool:
            messages.append(Message(role="tool", content="test", tool_call_id=str(i)))
    return NS(messages=messages, run_end_reason="completed")


@pytest.fixture
def speech(tmp_path, monkeypatch):
    monkeypatch.setattr(voice, "_resolve_data_dir", lambda: tmp_path)
    config = {
        "provider_tts_settings": {"enable": True},
        "provider_settings": {
            "buffer_intermediate_messages": True,
            "streaming_response": False,
        }
    }
    gate = voice.TTSLengthGate(
        NS(get_config=lambda umo: config),
        {
            OPTION: "dedupe",
            "max_chars": 75,
            "min_chars": 5,
            "trigger_probability": 0.2,
            "on_demand_max_chars": 200,
            "memory_persist": False,
        },
    )
    audio = tmp_path / "dummy.wav"
    audio.write_bytes(b"test")
    gate._tts_provider = AsyncMock(return_value=NS())
    gate._synth.synthesize = AsyncMock(return_value=str(audio))
    monkeypatch.setattr(C.Record, "fromFileSystem", lambda path: C.Record(file=path))
    gate._remember = Mock()
    extra = {}
    event = NS(
        message_str="请用语音回复搜索结果",
        message_obj=NS(message=[]),
        unified_msg_origin="mock",
        get_platform_name=lambda: "aiocqhttp",
        trace=Mock(),
        get_extra=extra.get,
        set_extra=extra.__setitem__,
        get_result=lambda: event.result,
        clear_result=lambda: setattr(event, "result", None),
        send=AsyncMock(return_value=None),
    )
    gate._set_on_demand_flag(event, True)
    return gate, event, config["provider_settings"]


async def complete(gate, event, run):
    if run.messages:
        await gate.remember_merged_segments(
            event, run, NS(completion_text=run.messages[-1].content[0].text)
        )


async def speak(gate, event, chain):
    event.result = MessageEventResult(
        chain=chain, result_content_type=ResultContentType.LLM_RESULT
    )
    await gate.gate_tts(event)
    if event.result and event.result.chain:
        await event.send(event.result)
    await gate.remember_sent_voice(event)
    return event.result.chain if event.result else []


@pytest.mark.parametrize(
    "merged,enabled,expected",
    [
        (False, "dedupe", [A, B]),
        (True, None, [A + A + B]),
        (True, "all", [A + A + B]),
        (True, "invalid", [A + A + B]),
        (True, "dedupe", [A + B]),
        (True, "final", [B]),
    ],
)
def test_two_tool_calls(speech, merged, enabled, expected):
    gate, event, settings = speech
    settings["buffer_intermediate_messages"] = merged
    if enabled is None:
        gate.config.pop(OPTION)
    else:
        gate.config[OPTION] = enabled
    run = agent_context(PARTS)
    history = [m.model_dump() for m in run.messages]
    boundaries = []

    async def events():
        for i, text in enumerate(PARTS):
            msg = MessageCompleted(message_id=str(i), content=(PlainOutput(text=text),))
            yield NS(payload=msg)
            if i < 2:
                ids = dict(execution_id=str(i), call_id=str(i))
                yield NS(
                    payload=ToolStarted(**ids, name="search", arguments={}),
                    created_at=datetime.now(timezone.utc),
                )
                yield NS(
                    payload=ToolFinished(
                        **ids,
                        status=TurnStatus.COMPLETED,
                        content=(PlainOutput(text="result"),),
                    )
                )
        await complete(gate, event, run)
        yield NS(payload=TurnFinished(result=TurnResult(content=msg.content)))

    async def replay():
        async for chain in present_turn(
            NS(input=NS(event=event), events=events),
            streaming=False,
            show_tool_use=False,
            buffer_intermediate_messages=merged,
        ):
            boundaries.append([x.text for x in chain.chain if isinstance(x, C.Plain)])
            await speak(gate, event, chain.chain)

    asyncio.run(replay())
    assert boundaries == ([PARTS] if merged else [[x] for x in PARTS])
    assert [m.model_dump() for m in run.messages] == history
    assert [call.args[1] for call in gate._synth.synthesize.await_args_list] == expected
    assert [call.args[1] for call in gate._remember.call_args_list] == expected


def render(speech, parts, chain=None, run=None):
    gate, event, _ = speech
    if run is None:
        run = agent_context(parts)
    if chain is None:
        chain = [C.Plain(p) for p in parts]
    asyncio.run(complete(gate, event, run))
    output = asyncio.run(speak(gate, event, chain))
    spoken = (
        gate._synth.synthesize.await_args.args[1] if gate._synth.synthesize.await_count else None
    )
    return spoken, output


@pytest.mark.parametrize(
    "parts,expected",
    [
        ([A, A, A, B], A + B),
        ([A, " " + A + " ", B], A + B),
        ([A, A + "!", B], A + A + "!" + B),
        ([A, B, A], A + B + A),
        (["快跑！快跑！"], "快跑！快跑！"),
        ([A, "", A], A + A),
        (["读" * 100, "读" * 100, "好"], "读" * 100 + "好"),
        (["读" * 100, "读" * 100, "好" * 101], None),
    ],
)
def test_adjacent_only(speech, parts, expected):
    spoken, output = render(speech, parts)
    assert spoken == expected
    if expected is None:
        assert "".join(x.text for x in output) == "".join(parts)


@pytest.mark.parametrize(
    "case",
    [
        "quote",
        "literal",
        "streaming",
        "cancelled",
        "combined",
        "mismatch",
        "no_tool",
        "no_message",
    ],
)
@pytest.mark.parametrize("mode", ["dedupe", "final"])
def test_ambiguous_preserved(speech, case, mode):
    speech[0].config[OPTION] = mode
    gate, event, settings = speech
    run = agent_context(PARTS)
    chain = None
    if case == "quote":
        event.message_obj.message = [C.Reply(id="42", chain=[C.Plain(A)])]
    if case == "literal":
        event.message_str = "请逐字朗读以下文字"
    if case == "streaming":
        settings["streaming_response"] = True
    if case == "cancelled":
        run.run_end_reason = "cancelled"
    if case == "combined":
        chain = [C.Plain(A + A + B)]
    if case == "mismatch":
        run.messages[1].content[0].text = "other"
    if case == "no_tool":
        run.messages[1].tool_calls = None
    if case == "no_message":
        run.messages = []
    spoken, _ = render(speech, PARTS, chain, run)
    assert spoken == A + A + B


@pytest.mark.parametrize(
    "barrier", [C.Image(file="mock.png"), C.Reply(id="123"), C.Face(id=1)]
)
def test_media_kept(speech, barrier):
    spoken, output = render(
        speech, PARTS, [C.Plain(A), barrier, C.Plain(A), C.Plain(B)]
    )
    assert spoken == A + A + B
    assert output.count(barrier) == 1


@pytest.mark.parametrize(
    "fail,keep", [(False, True), (False, False), (True, False), (True, True)]
)
def test_original_text_and_url(speech, fail, keep):
    gate, _, _ = speech
    gate.config["keep_text"] = keep
    if fail:
        gate._synth.synthesize.return_value = None
    url = "https://example.invalid/page"
    parts = [A, A, B + " " + url]
    spoken, output = render(speech, parts)
    assert spoken == A + B
    assert "".join(c.text for c in output if isinstance(c, C.Plain)) == (
        "".join(parts) if fail or keep else url
    )
    assert sum(isinstance(c, C.Record) for c in output) == int(not fail)


@pytest.mark.parametrize(
    "force,n,draw,called",
    [
        (False, 4, 0.1, False),
        (False, 5, 0.1, True),
        (False, 5, 0.3, False),
        (False, 75, 0.1, True),
        (False, 76, 0.1, False),
        (True, 75, 0.9, True),
        (True, 76, 0.9, True),
        (True, 150, 0.9, True),
        (True, 200, 0.9, True),
        (True, 201, 0.9, False),
    ],
)
def test_voice_limits(speech, monkeypatch, force, n, draw, called):
    gate, event, _ = speech
    gate._set_on_demand_flag(event, force)
    monkeypatch.setattr(voice.random, "random", lambda: draw)
    text = "字" * n
    spoken, output = render(speech, [text, text])
    assert spoken == (text if called else None)
    if not called:
        assert "".join(c.text for c in output) == text * 2


def test_tool_response_must_match_the_call(speech):
    run = agent_context(PARTS)
    run.messages[2].tool_call_id = "unrelated"
    spoken, _ = render(speech, PARTS, run=run)
    assert spoken == A + A + B


@pytest.mark.parametrize(
    "protected",
    ["https://example.invalid/a", "~~~code~~~", "`code`", "> quote", "[At:810001]"],
)
def test_preserve_protected_segments(protected):
    parts = [protected, protected, B]
    fingerprint = voice.agent_speech.segments_for_turn(agent_context(parts).messages)
    assert voice._speech_candidate([C.Plain(x) for x in parts], fingerprint) == "".join(
        parts
    )


def test_code_fence_crosses_component_boundaries():
    parts = ["```text\n", A, A, "\n```"]
    fingerprint = voice.agent_speech.segments_for_turn(agent_context(parts).messages)
    candidate = voice._speech_candidate([C.Plain(x) for x in parts], fingerprint)
    assert candidate is None or candidate == "".join(parts)


def test_verbatim_english_preserves_repetition(speech):
    gate, event, _ = speech
    event.message_str = "Read this exactly as written"
    spoken, _ = render(speech, PARTS)
    assert spoken == A + A + B


@pytest.mark.parametrize("mode,expected", [("final", B), ("dedupe", A + B)])
def test_silent_tool_step(speech, mode, expected):
    speech[0].config[OPTION] = mode
    run = agent_context([A, "silent", A, B])
    run.messages[3].content = None
    spoken, _ = render(speech, PARTS, run=run)
    assert spoken == expected


@pytest.mark.parametrize("mode", ["dedupe", "final"])
def test_altered_last_segment(speech, mode):
    speech[0].config[OPTION] = mode
    chain = [C.Plain(A), C.Plain(A), C.Plain("改写后的结果")]
    spoken, _ = render(speech, PARTS, chain)
    assert spoken == A + A + "改写后的结果"
