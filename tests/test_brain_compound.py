"""Compound requests: parallel tool rounds, templated merge, partial-failure reporting."""
import asyncio
import time
from types import SimpleNamespace

from respond_rig import ScriptedLLM, call, calls, run, said, text

from cabin.brain.compound import ToolOutcome, merge_reply, outcome_from
from cabin.tools import gather_tools


def test_compound_runs_tools_in_parallel():
    async def slow(**_):
        await asyncio.sleep(0.3)
        return {"ok": True}, None, None

    box = SimpleNamespace(run=lambda name, args: slow())
    calls = [{"id": "a", "name": "x", "arguments": "{}"}, {"id": "b", "name": "y", "arguments": "{}"}]
    t = time.monotonic()
    out = asyncio.run(gather_tools(box, calls))
    assert len(out) == 2 and time.monotonic() - t < 0.4


def test_merge_reply_templates():
    ok = [ToolOutcome("set_climate", True, "set to 20 degrees", None),
          ToolOutcome("shop_find_places", True, "the nearest shopping centre is Westfield, 8 minutes away", None)]
    assert merge_reply(ok) == "Set to 20 degrees. The nearest shopping centre is Westfield, 8 minutes away."
    assert merge_reply([]) is None


def test_outcome_summaries():
    o = outcome_from("set_climate", {}, {"ok": True, "cabin_temp_f": 68}, metric=True)
    assert o.summary == "set to 20 degrees"
    o = outcome_from("find_places", {"query": "shopping centre"},
                     {"results": [{"name": "Mall", "distance": "2.0 km"}]})
    assert o.summary == "the nearest shopping centre is Mall, 2.0 km away"
    assert not outcome_from("find_places", {"query": "x"}, {"results": []}).ok
    assert outcome_from("web_search", {}, {"error": "boom"}).error == "boom"


TWO_CALLS = calls(("set_climate", {"temperature_f": 68}), ("shop_find_places", {"query": "shopping centres"}))
COMPOUND = "set it to 20 degrees and find shopping centres"


async def _ok_run(name, args):
    return {"ok": True, "cabin_temp_f": 68}, None, None


def test_compound_partial_failure_reports_which_half(brain):
    async def run_tool(name, args):
        if name == "shop_find_places":
            return {"error": "RuntimeError: places down"}, None, None
        return await _ok_run(name, args)
    rig = brain(llm=ScriptedLLM([TWO_CALLS], []), run=run_tool, planner=True)
    run(rig.turn(COMPOUND))
    reply = " ".join(said(rig)).lower()
    assert "set to 20 degrees" in reply and "couldn't find shopping centres" in reply
    assert "several parts" in rig.llm.systems[0]
    assert any("places down" in str(m.get("content")) for m in rig.messages if m["role"] == "tool")


def test_compound_deadline_speaks_merge_once(brain):
    rig = brain(llm=ScriptedLLM([TWO_CALLS], [text("Okay, "), ("hang",)]), run=_ok_run, planner=True, budget=0.5)

    async def go():
        await rig.ready()
        t = time.monotonic()
        await rig.turn(COMPOUND)
        return time.monotonic() - t
    took = run(go())
    assert took < 1.5
    assert len(said(rig)) == 1 and "set to 20 degrees" in said(rig)[0].lower()


def test_model_text_after_tools_suppresses_merge(brain):
    rig = brain(llm=ScriptedLLM([TWO_CALLS], [text("Done, it is 20 degrees and the mall is close.")]),
                run=_ok_run, planner=True)
    run(rig.turn(COMPOUND))
    assert said(rig) == ["Done, it is 20 degrees and the mall is close."]


def test_rounds_exhausted_with_tools_only_speaks_merge(brain):
    rounds = [[call("set_climate", {"temperature_f": 60 + i})] for i in range(1, 6)]
    rig = brain(llm=ScriptedLLM(*rounds), run=_ok_run, planner=True)
    run(rig.turn(COMPOUND))
    assert len(said(rig)) == 1 and "set to" in said(rig)[0].lower()


def test_two_calls_of_a_round_run_in_parallel_on_both_loops(brain):
    spans = []

    async def slow(name, args):
        t = time.monotonic()
        await asyncio.sleep(0.3)
        spans.append((t, time.monotonic()))
        return {"ok": True}, None, None
    rig = brain(llm=ScriptedLLM([calls(("find_places", {"query": "a"}), ("get_datetime", {}))], [text("Both done.")]),
                run=slow)
    run(rig.turn("tell me something"))
    (a0, a1), (b0, b1) = spans
    assert max(a0, b0) < min(a1, b1)
    assert len(rig.llm.seen) == 2 and said(rig) == ["Both done."]
