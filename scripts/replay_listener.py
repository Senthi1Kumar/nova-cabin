#!/usr/bin/env python3
"""Feed a WAV at real-time pace through the Pipecat listener and print one line per turn.

    python scripts/replay_listener.py clip.wav [--wake] [--fake] [--slow-ms N] [--fallback parakeet|fake]

Settings come from .env (NEMOTRON_MODEL, VAD_*, WAKE_WORD). --fake swaps the recogniser for a stub that
answers every utterance with a fixed phrase, so the VAD and bridge can be checked without the model.
--wake turns the wake gate on (WAKE_WORD, or "hey nova" when unset).
--slow-ms N adds N ms of delay to every Nemotron feed, to imitate a throttled Pi. --fallback parakeet answers
slow, hot or failed turns with the local Parakeet (--fallback fake: a stub, no model needed). --hot starts
with the thermal ladder fully engaged. Each turn prints engine= (nemotron or parakeet), the reason and
speech_end_ms= (VAD stop to final text).
--partials off|auto|on sets PARAKEET_PARTIALS (partial transcripts from Parakeet re-decodes). Each turn then also prints
partials= (count), gap_ms= (mean time between partials) and cpu_s= (process CPU seconds used since the previous turn).
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import re
import sys
import time
import types
import wave
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from cabin.config import Settings  # noqa: E402
from cabin.pipeline.listener import build_listener  # noqa: E402

FRAME = 320                                    # 20 ms at 16 kHz


class StubEngine:
    """Implements the calls the bridge makes and prints each answered turn."""

    barge_in, voice_ok, handsfree = True, True, True

    def __init__(self) -> None:
        self.state = "idle"
        self.turns = 0
        self.stopped_at = 0.0
        self.thermal_flags = {"avatar_30fps": False, "short_tts": False, "map_service_off": False}
        self.last_engine = ("nemotron", "-")
        self.bridge = None
        self.partial_at: list[float] = []
        self.cpu_mark = time.process_time()

    def emit(self, kind, value) -> None:
        if kind == "user" and isinstance(value, dict) and value.get("partial") and value.get("text"):
            self.partial_at.append(time.monotonic())

    def wake_required(self) -> bool:
        return True

    def voice_started(self) -> None:
        if self.state == "idle":
            self.state = "listening"

    def voice_stopped(self) -> None:
        self.stopped_at = time.monotonic()
        self.state = "thinking"

    def voice_barge_in(self) -> None:
        pass

    def voice_respond(self, text: str) -> None:
        if self.state == "listening":
            self.voice_stopped()
        self.turns += 1
        ms = round((time.monotonic() - self.stopped_at) * 1000) if self.stopped_at else -1
        engine, reason = self.last_engine
        speech_end = round(self.bridge.last_speech_end_ms) if self.bridge and self.bridge.last_speech_end_ms else -1
        gaps = [b - a for a, b in zip(self.partial_at, self.partial_at[1:])]
        gap_ms = round(1000 * sum(gaps) / len(gaps)) if gaps else -1
        cpu = time.process_time()
        print(f"turn {self.turns}  text={text}  final_ms={ms}  engine={engine} reason={reason}  "
              f"speech_end_ms={speech_end}  partials={len(self.partial_at)} gap_ms={gap_ms} "
              f"cpu_s={cpu - self.cpu_mark:.2f}", flush=True)
        self.cpu_mark, self.partial_at = cpu, []
        self.state = "idle"

    def voice_dropped(self) -> None:
        self.state = "idle"


def install_fake_binding() -> None:
    """A recogniser that reveals one word per audio chunk of a fixed phrase."""
    words = "turn the temperature up".split()

    class Text:
        def __init__(self, c, t):
            self.committed, self.tentative = c, t

    class Update:
        committed_changed = tentative_changed = True

    class Stream:
        def __init__(self):
            self.n, self.done = 0, False

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def feed(self, samples):
            self.n += 1
            return Update()

        def text(self):
            k = min(self.n, len(words))
            if self.done:
                return Text(" ".join(words), "")
            return Text(" ".join(words[:k - 1]), words[k - 1] if k else "")

        def finalize(self):
            self.done = True

    class Session:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def stream(self, language, family):
            return Stream()

    class Model:
        def __init__(self, path):
            pass

        def session(self, n_threads):
            return Session()

    class Options:
        def __init__(self, att_context_right=None):
            pass

    mod = types.ModuleType("transcribe_cpp")
    mod.Model, mod.ParakeetStreamOptions = Model, Options
    sys.modules["transcribe_cpp"] = mod


class EngineLog(logging.Handler):
    """Remembers the engine that answered last, from the recogniser's ``stt_engine=`` log line."""

    def __init__(self, engine) -> None:
        super().__init__(logging.INFO)
        self.engine = engine

    def emit(self, record) -> None:
        m = re.match(r"stt_engine=(\w+) reason=(\S+)", record.getMessage())
        if m:
            self.engine.last_engine = m.groups()


def slow_feed(stt, delay_s: float) -> None:
    """Every Nemotron feed takes ``delay_s`` longer, on the recogniser's worker thread."""
    inner = stt._feed

    def slow(pcm16):
        time.sleep(delay_s)
        return inner(pcm16)
    stt._feed = slow


def read_wav(path: str) -> np.ndarray:
    with wave.open(path, "rb") as w:
        if w.getframerate() != 16000 or w.getsampwidth() != 2:
            sys.exit(f"{path}: need 16 kHz 16-bit PCM, got {w.getframerate()} Hz / {8 * w.getsampwidth()}-bit")
        data = np.frombuffer(w.readframes(w.getnframes()), np.int16)
        return data[:: w.getnchannels()]


async def main(args) -> int:
    settings = Settings.load()
    if args.wake and not settings.get("WAKE_WORD"):
        settings.raw["WAKE_WORD"] = "hey nova"
    elif not args.wake:
        settings.raw["WAKE_WORD"] = ""
    if args.fake:
        install_fake_binding()
        settings.raw["NEMOTRON_MODEL"] = settings.get("NEMOTRON_MODEL", "fake.gguf")
    if args.partials:
        settings.raw["PARAKEET_PARTIALS"] = args.partials
    engine = StubEngine()
    if args.hot:
        engine.thermal_flags = dict.fromkeys(engine.thermal_flags, True)
    logging.getLogger("pipeline.stt").addHandler(EngineLog(engine))
    logging.getLogger("pipeline.stt").setLevel(logging.INFO)
    fallback = None
    if args.fallback == "fake":
        fallback = lambda pcm: "turn the temperature up"            # noqa: E731
    elif args.fallback == "parakeet":
        from cabin.providers import stt_parakeet
        local = stt_parakeet.load(settings.get("PARAKEET_LIB"), settings.get("PARAKEET_MODEL"))
        if local is None:
            print("Parakeet is not available; no fallback", file=sys.stderr)
        else:
            fallback = local.transcribe_sync
    listener = build_listener(settings, engine, fallback=fallback)
    if listener is not None:
        engine.bridge = listener.bridge
        if args.slow_ms:
            slow_feed(listener.stt, args.slow_ms / 1000)
    if listener is None or not await listener.start():
        print("listener unavailable (see log above)", file=sys.stderr)
        return 1
    data = read_wav(args.wav)
    t0 = time.monotonic()
    for k, i in enumerate(range(0, len(data) - FRAME + 1, FRAME)):
        listener.push_pcm(data[i:i + FRAME].tobytes())
        await asyncio.sleep(max(0.0, t0 + (k + 1) * 0.02 - time.monotonic()))
    await asyncio.sleep(2.0)                       # let the last turn finish
    await listener.stop()
    print(f"{engine.turns} turns in {len(data) / 16000:.1f}s of audio, cpu_total_s={time.process_time():.1f}")
    return 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("wav")
    ap.add_argument("--wake", action="store_true", help="require the wake phrase")
    ap.add_argument("--fake", action="store_true", help="stub recogniser instead of Nemotron")
    ap.add_argument("--slow-ms", type=int, default=0, help="extra delay per Nemotron feed (throttled Pi)")
    ap.add_argument("--fallback", choices=["parakeet", "fake"], help="per-turn fallback recogniser")
    ap.add_argument("--hot", action="store_true", help="thermal ladder fully engaged")
    ap.add_argument("--partials", choices=["off", "auto", "on"], help="PARAKEET_PARTIALS for this run")
    ap.add_argument("-v", "--verbose", action="store_true")
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO if a.verbose else logging.WARNING, format="%(name)s %(message)s")
    sys.exit(asyncio.run(main(a)))
