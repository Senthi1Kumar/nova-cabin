"""``LLM_PIPELINE=pipecat``: the planner's rule actions, the compound deadline and the merged answer, against the engine loop."""
import asyncio
import datetime as dt
import json
import logging
import re
import sys
import time
from pathlib import Path
from unittest import mock

import pytest
from loguru import logger
from respond_rig import ScriptedLLM, call, calls, make_rig, run, said, text, tool_msgs

from cabin.config import Settings
from cabin.pipeline import logs

COMPOUND = "set it to 20 degrees and find shopping centres"
CLIMATE = "set it to 20 degrees"
TWO_CALLS = calls(("set_climate", {"temperature_f": 68}), ("shop_find_places", {"query": "shopping centres"}))
HINT = "Already done this turn, do not call again: set_climate {'temperature_f': 68}"


async def ok(name, args):
    return {"ok": True, "cabin_temp_f": 68}, None, None


def _stable(messages):
    return json.loads(re.sub(r'\\"as_of\\": \\"[^\\"]*\\"', '\\"as_of\\": \\"T\\"', json.dumps(messages, sort_keys=True)))


def both(script, text_in, **kw):
    """The same turn on the engine loop and on the Pipecat loop."""
    out = {}
    clock = dt.datetime(2026, 1, 15, 9, 30, tzinfo=dt.timezone.utc)
    for kind in ("engine", "pipecat"):
        rig = make_rig(kind, llm=ScriptedLLM(*script), planner=True, **kw)
        with mock.patch("cabin.tools.local_now", lambda v: clock):
            run(rig.turn(text_in))
        out[kind] = rig
    return out["engine"], out["pipecat"]


# ── rule actions ─────────────────────────────────────────────────
def test_rule_action_runs_once_before_the_model_and_lands_in_the_hint(brain):
    order = []

    async def run_tool(name, args):
        order.append(("tool", name, len(rig.llm.seen)))
        return await ok(name, args)
    rig = brain(llm=ScriptedLLM([text("It is set.")]), run=run_tool, planner=True)
    run(rig.turn(CLIMATE))
    assert order == [("tool", "set_climate", 0)]                     # one run, before the first model call
    assert HINT in rig.llm.systems[0] and "Mention it briefly" in rig.llm.systems[0]
    assert tool_msgs(rig) == [] and [m["role"] for m in rig.messages] == ["user", "assistant"]
    assert said(rig) == ["It is set."]


def test_ledger_stops_the_model_repeating_a_rule_action(brain):
    rig = brain(llm=ScriptedLLM([call("set_climate", {"temperature_f": 68}, id="dup")], [text("Done now.")]),
                run=ok, planner=True)
    run(rig.turn(CLIMATE))
    assert [c[0] for c in rig.tool_calls] == ["set_climate"]
    assert tool_msgs(rig) == [{"role": "tool", "tool_call_id": "dup", "content": '{"ok": true, "already_done": true}'}]
    assert rig.eng.planner.seen("set_climate", {"temperature_f": 68})
    assert HINT in rig.llm.systems[0] and HINT in rig.llm.systems[1]


def test_a_failed_rule_action_is_reported_in_the_hint_and_not_ledgered(brain):
    async def run_tool(name, args):
        return {"error": "climate unavailable"}, None, None
    rig = brain(llm=ScriptedLLM([text("Sorry, the climate is down.")]), run=run_tool, planner=True)
    run(rig.turn(CLIMATE))
    system = rig.llm.systems[0]
    assert "Tried set_climate({'temperature_f': 68}) and it failed: climate unavailable. Tell the driver." in system
    assert "Already done" not in system
    assert not rig.eng.planner.seen("set_climate", {"temperature_f": 68})
    assert tool_msgs(rig) == []


def test_the_planner_runs_once_per_turn_and_the_turn_takes_the_pipecat_path(caplog):
    caplog.set_level("INFO", logger="engine")
    rig = make_rig("pipecat", llm=ScriptedLLM([text("Done.")]), run=ok, planner=True)
    planned = []
    before = rig.eng.planner.before

    async def counting(t):
        planned.append(t)
        return await before(t)
    rig.eng.planner.before = counting
    run(rig.turn(COMPOUND))
    assert planned == [COMPOUND]
    assert "brain_path=pipecat" in caplog.text


def test_engine_and_pipecat_agree_on_a_rule_action_turn():
    engine, pipecat = both([[text("It is set.")]], CLIMATE, run=ok)
    assert pipecat.tool_calls == engine.tool_calls
    assert pipecat.llm.systems == engine.llm.systems
    assert said(pipecat) == said(engine)
    assert [e for e in pipecat.kinds("vehicle")] == [e for e in engine.kinds("vehicle")]


# ── compound: parallel tools, deadline, merge ────────────────────
def test_compound_with_two_tools_in_parallel_then_merge_on_deadline_is_spoken_once(brain):
    spans = []

    async def slow(name, args):
        t = time.monotonic()
        await asyncio.sleep(0.2)
        spans.append((name, t, time.monotonic()))
        return await ok(name, args)
    parallel = calls(("find_places", {"query": "a"}), ("get_datetime", {}))
    rig = brain(llm=ScriptedLLM([parallel], [text("Okay, "), ("hang",)]), run=slow, planner=True, budget=1.5)
    run(rig.turn(COMPOUND))
    assert len(rig.llm.seen) == 2 and [s[0] for s in spans][0] == "set_climate"
    (_, a0, a1), (_, b0, b1) = spans[-2], spans[-1]
    assert max(a0, b0) < min(a1, b1)                                 # the model's two calls overlapped
    assert len(said(rig)) == 1 and "set to 20 degrees" in said(rig)[0].lower()
    assert "okay" not in said(rig)[0].lower()                        # the unfinished sentence was dropped
    assert rig.messages[-1] == {"role": "assistant", "content": said(rig)[0]}
    assert len(tool_msgs(rig)) == 2


def test_deadline_before_the_second_round_speaks_the_merge_without_asking_the_model_again(brain):
    async def slow(name, args):
        await asyncio.sleep(0.4)
        return await ok(name, args)
    rig = brain(llm=ScriptedLLM([TWO_CALLS], [text("Never asked.")]), run=slow, planner=True, budget=0.3)
    run(rig.turn(COMPOUND))
    assert len(said(rig)) == 1 and "set to 20 degrees" in said(rig)[0].lower()
    assert "Never asked." not in said(rig)[0]


def test_model_text_after_tools_suppresses_the_merge(brain):
    rig = brain(llm=ScriptedLLM([TWO_CALLS], [text("Done, it is 20 degrees and the mall is close.")]),
                run=ok, planner=True)
    run(rig.turn(COMPOUND))
    assert said(rig) == ["Done, it is 20 degrees and the mall is close."]
    assert rig.messages[-1]["content"].strip() == "Done, it is 20 degrees and the mall is close."


def test_an_empty_final_round_speaks_the_merge_and_stores_it(brain):
    rig = brain(llm=ScriptedLLM([TWO_CALLS], []), run=ok, planner=True)
    run(rig.turn(COMPOUND))
    assert len(said(rig)) == 1 and said(rig)[0].startswith("Set to 20 degrees")
    assert rig.messages[-1] == {"role": "assistant", "content": said(rig)[0]}
    assert [m["role"] for m in rig.messages].count("assistant") >= 2


def test_exhausted_rounds_with_tools_only_speak_the_merge_once(brain):
    rounds = [[call("set_climate", {"temperature_f": 60 + i})] for i in range(1, 6)]
    rig = brain(llm=ScriptedLLM(*rounds), run=ok, planner=True)
    run(rig.turn(COMPOUND))
    assert len(rig.llm.seen) == rig.eng.MAX_ROUNDS
    assert len(said(rig)) == 1 and "set to" in said(rig)[0].lower()
    assert rig.messages[-1] == {"role": "assistant", "content": said(rig)[0]}


@pytest.mark.usefixtures("frozen_clock")
def test_engine_and_pipecat_agree_on_the_compound_scripts():
    scripts = [([TWO_CALLS], []), ([TWO_CALLS], [text("Done, it is 20 degrees.")]),
               ([TWO_CALLS], [text("Okay, "), ("hang",)])]
    for script in scripts:
        engine, pipecat = both(script, COMPOUND, run=ok, budget=0.6)
        assert said(pipecat) == said(engine), script
        assert pipecat.tool_calls == engine.tool_calls, script
        assert pipecat.llm.systems == engine.llm.systems, script
        assert _stable(tool_msgs(pipecat)) == _stable(tool_msgs(engine)), script
        assert pipecat.messages[-1]["content"].strip() == engine.messages[-1]["content"].strip(), script


def test_the_merge_is_spoken_once_even_when_the_turn_is_routed_twice_in_a_row(brain):
    rig = brain(llm=ScriptedLLM([TWO_CALLS], []), run=ok, planner=True)

    async def go():
        await rig.turn(COMPOUND)
        first = list(said(rig))
        await rig.turn(COMPOUND)
        return first
    first = run(go())
    assert len(first) == 1 and len(said(rig)) == 2


# ── logging: Pipecat's loguru through ours ───────────────────────
MARKER = "MEMORY-PROFILE-LINE-7731"


@pytest.fixture
def pipecat_logs(monkeypatch):
    import pipecat.utils.log_config as log_config
    monkeypatch.delenv("PIPECAT_LOG_LLM_CONTEXT", raising=False)
    monkeypatch.setattr(log_config, "_llm_context_log_mode", None)
    yield
    if logs._forwarder is not None:
        logger.remove(logs._forwarder)
        logs._forwarder = None
    logger.add(sys.stderr, level="DEBUG")                             # Pipecat's own default sink, back for later tests
    logging.getLogger("pipecat").setLevel(logging.NOTSET)


def _turn_records(caplog, cfg):
    caplog.set_level(logging.DEBUG)
    level = logs.route_pipecat_logging(cfg)
    rig = make_rig("pipecat", llm=ScriptedLLM([text("Fine.")]), extra=[MARKER])
    rig.eng.messages[:] = [{"role": "system", "content": f"You are Aria. {MARKER}"}]
    run(rig.turn("tell me something"))
    return level, [r.getMessage() for r in caplog.records]


def _cfg(**raw):
    cfg = Settings.load(Path(__file__).parent / "empty.env")
    cfg.raw.update(raw)
    return cfg


def test_a_pipecat_turn_at_the_default_level_logs_no_prompt_or_conversation(pipecat_logs, caplog):
    level, records = _turn_records(caplog, _cfg())
    assert level == "INFO"
    assert not any(MARKER in r or "tell me something" in r or "Rules:" in r for r in records)
    assert not any("pipecat" in r.name and r.levelno < logging.INFO for r in caplog.records)


def test_debug_level_shows_the_pipecat_records_again(pipecat_logs, caplog):
    level, records = _turn_records(caplog, _cfg(LOG_LEVEL="DEBUG"))
    assert level == "DEBUG"
    assert any("tell me something" in r for r in records)            # the context line, only when asked for


def test_pipecat_log_level_overrides_the_app_level():
    from cabin.pipeline.logs import pipecat_level
    assert pipecat_level(_cfg(LOG_LEVEL="DEBUG", PIPECAT_LOG_LEVEL="warning")) == "WARNING"
    assert pipecat_level(_cfg(PIPECAT_LOG_LEVEL="debug")) == "DEBUG"
    assert pipecat_level(_cfg(PIPECAT_LOG_LEVEL="nonsense")) == "INFO"
    assert pipecat_level(_cfg()) == "INFO"
