"""Per-turn fallback from Nemotron to a second recogniser, and the listener watchdog."""
import asyncio
import logging
import sys
import threading
import time

import pytest
from pipecat.frames.frames import (
    ErrorFrame,
    InterimTranscriptionFrame,
    TranscriptionFrame,
    VADUserStartedSpeakingFrame,
    VADUserStoppedSpeakingFrame,
)
from pipecat.pipeline.pipeline import Pipeline
from pipecat.tests.utils import SleepFrame, run_test
from test_pipeline_listener import FakeEngine
from test_pipeline_stt_transcribe import FakeTranscribe, aio, of, pcm, utterance

from cabin.config import Settings
from cabin.pipeline.listener import EngineBridge, Listener, build_listener
from cabin.pipeline.stt_transcribe import TranscribeCppSTTService


@pytest.fixture
def fake(monkeypatch):
    mod = FakeTranscribe()
    monkeypatch.setitem(sys.modules, "transcribe_cpp", mod)
    return mod


class Fallback:
    """Fake second recogniser: records the PCM it gets and the thread it ran on."""

    def __init__(self, text="from parakeet", delay=0.0, fail=False):
        self.text, self.delay, self.fail = text, delay, fail
        self.calls, self.threads = [], []

    def __call__(self, pcm16: bytes) -> str:
        self.calls.append(pcm16)
        self.threads.append(threading.current_thread().name)
        time.sleep(self.delay)
        if self.fail:
            raise RuntimeError("parakeet failed")
        return self.text


async def run(frames, fallback, **kw):
    svc = TranscribeCppSTTService(model_path="m", warm_up=False, fallback=fallback, **kw)
    down, up = await run_test(svc, frames_to_send=frames)
    return svc, down, up


def finals(down):
    return [f.text for f in of(down, TranscriptionFrame)]


def engine_lines(caplog):
    return [r.getMessage() for r in caplog.records if r.getMessage().startswith("stt_engine=")]


@aio
async def test_healthy_turn_stays_on_nemotron(fake, caplog):
    fake.scripts = [["turn", "it", "up"]]
    fb = Fallback()
    with caplog.at_level(logging.INFO, logger="pipeline.stt"):
        _, down, _ = await run(utterance(3), fb, backlog_limit_ms=10_000)
    assert finals(down) == ["turn it up"] and fb.calls == []
    assert engine_lines(caplog) == ["stt_engine=nemotron reason=-"]


@aio
async def test_backlog_over_limit_uses_fallback_and_resets_the_stream(fake, caplog):
    """Feeds are slow, so audio queues in front of the recogniser; the stop arrives with ~560 ms of it."""
    fake.scripts = [["a", "b", "c"], ["next", "turn"]]
    fb = Fallback("fallback text")
    svc = TranscribeCppSTTService(model_path="m", warm_up=False, fallback=fb, backlog_limit_ms=300)
    orig, calls = svc._feed, []

    def slow_feed(pcm16):
        calls.append(1)
        if len(calls) <= 2:
            time.sleep(0.2)
        return orig(pcm16)
    svc._feed = slow_feed
    frames = [VADUserStartedSpeakingFrame(start_secs=0.2), SleepFrame(0.05), *[pcm() for _ in range(8)],
              VADUserStoppedSpeakingFrame(stop_secs=0.2), SleepFrame(0.6), *utterance(1)]
    with caplog.at_level(logging.INFO, logger="pipeline.stt"):
        down, _ = await run_test(svc, frames_to_send=frames)
    backlogs = [int(r.getMessage().split("=")[1]) for r in caplog.records if r.getMessage().startswith("stt_backlog_ms=")]
    assert backlogs[0] > 300
    assert finals(down) == ["fallback text", "next turn"]
    assert engine_lines(caplog) == ["stt_engine=parakeet reason=backlog", "stt_engine=nemotron reason=-"]
    assert fake.events.count("open") == fake.events.count("close") == 2
    assert fake.events.count("finalize") == 1            # the diverted turn was never finalized
    # the fallback got the whole turn on its own thread, not the Nemotron worker
    assert len(fb.calls) == 1 and len(fb.calls[0]) == 8 * 2560 and fb.threads[0].startswith("stt-fallback")
    assert len(calls) < 8                                # feeds queued behind the stop were skipped


@aio
async def test_audio_after_a_diverted_turn_does_not_reach_the_released_stream(fake, caplog):
    fake.scripts = [["a", "b"]]
    fb = Fallback("rescued")
    svc = TranscribeCppSTTService(model_path="m", warm_up=False, fallback=fb, hot=lambda: False,
                                  backlog_limit_ms=0)
    frames = [VADUserStartedSpeakingFrame(start_secs=0.2), SleepFrame(0.05), pcm(), pcm(),
              VADUserStoppedSpeakingFrame(stop_secs=0.2), *[pcm() for _ in range(6)], SleepFrame(0.3)]
    down, up = await run_test(svc, frames_to_send=frames)
    assert finals(down) == ["rescued"] and not of(up, ErrorFrame)


@aio
async def test_thermal_hot_uses_fallback_cool_uses_nemotron(fake, caplog):
    fake.scripts = [["nemotron", "text"]]
    fb = Fallback("hot text")
    hot = {"v": True}
    with caplog.at_level(logging.INFO, logger="pipeline.stt"):
        _, down, _ = await run(utterance(2), fb, hot=lambda: hot["v"], backlog_limit_ms=10_000)
    assert finals(down) == ["hot text"] and not of(down, InterimTranscriptionFrame)
    assert engine_lines(caplog) == ["stt_engine=parakeet reason=thermal"]
    assert fake.fed_samples == []          # Nemotron did no work for a turn it was not going to answer
    caplog.clear()
    hot["v"] = False
    with caplog.at_level(logging.INFO, logger="pipeline.stt"):
        _, down, _ = await run(utterance(2), fb, hot=lambda: hot["v"], backlog_limit_ms=10_000)
    assert finals(down) == ["nemotron text"]
    assert engine_lines(caplog) == ["stt_engine=nemotron reason=-"]


@aio
async def test_heat_arriving_mid_turn_diverts_at_the_stop(fake, caplog):
    fake.scripts = [["x", "y"]]
    fb = Fallback("late heat")
    hot = {"v": False}
    svc = TranscribeCppSTTService(model_path="m", warm_up=False, fallback=fb, hot=lambda: hot["v"],
                                  backlog_limit_ms=10_000)
    frames = [VADUserStartedSpeakingFrame(start_secs=0.2), SleepFrame(0.05), pcm(), SleepFrame(0.05)]
    with caplog.at_level(logging.INFO, logger="pipeline.stt"):
        task = asyncio.get_running_loop().call_later(0.08, hot.update, {"v": True})
        down, _ = await run_test(svc, frames_to_send=frames + [VADUserStoppedSpeakingFrame(stop_secs=0.2)])
        task.cancel()
    assert finals(down) == ["late heat"]
    assert engine_lines(caplog) == ["stt_engine=parakeet reason=thermal"]


@aio
async def test_nemotron_error_mid_turn_uses_fallback(fake, caplog):
    fake.scripts = [["one", "two", "three"], ["next", "words"]]
    fake.fail_feed_at = 2
    fb = Fallback("rescued")
    with caplog.at_level(logging.INFO, logger="pipeline.stt"):
        _, down, _ = await run(utterance(3) + [SleepFrame(0.1)] + utterance(2), fb, backlog_limit_ms=10_000)
    assert finals(down) == ["rescued", "next words"]
    assert fb.calls and engine_lines(caplog) == ["stt_engine=parakeet reason=error", "stt_engine=nemotron reason=-"]
    assert fake.events.count("open") == fake.events.count("close") == 2


@aio
async def test_slow_finalize_falls_back_once_and_the_late_text_is_ignored(fake, caplog):
    fake.scripts = [["slow", "text"]]
    fb = Fallback("fast text")
    svc = TranscribeCppSTTService(model_path="m", warm_up=False, fallback=fb, backlog_limit_ms=10_000,
                                  final_timeout_s=0.1)
    orig = svc._finalize

    def slow(vocab):
        time.sleep(0.4)
        return orig(vocab)
    svc._finalize = slow
    with caplog.at_level(logging.INFO, logger="pipeline.stt"):
        down, _ = await run_test(svc, frames_to_send=utterance(2) + [SleepFrame(0.7)])
    assert finals(down) == ["fast text"]
    assert engine_lines(caplog) == ["stt_engine=parakeet reason=timeout"]


@aio
async def test_nemotron_first_wins_the_race_and_the_fallback_is_ignored(fake, caplog):
    fake.scripts = [["quick", "enough"]]
    fb = Fallback("too late", delay=0.4)
    svc = TranscribeCppSTTService(model_path="m", warm_up=False, fallback=fb, backlog_limit_ms=10_000,
                                  final_timeout_s=0.05)
    orig = svc._finalize

    def slowish(vocab):
        time.sleep(0.15)
        return orig(vocab)
    svc._finalize = slowish
    with caplog.at_level(logging.INFO, logger="pipeline.stt"):
        down, _ = await run_test(svc, frames_to_send=utterance(2) + [SleepFrame(0.7)])
    assert finals(down) == ["quick enough"]
    assert engine_lines(caplog) == ["stt_engine=nemotron reason=-"]


@aio
async def test_fallback_text_gets_the_entity_fix(fake):
    fb = Fallback("take me to bob a guys")
    _, down, _ = await run(utterance(1), fb, hot=lambda: True, vocabulary=["Boba Guys"])
    assert finals(down) == ["take me to Boba Guys"]


@aio
async def test_fallback_failure_is_not_fatal(fake):
    fb = Fallback(fail=True)
    _, down, _ = await run(utterance(1), fb, hot=lambda: True)
    assert finals(down) == [] and fb.calls


@aio
async def test_without_a_fallback_behaviour_is_unchanged(fake, caplog):
    fake.scripts = [["same", "as", "before"]]
    with caplog.at_level(logging.INFO, logger="pipeline.stt"):
        svc = TranscribeCppSTTService(model_path="m", warm_up=False, backlog_limit_ms=0, final_timeout_s=0)
        down, _ = await run_test(svc, frames_to_send=utterance(2))
    assert finals(down) == ["same as before"]


# ── speech end stamp and the bridge metric ────────────────────────────────────────────────

class Clock:
    def __init__(self, t=100.0):
        self.t = t

    def __call__(self):
        return self.t


@aio
async def test_speech_end_metric_runs_from_the_vad_stamp(caplog):
    """The stop frame reaches the bridge 1 s after the VAD decided (queued behind audio); text is 2 s later."""
    clock, eng = Clock(), FakeEngine()
    eng.state = "listening"
    bridge = EngineBridge(eng, clock=clock)
    stop = VADUserStoppedSpeakingFrame(stop_secs=0.7)
    stop.vad_stopped_at = 100.0
    clock.t = 101.0
    with caplog.at_level(logging.INFO, logger="pipeline.listener"):
        await bridge._handle(stop)
        clock.t = 103.0
        await bridge._handle(TranscriptionFrame("turn it up", "u", "t"))
    assert round(bridge.last_final_ms) == 2000 and round(bridge.last_speech_end_ms) == 3000
    msgs = [r.getMessage() for r in caplog.records]
    assert "vad_stop_to_final_text_ms=2000" in msgs and "speech_end_to_final_text_ms=3000" in msgs
    assert eng.responded == ["turn it up"]


@aio
async def test_speech_end_metric_without_a_stamp_starts_at_arrival():
    clock, eng = Clock(), FakeEngine()
    eng.state = "listening"
    bridge = EngineBridge(eng, clock=clock)
    await bridge._handle(VADUserStoppedSpeakingFrame(stop_secs=0.0))
    clock.t += 0.5
    await bridge._handle(TranscriptionFrame("hello there", "u", "t"))
    assert round(bridge.last_speech_end_ms) == 500


@aio
async def test_vad_processor_stamps_the_stop_with_its_own_clock():
    import numpy as np
    from pipecat.audio.vad.vad_analyzer import VADAnalyzer, VADParams
    from pipecat.frames.frames import InputAudioRawFrame

    from cabin.pipeline.vad import FrontendVADProcessor

    class Loud(VADAnalyzer):
        def __init__(self):
            super().__init__(sample_rate=16000, params=VADParams(confidence=0.5, start_secs=0.032, stop_secs=0.064,
                                                                 min_volume=0))

        def num_frames_required(self):
            return 512

        def voice_confidence(self, buffer):
            return 1.0 if np.abs(np.frombuffer(buffer, np.int16)).max() > 5000 else 0.0

    def frame(v):
        return InputAudioRawFrame(audio=int(v).to_bytes(2, "little", signed=True) * 320, sample_rate=16000,
                                  num_channels=1)
    clock = Clock(42.0)
    proc = FrontendVADProcessor(vad_analyzer=Loud(), clock=clock)
    down, _ = await run_test(proc, frames_to_send=[frame(9000)] * 20 + [frame(0)] * 20)
    stops = of(down, VADUserStoppedSpeakingFrame)
    assert stops and stops[0].vad_stopped_at == 42.0


# ── listener watchdog ─────────────────────────────────────────────────────────────────────

class StuckSTT(TranscribeCppSTTService):
    async def run_stt(self, audio):
        await asyncio.sleep(60)
        yield None


async def stalled_listener(stt_cls, failures, watchdog_s=0.4):
    from pipecat.pipeline.worker import PipelineParams, PipelineWorker

    from cabin.pipeline.listener import EngineAudioSource
    stt = stt_cls(model_path="m", warm_up=False)
    source, bridge = EngineAudioSource(), EngineBridge(FakeEngine())
    worker = PipelineWorker(Pipeline([source, stt, bridge]),
                            params=PipelineParams(audio_in_sample_rate=16000), cancel_on_idle_timeout=False)
    listener = Listener(source, bridge, stt, worker, watchdog_s=watchdog_s, on_failure=failures.append)
    assert await listener.start(timeout=5)
    return listener


async def feed(listener, seconds):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        listener.push_pcm(pcm().audio)
        await asyncio.sleep(0.02)


@aio
async def test_watchdog_reports_a_listener_that_stops_processing_audio(fake):
    failures = []
    listener = await stalled_listener(StuckSTT, failures)
    await feed(listener, 1.2)
    assert failures == [listener] and listener.failed
    await listener.worker.cancel()
    await listener.stop()


@aio
async def test_watchdog_stays_quiet_for_a_healthy_pipeline_and_a_silent_mic(fake):
    failures = []
    listener = await stalled_listener(TranscribeCppSTTService, failures)
    await feed(listener, 1.0)
    await asyncio.sleep(1.2)                       # the mic goes quiet: nothing to process, nothing wrong
    await feed(listener, 0.3)
    assert failures == [] and not listener.failed
    await listener.stop()


@aio
async def test_engine_returns_to_the_legacy_listener_when_the_listener_fails():
    from test_pipeline_listener import listening_engine
    eng = listening_engine()
    stopped = []

    class Fake:
        async def stop(self):
            stopped.append(1)
    lst = Fake()
    eng.listener = lst
    eng.closers.append(lst.stop)
    eng.state = "listening"
    eng._listener_failed(lst)
    await asyncio.sleep(0)
    assert eng.listener is None and lst.stop not in eng.closers and stopped == [1]
    assert eng.state == "idle"
    assert any(k == "toast" for k, _ in eng.emitted)


def test_engine_hands_the_local_parakeet_to_the_listener(monkeypatch):
    from test_pipeline_listener import sim_engine

    from cabin.providers.stt_parakeet import ParakeetSTT
    eng = sim_engine(AEC="off")
    eng.stt = ParakeetSTT(object())
    seen = {}

    class Dead:
        async def start(self):
            return False

    def build(cfg, e, **kw):
        seen.update(kw)
        return Dead()
    monkeypatch.setattr("cabin.pipeline.listener.build_listener", build)
    asyncio.run(eng._start_listener())
    assert seen["fallback"] == eng.stt.transcribe_sync and seen["on_failure"] == eng._listener_failed


def test_build_listener_wires_fallback_thermal_and_policy(monkeypatch, fake):
    monkeypatch.setattr("cabin.pipeline.listener.build_frontend", lambda s, wake_required=None: __import__(
        "cabin.pipeline.frontend", fromlist=["Frontend"]).Frontend())
    eng = FakeEngine()
    eng.thermal_flags = {"avatar_30fps": True, "short_tts": True, "map_service_off": False}
    fb = Fallback()
    listener = build_listener(Settings({"NEMOTRON_MODEL": "/m.gguf", "STT_FALLBACK_BACKLOG_MS": "250",
                                        "STT_FINAL_TIMEOUT_MS": "450", "STT_FALLBACK_THERMAL_LEVEL": "2"}),
                              eng, fallback=fb)
    stt = listener.stt
    assert stt._fallback is fb and stt._backlog_limit_ms == 250 and stt._final_timeout_s == 0.45
    assert stt._hot() is True
    eng.thermal_flags = {**eng.thermal_flags, "short_tts": False}
    assert stt._hot() is False
    assert listener.worker is not None


def test_build_listener_without_fallback_changes_nothing(monkeypatch, fake):
    monkeypatch.setattr("cabin.pipeline.listener.build_frontend", lambda s, wake_required=None: __import__(
        "cabin.pipeline.frontend", fromlist=["Frontend"]).Frontend())
    listener = build_listener(Settings({"NEMOTRON_MODEL": "/m.gguf"}), FakeEngine())
    assert listener.stt._fallback is None
