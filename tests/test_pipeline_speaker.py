"""Speaker pipeline: text -> speech format -> TTS service -> player sink, and the engine on top of it."""
import asyncio
import functools
import logging
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

import numpy as np

from cabin.audio import TTS_SR
from cabin.config import Settings
from cabin.engine import Engine
from cabin.pipeline import speaker as sm
from cabin.pipeline.listener import EngineBridge
from cabin.pipeline.speaker import Speaker, build_speaker
from cabin.tts import Speech, estimate_words

ROOT = Path(__file__).resolve().parents[1]
CFG = SimpleNamespace(num=lambda k, d=None: d, get=lambda k, d="": d)


LIVE: list = []          # speakers a test started; stopped even when the test fails


def aio(fn):
    @functools.wraps(fn)
    def wrapper(*a, **kw):
        async def run():
            try:
                return await fn(*a, **kw)
            finally:
                while LIVE:
                    await asyncio.wait_for(LIVE.pop().stop(), 10)
        return asyncio.run(run())
    return wrapper


def pcm(sec: float) -> bytes:
    return (np.ones(int(TTS_SR * sec)) * 1000).astype(np.int16).tobytes()


class FakePlayer:
    """Counts samples like the real Player and plays them out in real time."""

    def __init__(self, t0: float | None = None) -> None:
        self.calls: list[tuple[int, int]] = []          # (bytes, sample rate)
        self.flushes = 0
        self._end = 0.0
        self._t0 = t0
        self.level_db = -40.0

    def enqueue(self, pcm16: bytes, sr: int = TTS_SR, final: bool = False) -> float:
        now = time.monotonic()
        start = max(self._end, now) if self._t0 is None else self._t0
        self._t0 = None if self._t0 is None else start + len(pcm16) / 2 / sr
        self._end = start + len(pcm16) / 2 / sr
        self.calls.append((len(pcm16), sr))
        return start

    def flush(self) -> None:
        self.flushes += 1
        self._end = 0.0

    @property
    def playing(self) -> bool:
        return time.monotonic() < self._end


class FakeTTS:
    """Streams three chunks per sentence; ``gate`` holds the stream after the first chunk."""

    def __init__(self, gate: asyncio.Event | None = None, fail_at: int | None = None) -> None:
        self.texts: list[str] = []
        self.gate = gate
        self.fail_at = fail_at
        self.closed = 0
        self.label = "fake"

    async def synth_stream(self, text: str):
        self.texts.append(text)
        try:
            for i in range(3):
                if self.fail_at == i:
                    raise RuntimeError("provider down")
                yield Speech(pcm(0.1), estimate_words(text, 0.1))
                if i == 0 and self.gate is not None:
                    await self.gate.wait()
                await asyncio.sleep(0.01)
        finally:
            self.closed += 1


class OneShotTTS:
    def __init__(self) -> None:
        self.texts: list[str] = []

    async def synth(self, text: str) -> Speech:
        self.texts.append(text)
        return Speech(pcm(0.2), estimate_words(text, 0.2))


class SpeakerHost:
    """The engine surface the speaker needs, recording what it is told."""

    def __init__(self, tts, player=None) -> None:
        self.tts, self.player = tts, player or FakePlayer()
        self.chunks, self.errors = [], []

    def speaker_chunk(self, chunk) -> None:
        self.chunks.append(chunk)

    def speaker_error(self, text, error, first) -> None:
        self.errors.append((text, error, first))


async def started(host, **kw) -> Speaker:
    sp = build_speaker(CFG, host, **kw)
    assert sp is not None
    LIVE.append(sp)
    assert await sp.start(5.0)
    return sp


@aio
async def test_two_sentences_formatted_in_order():
    host = SpeakerHost(FakeTTS())
    sp = await started(host)
    await sp.say("Pay ₹1,250 now.")
    await sp.say("Your code is 4821.")
    assert await sp.wait_done(5)
    assert host.tts.texts == ["Pay 1,250 rupees now.", "Your code is 4 8 2 1."]
    assert [c.first for c in host.chunks] == [True, False, False, True, False, False]
    assert [c.text for c in host.chunks[::3]] == host.tts.texts
    assert all(sr == TTS_SR for _, sr in host.player.calls) and len(host.player.calls) == 6
    starts = [c.start for c in host.chunks]
    assert starts == sorted(starts)
    assert abs(sp.spoken_s - sum(c.duration for c in host.chunks)) < 1e-9 and sp.spoken_s > 0.5


@aio
async def test_provider_without_streaming_gives_one_chunk_per_sentence():
    host = SpeakerHost(OneShotTTS())
    sp = await started(host)
    await sp.say("First sentence here.")
    await sp.say("Second sentence here.")
    assert await sp.wait_done(5)
    assert len(host.chunks) == 2 and all(c.first for c in host.chunks)
    assert all(c.words for c in host.chunks)


@aio
async def test_interrupt_drops_remaining_audio_and_next_say_works():
    gate = asyncio.Event()
    host = SpeakerHost(FakeTTS(gate))
    sp = await started(host)
    await sp.say("A long first sentence.")
    await sp.say("A second one queued behind it.")
    for _ in range(100):
        if host.chunks:
            break
        await asyncio.sleep(0.01)
    assert len(host.chunks) == 1
    await sp.interrupt()
    flushes = host.player.flushes
    assert flushes >= 1
    gate.set()
    await asyncio.sleep(0.2)
    assert len(host.chunks) == 1                                   # nothing more reached the player
    assert host.tts.texts == ["A long first sentence."] and host.tts.closed == 1
    await sp.say("Next works.")
    assert await sp.wait_done(5)
    assert host.tts.texts[-1] == "Next works." and len(host.chunks) == 4
    assert sp.active


@aio
async def test_first_audio_latency_logged_with_injected_clock(caplog):
    caplog.set_level(logging.INFO, logger="pipeline.speaker")
    host = SpeakerHost(FakeTTS(), FakePlayer(t0=100.35))        # audible at 100.35 on the shared clock
    stamps = [100.0]                                                # handed out once, like the bridge does
    sp = await started(host, clock=lambda: 100.5, speech_end=lambda: stamps.pop() if stamps else None)
    await sp.say("Hello there.")
    assert await sp.wait_done(5)
    assert round(sp.last_first_audio_ms) == 350
    assert "speech_end_to_first_audio_ms=350" in caplog.text
    assert caplog.text.count("speech_end_to_first_audio_ms") == 1   # once per turn
    await sp.say("Typed turn.")                                    # no stamp left: nothing logged
    assert await sp.wait_done(5)
    assert caplog.text.count("speech_end_to_first_audio_ms") == 1


@aio
async def test_stale_speech_end_is_ignored(caplog):
    caplog.set_level(logging.INFO, logger="pipeline.speaker")
    host = SpeakerHost(FakeTTS())
    sp = await started(host, clock=lambda: 500.0, speech_end=lambda: 100.0)
    await sp.say("Hello there.")
    assert await sp.wait_done(5)
    assert sp.last_first_audio_ms is None and "speech_end_to_first_audio_ms" not in caplog.text


@aio
async def test_tts_time_to_first_byte_logged(caplog):
    caplog.set_level(logging.INFO, logger="pipeline.speaker")
    host = SpeakerHost(FakeTTS())
    sp = await started(host)
    await sp.say("Hello there.")
    assert await sp.wait_done(5)
    assert "tts_ttfb_ms=" in caplog.text


def test_bridge_hands_out_the_vad_stop_once():
    eng = SimpleNamespace(state="listening", voice_respond=lambda t: True, voice_dropped=lambda: None)
    bridge = EngineBridge(eng)
    bridge._speech_end_at = 42.0
    bridge._on_final("open the sunroof")
    assert bridge.take_speech_end() == 42.0 and bridge.take_speech_end() is None


def test_build_failure_returns_none(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("no pipeline")
    monkeypatch.setattr(sm, "PipelineWorker", boom)
    assert build_speaker(CFG, SpeakerHost(FakeTTS())) is None
    assert build_speaker(CFG, SpeakerHost(None)) is None            # no provider


# ── engine on top of the speaker ─────────────────────────────────

def make_engine(tts) -> tuple[Engine, list]:
    eng = Engine.__new__(Engine)
    eng.player, eng.tts, eng.state, eng._spoken = FakePlayer(), tts, "thinking", ""
    eng.cfg, eng.closers, eng.listener, eng._turn, eng._speaker = CFG, [], None, None, None
    out: list = []
    eng.emit = lambda k, v: out.append((k, v))
    return eng, out


async def boot(eng):
    await eng._start_speaker()
    if eng.pipe_speaker is not None:
        LIVE.append(eng.pipe_speaker)


async def speak(eng, *sentences):
    q: asyncio.Queue = asyncio.Queue()
    for s in sentences:
        q.put_nowait(s)
    q.put_nowait(None)
    await eng._speak_loop(q)


def states(out):
    return [v for k, v in out if k == "state"]


@aio
async def test_engine_speaks_through_the_pipeline_then_drains():
    eng, out = make_engine(FakeTTS())
    await boot(eng)
    assert eng.pipe_speaker is not None and eng.pipe_speaker.active
    await speak(eng, "Pay ₹1,250 now.", "Safe travels.")
    assert eng.tts.texts == ["Pay 1,250 rupees now.", "Safe travels."]
    assert states(out) == ["speaking"] and not eng.player.playing   # drained before the loop returned
    assert eng.state == "speaking"
    assert eng._spoken.split() == "Pay 1,250 rupees now. Safe travels.".split()
    words = [w for k, v in out if k == "words" for w in v]
    assert [w[0] for w in words[:4]] == ["Pay", "1,250", "rupees", "now."]
    assert any(k == "level" for k, _ in out)


@aio
async def test_legacy_loop_is_unchanged_without_the_speaker():
    eng, out = make_engine(FakeTTS())
    eng.player.enqueue = lambda b, sr=TTS_SR: 0.0 + FakePlayer.enqueue(eng.player, b, sr)
    await speak(eng, "Pay ₹1,250 now.")
    assert eng.tts.texts == ["Pay ₹1,250 now."]                    # legacy path does not reformat
    assert eng.pipe_speaker is None and len(eng.player.calls) == 3


@aio
async def test_cancel_turn_interrupts_the_speaker():
    gate = asyncio.Event()
    eng, out = make_engine(FakeTTS(gate))
    await boot(eng)
    task = asyncio.create_task(speak(eng, "A long first sentence.", "Another sentence follows."))
    eng._speaker = task
    for _ in range(100):
        if eng.state == "speaking":
            break
        await asyncio.sleep(0.01)
    assert eng.state == "speaking"
    await eng._cancel_turn()
    assert task.cancelled() or task.done()
    assert eng.player.flushes >= 1 and ("lips_stop", None) in out
    gate.set()
    await asyncio.sleep(0.2)
    assert len(eng.player.calls) == 1
    await speak(eng, "Back again.")
    assert eng.tts.texts[-1] == "Back again." and len(eng.player.calls) == 4


@aio
async def test_provider_error_toasts_and_the_avatar_talks_silently():
    eng, out = make_engine(FakeTTS(fail_at=0))
    await boot(eng)
    await speak(eng, "First sentence is long enough.", "Second sentence is queued.")
    toasts = [v for k, v in out if k == "toast"]
    assert len(toasts) == 1 and toasts[0].startswith("Voice unavailable: provider down")
    assert eng.tts is None and not eng.player.calls
    assert states(out) == ["speaking"]
    assert eng._spoken.split() == "First sentence is long enough. Second sentence is queued.".split()
    words = [w[0] for k, v in out if k == "words" for w in v]
    assert words[:5] == ["First", "sentence", "is", "long", "enough."] and "queued." in words
    assert eng.pipe_speaker is not None and eng.pipe_speaker.active   # the pipeline survived
    await speak(eng, "A later sentence.")                           # legacy silent path from here on
    assert len([v for k, v in out if k == "toast"]) == 1


@aio
async def test_failure_after_first_chunk_keeps_what_was_played():
    eng, out = make_engine(FakeTTS(fail_at=2))
    await boot(eng)
    await speak(eng, "A sentence that breaks late.")
    assert len(eng.player.calls) == 2 and eng.tts is not None
    assert not [1 for k, _ in out if k == "toast"]


@aio
async def test_speaker_that_cannot_start_leaves_the_legacy_path(monkeypatch):
    class Dead:
        active = False

        async def start(self, timeout=0):
            return False

    monkeypatch.setattr(sm, "build_speaker", lambda *a, **k: Dead())
    eng, out = make_engine(FakeTTS())
    await eng._start_speaker()
    assert eng.pipe_speaker is None and eng.closers == []
    assert any(k == "toast" and "standard voice path" in v for k, v in out)
    await speak(eng, "Pay ₹1,250 now.")
    assert eng.tts.texts == ["Pay ₹1,250 now."] and len(eng.player.calls) == 3


@aio
async def test_speaker_stall_falls_back_to_the_legacy_path():
    eng, out = make_engine(FakeTTS())
    await boot(eng)
    sp = eng.pipe_speaker
    sp._done_timeout_s = 0.05
    sp._idle.clear()                                               # a sentence that never finishes
    await sp.wait_done()
    assert eng.pipe_speaker is None
    assert any(k == "toast" and "standard voice path" in v for k, v in out)
    await speak(eng, "Back on legacy.")
    assert eng.tts.texts[-1] == "Back on legacy."


def sim_engine(pipeline: str):
    cfg = Settings.load(ROOT / "tests" / "empty.env")
    cfg.raw["SIM_VOICE"] = "murmur"
    cfg.raw["VOICE_PIPELINE"] = pipeline
    out: list = []
    return Engine(cfg, lambda k, v: out.append((k, v)), Path(tempfile.mkdtemp()), sim=True), out


async def run_turn(pipeline: str):
    eng, out = sim_engine(pipeline)
    await eng.start()
    eng.submit_text("What is the weather like")
    t0 = time.monotonic()
    await asyncio.sleep(0.3)
    while (eng.state != "idle" or time.monotonic() - t0 < 1) and time.monotonic() - t0 < 60:
        await asyncio.sleep(0.1)
    piped = eng.pipe_speaker is not None
    await eng.stop()
    return out, piped


def collapse(seq):
    return [x for i, x in enumerate(seq) if i == 0 or seq[i - 1] != x]


def test_full_turn_matches_legacy_state_sequence():
    legacy, legacy_piped = asyncio.run(run_turn("legacy"))
    piped_out, piped = asyncio.run(run_turn("pipecat"))
    assert not legacy_piped and piped
    assert collapse(states(legacy)) == collapse(states(piped_out))
    assert collapse(states(piped_out))[-2:] == ["speaking", "idle"]
    assert [v for k, v in legacy if k == "reply"][-1] == [v for k, v in piped_out if k == "reply"][-1]
    assert any(k == "words" for k, _ in piped_out)
