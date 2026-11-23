"""One remote client, one pipeline: what the session server builds per connection.

    client mic -> transport.input -> SessionInput (16 kHz mono) -> VAD -> RoomSTT -> wake gate
               -> EngineBridge -> SessionTurnGate -> engine
    engine sentences -> ... -> PlayerSink -> fan-out -> SessionAudioOut -> transport.output -> client speaker
    engine events (captions, cards) -> event tap -> RTVI server messages

Per session: the transport, the VAD and recogniser state, the caption stream, the idle clock and the gate.
Shared with the car and with the LiveKit room: the engine, its single LLM context and turn queue, the
Parakeet model and the speaker pipeline.

The engine runs one turn at a time, so a remote session is a second input and output on the same brain, not a
second brain. Car priority is the same rule as the room's: a remote turn starts only while the engine is idle,
and the remote client sees only events of turns it started. Admission allows one remote session at a time.
"""
from __future__ import annotations

import asyncio
import json
import logging
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol

from pipecat.audio.utils import create_stream_resampler
from pipecat.frames.frames import (
    CancelFrame,
    EndFrame,
    Frame,
    InputAudioRawFrame,
    InterruptionFrame,
    LLMConfigureOutputFrame,
    LLMMessagesAppendFrame,
    OutputAudioRawFrame,
    StartFrame,
)
from pipecat.pipeline.pipeline import Pipeline
from pipecat.workers.runner import WorkerRunner
from pipecat.pipeline.worker import PipelineParams, PipelineWorker
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from pipecat.processors.frameworks.rtvi import RTVIObserverParams, RTVISendTextFrame

from ..config import Settings
from ..pipeline.frontend import build_frontend
from ..pipeline.listener import SAMPLE_RATE, EngineBridge, ErrorLogger
from ..pipeline.room import OUT_RATE, PARTIAL_CAPTION_S, RoomSTT, RoomTurnGate
from ..telemetry import otel
from .auth import Claims

log = logging.getLogger("server.session")

DEFAULT_IDLE_TIMEOUT_S = 300.0
CONNECT_TIMEOUT_S = 30.0
MAX_EVENT_BYTES = 16384
# Engine events a remote client may see, and only for turns it started. Payment, wallet, driver and
# vehicle events never leave the car.
FORWARDED_EVENTS = frozenset({"user", "reply", "state", "card", "caption", "nav", "nav_cue", "toast", "notice"})
MESSAGE_VERSION = 1


class SessionRefused(Exception):
    """A connection was not admitted; ``reason`` is ``busy`` or ``unavailable``."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class SessionTransport(Protocol):
    def input(self) -> FrameProcessor: ...
    def output(self) -> FrameProcessor: ...


# ── car priority ─────────────────────────────────────────────────────────────────────

class SessionTurnGate(RoomTurnGate):
    """``RoomTurnGate`` for a remote session: the same idle-only start, plus a stricter notion of whose turn it is.

    After a car barge-in or a car-typed turn the engine never passes through idle, so the room's flag would still
    read "mine"; here a voice turn counts as the session's only while the engine says it began remotely, and a
    typed turn only until the engine shows other text. Nothing here logs what was said."""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._typed_text: str | None = None

    @property
    def owns_turn(self) -> bool:
        if not super().owns_turn:
            self._typed_text = None
            return False
        if (self._engine.state != "idle" and self._typed_text is None
                and not getattr(self._engine, "_remote_turn", False)):
            self._mine = False
            return False
        return True

    def release(self) -> None:
        self._mine, self._pending_until, self._typed_text = False, 0.0, None

    def note_user_text(self, text: str) -> None:
        """A final user line the engine emitted; a typed claim ends when it is somebody else's text."""
        if self._typed_text is not None and text.strip() != self._typed_text:
            self.release()

    def voice_respond(self, text: str) -> bool:
        if not self.owns_turn:
            log.info("remote speech ignored, the car has the turn (engine %s)", self._engine.state)
            return False
        return self._engine.voice_respond(text) is not False

    def submit_text(self, text: str) -> bool:
        if self._engine.state == "idle":
            self._mine, self._pending_until = True, self._clock() + 2.0
        elif not self.owns_turn:
            log.info("remote text ignored, the car has the turn (engine %s)", self._engine.state)
            return False
        self._typed_text = text.strip()
        self._engine.submit_text(text)
        return True


# ── processors ───────────────────────────────────────────────────────────────────────

class SessionInput(FrameProcessor):
    """Client audio to what the front end expects: PCM16, 16 kHz, mono."""

    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self._resampler = create_stream_resampler()

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        if isinstance(frame, InputAudioRawFrame):
            audio = frame.audio
            if frame.num_channels > 1:
                import numpy as np
                samples = np.frombuffer(audio, dtype="<i2").reshape(-1, frame.num_channels)
                audio = samples.mean(axis=1).astype("<i2").tobytes()
            if frame.sample_rate != SAMPLE_RATE:
                audio = await self._resampler.resample(audio, frame.sample_rate, SAMPLE_RATE)
            if audio:
                await self.push_frame(InputAudioRawFrame(audio=audio, sample_rate=SAMPLE_RATE, num_channels=1), direction)
            return
        await self.push_frame(frame, direction)


class SessionClientBridge(FrameProcessor):
    """Typed text sent with RTVI ``send-text`` becomes an engine turn through the gate. The LLM frames that
    RTVI pushes along with it have no meaning here (the engine owns the context) and stop at this stage."""

    def __init__(self, session: RemoteSession, **kwargs) -> None:
        super().__init__(**kwargs)
        self._session = session

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        if isinstance(frame, RTVISendTextFrame):
            self._session.touch()
            if not self._session.gate.submit_text(frame.text):
                self._session.notify("nova.refused", reason="busy")
            return
        if isinstance(frame, (LLMMessagesAppendFrame, LLMConfigureOutputFrame)):
            return
        await self.push_frame(frame, direction)


class SessionAudioOut(FrameProcessor):
    """Engine speech into the session's pipeline. ``push_audio`` and ``clear`` are called on the loop by the
    speaker's fan-out; the pump task hands each chunk to the transport as an output audio frame."""

    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self._queue: asyncio.Queue[bytes | None] = asyncio.Queue()
        self._pump: asyncio.Task | None = None

    def push_audio(self, pcm: bytes) -> None:
        self._queue.put_nowait(pcm)

    def clear(self) -> None:
        while not self._queue.empty():
            self._queue.get_nowait()
        self._queue.put_nowait(None)                    # a marker: cut what the transport already holds

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        if isinstance(frame, StartFrame):
            await self.push_frame(frame, direction)
            self._pump = asyncio.create_task(self._run())
            return
        if isinstance(frame, (EndFrame, CancelFrame)) and self._pump is not None:
            self._pump.cancel()
            self._pump = None
        await self.push_frame(frame, direction)

    async def _run(self) -> None:
        while True:
            chunk = await self._queue.get()
            try:
                if chunk is None:
                    await self.push_frame(InterruptionFrame())
                else:
                    await self.push_frame(OutputAudioRawFrame(audio=chunk, sample_rate=OUT_RATE, num_channels=1))
            except asyncio.CancelledError:
                raise
            except Exception:                                        # noqa: BLE001
                log.exception("session audio push failed")


# ── the session ──────────────────────────────────────────────────────────────────────

FrontendFactory = Callable[..., Any]


class RemoteSession:
    def __init__(self, manager: SessionManager, claims: Claims, kind: str) -> None:
        self.manager, self.claims, self.kind = manager, claims, kind
        self.id = secrets.token_hex(4)
        engine, settings = manager.engine, manager.settings
        wake = settings.flag("SESSION_WAKE_REQUIRED", False)
        self.gate = SessionTurnGate(engine, wake_required=lambda: wake, clock=manager.clock)
        self.audio_out = SessionAudioOut()
        self.worker: PipelineWorker | None = None
        self.reason = ""
        self.connected = False
        self.closed = asyncio.Event()
        self._started_at = manager.clock()
        self._last_activity = self._started_at
        self._stopping = False
        self._outbox: asyncio.Queue[dict] = asyncio.Queue()
        self._tasks: set[asyncio.Task] = set()
        self._reply = ""
        self._reply_final_sent = True
        self._reply_sent_at = -1e9
        self._reply_timer: asyncio.TimerHandle | None = None
        self._tap_installed = False
        self._stop_task: asyncio.Task | None = None

    # ── lifecycle ──

    def touch(self) -> None:
        self._last_activity = self.manager.clock()

    def mark_connected(self) -> None:
        self.connected = True
        self.touch()

    def attach_transport_events(self, transport) -> None:
        """Connect and disconnect callbacks, for transports that report them."""
        if not hasattr(transport, "event_handler"):
            return

        @transport.event_handler("on_client_connected")
        async def _connected(_transport, _client):
            self.mark_connected()

        @transport.event_handler("on_client_disconnected")
        async def _disconnected(_transport, _client):
            # not awaited here: this callback runs inside the pipeline that ``stop`` cancels
            self.detach_stop("client_left")

    def _build(self, transport: SessionTransport) -> PipelineWorker:
        settings, engine = self.manager.settings, self.manager.engine
        stages: list[FrameProcessor] = [transport.input(), SessionClientBridge(self), SessionInput()]
        transcribe = self.manager.transcribe
        if transcribe is not None:
            wake = settings.flag("SESSION_WAKE_REQUIRED", False)
            front = self.manager.frontend_factory(settings, wake_required=lambda: wake)
            stages += [*front.before_stt, RoomSTT(transcribe), *front.after_stt, EngineBridge(self.gate)]
        stages += [self.audio_out, transport.output()]
        params = PipelineParams(audio_in_sample_rate=SAMPLE_RATE, audio_out_sample_rate=OUT_RATE,
                                enable_metrics=False, enable_heartbeats=False)
        worker = PipelineWorker(Pipeline(stages), params=params, observers=[ErrorLogger()],
                                rtvi_observer_params=RTVIObserverParams(vad_user_speaking_enabled=True),
                                cancel_on_idle_timeout=False, **otel.worker_kwargs("session"))
        otel.attach(worker, "session")
        return worker

    async def run(self, transport: SessionTransport) -> None:
        """Run the pipeline until the client leaves, the idle clock fires or ``stop`` is called; always cleans up."""
        watch: asyncio.Task | None = None
        try:
            if self._stopping:
                return
            self.attach_transport_events(transport)
            self.worker = self._build(transport)
            self._install_tap()
            runner = WorkerRunner(handle_sigint=False, handle_sigterm=False)
            await runner.add_workers(self.worker)
            self._spawn(self._send_loop())
            watch = asyncio.create_task(self._watch())
            log.info("session %s started (%s, client %s)", self.id, self.kind, self.claims.sub)
            await runner.run()
        except asyncio.CancelledError:
            raise
        except Exception:                                            # noqa: BLE001
            log.exception("session %s failed", self.id)
        finally:
            if watch is not None and watch is not asyncio.current_task():
                watch.cancel()
            await self._cleanup()

    def detach_stop(self, reason: str) -> None:
        """``stop`` from code that cannot await it."""
        if self._stop_task is None:
            self._stop_task = asyncio.create_task(self.stop(reason))

    async def stop(self, reason: str = "closed") -> None:
        if self._stopping:
            return
        self._stopping = True
        self.reason = reason
        log.info("session %s stopping (%s)", self.id, reason)
        worker = self.worker
        if worker is not None:
            try:
                await worker.cancel()
            except Exception:                                        # noqa: BLE001
                log.debug("session worker cancel failed", exc_info=True)
        else:
            self.closed.set()                       # never started: nothing runs, so nothing to wait for

    async def _watch(self) -> None:
        tick = max(0.01, min(1.0, self.manager.idle_timeout_s / 4, self.manager.connect_timeout_s / 4))
        while True:
            await asyncio.sleep(tick)
            now = self.manager.clock()
            if not self.connected and now - self._started_at > self.manager.connect_timeout_s:
                await self.stop("connect_timeout")
                return
            if self.connected and now - self._last_activity > self.manager.idle_timeout_s:
                await self.stop("idle")
                return

    async def _cleanup(self) -> None:
        self._stopping = True
        self._remove_tap()
        if self._reply_timer is not None:
            self._reply_timer.cancel()
            self._reply_timer = None
        for task in list(self._tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()
        await self._hand_back()
        self.manager.release(self)
        self.closed.set()
        log.info("session %s ended (%s)", self.id, self.reason or "pipeline ended")

    async def _hand_back(self) -> None:
        """Give the engine back: a turn this session was in the middle of ends with it."""
        engine, gate = self.manager.engine, self.gate
        try:
            if gate.owns_turn:
                if engine.state == "listening":
                    gate.voice_dropped()
                elif engine.state != "idle":
                    await engine._interrupt_to_idle()
        except Exception:                                            # noqa: BLE001
            log.exception("could not end the session's turn")
        finally:
            gate.release()

    def _spawn(self, coro) -> asyncio.Task:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    # ── engine events to the client ──

    def _install_tap(self) -> None:
        taps = getattr(self.manager.engine, "event_taps", None)
        if taps is not None:
            taps.append(self.on_event)
            self._tap_installed = True

    def _remove_tap(self) -> None:
        taps = getattr(self.manager.engine, "event_taps", None)
        if self._tap_installed and taps is not None and self.on_event in taps:
            taps.remove(self.on_event)
        self._tap_installed = False

    def on_event(self, kind: str, value: object) -> None:
        if kind not in FORWARDED_EVENTS or self._stopping:
            return
        if kind == "user" and isinstance(value, dict) and not value.get("partial", False):
            self.gate.note_user_text(str(value.get("text") or ""))
        if not self.gate.owns_turn:
            return
        self.touch()
        if kind == "user" and isinstance(value, dict):
            text = str(value.get("text") or "").strip()
            if text:
                self.notify("nova.caption", role="user", text=text, final=not value.get("partial", False))
        elif kind == "reply" and isinstance(value, str):
            self._reply_text(value.strip())
        elif kind == "state":
            if value == "idle":
                self._reply_end()
            self.notify("nova.state", value=str(value))
        else:
            self.notify("nova.event", kind=kind, value=value)

    def _reply_text(self, text: str) -> None:
        if not text:
            self._reply, self._reply_final_sent = "", True
            return
        self._reply, self._reply_final_sent = text, False
        now = self.manager.clock()
        if now - self._reply_sent_at >= PARTIAL_CAPTION_S:
            self._reply_flush()
        elif self._reply_timer is None:
            self._reply_timer = asyncio.get_running_loop().call_later(PARTIAL_CAPTION_S, self._reply_flush)

    def _reply_flush(self) -> None:
        self._reply_timer = None
        if self._reply and not self._reply_final_sent:
            self._reply_sent_at = self.manager.clock()
            self.notify("nova.caption", role="reply", text=self._reply, final=False)

    def _reply_end(self) -> None:
        if self._reply_timer is not None:
            self._reply_timer.cancel()
            self._reply_timer = None
        if self._reply and not self._reply_final_sent:
            self._reply_final_sent = True
            self.notify("nova.caption", role="reply", text=self._reply, final=True)

    def notify(self, type_: str, **fields: Any) -> None:
        """Queue one RTVI server message; a value that is not plain JSON or is too large is dropped."""
        message = {"type": type_, "v": MESSAGE_VERSION, **fields}
        try:
            message = json.loads(json.dumps(message, ensure_ascii=False, default=str))
        except (TypeError, ValueError):
            return
        if len(json.dumps(message, ensure_ascii=False)) > MAX_EVENT_BYTES:
            log.info("session %s dropped an oversized %s message", self.id, type_)
            return
        self._outbox.put_nowait(message)

    async def _send_loop(self) -> None:
        while True:
            message = await self._outbox.get()
            try:
                await self.worker.rtvi.send_server_message(message)
            except asyncio.CancelledError:
                raise
            except Exception:                                        # noqa: BLE001
                log.debug("server message not sent", exc_info=True)


# ── admission ────────────────────────────────────────────────────────────────────────

class SessionManager:
    """Admits remote sessions (one at a time) and is the speaker's output for them."""

    def __init__(self, settings: Settings, engine, *, transcribe: Callable[[bytes], str] | None = None,
                 frontend_factory: FrontendFactory = build_frontend, clock: Callable[[], float] = time.monotonic,
                 idle_timeout_s: float | None = None, connect_timeout_s: float = CONNECT_TIMEOUT_S,
                 max_sessions: int = 1) -> None:
        self.settings, self.engine = settings, engine
        self.transcribe = transcribe
        self.frontend_factory = frontend_factory
        self.clock = clock
        self.idle_timeout_s = idle_timeout_s if idle_timeout_s is not None else settings.num(
            "SESSION_IDLE_TIMEOUT_S", DEFAULT_IDLE_TIMEOUT_S)
        self.connect_timeout_s = connect_timeout_s
        self.max_sessions = max_sessions
        self.sessions: dict[str, RemoteSession] = {}
        self._runs: set[asyncio.Task] = set()

    @property
    def active(self) -> RemoteSession | None:
        return next(iter(self.sessions.values()), None)

    def admit(self, claims: Claims, kind: str) -> RemoteSession:
        if len(self.sessions) >= self.max_sessions:
            log.info("remote session refused: busy (%s)", kind)
            raise SessionRefused("busy")
        session = RemoteSession(self, claims, kind)
        self.sessions[session.id] = session
        return session

    def release(self, session: RemoteSession) -> None:
        self.sessions.pop(session.id, None)

    def start(self, session: RemoteSession, transport: SessionTransport) -> asyncio.Task:
        """Run ``session`` in the background; the task ends when the session does."""
        task = asyncio.create_task(session.run(transport))
        self._runs.add(task)
        task.add_done_callback(self._runs.discard)
        return task

    async def close_all(self) -> None:
        for session in list(self.sessions.values()):
            await session.stop("server_stopping")
        if self._runs:
            done, pending = await asyncio.wait(list(self._runs), timeout=10)
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
        for session in list(self.sessions.values()):             # sessions that never reached ``run``
            session.manager.release(session)

    # RoomOutput: what the speaker's fan-out calls. Only the audio of a turn the session started is sent.
    def publish_audio(self, pcm: bytes) -> None:
        session = self.active
        if session is not None and session.gate.owns_turn:
            session.audio_out.push_audio(pcm)

    def clear_audio(self) -> None:
        session = self.active
        if session is not None:
            session.audio_out.clear()


class AudioFanout:
    """The speaker has one room output; this gives it several (the LiveKit room and the session server)."""

    def __init__(self, *outputs) -> None:
        self._outputs = [o for o in outputs if o is not None]

    def publish_audio(self, pcm: bytes) -> None:
        for out in self._outputs:
            out.publish_audio(pcm)

    def clear_audio(self) -> None:
        for out in self._outputs:
            out.clear_audio()


__all__ = ["AudioFanout", "RemoteSession", "SessionAudioOut", "SessionManager", "SessionRefused", "SessionTurnGate"]
