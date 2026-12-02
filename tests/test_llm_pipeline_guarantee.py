"""``LLM_PIPELINE=pipecat``: the tool-call guarantee and the "can't do that" check, against the engine loop."""
import asyncio
import datetime as dt
import json
from types import SimpleNamespace
from unittest import mock

import pytest

from pipecat.frames.frames import (FunctionCallsStartedFrame, LLMFullResponseEndFrame, LLMFullResponseStartFrame,
                                   LLMRunFrame, LLMTextFrame)
from pipecat.tests.utils import run_test
from respond_rig import ScriptedLLM, call, make_rig, run, said, text, tool_msgs

from cabin.brain.guarantee import ASK_PLACE, LET_ME_TRY, NUDGE
from cabin.pipeline.guarantee import FirstTokenFrame, ToolGuarantee

SCHEMAS = [{"type": "function", "function": {"name": n, "parameters": {}}} for n in
           ("shop_find_places", "find_places", "get_weather", "navigate_to", "get_datetime")]
FIND = "find a pharmacy"


async def found(name, args):
    return {"results": [{"name": "CVS"}]}, None, None


def both(script, text_in, patch=None, tool=found, **kw):
    """The same scripted turn on the engine loop and on the Pipecat loop."""
    out = {}
    clock = dt.datetime(2026, 1, 15, 9, 30, tzinfo=dt.timezone.utc)
    for kind in ("engine", "pipecat"):
        rig = make_rig(kind, llm=ScriptedLLM(*script), planner=True, schemas=SCHEMAS, run=tool, **kw)
        if patch:
            patch(rig)
        with mock.patch("cabin.tools.local_now", lambda v: clock):
            run(rig.turn(text_in))
        out[kind] = rig
    return out["engine"], out["pipecat"]


def same(engine, pipecat):
    assert said(pipecat) == said(engine)
    assert pipecat.tool_calls == engine.tool_calls
    assert [m["role"] for m in pipecat.messages] == [m["role"] for m in engine.messages]
    assert [m.get("tool_calls") and [c["function"]["name"] for c in m["tool_calls"]] for m in pipecat.messages] == \
           [m.get("tool_calls") and [c["function"]["name"] for c in m["tool_calls"]] for m in engine.messages]
    assert pipecat.llm.systems == engine.llm.systems


def not_needing(rig):
    async def no(text, plan):
        return False
    rig.eng._needs_tool = no


# ── held text ────────────────────────────────────────────────────
def test_held_text_is_released_when_the_model_calls_a_tool():
    engine, pipecat = both([[text("Let me look that up. "), call("get_datetime", id="c1")], [text("It is noon.")]],
                           "what time is it")
    same(engine, pipecat)
    assert said(pipecat) == ["Let me look that up.", "It is noon."]
    first = next(m for m in pipecat.messages if m.get("tool_calls"))
    assert first["content"].strip() == "Let me look that up."


def test_no_call_nudges_once_without_speaking_the_held_text_then_forces_the_rules_call():
    engine, pipecat = both([[text("Sure, there is one nearby.")], [text("It is just down the road.")],
                            [text("Found one.")]], FIND)
    same(engine, pipecat)
    assert [NUDGE in s for s in pipecat.llm.systems] == [False, True, False]
    assert pipecat.tool_calls == [("shop_find_places", {"category": "pharmacy"})]
    spoken = " ".join(said(pipecat))
    assert "nearby" not in spoken and "down the road" not in spoken and said(pipecat)[-1] == "Found one."
    assert len(tool_msgs(pipecat)) == 1


def test_a_refusal_on_the_second_try_is_replaced_by_let_me_try_before_the_forced_call():
    engine, pipecat = both([[text("I can't do that.")], [text("I can't do that.")], [text("Found one.")]], FIND)
    same(engine, pipecat)
    assert said(pipecat) == [LET_ME_TRY, "Found one."]
    assert [m["role"] for m in pipecat.messages] == ["user", "assistant", "tool", "assistant"]
    assert pipecat.messages[1]["content"] in (None, "")


@pytest.mark.usefixtures("frozen_clock")
def test_the_second_try_that_calls_a_tool_is_not_forced():
    engine, pipecat = both([[text("Hm.")], [text("Looking. "), call("find_places", {"query": "pharmacy"}, id="c5")],
                            [text("Found one.")]], FIND)
    same(engine, pipecat)
    assert pipecat.tool_calls == [("find_places", {"query": "pharmacy"})]
    assert said(pipecat) == ["Looking.", "Found one."]


def test_an_unmapped_request_asks_one_question_and_runs_no_tool():
    engine, pipecat = both([[text("I cannot help with that.")]], "is there any news about the thing")
    same(engine, pipecat)
    assert pipecat.tool_calls == [] and said(pipecat) == [ASK_PLACE]
    assert pipecat.messages[-1] == {"role": "assistant", "content": ASK_PLACE}


def test_an_unmapped_answer_that_is_not_a_refusal_is_kept():
    engine, pipecat = both([[text("Here is a short answer.")]], "is there any news about the thing")
    same(engine, pipecat)
    assert said(pipecat) == ["Here is a short answer."] and len(pipecat.llm.systems) == 2


# ── chat turn ────────────────────────────────────────────────────
def test_a_chat_turn_is_one_round_with_no_nudge():
    engine, pipecat = both([[text("Glad to hear it, friend. "), text("Anything else?")]], "thanks")
    same(engine, pipecat)
    assert len(pipecat.llm.systems) == 1 and pipecat.tool_calls == []
    assert pipecat.messages[-1]["content"].strip() == "Glad to hear it, friend. Anything else?"


def test_a_chat_turn_streams_through_the_stage_without_waiting_for_the_round_to_end():
    guard, _turn = _guard(needs=False, text_in="thanks")
    down, _up = run_test_sync(guard, [LLMFullResponseStartFrame(), LLMTextFrame("Glad to hear it, friend. ")])
    assert _texts(down) == ["Glad to hear it, friend. "] and "FirstTokenFrame" not in [type(f).__name__ for f in down]


# ── the first-sentence check (a turn the planner did not mark as needing a tool) ──
@pytest.mark.usefixtures("frozen_clock")
def test_a_refusal_with_no_tool_error_becomes_let_me_try_and_the_rules_call_runs():
    engine, pipecat = both([[text("I can't do that. Sorry about that.")], [text("Found one.")]], FIND, patch=not_needing)
    same(engine, pipecat)
    assert said(pipecat) == [LET_ME_TRY, "Found one."]
    assert pipecat.tool_calls == [("shop_find_places", {"category": "pharmacy"})]
    assert pipecat.messages[1]["content"].strip() == LET_ME_TRY


def test_a_refusal_after_a_tool_error_is_allowed():
    async def broken(name, args):
        return {"error": "places down"}, None, None
    for kind in ("engine", "pipecat"):
        rig = make_rig(kind, llm=ScriptedLLM([call("find_places", {"query": "x"}, id="a")],
                                             [text("I can't reach the places service right now.")]),
                       planner=True, schemas=SCHEMAS, run=broken)
        not_needing(rig)
        run(rig.turn(FIND))
        assert said(rig) == ["I can't reach the places service right now."], kind


@pytest.mark.usefixtures("frozen_clock")
def test_zero_results_then_a_refusal_is_spoken_without_another_call():
    async def empty(name, args):
        return {"results": []}, None, None
    engine, pipecat = both([[call("shop_find_places", {"category": "pharmacy"}, id="a")],
                            [text("I can't find any pharmacies nearby.")]], FIND, tool=empty)
    same(engine, pipecat)
    assert len(pipecat.tool_calls) == 1 and said(pipecat) == ["I can't find any pharmacies nearby."]


def test_a_refusal_in_a_round_that_calls_a_tool_does_not_silence_the_next_round():
    engine, pipecat = both([[text("I can't do that. "), call("find_places", {"query": "x"}, id="a")],
                            [text("Here is what I found nearby.")]], "find a coffee shop")
    assert said(pipecat)[-1] == said(engine)[-1] == "Here is what I found nearby."
    assert pipecat.tool_calls == engine.tool_calls and "can't" not in " ".join(said(pipecat))


def test_the_turn_ends_after_the_forced_round_and_the_next_turn_starts_clean():
    rig = make_rig("pipecat", llm=ScriptedLLM([text("Hm.")], [text("Hm.")], [text("Found one.")],
                                              [text("Glad to hear it.")]), planner=True, schemas=SCHEMAS, run=found)

    async def go():
        await rig.turn(FIND)
        await rig.turn("thanks")
    run(go())
    assert said(rig) == ["Found one.", "Glad to hear it."] and len(rig.llm.systems) == 4
    assert NUDGE not in rig.llm.systems[3]


# ── frame order ──────────────────────────────────────────────────
def _end(called: bool, last: bool = False):
    end = LLMFullResponseEndFrame()
    end.had_tool_calls, end.last_round = called, last
    return end


def _guard(needs=True, text_in=FIND):
    llm = SimpleNamespace(deadline_hit=False, context=None, ran=[])

    async def run_function_calls(calls):
        llm.ran.extend((c.function_name, c.arguments) for c in calls)
    llm.run_function_calls = run_function_calls
    turn = SimpleNamespace(e=SimpleNamespace(tools=SimpleNamespace(schemas=SCHEMAS), planner=None), hint="",
                           outcomes=[], llm=llm, context=None, wrote=lambda t: None)
    guard = ToolGuarantee(turn)
    guard.begin(text_in, needs)
    return guard, turn


def _texts(frames):
    return [f.text for f in frames if isinstance(f, LLMTextFrame)]


def test_held_text_leaves_ahead_of_the_end_frame_even_when_a_system_frame_overtakes_it():
    guard, _turn = _guard()
    started = FunctionCallsStartedFrame(function_calls=[])
    down, _up = run_test_sync(guard, [LLMFullResponseStartFrame(), LLMTextFrame("Let me "), started,
                                      LLMTextFrame("look. "), _end(True)])
    kinds = [type(f).__name__ for f in down]
    assert _texts(down) == ["Let me look. "] and "FirstTokenFrame" in kinds
    assert kinds.index("LLMTextFrame") < kinds.index("LLMFullResponseEndFrame")
    assert down[-1].retry is False


def test_a_round_that_ends_without_a_call_drops_the_held_text_and_asks_for_another_round():
    guard, turn = _guard()
    down, up = run_test_sync(guard, [LLMFullResponseStartFrame(), LLMTextFrame("Sure, one nearby. "), _end(False)])
    assert _texts(down) == [] and down[-1].retry is True
    assert [type(f) for f in up] == [LLMRunFrame] and NUDGE in turn.hint and guard.nudged


def test_a_second_round_without_a_call_runs_the_rules_call_through_the_llm_service():
    guard, turn = _guard()
    guard.nudged = True
    turn.hint = NUDGE
    down, _up = run_test_sync(guard, [LLMFullResponseStartFrame(), LLMTextFrame("I can't. "), _end(False)])
    assert turn.llm.ran == [("shop_find_places", {"category": "pharmacy"})]
    assert _texts(down) == [] and down[-1].retry is True and NUDGE not in turn.hint and guard.forced


def test_the_round_flag_decides_not_the_order_of_the_call_frames():
    # the call's frame is a system frame that arrives before the text; the end frame says the round had no call
    guard, turn = _guard()
    down, up = run_test_sync(guard, [LLMFullResponseStartFrame(), FunctionCallsStartedFrame(function_calls=[]),
                                     LLMTextFrame("Sure, one nearby. "), _end(False)])
    assert _texts(down) == [] and [type(f) for f in up] == [LLMRunFrame]


def run_test_sync(guard, frames):
    async def go():
        # EndFrame follows the data frames in order and the runner returns only once it has drained the stage, so
        # no fixed sleep is needed; the start timeout is only an upper bound for a slow host.
        return await run_test(guard, frames_to_send=frames, start_timeout=30.0)
    return asyncio.run(go())
