"""Streaming speech-to-text for Pipecat: NVIDIA Nemotron ASR through transcribe.cpp.

Audio is fed to the recogniser while the driver is still speaking, so the final transcript is ready
shortly after the VAD reports the end of speech. The recogniser takes no vocabulary, so the final
text goes through the same on-screen-name repair as the Parakeet provider.
"""
from __future__ import annotations

import asyncio
import logging
import os
import time
from collections.abc import AsyncGenerator, Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

import numpy as np
from pipecat.frames.frames import (
    CancelFrame,
    EndFrame,
    ErrorFrame,
    Frame,
    InputAudioRawFrame,
    InterimTranscriptionFrame,
    InterruptionFrame,
    StartFrame,
    TranscriptionFrame,
    VADUserStartedSpeakingFrame,
    VADUserStoppedSpeakingFrame,
)
from pipecat.processors.frame_processor import FrameDirection
from pipecat.services.settings import STTSettings
from pipecat.services.stt_service import STTService
from pipecat.utils.time import time_now_iso8601

from ..providers.stt_parakeet import fix_entity_names
from .pseudo_stream import MAX_PARTIAL_S, MIN_NEW_AUDIO_S, PARTIAL_EVERY_S, PrefixStabilizer

log = logging.getLogger("pipeline.stt")

SAMPLE_RATE = 16000
# The VAD confirms speech a few hundred ms after it began; audio from before that is replayed into the stream.
PREROLL_S = 0.5
PREROLL_BYTES = int(PREROLL_S * SAMPLE_RATE) * 2
# Measured speech-end to final-text latency at two threads, with headroom for the turn strategies.
TTFS_P99_S = 0.35

# Audio queued in front of the recogniser beyond this at the end of speech sends the turn to the fallback.
BACKLOG_LIMIT_MS = 1000  # Nemotron decodes in ~0.5 s chunks, so up to one chunk queued is normal
# Final text later than this after the end of speech starts the fallback in parallel.
FINAL_TIMEOUT_S = 0.6
BYTES_PER_MS = SAMPLE_RATE * 2 // 1000

Vocabulary = Callable[[], Iterable[str]] | Iterable[str] | None


@dataclass(eq=False)
class _Turn:
    """One utterance, from the speech start to its transcript. Created and decided on the event loop."""

    pcm: bytearray = field(default_factory=bytearray)   # whole turn incl. pre-roll, kept for the fallback
    skip: bool = False          # Nemotron is not used (or no longer needed): its feeds are skipped
    reason: str = "-"           # why the fallback answers: backlog | thermal | error | timeout
    errored: bool = False
    stopped: bool = False       # the speech stop has been queued
    speech_end_at: float | None = None   # VAD decision time of the stop (``vad_stopped_at``) for the bridge metric
    done: bool = False          # a transcript for this turn has been settled; later ones are ignored
    task: asyncio.Task | None = None
    watchdog: asyncio.TimerHandle | None = None
    partials: asyncio.Task | None = None   # re-decodes the growing buffer for on-screen partials


class TranscribeCppSTTService(STTService):
    """Streaming Nemotron recogniser. Needs ``VADUserStartedSpeakingFrame`` / ``VADUserStoppedSpeakingFrame``
    from a VAD earlier in the pipeline: they open and finalize the stream for each utterance.

    With a ``fallback`` (``pcm16 -> text``, run on its own thread) each turn can be answered by another
    recogniser instead. The engine is chosen when the speech stop enters this service's input queue,
    before the audio queued ahead of it has been fed: the stop frame is processed only after every
    queued frame, so waiting for that would hide the delay it is meant to avoid.

    * audio queued but not yet fed exceeds ``backlog_limit_ms``, ``hot()`` is true, or Nemotron
      raised an error in this turn: the buffered turn goes to the fallback and the Nemotron stream is dropped;
    * Nemotron's text is not there ``final_timeout_s`` after the stop: the fallback runs in parallel and
      the first text to arrive is used.
    """

    def __init__(
        self,
        *,
        model_path: str,
        n_threads: int = 2,
        language: str = "en-US",
        att_context_right: int | None = None,
        vocabulary: Vocabulary = None,
        library: str | None = None,
        warm_up: bool = True,
        ttfs_p99_latency: float = TTFS_P99_S,
        fallback: Callable[[bytes], str] | None = None,
        hot: Callable[[], bool] | None = None,
        backlog_limit_ms: float = BACKLOG_LIMIT_MS,
        final_timeout_s: float = FINAL_TIMEOUT_S,
        parakeet_partials: str = "off",
        partial_every_s: float = PARTIAL_EVERY_S,
        on_turn_audio: Callable[[bytes], object] | None = None,
        **kwargs,
    ) -> None:
        super().__init__(ttfs_p99_latency=ttfs_p99_latency,
                         settings=STTSettings(model=os.path.basename(model_path), language=None), **kwargs)
        self._model_path = model_path
        self._n_threads = n_threads
        self._language = language
        # None keeps the model's default lookahead; 0 cannot keep up with real time on the Pi.
        self._att_context_right = att_context_right
        self._warm_up_on_load = warm_up
        self._vocabulary_source = vocabulary
        if library:
            os.environ["TRANSCRIBE_LIBRARY"] = library
        self._load_error: Exception | None = None
        self._tc = None
        self._session_cm = None
        self._session = None
        self._stream_cm = None
        self._stream = None
        self._last_interim = ""
        self._preroll = bytearray()
        self._fallback = fallback
        self._hot = hot
        self._backlog_limit_ms = backlog_limit_ms
        self._final_timeout_s = final_timeout_s
        # off | auto (partials only for a turn Parakeet answers from its start) | on (also decoded while Nemotron
        # leads; shown once the turn is handed to Parakeet)
        self._partials_mode = parakeet_partials
        self._partial_every_s = partial_every_s
        self._on_turn_audio = on_turn_audio       # called with each finished turn's PCM
        self._rolling = bytearray()               # queue-side pre-roll for the fallback's copy of the turn
        self._q_turn: _Turn | None = None         # turn whose stop has not been queued yet
        self._p_turn: _Turn | None = None         # turn being processed
        self._pending_bytes = 0                   # audio queued in front of the recogniser, not yet fed
        self._tasks: set[asyncio.Task] = set()
        self._fallback_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="stt-fallback")
        self.last_audio_at: float | None = None   # monotonic time the last audio frame finished processing
        # Feeding is CPU-bound and the binding is single-threaded: one worker thread keeps every call
        # off the event loop and in order.
        self._worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="transcribe")

    @classmethod
    def from_settings(cls, settings, **kwargs) -> TranscribeCppSTTService | None:
        """Build from the ``NEMOTRON_*`` / ``TRANSCRIBE_LIBRARY`` keys; None when no model is configured."""
        cfg = settings.nemotron()
        if not cfg:
            return None
        policy = settings.stt_fallback()
        return cls(**cfg, backlog_limit_ms=policy["backlog_ms"], final_timeout_s=policy["final_timeout_s"],
                   parakeet_partials=policy["parakeet_partials"], **kwargs)

    def set_fallback(self, fallback: Callable[[bytes], str] | None, hot: Callable[[], bool] | None = None) -> None:
        self._fallback, self._hot = fallback, hot

    @property
    def ready(self) -> bool:
        """True once the model is loaded and a session is open."""
        return self._session is not None

    @property
    def load_error(self) -> Exception | None:
        return self._load_error

    def can_generate_metrics(self) -> bool:
        return True

    @property
    def send_sample_rate(self) -> int:
        return SAMPLE_RATE

    # ── lifecycle ──

    async def start(self, frame: StartFrame):
        await super().start(frame)
        try:
            await self._call(self._load)
        except Exception as e:                                       # noqa: BLE001
            self._load_error = e
            await self.push_error(f"Nemotron model failed to load: {e}", exception=e)

    async def cancel(self, frame: CancelFrame):
        await super().cancel(frame)
        self._drop_turns()
        await self._reset_stream()

    async def cleanup(self):
        await super().cleanup()
        self._drop_turns()
        await self._reset_stream()
        await self._call(self._unload)
        self._worker.shutdown(wait=False)
        self._fallback_pool.shutdown(wait=False)

    # ── frames ──

    async def queue_frame(self, frame: Frame, direction: FrameDirection = FrameDirection.DOWNSTREAM, callback=None):
        """Runs when a frame enters the input queue, ahead of ``process_frame``: audio is counted and the
        turn's PCM kept here, and the engine for a turn is chosen when its speech stop arrives."""
        if direction == FrameDirection.DOWNSTREAM:
            self._track(frame)
        await super().queue_frame(frame, direction, callback)

    def _track(self, frame: Frame) -> None:
        if isinstance(frame, InputAudioRawFrame):
            frame.stt_bytes = len(frame.audio)
            self._pending_bytes += frame.stt_bytes
            turn = self._q_turn
            if turn is not None:
                if self._keeps_pcm():
                    turn.pcm.extend(frame.audio)
            else:
                self._rolling.extend(frame.audio)
                del self._rolling[:-PREROLL_BYTES]
        elif isinstance(frame, VADUserStartedSpeakingFrame):
            self._queue_start(frame)
        elif isinstance(frame, VADUserStoppedSpeakingFrame):
            self._queue_stop(frame)
        elif isinstance(frame, InterruptionFrame) and self._q_turn is None:
            self._rolling.clear()

    def _queue_start(self, frame: VADUserStartedSpeakingFrame) -> None:
        turn = _Turn()
        if self._keeps_pcm():
            turn.pcm.extend(self._rolling)
        if self._fallback is not None and self._is_hot():
            turn.skip, turn.reason = True, "thermal"      # no point loading the CPU for a turn it will not answer
        self._rolling.clear()
        self._q_turn = frame.stt_turn = turn
        if self._fallback is not None and (self._partials_mode == "on" or (self._partials_mode == "auto" and turn.skip)):
            turn.partials = asyncio.ensure_future(self._partial_loop(turn))
            self._tasks.add(turn.partials)
            turn.partials.add_done_callback(self._tasks.discard)

    def _keeps_pcm(self) -> bool:
        return self._fallback is not None or self._on_turn_audio is not None

    def _queue_stop(self, frame: VADUserStoppedSpeakingFrame) -> None:
        turn, self._q_turn = self._q_turn, None
        frame.stt_turn = turn
        if turn is None:
            return
        turn.stopped = True
        self._stop_partials(turn)
        if self._on_turn_audio is not None and turn.pcm:
            try:
                self._on_turn_audio(bytes(turn.pcm))
            except Exception as e:                                   # noqa: BLE001
                log.warning("turn audio callback failed: %s", e)
        turn.speech_end_at = getattr(frame, "vad_stopped_at", None)
        backlog_ms = round(self._pending_bytes / BYTES_PER_MS)
        log.info("stt_backlog_ms=%d", backlog_ms)
        if self._fallback is None:
            return
        if turn.skip:
            self._divert(turn, turn.reason)
        elif backlog_ms > self._backlog_limit_ms:
            self._divert(turn, "backlog")
        elif self._is_hot():
            self._divert(turn, "thermal")
        elif turn.errored:
            self._divert(turn, "error")
        else:
            turn.watchdog = asyncio.get_running_loop().call_later(self._final_timeout_s, self._on_timeout, turn)

    def _is_hot(self) -> bool:
        try:
            return bool(self._hot and self._hot())
        except Exception:                                            # noqa: BLE001
            return False

    async def process_frame(self, frame: Frame, direction: FrameDirection):
        if isinstance(frame, EndFrame):
            await self._settle_tasks()
        try:
            await super().process_frame(frame, direction)
            if isinstance(frame, VADUserStartedSpeakingFrame):
                await self._begin_utterance(getattr(frame, "stt_turn", None))
            elif isinstance(frame, VADUserStoppedSpeakingFrame):
                await self._finish_utterance(getattr(frame, "stt_turn", None))
            elif isinstance(frame, InterruptionFrame) and not self._user_speaking:
                # While the driver speaks, the interruption is their own barge-in and the utterance goes on.
                await self._reset_stream()
        finally:
            if isinstance(frame, InputAudioRawFrame):
                self._pending_bytes = max(0, self._pending_bytes - getattr(frame, "stt_bytes", 0))
                self.last_audio_at = time.monotonic()

    async def run_stt(self, audio: bytes) -> AsyncGenerator[Frame | None, None]:
        if self._p_turn is not None and self._p_turn.skip:
            yield None
            return
        if self._stream is None:
            self._preroll.extend(audio)
            del self._preroll[:-PREROLL_BYTES]
            yield None
            return
        interim = await self._guarded(self._call(self._feed, audio), self._p_turn)
        if interim is not None and interim != self._last_interim:
            self._last_interim = interim
            yield InterimTranscriptionFrame(interim, self._user_id, time_now_iso8601(), result=None)
        else:
            yield None

    # ── utterance handling ──

    async def _begin_utterance(self, turn: _Turn | None) -> None:
        self._p_turn = turn
        if turn is not None and turn.skip:
            self._preroll.clear()
            self._release_stream()
            return
        await self._close_open_stream()
        if self._session is None:
            return
        if await self._guarded(self._call(self._open_stream), turn) is None:
            return
        preroll, self._preroll = bytes(self._preroll), bytearray()
        if preroll:
            await self._guarded(self._call(self._feed, preroll), turn)

    async def _finish_utterance(self, turn: _Turn | None) -> None:
        self._p_turn = None
        if turn is None:
            if self._stream is None:
                return
        elif turn.skip:
            self._release_stream()
            return
        if self._stream is None:
            return
        started = time.monotonic()
        text = await self._guarded(self._call(self._finalize, self._vocabulary()), turn)
        if text is None:
            return
        elapsed_ms = round((time.monotonic() - started) * 1000)
        log.info("stt_final_ms=%d", elapsed_ms)
        if turn is not None:
            if turn.done:
                log.info("late nemotron text ignored: %r", text)
                return
            turn.done = True
            self._cancel_watchdog(turn)
        log.info("stt_engine=nemotron reason=-")
        if text:
            await self._emit_final(text)

    async def _emit_final(self, text: str, turn: _Turn | None = None) -> None:
        await self.emit_stt_usage_metrics()
        # Marks the frame finalized so the base class reports TTFB (speech end to final text) at once.
        self.request_finalize()
        self.confirm_finalize()
        final = TranscriptionFrame(text, self._user_id, time_now_iso8601())
        # A fallback text can pass the speech stop on its way to the bridge; this keeps the stamp with the text.
        final.vad_stopped_at = turn.speech_end_at if turn is not None else None
        await self.push_frame(final)

    # ── pseudo-streaming for the fallback recogniser ──

    def _stop_partials(self, turn: _Turn) -> None:
        if turn.partials is not None:
            turn.partials.cancel()
            turn.partials = None

    async def _partial_loop(self, turn: _Turn) -> None:
        """Decode the growing buffer every ``partial_every_s`` and push what two decodes in a row agree on as an
        interim. Runs beside the turn on the fallback thread; the final is queued behind at most one decode."""
        stable, decoded = PrefixStabilizer(), 0
        min_new, cap = int(MIN_NEW_AUDIO_S * SAMPLE_RATE) * 2, int(MAX_PARTIAL_S * SAMPLE_RATE) * 2
        loop = asyncio.get_running_loop()
        while not turn.stopped and not turn.done:
            await asyncio.sleep(self._partial_every_s)
            size = len(turn.pcm)
            if turn.stopped or turn.done or size > cap:
                return
            if size - decoded < min_new:
                continue
            decoded = size
            try:
                text = await loop.run_in_executor(self._fallback_pool, self._fallback, bytes(turn.pcm[:size]))
            except Exception as e:                                   # noqa: BLE001
                log.debug("partial decode failed: %s", e)
                continue
            shown = stable.update((text or "").strip())
            # While Nemotron leads, its own interims are on screen; Parakeet's show once it owns the turn.
            if shown and not turn.stopped and not turn.done and turn.skip:
                shown = fix_entity_names(shown, self._vocabulary())
                await self.push_frame(InterimTranscriptionFrame(shown, self._user_id, time_now_iso8601(), result=None))

    # ── fallback ──

    def _divert(self, turn: _Turn, reason: str) -> None:
        """Answer ``turn`` with the fallback alone and let go of the Nemotron stream."""
        if turn.done:
            return
        turn.skip = True
        self._cancel_watchdog(turn)
        if turn.task is None:
            turn.reason = reason
            self._start_fallback(turn)
        self._abort_native()

    def _on_timeout(self, turn: _Turn) -> None:
        turn.watchdog = None
        if turn.done or turn.task is not None:
            return
        log.info("nemotron final not ready %.0f ms after the stop; running the fallback", self._final_timeout_s * 1000)
        turn.reason = "timeout"
        self._start_fallback(turn)

    def _start_fallback(self, turn: _Turn) -> None:
        task = asyncio.ensure_future(self._run_fallback(turn))
        turn.task = task
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _run_fallback(self, turn: _Turn) -> None:
        started = time.monotonic()
        try:
            text = await asyncio.get_running_loop().run_in_executor(self._fallback_pool, self._fallback,
                                                                    bytes(turn.pcm))
        except Exception as e:                                       # noqa: BLE001
            log.warning("fallback recogniser failed: %s", e)
            if turn.skip:
                turn.done = True                                     # nothing else is coming for this turn
            return
        if turn.done:
            log.info("late fallback text ignored")
            return
        turn.done = turn.skip = True
        self._cancel_watchdog(turn)
        self._abort_native()
        text = fix_entity_names((text or "").strip(), self._vocabulary())
        log.info("stt_final_ms=%d", round((time.monotonic() - started) * 1000))
        log.info("stt_engine=parakeet reason=%s", turn.reason)
        if text:
            await self._emit_final(text, turn)

    def _on_error(self, turn: _Turn | None) -> None:
        if self._fallback is None or turn is None or turn.done:
            return
        turn.errored = turn.skip = True
        turn.reason = "error"
        if turn.stopped:
            self._divert(turn, "error")

    def _cancel_watchdog(self, turn: _Turn) -> None:
        if turn.watchdog is not None:
            turn.watchdog.cancel()
            turn.watchdog = None

    def _abort_native(self) -> None:
        """Ask the binding to stop work on the open stream, when it offers a way to."""
        abort = getattr(self._stream, "abort", None)
        if callable(abort):
            try:
                abort()
            except Exception as e:                                   # noqa: BLE001
                log.debug("stream abort failed: %s", e)

    def _release_stream(self) -> None:
        """Close the open stream on the worker without waiting: it runs after the call in flight, before the next open."""
        if self._stream_cm is None:
            return
        self._last_interim = ""
        cm, self._stream_cm, self._stream = self._stream_cm, None, None   # later audio must not reach it
        fut = asyncio.get_running_loop().run_in_executor(self._worker, self._exit_stream, cm)
        fut.add_done_callback(lambda f: f.exception())

    async def _settle_tasks(self) -> None:
        if self._tasks:
            await asyncio.wait(set(self._tasks), timeout=5.0)

    def _drop_turns(self) -> None:
        for task in list(self._tasks):
            task.cancel()
        for turn in (self._q_turn, self._p_turn):
            if turn is not None:
                self._cancel_watchdog(turn)
                self._stop_partials(turn)
        self._q_turn = self._p_turn = None
        self._pending_bytes = 0
        self._rolling.clear()

    async def _guarded(self, awaitable, turn: _Turn | None = None):
        """Await a recogniser call; on failure drop the utterance, report a non-fatal error and return None."""
        try:
            return await awaitable
        except Exception as e:                                       # noqa: BLE001
            log.warning("transcribe.cpp call failed: %s", e)
            await self._reset_stream()
            await self.push_error(f"Nemotron streaming failed: {e}", exception=e)
            self._on_error(turn)
            return None

    async def _close_open_stream(self) -> None:
        self._last_interim = ""
        if self._stream is not None:
            await self._call(self._close_stream)

    async def _reset_stream(self) -> None:
        self._preroll.clear()
        await self._close_open_stream()

    def _vocabulary(self) -> list[str]:
        src = self._vocabulary_source
        try:
            return list(src() if callable(src) else src or ())
        except Exception:                                            # noqa: BLE001
            return []

    async def _call(self, fn, *args):
        return await asyncio.get_running_loop().run_in_executor(self._worker, fn, *args)

    # ── worker-thread side: the only code that touches transcribe_cpp ──

    def _load(self) -> None:
        if self._session is not None:
            return
        import transcribe_cpp as tc
        self._tc = tc
        model = tc.Model(self._model_path)
        self._session_cm = model.session(n_threads=self._n_threads)
        self._session = self._session_cm.__enter__()
        if self._warm_up_on_load:
            self._warm_up()

    def _warm_up(self) -> None:
        """Run one second of silence so the first real turn does not pay for graph and buffer allocation."""
        try:
            self._open_stream()
            self._stream.feed(np.zeros(16000, dtype=np.float32))
            self._stream.finalize()
        except Exception as e:                                       # noqa: BLE001
            log.warning("stt warm-up failed: %s", e)
        finally:
            self._close_stream()

    def _unload(self) -> None:
        self._close_stream()
        if self._session_cm is not None:
            try:
                self._session_cm.__exit__(None, None, None)
            finally:
                self._session_cm = self._session = None

    def _open_stream(self) -> bool:
        self._stream_cm = self._session.stream(
            language=self._language,
            family=self._tc.ParakeetStreamOptions(att_context_right=self._att_context_right),
        )
        self._stream = self._stream_cm.__enter__()
        return True

    def _close_stream(self) -> None:
        cm, self._stream_cm, self._stream = self._stream_cm, None, None
        self._exit_stream(cm)

    @staticmethod
    def _exit_stream(cm) -> None:
        if cm is not None:
            try:
                cm.__exit__(None, None, None)
            except Exception as e:                                   # noqa: BLE001
                log.debug("stream reset failed: %s", e)

    def _feed(self, pcm16: bytes) -> str | None:
        samples = np.frombuffer(pcm16, dtype=np.int16).astype(np.float32) / 32768.0
        update = self._stream.feed(samples)
        if not (update.committed_changed or update.tentative_changed):
            return None
        text = self._stream.text()
        return " ".join(p for p in (text.committed.strip(), text.tentative.strip()) if p)

    def _finalize(self, vocabulary: list[str]) -> str:
        try:
            self._stream.finalize()
            text = self._stream.text().committed.strip()
        finally:
            self._close_stream()
        return fix_entity_names(text, vocabulary)
