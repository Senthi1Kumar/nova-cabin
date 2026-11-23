"""Soak the turn loop: N scripted turns against tests/mock_openai.py on both LLM_PIPELINE values.

    .venv/bin/python scripts/soak_pipeline.py [-n 50] [--barge-every 5] [--only engine|pipecat]

Each run starts the local OpenAI-compatible mock (chat, tool call, compound, barge-in turns in rotation), an engine with
the real turn loop and the real speaker pipeline over a silent player, and a fake TTS; it prints p50/p95 of
first-token and first-audio and the asyncio tasks that outlive the run. Nothing leaves the machine.
"""
from __future__ import annotations

import argparse
import asyncio
import gc
import logging
import os
import statistics
import sys
import tempfile
import threading
import time
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tests")]
os.environ.setdefault("NOVA_AUDIO_MUTE", "1")
os.environ.setdefault("NOVA_CABIN_DATA", tempfile.mkdtemp(prefix="nova-cabin-soak-"))

import numpy as np  # noqa: E402

import httpx  # noqa: E402

from cabin.audio import TTS_SR  # noqa: E402
from cabin.brain import Planner  # noqa: E402
from cabin.config import Settings  # noqa: E402
from cabin.engine import Engine  # noqa: E402
from cabin.llm import ChatClient  # noqa: E402
from cabin.pipeline.speaker import build_speaker  # noqa: E402
from cabin.tools import SCHEMAS  # noqa: E402
from cabin.telemetry.spans import TurnSpans  # noqa: E402
from cabin.tts import Speech, estimate_words  # noqa: E402

TURNS = [("chat", "hello how are you"), ("tool", "any good coffee nearby"), ("compound", "set the cabin to 70 and find coffee"),
         ("chat", "tell me something fun"), ("tool", "what's the weather like")]


class SilentTTS:
    label = "fake"

    async def synth_stream(self, text):
        for _ in range(3):
            pcm = (np.ones(int(TTS_SR * 0.05)) * 1000).astype(np.int16).tobytes()
            yield Speech(pcm, estimate_words(text, 0.05))
            await asyncio.sleep(0.01)


class Player:
    level_db, gain = -40.0, 1.0

    def __init__(self):
        self._end = 0.0

    def enqueue(self, pcm16, sr=TTS_SR):
        start = max(self._end, time.monotonic())
        self._end = start + len(pcm16) / 2 / sr
        return start

    def flush(self):
        self._end = 0.0

    @property
    def playing(self):
        return time.monotonic() < self._end


def pct(xs, p):
    if not xs:
        return float("nan")
    xs = sorted(xs)
    return xs[min(len(xs) - 1, round(p / 100 * (len(xs) - 1)))]


class Tel:
    def __init__(self):
        self.recs = []

    def event(self, *_):
        pass

    def turn(self):
        return TurnSpans("soak", on_done=self.recs.append)

    def tool(self, *a, **k):
        pass

    def llm(self, *a):
        pass


class QuietServer(ThreadingHTTPServer):
    def handle_error(self, request, client_address):                 # a barge-in closes the stream mid-reply
        pass


async def soak(kind: str, n: int, barge_every: int, port: int) -> dict:
    from mock_openai import H
    server = QuietServer(("127.0.0.1", port), H)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    raw = {"LLM_PROVIDER": "openai", "OPENAI_API_KEY": "soak", "OPENAI_BASE_URL": f"http://127.0.0.1:{port}/v1",
           "OPENAI_MODEL": "mock", "LLM_PIPELINE": kind}
    cfg = Settings.load(ROOT / "tests" / "empty.env")
    cfg.raw.update(raw)
    events: list = []
    eng = Engine(cfg, lambda k, v: events.append((k, v)), Path(tempfile.mkdtemp()), sim=True)
    eng.sim = False
    eng.messages = []
    eng.tts, eng.player = SilentTTS(), Player()
    tel = eng.telemetry = Tel()
    eng.llm = ChatClient(httpx.AsyncClient(), cfg.llm())

    async def run_tool(name, args):
        await asyncio.sleep(0.05)
        card = {"kind": "places"} if name == "find_places" else None
        return {"ok": True}, card, None
    eng.tools = SimpleNamespace(schemas=SCHEMAS, captions={}, run=run_tool)
    eng.planner = Planner(eng)
    before = {t for t in asyncio.all_tasks()}
    brain = eng._make_brain() if kind == "pipecat" else None
    if kind == "pipecat":
        assert brain is not None, "no Pipecat brain for this provider"
    speaker = build_speaker(cfg, eng, brain=brain)
    assert speaker is not None and await speaker.start()
    eng.pipe_speaker = speaker
    eng.closers.append(speaker.stop)
    if brain is not None:
        eng.brain = brain
        brain.context.set_messages(eng._messages)
        brain.bind_tools()
    barges = 0
    for i in range(n):
        label, text = TURNS[i % len(TURNS)]
        eng._turn = None
        eng.submit_text(text)
        for _ in range(100):
            await asyncio.sleep(0)
            if eng._turn is not None:
                break
        if barge_every and (i + 1) % barge_every == 0:
            await asyncio.sleep(0.6)                                # speech has started; the driver cuts in
            barges += 1
            turn = eng._turn
            await eng._cancel_turn()
            try:
                await turn
            except (asyncio.CancelledError, Exception):              # noqa: BLE001
                pass
        else:
            try:
                await asyncio.wait_for(eng._turn, 30)
            except (asyncio.CancelledError, asyncio.TimeoutError):
                pass
        await asyncio.sleep(0.05)
        eng.messages[:] = eng.messages[-12:]
    for closer in list(eng.closers):
        try:
            await closer()
        except Exception:                                            # noqa: BLE001
            pass
    await asyncio.sleep(0.5)
    server.shutdown()
    gc.collect()
    leaked = [t for t in asyncio.all_tasks() if t not in before and t is not asyncio.current_task() and not t.done()]
    ft = [r["first_token_ms"] for r in tel.recs if r.get("first_token_ms") is not None]
    fa = [r["first_audio_ms"] for r in tel.recs if r.get("ttfa_ms") is not None]
    ttfa = [r["ttfa_ms"] for r in tel.recs if r.get("ttfa_ms") is not None]
    return {"kind": kind, "turns": n, "records": len(tel.recs), "barge_ins": barges, "first_token": ft, "ttfa": ttfa,
            "leaked": leaked}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("-n", type=int, default=50)
    ap.add_argument("--barge-every", type=int, default=5)
    ap.add_argument("--only", choices=("engine", "pipecat"))
    ap.add_argument("--port", type=int, default=8791)
    a = ap.parse_args()
    logging.disable(logging.CRITICAL)
    from loguru import logger
    logger.remove()
    print(f"{'path':8} {'turns':>5} {'rec':>4} {'barge':>5}  {'first_token p50/p95 ms':>24}  {'ttfa p50/p95 ms':>24}  leaked")
    for i, kind in enumerate([a.only] if a.only else ["engine", "pipecat"]):
        res = asyncio.run(soak(kind, a.n, a.barge_every, a.port + i))
        ft, fa = res["first_token"], res["ttfa"]
        print(f"{kind:8} {res['turns']:>5} {res['records']:>4} {res['barge_ins']:>5}  "
              f"{pct(ft, 50):>11.0f} /{pct(ft, 95):>9.0f}  {pct(fa, 50):>11.0f} /{pct(fa, 95):>9.0f}  {len(res['leaked'])}")
        for t in res["leaked"][:5]:
            print("   leaked:", t.get_name(), getattr(t.get_coro(), "__qualname__", t.get_coro()))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
