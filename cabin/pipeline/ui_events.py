"""UI events as frames: what the tools show leaves the pipeline through one stage at its end.

    tool handler / turn tap -> UIEventFrame(kind, value) -> ... -> UISink -> engine.emit(kind, value)

A card, the navigation panel, the vehicle snapshot or a caption is a frame that travels with the turn's speech, so
it keeps its place relative to the text and audio around it, and a stage that wants these events (a data channel, a
client protocol) can read the same frames. ``UISink`` hands each one to ``engine.emit``, which is also what the room's
caption tap and telemetry listen to, so they receive the events exactly as on the engine loop.

The frame survives a barge-in: the tool that produced it has run, and the UI shows its result either way.
"""
from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from pipecat.frames.frames import DataFrame, Frame
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor

log = logging.getLogger("pipeline.ui")


@dataclass
class UIEventFrame(DataFrame):
    """One UI event: the ``emit`` key and its value."""

    interruptible: bool = field(default=False, init=False)

    kind: str
    value: Any = None


class UISink(FrameProcessor):
    """Last stage: calls ``emit(kind, value)`` for every ``UIEventFrame`` and ``on_done`` after it."""

    def __init__(self, emit: Callable[[str, Any], None], on_done: Callable[[], None] | None = None, **kwargs) -> None:
        super().__init__(**kwargs)
        self._emit = emit
        self._on_done = on_done

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        if isinstance(frame, UIEventFrame):
            try:
                self._emit(frame.kind, frame.value)
            except Exception:                                        # noqa: BLE001
                log.exception("ui event %s failed", frame.kind)
            finally:
                if self._on_done is not None:
                    self._on_done()
            return
        await self.push_frame(frame, direction)


__all__ = ["UIEventFrame", "UISink"]
