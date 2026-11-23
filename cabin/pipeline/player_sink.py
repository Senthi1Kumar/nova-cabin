"""Local audio output for the speaker pipeline: ``TTSAudioRawFrame`` -> the engine's ``Player``.

The ``Player`` already owns the output device (PipeWire's default sink on the Pi), the playback level the
echo gate reads, ``on_drained`` and the clock lip sync follows, so the sink only feeds it. No second
output device is opened. Frames flow on after playing so another sink (the LiveKit room track) can follow.
"""
from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field

from pipecat.frames.frames import DataFrame, Frame, InterruptionFrame, TTSAudioRawFrame, TTSStoppedFrame
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor

log = logging.getLogger("pipeline.sink")


@dataclass
class SentenceDoneFrame(DataFrame):
    """Queued behind a sentence's audio; reaching the sink means that sentence has been fully played out."""

    sentence_id: int = 0


@dataclass
class AudioChunk:
    start: float                 # audible start time on the Player clock
    duration: float
    words: list = field(default_factory=list)       # (word, start_s, dur_s), relative to this chunk
    text: str = ""               # sentence the chunk belongs to
    first: bool = False          # first chunk of that sentence
    sample_rate: int = 24000


class PlayerSink(FrameProcessor):
    def __init__(self, player, *, on_chunk: Callable[[AudioChunk], None] | None = None,
                 on_sentence_done: Callable[[int], None] | None = None,
                 on_interrupted: Callable[[], None] | None = None, **kwargs) -> None:
        super().__init__(**kwargs)
        self._player = player
        self._on_chunk = on_chunk
        self._on_sentence_done = on_sentence_done
        self._on_interrupted = on_interrupted
        self.dropping = False          # set while an interruption is on its way: audio ahead of it is stale

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        if isinstance(frame, TTSAudioRawFrame):
            if self.dropping:
                return                                  # stale audio ahead of an interruption goes no further
            self._play(frame)
        elif isinstance(frame, InterruptionFrame):
            self._player.flush()
            if self._on_interrupted is not None:
                self._on_interrupted()
        elif isinstance(frame, TTSStoppedFrame):
            self._release()                             # the utterance is complete: stop holding for pre-roll
        elif isinstance(frame, SentenceDoneFrame):
            self._release()
            if self._on_sentence_done is not None:
                self._on_sentence_done(frame.sentence_id)
        await self.push_frame(frame, direction)

    def _release(self) -> None:
        release = getattr(self._player, "release", None)
        if release is not None:
            release()

    def _play(self, frame: TTSAudioRawFrame) -> None:
        try:
            start = self._player.enqueue(frame.audio, frame.sample_rate)
        except Exception:                                            # noqa: BLE001
            log.exception("player rejected an audio chunk")
            return
        if self._on_chunk is not None:
            duration = len(frame.audio) / 2 / frame.sample_rate
            self._on_chunk(AudioChunk(start, duration, list(getattr(frame, "words", None) or []),
                                      getattr(frame, "sentence", ""), bool(getattr(frame, "first", False)),
                                      frame.sample_rate))


__all__ = ["AudioChunk", "PlayerSink", "SentenceDoneFrame"]
