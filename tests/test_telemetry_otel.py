"""OpenTelemetry tracing: off by default, spans from the Pipecat workers, engine marks as events."""
import asyncio
import functools
import logging
import time

import pytest
from opentelemetry import trace
from opentelemetry.util._once import Once
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SpanExporter, SpanExportResult
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from pipecat.frames.frames import BotStartedSpeakingFrame, BotStoppedSpeakingFrame, UserStartedSpeakingFrame

from pipecat.workers.runner import WorkerRunner

from cabin import telemetry
from cabin.config import Settings
from cabin.pipeline import room as room_mod
from cabin.pipeline import speaker as sm
from cabin.telemetry import otel
from cabin.telemetry.spans import TurnSpans
from test_pipeline_speaker import CFG, FakeTTS, SpeakerHost

ON = Settings({"OTEL_ENABLED": "true"})


def aio(fn):
    @functools.wraps(fn)
    def wrapper(*a, **kw):
        return asyncio.run(fn(*a, **kw))
    return wrapper


def _reset_global_provider() -> None:
    trace._TRACER_PROVIDER = None
    trace._TRACER_PROVIDER_SET_ONCE = Once()


@pytest.fixture(autouse=True)
def clean():
    otel.shutdown()
    _reset_global_provider()
    yield
    otel.shutdown()
    _reset_global_provider()


class Memory(InMemorySpanExporter):
    pass


def start(exporter=None) -> InMemorySpanExporter:
    exporter = exporter or Memory()
    assert otel.setup_tracing(ON, exporter=exporter)
    return exporter


def flush() -> None:
    otel._provider.force_flush()


async def run(worker):
    runner = WorkerRunner(handle_sigint=False, handle_sigterm=False)
    await runner.add_workers(worker)
    return asyncio.create_task(runner.run())


async def one_turn(worker, marks=()) -> None:
    """A user turn through a running worker; ``marks`` are stamped while the turn span is open."""
    task = await run(worker)
    await asyncio.sleep(0.1)
    await worker.queue_frame(UserStartedSpeakingFrame())
    await asyncio.sleep(0.1)
    for name in marks:
        otel.mark(name, time.time())
    await worker.queue_frame(BotStartedSpeakingFrame())
    await worker.queue_frame(BotStoppedSpeakingFrame())
    await asyncio.sleep(0.1)
    await worker.stop_when_done()
    await asyncio.wait_for(task, 5)


def by_name(spans, name):
    return [s for s in spans if s.name == name]


def test_disabled_installs_nothing():
    assert not otel.setup_tracing(Settings({}))
    assert not otel.setup_tracing(Settings({"OTEL_ENABLED": "false"}))
    assert not otel.active() and otel.session_id() is None
    assert otel._provider is None and not isinstance(trace.get_tracer_provider(), TracerProvider)
    assert otel.worker_kwargs("listener") == {}
    otel.mark("speech_end", 1.0)            # no-ops
    otel.turn_done({"turn_id": "x"})


def test_disabled_turn_has_no_hook():
    tel = telemetry.Telemetry(None)
    assert tel.turn()._on_mark is None


def test_resource_and_endpoint():
    exporter = start()
    assert otel.session_id()
    assert otel.worker_kwargs("speaker")["conversation_id"] == otel.session_id()
    res = otel._provider.resource.attributes
    assert res["service.name"] == "nova-cabin" and res["service.version"] and res["host.name"]
    assert otel._traces_url("http://h:4317") == "http://h:4318/v1/traces"
    assert otel._traces_url("http://h:4318/") == "http://h:4318/v1/traces"
    assert exporter is not None


@aio
async def test_speaker_turn_span_has_conversation_id_and_marks():
    exporter = start()
    host = SpeakerHost(FakeTTS())
    sp = sm.build_speaker(CFG, host)
    assert sp is not None
    task = await run(sp.worker)
    await asyncio.sleep(0.1)
    await sp.worker.queue_frame(UserStartedSpeakingFrame())
    await asyncio.sleep(0.1)
    sid = otel.session_id()
    clock = [100.0]
    spans_ = TurnSpans("t1", clock=lambda: clock[0], on_mark=otel.mark)
    for name in ("speech_end", "stt_done", "first_token", "first_audio", "done"):
        clock[0] += 0.1
        spans_.mark(name)
    await sp.worker.queue_frame(BotStartedSpeakingFrame())
    await sp.worker.queue_frame(BotStoppedSpeakingFrame())
    await asyncio.sleep(0.1)
    await sp.worker.stop_when_done()
    await asyncio.wait_for(task, 5)
    flush()
    spans = exporter.get_finished_spans()
    convo, turns = by_name(spans, "conversation"), by_name(spans, "turn")
    assert len(convo) == 1 and turns
    assert convo[0].attributes["conversation.id"] == sid and convo[0].attributes["nova.role"] == "speaker"
    turn = next(t for t in turns if t.events)
    assert turn.attributes["conversation.id"] == sid
    assert turn.parent.span_id == convo[0].context.span_id
    assert [e.name for e in turn.events] == [f"nova.{n}" for n in
                                             ("speech_end", "stt_done", "first_token", "first_audio", "done")]


@aio
async def test_room_listener_traces_with_the_same_conversation_id():
    exporter = start()
    listener = room_mod.build_room_listener(Settings({"OTEL_ENABLED": "true", "LIVEKIT_WAKE_REQUIRED": "false"}),
                                            object(), lambda pcm: "")
    assert listener is not None
    await one_turn(listener.worker, marks=("stt_done",))
    flush()
    spans = exporter.get_finished_spans()
    convo = by_name(spans, "conversation")
    assert convo and convo[0].attributes["conversation.id"] == otel.session_id()
    assert convo[0].attributes["nova.role"] == "room"
    assert any(e.name == "nova.stt_done" for t in by_name(spans, "turn") for e in t.events)


def test_turn_done_sets_stage_attributes():
    class FakeSpan:
        def __init__(self):
            self.attrs = {}

        def set_attribute(self, k, v):
            self.attrs[k] = v

    start()
    span = FakeSpan()
    otel._current_span = lambda: span
    otel.turn_done({"turn_id": "7", "stt_ms": 120.0, "first_audio_ms": None, "total_ms": 900.0})
    assert span.attrs == {"nova.turn_id": "7", "nova.stt_ms": 120.0, "nova.total_ms": 900.0}


def test_mark_without_an_open_turn_is_dropped():
    start()
    otel.mark("speech_end", 1.0)


class Failing(SpanExporter):
    calls = 0

    def export(self, spans):
        Failing.calls += 1
        raise ConnectionError("collector down")

    def shutdown(self):
        pass


@aio
async def test_exporter_failure_does_not_break_a_turn(caplog):
    Failing.calls = 0
    start(Failing())
    host = SpeakerHost(FakeTTS())
    sp = sm.build_speaker(CFG, host)
    assert sp is not None
    with caplog.at_level(logging.ERROR, logger="nova.otel"):
        await one_turn(sp.worker, marks=("speech_end",))
        flush()
        otel._provider.force_flush()
    assert Failing.calls == 1                      # switched itself off after the first failure
    assert sum("trace export failed" in r.getMessage() for r in caplog.records) == 1


def test_setup_failure_leaves_tracing_off(monkeypatch, caplog):
    import opentelemetry.sdk.trace as sdk_trace

    def boom(*a, **kw):
        raise RuntimeError("no sdk")
    monkeypatch.setattr(sdk_trace, "TracerProvider", boom)
    assert not otel.setup_tracing(ON, exporter=Memory())
    assert not otel.active()


def test_on_mark_failure_never_breaks_the_turn_record():
    def bad(name, at):
        raise RuntimeError("x")
    t = TurnSpans("t", on_mark=bad)
    t.mark("speech_end")
    t.mark("done")
    assert t.record()["total_ms"] is not None
