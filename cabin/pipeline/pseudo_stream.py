"""Partial transcripts from a recogniser that only decodes whole buffers.

The growing buffer is decoded again every ``PARTIAL_EVERY_S`` while the driver speaks. A word is committed once
two decodes in a row agree on it as a prefix; committed words are never taken back, the tail follows the latest decode.
"""
from __future__ import annotations

import re

PARTIAL_EVERY_S = 0.5
MIN_NEW_AUDIO_S = 0.25     # no decode when less than this arrived since the last one
MAX_PARTIAL_S = 10.0       # decoding the whole buffer each time grows quadratically; beyond this the final answers alone


def _norm(word: str) -> str:
    return re.sub(r"[^\w']", "", word).lower()


class PrefixStabilizer:
    def __init__(self) -> None:
        self._prev: list[str] = []
        self._committed: list[str] = []
        self.shown = ""

    @property
    def committed(self) -> str:
        return " ".join(self._committed)

    def update(self, text: str) -> str | None:
        """Feed one decode; the text to show when it changed, else None."""
        words = text.split()
        agree = 0
        for a, b in zip(self._prev, words):
            if _norm(a) != _norm(b):
                break
            agree += 1
        if agree > len(self._committed):
            self._committed = self._committed + words[len(self._committed):agree]
        self._prev = words
        shown = " ".join(self._committed + words[len(self._committed):])
        if not shown or shown == self.shown:
            return None
        self.shown = shown
        return shown
