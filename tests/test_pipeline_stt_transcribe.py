"""TranscribeCppSTTService against a fake ``transcribe_cpp``; the real library is exercised on the Pi."""
import asyncio
import functools
import logging
import sys
import threading
import types

import pytest
from pipecat.frames.frames import (
    CancelFrame,
    ErrorFrame,
    InputAudioRawFrame,
    InterimTranscriptionFrame,
    InterruptionFrame,
    TranscriptionFrame,
    VADUserStartedSpeakingFrame,
    VADUserStoppedSpeakingFrame,
)
from pipecat.tests.utils import SleepFrame, run_test

from cabin.pipeline.stt_transcribe import TranscribeCppSTTService


def aio(fn):
    """The suite runs coroutines with asyncio.run rather than an async pytest plugin."""
    @functools.wraps(fn)
    def wrapper(*a, **kw):
        return asyncio.run(fn(*a, **kw))
    return wrapper


class _Text:
    def __init__(self, committed, tentative):
        self.committed, self.tentative = committed, tentative


class _Update:
    def __init__(self, changed):
        self.committed_changed = self.tentative_changed = changed


class FakeStream:
    """Each feed reveals one more scripted word: the newest is tentative, the rest committed."""

    def __init__(self, owner, words):
        self.owner, self.words, self.fed = owner, words, 0
        self.committed = ""
        self.tentative = ""

    def __enter__(self):
        self.owner.events.append("open")
        return self

    def __exit__(self, *exc):
        self.owner.events.append("close")
        self.owner.active = None

    def feed(self, samples):
        assert samples.dtype.name == "float32" and abs(samples).max() <= 1.0
        self.owner.events.append(("feed", threading.current_thread().name, len(samples)))
        self.owner.fed_samples.append(samples)
        if self.owner.fail_feed_at == len(self.owner.fed_samples):
            raise RuntimeError("decoder exploded")
        self.fed += 1
        shown = self.words[: self.fed]
        self.committed, self.tentative = " ".join(shown[:-1]), (shown[-1] if shown else "")
        return _Update(bool(shown))

    def text(self):
        return _Text(self.committed, self.tentative)

    def finalize(self):
        self.owner.events.append("finalize")
        self.committed, self.tentative = " ".join(self.words), ""


class FakeSession:
    def __init__(self, owner):
        self.owner = owner

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.owner.events.append("session_closed")

    def stream(self, language, family):
        self.owner.stream_args.append((language, family.att_context_right))
        words = self.owner.scripts.pop(0) if self.owner.scripts else []
        self.owner.active = FakeStream(self.owner, words)
        return self.owner.active


class FakeTranscribe(types.ModuleType):
    def __init__(self):
        super().__init__("transcribe_cpp")
        self.events, self.stream_args, self.fed_samples, self.scripts = [], [], [], []
        self.fail_feed_at = None
        self.active = None
        self.paths = []
        outer = self

        class Model:
            def __init__(self, path):
                outer.paths.append(path)

            def session(self, n_threads):
                outer.n_threads = n_threads
                return FakeSession(outer)

        class ParakeetStreamOptions:
            def __init__(self, att_context_right=None):
                self.att_context_right = att_context_right

        self.Model, self.ParakeetStreamOptions = Model, ParakeetStreamOptions


@pytest.fixture
def fake(monkeypatch):
    mod = FakeTranscribe()
    monkeypatch.setitem(sys.modules, "transcribe_cpp", mod)
    return mod


def pcm(n_frames=1, value=1000):
    return InputAudioRawFrame(audio=(value).to_bytes(2, "little", signed=True) * 1280 * n_frames,
                              sample_rate=16000, num_channels=1)


def utterance(n_audio):
    return [VADUserStartedSpeakingFrame(start_secs=0.2), *[pcm() for _ in range(n_audio)],
            VADUserStoppedSpeakingFrame(stop_secs=0.2)]


async def run(frames, **kw):
    svc = TranscribeCppSTTService(model_path="/models/nemotron.gguf", **{"warm_up": False, **kw})
    down, up = await run_test(svc, frames_to_send=frames)
    return svc, down, up


def of(frames, kind):
    return [f for f in frames if isinstance(f, kind)]


@aio
async def test_interims_grow_then_one_final(fake):
    fake.scripts = [["turn", "the", "temperature", "up"]]
    _, down, _ = await run(utterance(4))
    interims = [f.text for f in of(down, InterimTranscriptionFrame)]
    assert interims == ["turn", "turn the", "turn the temperature", "turn the temperature up"]
    finals = of(down, TranscriptionFrame)
    assert [f.text for f in finals] == ["turn the temperature up"]
    assert finals[0].finalized
    assert down.index(finals[0]) > max(down.index(f) for f in of(down, InterimTranscriptionFrame))


@aio
async def test_model_and_stream_options(fake):
    fake.scripts = [["hello"]]
    await run(utterance(1), n_threads=3, language="en-GB", att_context_right=2)
    assert fake.paths == ["/models/nemotron.gguf"]
    assert fake.n_threads == 3
    assert fake.stream_args == [("en-GB", 2)]


@aio
async def test_default_lookahead_is_model_default(fake):
    fake.scripts = [["hello"]]
    await run(utterance(1))
    assert fake.stream_args == [("en-US", None)]


@aio
async def test_entity_fix_applied_to_final_only(fake):
    fake.scripts = [["take", "me", "to", "bob", "a", "guys", "please"]]
    _, down, _ = await run(utterance(2), vocabulary=lambda: ["Boba Guys"])
    assert of(down, TranscriptionFrame)[0].text == "take me to Boba Guys please"


@aio
async def test_vocabulary_list(fake):
    fake.scripts = [["take", "me", "to", "bob", "a", "guys"]]
    _, down, _ = await run(utterance(1), vocabulary=["Boba Guys"])
    assert of(down, TranscriptionFrame)[0].text == "take me to Boba Guys"


@aio
async def test_second_utterance_starts_clean(fake):
    fake.scripts = [["first", "thing"], ["second", "one"]]
    _, down, _ = await run(utterance(2) + [SleepFrame(0.05)] + utterance(2))
    assert [f.text for f in of(down, TranscriptionFrame)] == ["first thing", "second one"]
    assert not any("first" in f.text for f in of(down, InterimTranscriptionFrame)[2:])
    assert fake.events.count("open") == 2 and fake.events.count("close") == 2


@aio
async def test_preroll_audio_reaches_stream(fake):
    fake.scripts = [["hi"]]
    frames = [pcm(value=7), pcm(value=7), *utterance(1)]
    await run(frames)
    first = fake.fed_samples[0]
    assert len(first) == 2 * 1280 and abs(first[0] - 7 / 32768) < 1e-6
    assert len(fake.fed_samples) == 2


@aio
async def test_audio_without_speech_is_not_fed(fake):
    _, down, _ = await run([pcm(), pcm()])
    assert fake.fed_samples == [] and not of(down, TranscriptionFrame)


@aio
async def test_empty_final_pushes_nothing(fake):
    fake.scripts = [[]]
    _, down, up = await run(utterance(1))
    assert not of(down, TranscriptionFrame) and not of(up, ErrorFrame)


@aio
async def test_feeds_are_ordered_on_one_worker_thread(fake):
    fake.scripts = [["a", "b", "c", "d", "e", "f"]]
    frames = [VADUserStartedSpeakingFrame(start_secs=0.2)]
    frames += [pcm(value=i + 1) for i in range(6)] + [VADUserStoppedSpeakingFrame(stop_secs=0.2)]
    await run(frames)
    values = [round(s[0] * 32768) for s in fake.fed_samples]
    assert values == [1, 2, 3, 4, 5, 6]
    threads = {e[1] for e in fake.events if isinstance(e, tuple)}
    assert len(threads) == 1 and threading.main_thread().name not in threads


@aio
async def test_feed_error_pushes_error_and_pipeline_continues(fake):
    fake.scripts = [["one", "two", "three"], ["next", "words"]]
    fake.fail_feed_at = 2
    _, down, up = await run(utterance(3) + [SleepFrame(0.05)] + utterance(2))
    errors = of(up, ErrorFrame)
    assert len(errors) == 1 and not errors[0].fatal
    assert [f.text for f in of(down, TranscriptionFrame)] == ["next words"]
    assert fake.events.count("open") == fake.events.count("close") == 2


@aio
async def test_model_load_failure_is_an_error_not_a_crash(monkeypatch):
    broken = types.ModuleType("transcribe_cpp")

    def boom(path):
        raise OSError("no such model")
    broken.Model = boom
    monkeypatch.setitem(sys.modules, "transcribe_cpp", broken)
    _, down, up = await run(utterance(2))
    assert len(of(up, ErrorFrame)) == 1 and not of(down, TranscriptionFrame)


@aio
async def test_interruption_while_speaking_keeps_utterance(fake):
    fake.scripts = [["keep", "going", "now"]]
    frames = [VADUserStartedSpeakingFrame(start_secs=0.2), pcm(), InterruptionFrame(), pcm(), pcm(),
              VADUserStoppedSpeakingFrame(stop_secs=0.2)]
    _, down, _ = await run(frames)
    assert [f.text for f in of(down, TranscriptionFrame)] == ["keep going now"]


@aio
async def test_interruption_when_idle_drops_preroll(fake):
    fake.scripts = [["fresh"]]
    frames = [pcm(value=9), SleepFrame(0.05), InterruptionFrame(), SleepFrame(0.05), *utterance(1)]
    await run(frames)
    assert len(fake.fed_samples) == 1      # no pre-interruption audio replayed


@aio
async def test_cancel_closes_open_stream(fake):
    fake.scripts = [["half", "said"]]
    svc = TranscribeCppSTTService(model_path="m", warm_up=False)
    await run_test(svc, frames_to_send=[VADUserStartedSpeakingFrame(start_secs=0.2), pcm(), SleepFrame(0.05),
                                        CancelFrame()], send_end_frame=False)
    assert fake.events.count("open") == fake.events.count("close") == 1
    assert fake.events[-1] == "session_closed"


@aio
async def test_logs_final_latency(fake, caplog):
    fake.scripts = [["hello", "there"]]
    with caplog.at_level(logging.INFO, logger="pipeline.stt"):
        await run(utterance(2))
    assert any(r.getMessage().startswith("stt_final_ms=") for r in caplog.records)


def test_from_settings(monkeypatch):
    from cabin.config import Settings
    assert TranscribeCppSTTService.from_settings(Settings({})) is None
    svc = TranscribeCppSTTService.from_settings(Settings({"NEMOTRON_MODEL": "/m.gguf", "NEMOTRON_THREADS": "3",
                                                          "TRANSCRIBE_LIBRARY": "/lib/libtranscribe.so"}))
    assert (svc._model_path, svc._n_threads, svc._language) == ("/m.gguf", 3, "en-US")
    import os
    assert os.environ["TRANSCRIBE_LIBRARY"] == "/lib/libtranscribe.so"
    monkeypatch.delenv("TRANSCRIBE_LIBRARY")


def test_load_warms_up_with_one_silent_stream(monkeypatch):
    fake = FakeTranscribe()
    monkeypatch.setitem(sys.modules, "transcribe_cpp", fake)
    svc = TranscribeCppSTTService(model_path="m")
    svc._load()
    assert fake.events[:2] == ["open", ("feed", fake.events[1][1], 16000)]
    assert fake.events[2:4] == ["finalize", "close"] and svc._stream is None
