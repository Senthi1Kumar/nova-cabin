"""Wake phrase gate on final transcripts, using the legacy ``WakeMatcher``.

Sits after the recogniser. A turn that needs the wake phrase is dropped unless its transcript starts
with it; the phrase is stripped from what continues. No phrase is needed while ``required()`` says
so (tap to talk, an open checkout), for ``followup_s`` after the assistant stops speaking, or for
``followup_s`` after a bare wake phrase.
"""
from __future__ import annotations

import dataclasses
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass

from pipecat.frames.frames import (
    BotStoppedSpeakingFrame,
    DataFrame,
    Frame,
    InterimTranscriptionFrame,
    TranscriptionFrame,
    VADUserStartedSpeakingFrame,
)
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor

from ..providers.wake import WakeMatcher

log = logging.getLogger("pipeline.wake")


@dataclass
class WakeDetectedFrame(DataFrame):
    """The wake phrase opened a turn; ``text`` is what followed it (empty for a bare phrase)."""

    text: str = ""


@dataclass
class WakeRejectedFrame(DataFrame):
    """A turn that needed the wake phrase ended without it; ``text`` is what was heard."""

    text: str = ""


class WakeGate(FrameProcessor):
    def __init__(self, matcher: WakeMatcher, *, required: Callable[[], bool] | None = None,
                 followup_s: float = 8.0, clock: Callable[[], float] = time.monotonic,
                 ascil=None, **kwargs) -> None:
        super().__init__(**kwargs)
        self._matcher = matcher
        self._required = required or (lambda: True)
        self._followup_s = followup_s
        self._clock = clock
        self._ascil = ascil
        self._bot_ended = float("-inf")
        self._armed_until = float("-inf")
        self._gated: bool | None = None            # decision taken when the current turn started
        self._last_wake_text = ""
        self._last_wake_at = float("-inf")

    def _needs_wake(self) -> bool:
        if not self._matcher or not self._required():
            return False
        now = self._clock()
        return now >= self._armed_until and now - self._bot_ended >= self._followup_s

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        if isinstance(frame, BotStoppedSpeakingFrame):
            self._bot_ended = self._clock()
        elif isinstance(frame, VADUserStartedSpeakingFrame):
            self._gated = self._needs_wake()
        elif isinstance(frame, InterimTranscriptionFrame):
            if not self._turn_gated():
                await self.push_frame(frame, direction)
            return
        elif isinstance(frame, TranscriptionFrame):
            await self._final(frame, direction)
            return
        await self.push_frame(frame, direction)

    def _turn_gated(self) -> bool:
        return self._needs_wake() if self._gated is None else self._gated

    async def _final(self, frame: TranscriptionFrame, direction: FrameDirection) -> None:
        gated, self._gated = self._turn_gated(), None
        now = self._clock()
        if (self._ascil is not None and self._last_wake_text
                and now - self._last_wake_at <= self._followup_s
                and self._ascil.is_feedback_cancel(frame.text)):
            count = self._ascil.record_false_wake(self._last_wake_text)
            log.info("wake_ascil_feedback count=%d", count)
            self._last_wake_text = ""
        if not gated:
            await self.push_frame(frame, direction)
            return
        if self._ascil is not None and self._ascil.should_suppress(frame.text):
            log.info("wake_ascil_suppress text=%r", frame.text)
            await self.push_frame(WakeRejectedFrame(text=frame.text), direction)
            return
        ok, rest = self._matcher.match(frame.text)
        if not ok:
            log.info("wake_drop text=%r", frame.text)
            await self.push_frame(WakeRejectedFrame(text=frame.text), direction)
            return
        self._last_wake_text = frame.text
        self._last_wake_at = now
        if not rest:
            self._armed_until = now + self._followup_s
        await self.push_frame(WakeDetectedFrame(text=rest), direction)
        if rest:
            await self.push_frame(dataclasses.replace(frame, text=rest), direction)
