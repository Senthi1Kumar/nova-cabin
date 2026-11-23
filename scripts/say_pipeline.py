#!/usr/bin/env python3
"""Speak text through the Pipecat speaker pipeline and print the time to first audio.

    python scripts/say_pipeline.py "Your OTP is 482913. Pay ₹1,250 at 10:30 AM." [--mute] [-v]

The TTS provider comes from .env (TTS_PROVIDER, PHONON_*, ...). Text is split into sentences the way the
engine does and handed to the speaker one by one. --mute (or NOVA_AUDIO_MUTE=1) runs the whole pipeline
but opens no output device. Output goes to AUDIO_OUTPUT_DEVICE, else the system default sink.
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import os
import re
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

SENT = re.compile(r"(?<=[.!?…])\s+")


class Host:
    """The engine surface the speaker needs; prints each chunk."""

    def __init__(self, tts, player) -> None:
        self.tts, self.player = tts, player
        self.t0 = 0.0
        self.first_ms: float | None = None
        self.chunks = 0
        self.errors: list = []

    def speaker_chunk(self, chunk) -> None:
        self.chunks += 1
        if self.first_ms is None:
            self.first_ms = (time.monotonic() - self.t0) * 1000
        if chunk.first:
            print(f"  speaking: {chunk.text!r}")

    def speaker_error(self, text, error, first) -> None:
        self.errors.append((text, error))
        print(f"  tts error: {error}")


async def main(a) -> int:
    if a.mute:
        os.environ["NOVA_AUDIO_MUTE"] = "1"
    import httpx
    from cabin.audio import Player, resolve_device
    from cabin.config import Settings
    from cabin.pipeline.speaker import build_speaker
    from cabin.pipeline.speech_format import format_speech
    from cabin.tts import make_tts

    cfg = Settings.load()
    async with httpx.AsyncClient(timeout=cfg.num("HTTP_TIMEOUT_S", 20)) as http:
        tts = make_tts(cfg, http)
        if tts is None:
            print("no TTS provider available (see TTS_PROVIDER in .env)")
            return 1
        player = Player(resolve_device(cfg.get("AUDIO_OUTPUT_DEVICE"), kind="output"))
        host = Host(tts, player)
        speaker = build_speaker(cfg, host)
        if speaker is None or not await speaker.start():
            print("speaker pipeline did not start")
            return 1
        sentences = [s for s in SENT.split(a.text.strip()) if s]
        print(f"provider: {tts.label}; muted: {not player.available}")
        for s in sentences:
            print(f"  text: {s!r} -> {format_speech(s)!r}")
        host.t0 = time.monotonic()
        for s in sentences:
            await speaker.say(s)
        ok = await speaker.wait_done(a.timeout)
        while player.playing:
            await asyncio.sleep(0.05)
        total = (time.monotonic() - host.t0) * 1000
        await speaker.stop()
    first = "none" if host.first_ms is None else f"{host.first_ms:.0f} ms"
    print(f"time to first audio: {first}; chunks: {host.chunks}; audio: {speaker.spoken_s:.2f} s; "
          f"wall: {total:.0f} ms; finished: {ok}")
    return 0 if ok and host.first_ms is not None else 1


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("text")
    ap.add_argument("--mute", action="store_true", help="run the pipeline without opening an output device")
    ap.add_argument("--timeout", type=float, default=60.0)
    ap.add_argument("-v", "--verbose", action="store_true")
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO if a.verbose else logging.WARNING, format="%(name)s %(message)s")
    if not a.verbose:
        from loguru import logger
        logger.remove()
    sys.exit(asyncio.run(main(a)))
