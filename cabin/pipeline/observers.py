"""Frame observers of the brain pipeline: per-turn latency read from the frames the stages push.

``CabinMetricsObserver`` stamps the same milestones as the engine's turn marks, from frames, into a ``TurnSpans``
(so the stage durations mean what they mean in the telemetry record):

    speech_end   the run frame that starts the model (the engine has finished its intercepts and rule actions)
    first_token  the first ``LLMTextFrame`` or ``FunctionCallsStartedFrame`` of the turn
    tools_done   the last ``FunctionCallResultFrame`` seen (moves with every tool round)
    first_audio  the first TTS audio frame

and logs one line per turn, ``first_token_ms``, ``tools_ms``, ``first_audio_ms`` (no message text). It does not
add spans or events to the OpenTelemetry trace: the engine's own marks, which the turn also makes, already land
there (``telemetry/otel.py``), and the same milestone must not appear twice.

``UserBotLatencyObserver`` (Pipecat's) measures from a VAD stop to the bot starting to speak. The speaker worker has
neither frame (the listener worker owns the VAD, the player is not a transport), so it reports only in a pipeline
that does; it is attached for that case and logs at debug level.
"""
from __future__ import annotations

import logging
import time
from collections.abc import Callable

from pipecat.frames.frames import (FunctionCallResultFrame, FunctionCallsStartedFrame, LLMRunFrame, LLMTextFrame,
                                   TTSAudioRawFrame)
from pipecat.observers.base_observer import BaseObserver, FramePushed
from pipecat.observers.user_bot_latency_observer import UserBotLatencyObserver

from ..telemetry.spans import TurnSpans

log = logging.getLogger("pipeline.metrics")


class CabinMetricsObserver(BaseObserver):
    def __init__(self, clock: Callable[[], float] = time.monotonic, **kwargs) -> None:
        super().__init__(**kwargs)
        self._clock = clock
        self._spans: TurnSpans | None = None
        self.records: list[dict] = []            # finished turns, newest last (bounded)

    def begin(self) -> None:
        self._spans = TurnSpans("pipecat", clock=self._clock)
        self._spans.mark("speech_end")

    def finish(self) -> dict | None:
        """The turn ended (answered or cut off): log its record and forget it."""
        spans, self._spans = self._spans, None
        if spans is None:
            return None
        spans.mark("done")
        rec = spans.record()
        self.records = [*self.records[-99:], rec]
        log.info("turn first_token_ms=%s tools_ms=%s first_audio_ms=%s", *(
            "-" if rec.get(k) is None else round(rec[k]) for k in ("first_token_ms", "tools_ms", "first_audio_ms")))
        return rec

    async def on_push_frame(self, data: FramePushed) -> None:
        frame = data.frame
        if isinstance(frame, LLMRunFrame):
            if self._spans is None:
                self.begin()
            return
        spans = self._spans
        if spans is None:
            return
        if isinstance(frame, (LLMTextFrame, FunctionCallsStartedFrame)):
            spans.mark("first_token")
        elif isinstance(frame, FunctionCallResultFrame):
            spans.mark("tools_done", replace=True)
        elif isinstance(frame, TTSAudioRawFrame):
            spans.mark("first_audio")


def user_bot_latency() -> UserBotLatencyObserver:
    observer = UserBotLatencyObserver()

    @observer.event_handler("on_latency_measured")
    async def _measured(_observer, seconds):
        log.debug("user_bot_latency_ms=%d", round(seconds * 1000))
    return observer


__all__ = ["CabinMetricsObserver", "user_bot_latency"]
