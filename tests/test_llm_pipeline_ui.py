"""``LLM_PIPELINE=pipecat``: UI events as frames, the metrics observer, and the OTel marks they must not duplicate."""
import asyncio

from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from pipecat.frames.frames import (FunctionCallResultFrame, FunctionCallsStartedFrame, InterruptionFrame, LLMRunFrame,
                                   LLMTextFrame, TTSAudioRawFrame)
from pipecat.observers.base_observer import FramePushed
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.worker import PipelineWorker
from pipecat.workers.runner import WorkerRunner
from respond_rig import ScriptedLLM, call, make_rig, run, text

from cabin import telemetry
from cabin.pipeline.brain import BrainTurn
from cabin.pipeline.observers import CabinMetricsObserver
from cabin.pipeline.ui_events import UIEventFrame, UISink
from cabin.telemetry import otel
from test_llm_pipeline_tools import ASK, PLACES
from test_telemetry_otel import ON, clean, flush  # noqa: F401  (clean: autouse fixture resetting the tracer)


# ── the frame and its sink ───────────────────────────────────────
def test_the_ui_frame_survives_a_barge_in_and_the_sink_emits_it_in_order():
    got = []

    async def go():
        sink = UISink(lambda k, v: got.append((k, v)))
        worker = PipelineWorker(Pipeline([sink]), cancel_on_idle_timeout=False)
        runner = WorkerRunner(handle_sigint=False, handle_sigterm=False)
        await runner.add_workers(worker)
        task = asyncio.create_task(runner.run())
        await asyncio.sleep(0.05)
        await worker.queue_frames([UIEventFrame("card", {"a": 1}), InterruptionFrame(), UIEventFrame("caption", "x")])
        await asyncio.sleep(0.1)
        await worker.stop_when_done()
        await asyncio.wait_for(task, 5)
    assert UIEventFrame("k").interruptible is False
    run(go())
    assert got == [("card", {"a": 1}), ("caption", "x")]


def test_a_failing_emit_does_not_stop_the_stage_and_still_counts_as_done():
    done = []

    def emit(k, v):
        raise RuntimeError("ui gone")
    sink = UISink(emit, lambda: done.append(1))
    from pipecat.processors.frame_processor import FrameProcessor

    async def noop(self, frame, direction):
        return None
    FrameProcessor.process_frame, saved = noop, FrameProcessor.process_frame
    try:
        asyncio.run(sink.process_frame(UIEventFrame("card", 1), None))
    finally:
        FrameProcessor.process_frame = saved
    assert done == [1]


def _tool_rig(**kw):
    card, nav = {"kind": "places"}, {"route": 1}

    async def tools(name, args):
        return {"ok": True}, card, nav
    return make_rig("pipecat", llm=ScriptedLLM([call("find_places", {"query": "x"})], [text("Found one nearby.")]),
                    schemas=[PLACES], run=tools, captions={"find_places": "Searching"}, **kw), card, nav


def test_tool_events_are_sent_as_ui_frames_and_reach_engine_emit_and_the_room_tap(monkeypatch):
    sent = []
    real = BrainTurn.ui_frame

    def spy(self, kind, value=None):
        sent.append(kind)
        return real(self, kind, value)
    monkeypatch.setattr(BrainTurn, "ui_frame", spy)
    rig, card, nav = _tool_rig()
    tapped = []
    rig.eng.event_taps.append(lambda k, v: tapped.append((k, v)))
    run(rig.turn(ASK))
    assert sent.count("card") == 1 and sent.count("nav") == 1 and "caption" in sent
    assert ("card", card) in rig.events and ("nav", nav) in rig.events
    assert ("card", card) in tapped and ("nav", nav) in tapped and ("caption", "Searching") in tapped
    assert rig.turn_loop._ui_pending == 0


def test_a_ui_frame_that_never_arrives_does_not_hold_the_turn_for_long(monkeypatch):
    monkeypatch.setattr("cabin.pipeline.brain.UI_FLUSH_TIMEOUT_S", 0.2)
    monkeypatch.setattr(UISink, "process_frame", _swallow)
    rig, *_ = _tool_rig()
    run(rig.turn(ASK))
    assert rig.turn_loop._ui_pending == 0 and rig.eng.state == "idle"


async def _swallow(self, frame, direction):
    from pipecat.processors.frame_processor import FrameProcessor
    await FrameProcessor.process_frame(self, frame, direction)
    if not isinstance(frame, UIEventFrame):                          # a UI frame is dropped: nothing is emitted
        await self.push_frame(frame, direction)


# ── the metrics observer ─────────────────────────────────────────
class _Clock:
    t = 100.0

    def __call__(self):
        return self.t


def _push(obs, frame):
    asyncio.run(obs.on_push_frame(FramePushed(source=None, destination=None, frame=frame, direction=None, timestamp=0)))


def test_observer_reads_the_engine_milestones_from_frames(caplog):
    clock, obs = _Clock(), None
    obs = CabinMetricsObserver(clock=clock)
    _push(obs, TTSAudioRawFrame(b"\0\0", 24000, 1))                    # no turn open: ignored
    _push(obs, LLMRunFrame())
    clock.t += 0.40
    _push(obs, FunctionCallsStartedFrame(function_calls=[]))
    clock.t += 0.30
    _push(obs, FunctionCallResultFrame(function_name="f", tool_call_id="1", arguments={}, result={}))
    clock.t += 0.20
    _push(obs, LLMTextFrame("Hello."))
    clock.t += 0.10
    _push(obs, TTSAudioRawFrame(b"\0\0", 24000, 1))
    clock.t += 0.5
    import logging
    with caplog.at_level(logging.INFO, logger="pipeline.metrics"):
        rec = obs.finish()
    assert round(rec["first_token_ms"]) == 400 and round(rec["tools_ms"]) == 300 and round(rec["first_audio_ms"]) == 300
    assert [r.getMessage() for r in caplog.records if r.name == "pipeline.metrics"] == [
        "turn first_token_ms=400 tools_ms=300 first_audio_ms=300"]
    assert "Hello" not in caplog.text and obs.finish() is None


def test_a_real_tool_turn_leaves_one_record_with_all_three_stages():
    rig, *_ = _tool_rig()
    run(rig.turn(ASK))
    recs = rig.turn_loop.metrics.records
    assert len(recs) == 1
    assert all(recs[0][k] is not None for k in ("first_token_ms", "tools_ms", "first_audio_ms"))


# ── OTel: the turn span gets each engine mark once, in order ──────
class _Span:
    def __init__(self):
        self.events = []

    def add_event(self, name, timestamp=None):
        self.events.append(name)

    def set_attribute(self, *a):
        pass


def test_otel_turn_span_gets_each_engine_mark_once_and_in_order(clean, monkeypatch):      # noqa: F811
    assert otel.setup_tracing(ON, exporter=InMemorySpanExporter())
    span = _Span()
    monkeypatch.setattr(otel, "_current_span", lambda: span)
    rig, *_ = _tool_rig()
    rig.eng.telemetry = telemetry.Telemetry(None)
    run(rig.turn(ASK))
    events = span.events
    assert events.count("nova.first_token") == 1 and events.count("nova.first_audio") == 1
    assert events.count("nova.tools_done") == 1 and events.count("nova.done") == 1
    assert [e for e in events if e not in ("nova.tts_first_chunk",)] == [
        "nova.speech_end", "nova.first_token", "nova.tools_done", "nova.first_audio", "nova.done"]
    assert set(events) <= {f"nova.{n}" for n in ("speech_end", "stt_done", "first_token", "tools_done", "tts_first_chunk",
                                                  "first_audio", "done")}
