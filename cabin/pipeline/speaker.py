"""The speaking half of the engine as a Pipecat pipeline.

    engine sentences -> SpeechFormat -> CabinTTSService -> PlayerSink -> Player (the device)

The engine keeps reasoning, sentence vetting, the UI and tracing; it hands each vetted sentence to
``Speaker.say`` and hears back, per audio chunk, when and how long it plays (``speaker_chunk``) so avatar
lip sync, captions and state keep their own clock. With a LiveKit room, a ``RoomSink`` follows ``PlayerSink``.
"""
from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from collections.abc import Callable
from typing import Protocol

from pipecat.frames.frames import InterruptionFrame, LLMRunFrame, MetricsFrame, TTSSpeakFrame
from pipecat.metrics.metrics import TTFBMetricsData
from pipecat.observers.base_observer import BaseObserver, FramePushed
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.worker import PipelineParams, PipelineWorker
from pipecat.workers.runner import WorkerRunner

from ..audio import TTS_SR
from ..config import Settings
from ..telemetry import otel
from .brain import BrainTurn, TurnTail
from .listener import ErrorLogger
from .observers import user_bot_latency
from .player_sink import AudioChunk, PlayerSink, SentenceDoneFrame
from .room import RoomSink
from .speech_format import SpeechFormat
from .tts_service import CabinTTSService

log = logging.getLogger("pipeline.speaker")

START_TIMEOUT_S = 15.0
INTERRUPT_TIMEOUT_S = 1.0
DONE_TIMEOUT_S = 60.0
# A voice-activity stop older than this belongs to a turn that never spoke (typed text, dropped turn).
STAMP_MAX_AGE_S = 30.0


class SpeakerEngine(Protocol):
    """What the speaker needs from the engine."""

    tts: object
    player: object

    def speaker_chunk(self, chunk: AudioChunk) -> None: ...
    def speaker_error(self, text: str, error: Exception | None, first: bool) -> None: ...


class _TtfbLogger(BaseObserver):
    def __init__(self) -> None:
        super().__init__()
        self._seen: deque[int] = deque(maxlen=64)

    async def on_push_frame(self, data: FramePushed) -> None:
        # A frame is pushed once per stage it crosses, interleaved with other metrics frames.
        if isinstance(data.frame, MetricsFrame) and data.frame.id not in self._seen:
            self._seen.append(data.frame.id)
            for m in data.frame.data:
                if isinstance(m, TTFBMetricsData):
                    log.info("tts_ttfb_ms=%d", round(m.value * 1000))


class Speaker:
    def __init__(self, worker: PipelineWorker, tts: CabinTTSService, sink: PlayerSink,
                 *, engine: SpeakerEngine, clock: Callable[[], float] = time.monotonic,
                 speech_end: Callable[[], float | None] | None = None,
                 done_timeout_s: float = DONE_TIMEOUT_S,
                 on_failure: Callable[[Speaker], None] | None = None) -> None:
        self.worker, self.tts, self.sink = worker, tts, sink
        self._engine = engine
        self._clock = clock
        self._speech_end = speech_end
        self._done_timeout_s = done_timeout_s
        self._on_failure = on_failure
        self._runner: WorkerRunner | None = None
        self._run_task: asyncio.Task | None = None
        self._outstanding: set[int] = set()
        self._next_id = 0
        self._idle = asyncio.Event()
        self._idle.set()
        self._interrupted: asyncio.Event | None = None
        self._turn_open = False
        self._turn_stamp: float | None = None
        self.interrupts = 0                  # interruptions so far; a turn compares it to know it was cut off
        self.spoken_s = 0.0                  # audio handed to the player this turn
        self.audio_end_at = 0.0              # audible end of the last chunk, on the Player clock
        self.last_first_audio_ms: float | None = None
        self.started = False
        self.failed = False

    @property
    def active(self) -> bool:
        return self.started and not self.failed

    async def start(self, timeout: float = START_TIMEOUT_S) -> bool:
        started = asyncio.Event()

        @self.worker.event_handler("on_pipeline_started")
        async def _started(worker, frame):
            started.set()

        self._runner = WorkerRunner(handle_sigint=False, handle_sigterm=False)
        await self._runner.add_workers(self.worker)
        self._run_task = asyncio.create_task(self._run())
        try:
            await asyncio.wait_for(started.wait(), timeout)
        except asyncio.TimeoutError:
            log.error("speaker pipeline did not start within %.0fs", timeout)
            await self.stop()
            return False
        self.started = True
        return True

    async def _run(self) -> None:
        try:
            await self._runner.run()
        except asyncio.CancelledError:
            raise
        except Exception:                                            # noqa: BLE001
            log.exception("speaker pipeline crashed")
        if self.started and self._run_task is not None:              # ended without stop()
            self._fail("speaker pipeline ended")

    def _fail(self, why: str) -> None:
        if self.failed:
            return
        log.error("%s; speech is back on the legacy path", why)
        self.failed = True
        self._outstanding.clear()
        self._idle.set()
        if self._on_failure is not None:
            self._on_failure(self)

    # ── speaking ─────────────────────────────────────────────────
    def _open_sentence(self) -> int:
        if not self._turn_open:
            self._turn_open = True
            self.spoken_s = 0.0
            self._turn_stamp = self._take_stamp()
        self._next_id += 1
        sid = self._next_id
        self._outstanding.add(sid)
        self._idle.clear()
        return sid

    async def say(self, text: str) -> None:
        """Queue one vetted sentence; returns once it is in the pipeline, not when it has played."""
        sid = self._open_sentence()
        await self.worker.queue_frames([TTSSpeakFrame(text, append_to_context=False), SentenceDoneFrame(sentence_id=sid)])

    async def respond(self) -> int:
        """Run the model over the context; ``wait_done`` returns once the sentence id this returns is done.

        The caller closes it: a turn may take several model rounds (each tool round ends in another one), so the
        pipeline stage that sees the last round end queues the ``SentenceDoneFrame`` behind that round's speech."""
        sid = self._open_sentence()
        await self.worker.queue_frame(LLMRunFrame())
        return sid

    async def wait_done(self, timeout: float | None = None) -> bool:
        """Return once every queued sentence has been synthesised and handed to the player."""
        try:
            await asyncio.wait_for(self._idle.wait(), self._done_timeout_s if timeout is None else timeout)
            return True
        except asyncio.TimeoutError:
            self._fail("speaker pipeline stalled")
            return False
        finally:
            self._turn_open = False

    async def interrupt(self) -> None:
        """Drop queued text and audio now; the next ``say`` starts clean."""
        self.interrupts += 1
        self._outstanding.clear()
        self._idle.set()
        self._turn_open = False
        self.spoken_s = 0.0
        if not self.active:
            return
        self.sink.dropping = True
        self._engine.player.flush()
        self._interrupted = event = asyncio.Event()
        try:
            await self.worker.queue_frame(InterruptionFrame())
            await asyncio.wait_for(event.wait(), INTERRUPT_TIMEOUT_S)
        except asyncio.TimeoutError:
            log.warning("interruption did not reach the player sink within %.1fs", INTERRUPT_TIMEOUT_S)
        finally:
            self.sink.dropping = False
            self._interrupted = None

    # ── sink callbacks ───────────────────────────────────────────
    def _chunk(self, chunk: AudioChunk) -> None:
        if self._turn_stamp is not None:
            ms = (chunk.start - self._turn_stamp) * 1000
            self._turn_stamp = None
            self.last_first_audio_ms = ms
            log.info("speech_end_to_first_audio_ms=%d", round(ms))
        self.spoken_s += chunk.duration
        self.audio_end_at = max(self.audio_end_at, chunk.start + chunk.duration)
        try:
            self._engine.speaker_chunk(chunk)
        except Exception:                                            # noqa: BLE001
            log.exception("engine rejected an audio chunk")

    def _sentence_done(self, sid: int) -> None:
        self._outstanding.discard(sid)
        if not self._outstanding:
            self._idle.set()

    def _flushed(self) -> None:
        if self._interrupted is not None:
            self._interrupted.set()

    def _take_stamp(self) -> float | None:
        stamp = self._speech_end() if self._speech_end is not None else None
        if stamp is None or self._clock() - stamp > STAMP_MAX_AGE_S:
            return None
        return stamp

    async def stop(self) -> None:
        self.started = False
        task, self._run_task = self._run_task, None
        self._outstanding.clear()
        self._idle.set()
        if task is None:
            return
        try:
            await self.worker.stop_when_done()
            await asyncio.wait_for(task, 5.0)
        except Exception:                                            # noqa: BLE001
            task.cancel()
            try:
                await self.worker.cancel()
            except Exception:                                        # noqa: BLE001
                pass


def build_speaker(settings: Settings, engine: SpeakerEngine, *, clock: Callable[[], float] = time.monotonic,
                  speech_end: Callable[[], float | None] | None = None,
                  on_failure: Callable[[Speaker], None] | None = None,
                  fmt: Callable[[str], str] | None = None, room=None, brain: BrainTurn | None = None) -> Speaker | None:
    """Assemble the output pipeline, or return None (reason logged) when it cannot be built.

    ``room`` (a ``RoomOutput``) gets a copy of the audio after the player; ``speech_end`` returns the monotonic time the driver's speech last ended (and forgets it), for the
    ``speech_end_to_first_audio_ms`` log; ``on_failure`` is called when a started speaker stops working.
    ``brain`` puts the LLM stages in front of the speech stages (see ``pipeline/brain.py``)."""
    provider = getattr(engine, "tts", None)
    if provider is None:
        log.info("no TTS provider; the speaker pipeline is not built")
        return None
    try:
        holder: dict[str, Speaker] = {}
        tts = CabinTTSService(provider, on_error=lambda *a: engine.speaker_error(*a))
        sink = PlayerSink(engine.player,
                          on_chunk=lambda c: holder["s"]._chunk(c),
                          on_sentence_done=lambda i: holder["s"]._sentence_done(i),
                          on_interrupted=None if brain else lambda: holder["s"]._flushed())
        stages = [SpeechFormat(fmt) if fmt else SpeechFormat(), tts, sink]
        if room is not None:
            stages.append(RoomSink(room))
        if brain is not None:
            head, tail = brain.stages()
            stages = [*head, *stages, *tail, TurnTail(lambda: holder["s"]._flushed()), brain.ui_stage()]
        pipeline = Pipeline(stages)
        params = PipelineParams(audio_out_sample_rate=TTS_SR, enable_metrics=True, enable_usage_metrics=bool(brain))
        observers = [ErrorLogger(), _TtfbLogger()]
        if brain is not None:
            observers += [brain.metrics, user_bot_latency()]
        worker = PipelineWorker(pipeline, params=params, observers=observers,
                                cancel_on_idle_timeout=False, **otel.worker_kwargs("speaker"))
        otel.attach(worker, "speaker")
        speaker = Speaker(worker, tts, sink, engine=engine, clock=clock, speech_end=speech_end,
                          done_timeout_s=settings.num("TTS_DONE_TIMEOUT_S", DONE_TIMEOUT_S), on_failure=on_failure)
        holder["s"] = speaker
        if brain is not None:
            brain.speaker = speaker
    except Exception:                                                # noqa: BLE001
        log.exception("could not build the Pipecat speaker; using the legacy speech path")
        return None
    return speaker


__all__ = ["Speaker", "SpeakerEngine", "build_speaker"]
