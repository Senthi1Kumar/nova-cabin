"""Echo-aware turn start for the listening pipeline.

    VAD -> EchoGate -> STT

While the assistant's own voice is audible, Silero hears it through the microphone and reports
speech. ``EchoGate`` lets a ``VADUserStartedSpeakingFrame`` through only when the microphone is
louder than the legacy ``EnergyVAD`` echo threshold (playback level + learned coupling + 9 dB), and
only when the engine can use a turn at all. A withheld start takes its matching stop with it. If
the driver starts talking over a withheld start, the start is released late. Audio frames always
flow, so the recogniser never opens a stream for echo.
"""
from __future__ import annotations

import logging
from typing import Callable

import numpy as np
from pipecat.frames.frames import (
    CancelFrame,
    EndFrame,
    Frame,
    InputAudioRawFrame,
    VADUserStartedSpeakingFrame,
    VADUserStoppedSpeakingFrame,
)
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor

from ..audio import FRAME_MS, EnergyVAD, VADConfig

log = logging.getLogger("pipeline.echo")

PLAYBACK_AUDIBLE_DB = -60.0      # same cut-off EnergyVAD uses to lift its threshold
INT16_FULL_SCALE = 32768.0


class EchoGate(FrameProcessor):
    """Withholds speech starts that are echo, or that nobody can use."""

    def __init__(self, *, accepting: Callable[[], bool] | None = None, sensitivity: float = 0.6,
                 **kwargs) -> None:
        super().__init__(**kwargs)
        self._accepting = accepting
        # EnergyVAD supplies the noise floor, the learned echo coupling and the lifted threshold.
        self.energy = EnergyVAD(VADConfig(sensitivity=sensitivity))
        self._pending: VADUserStartedSpeakingFrame | None = None   # start held back, stop still due
        self._playback_db: float | None = None
        self.suppressed = 0

    def _accepts(self) -> bool:
        return self._accepting is None or bool(self._accepting())

    def _echo_possible(self) -> bool:
        return self._playback_db is not None and self._playback_db > PLAYBACK_AUDIBLE_DB

    def _clear_of_echo(self, *, sustained: bool) -> bool:
        if not self._echo_possible():
            return True
        return self.energy.in_speech or (not sustained and self.energy.run_on > 0)

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        if direction != FrameDirection.DOWNSTREAM:
            await self.push_frame(frame, direction)
            return
        if isinstance(frame, InputAudioRawFrame):
            await self._on_audio(frame)
            return
        if isinstance(frame, VADUserStartedSpeakingFrame):
            if self._accepts() and self._clear_of_echo(sustained=False):
                await self.push_frame(frame, direction)
            else:
                self._pending = frame
                self.suppressed += 1
                log.info("speech start withheld (playback_db=%s, echo_gain_db=%.1f)",
                         None if self._playback_db is None else round(self._playback_db, 1),
                         self.energy.echo_gain_db)
            return
        if isinstance(frame, VADUserStoppedSpeakingFrame):
            if self._pending is not None:
                self._pending = None
                return
        elif isinstance(frame, (EndFrame, CancelFrame)):
            self._pending = None
        await self.push_frame(frame, direction)

    async def _on_audio(self, frame: InputAudioRawFrame) -> None:
        self._playback_db = getattr(frame, "playback_db", None)
        samples = np.frombuffer(frame.audio, np.int16).astype(np.float32) / INT16_FULL_SCALE
        step = FRAME_MS * 16
        for i in range(0, len(samples), step):
            self.energy.update(samples[i:i + step], self._playback_db)
        if self._pending is not None and self._accepts() and self._clear_of_echo(sustained=True):
            held, self._pending = self._pending, None
            log.info("speech start released")
            await self.push_frame(held, FrameDirection.DOWNSTREAM)
        await self.push_frame(frame, FrameDirection.DOWNSTREAM)

    def clear_pending(self) -> None:
        self._pending = None


__all__ = ["EchoGate"]
