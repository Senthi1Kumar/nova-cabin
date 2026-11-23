"""Pseudo-streaming Parakeet: the pure prefix stabiliser and the partial loop inside the STT service."""
import asyncio
import logging
import sys
import time

from pipecat.frames.frames import (
    InputAudioRawFrame,
    InterimTranscriptionFrame,
    TranscriptionFrame,
    VADUserStartedSpeakingFrame,
    VADUserStoppedSpeakingFrame,
)
from pipecat.tests.utils import SleepFrame, run_test
from test_pipeline_stt_fallback import Fallback, engine_lines, fake, finals  # noqa: F401
from test_pipeline_stt_transcribe import aio, of, pcm

from cabin.pipeline.pseudo_stream import PrefixStabilizer
from cabin.pipeline.stt_transcribe import TranscribeCppSTTService


def test_stabiliser_commits_after_two_agreeing_decodes_and_never_retracts():
    s = PrefixStabilizer()
    assert s.update("turn the") == "turn the" and s.committed == ""
    assert s.update("turn the temp") == "turn the temp" and s.committed == "turn the"
    assert s.update("turn a temperature up") == "turn the temperature up"   # committed words stay, tail follows
    assert s.committed == "turn the"
    assert s.update("turn a temperature up") is None
    s.update("Turn the Temperature, up!")
    assert s.committed.startswith("turn the")


def test_stabiliser_ignores_empty_decodes():
    s = PrefixStabilizer()
    assert s.update("") is None


class Growing:
    """Fallback that reveals one more word per call, so partials grow while the turn runs."""

    def __init__(self, words, delay=0.0):
        self.words, self.delay, self.calls, self.sizes = words, delay, 0, []

    def __call__(self, pcm16: bytes) -> str:
        self.calls += 1
        self.sizes.append(len(pcm16))
        time.sleep(self.delay)
        return " ".join(self.words[:self.calls])


def speaking(n, gap):
    return [VADUserStartedSpeakingFrame(start_secs=0.2), *sum(([pcm(), SleepFrame(gap)] for _ in range(n)), [])]


async def run(fb, frames, mode="auto", hot=True, **kw):
    svc = TranscribeCppSTTService(model_path="m", warm_up=False, fallback=fb, hot=lambda: hot,
                                  parakeet_partials=mode, partial_every_s=0.1, **kw)
    down, up = await run_test(svc, frames_to_send=frames)
    return svc, down, up


@aio
async def test_hot_turn_emits_growing_partials_then_the_final(fake):
    fb = Growing("turn the temperature up please".split())
    frames = speaking(12, 0.12) + [VADUserStoppedSpeakingFrame(stop_secs=0.2), SleepFrame(0.3)]
    _, down, _ = await run(fb, frames)
    interims = [f.text for f in of(down, InterimTranscriptionFrame)]
    assert len(interims) >= 2 and interims[0].split()[0] == "turn"
    assert all(len(b.split()) >= len(a.split()) for a, b in zip(interims, interims[1:]))
    assert len(finals(down)) == 1
    # decodes see a growing buffer
    assert fb.sizes == sorted(fb.sizes) and fb.sizes[-1] > fb.sizes[0]


@aio
async def test_partials_off_and_auto_on_a_cool_turn_do_nothing(fake):
    fake.scripts = [["x", "y"]]
    fb = Growing(["a", "b", "c"])
    frames = speaking(4, 0.12) + [VADUserStoppedSpeakingFrame(stop_secs=0.2), SleepFrame(0.3)]
    _, down, _ = await run(fb, frames, mode="off")
    assert not [f for f in of(down, InterimTranscriptionFrame)]
    fb2 = Growing(["a", "b", "c"])
    await run(fb2, speaking(4, 0.12) + [VADUserStoppedSpeakingFrame(stop_secs=0.2), SleepFrame(0.6)], mode="auto",
              hot=False, backlog_limit_ms=10_000)
    assert fb2.calls == 0                  # Nemotron answered; Parakeet never ran


@aio
async def test_no_interim_after_the_final_and_the_final_is_not_held_up(fake, caplog):
    fb = Growing(["one", "two", "three", "four", "five", "six"], delay=0.05)
    frames = speaking(5, 0.12) + [VADUserStoppedSpeakingFrame(stop_secs=0.2), SleepFrame(0.5)]
    with caplog.at_level(logging.INFO, logger="pipeline.stt"):
        _, down, _ = await run(fb, frames)
    order = [type(f).__name__ for f in down if isinstance(f, (InterimTranscriptionFrame, TranscriptionFrame))]
    assert order[-1] == "TranscriptionFrame" and order.count("TranscriptionFrame") == 1
    assert engine_lines(caplog) == ["stt_engine=parakeet reason=thermal"]


@aio
async def test_no_decode_when_no_new_audio(fake):
    fb = Growing(["a", "b", "c", "d"])
    frames = [VADUserStartedSpeakingFrame(start_secs=0.2), pcm(), SleepFrame(0.6),
              VADUserStoppedSpeakingFrame(stop_secs=0.2), SleepFrame(0.3)]
    await run(fb, frames)
    assert fb.calls <= 3                 # one buffer, one partial, one final; idle ticks decode nothing


@aio
async def test_on_mode_runs_partials_for_a_nemotron_turn_but_shows_them_only_when_diverted(fake):
    fake.scripts = [["x", "y", "z"]]
    fb = Growing(["a", "b"])
    frames = speaking(3, 0.12) + [VADUserStoppedSpeakingFrame(stop_secs=0.2), SleepFrame(0.4)]
    _, down, _ = await run(fb, frames, mode="on", hot=False, backlog_limit_ms=10_000)
    texts = [f.text for f in of(down, InterimTranscriptionFrame)]
    assert all(t in ("x", "x y", "x y z") for t in texts)        # Nemotron's own, none of Parakeet's
