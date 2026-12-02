"""Lightweight ASCIL post-ASR false wake-up suppression (arXiv:2609.12469)."""
from __future__ import annotations

import re
import time
from collections.abc import Callable

CANCEL_PHRASES = frozenset({
    "never mind", "nevermind", "cancel", "ignore that", "ignore me",
    "not you", "wasnt talking to you", "wasn't talking to you", "stop", "false alarm",
})
_WORD = re.compile(r"[\w']+")


def _norm(text: str) -> str:
    return " ".join(_WORD.findall((text or "").lower()))


class FalseWakeMemory:
    """Remembers recurring unintended wake-up transcripts from follow-up cancellations."""

    def __init__(self, *, threshold: int = 2, ttl_s: float = 1800.0, max_entries: int = 64,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.threshold = max(1, int(threshold))
        self.ttl_s = max(0.0, float(ttl_s))
        self.max_entries = max(1, int(max_entries))
        self._clock = clock
        self._entries: dict[str, tuple[int, float]] = {}

    @staticmethod
    def signature(text: str) -> str:
        words = _WORD.findall((text or "").lower())
        return " ".join(words[:3])

    @staticmethod
    def is_feedback_cancel(text: str) -> bool:
        return _norm(text) in CANCEL_PHRASES

    def _prune(self, now: float) -> None:
        if self.ttl_s > 0:
            expired = [sig for sig, (_, seen_at) in self._entries.items() if now - seen_at > self.ttl_s]
            for sig in expired:
                self._entries.pop(sig, None)
        while len(self._entries) > self.max_entries:
            oldest = min(self._entries.items(), key=lambda item: item[1][1])[0]
            self._entries.pop(oldest, None)

    def record_false_wake(self, text: str) -> int:
        sig = self.signature(text)
        if not sig:
            return 0
        now = self._clock()
        self._prune(now)
        prev = self._entries.get(sig, (0, now))[0]
        count = prev + 1
        self._entries[sig] = (count, now)
        self._prune(now)
        return count

    def should_suppress(self, text: str) -> bool:
        sig = self.signature(text)
        if not sig:
            return False
        now = self._clock()
        self._prune(now)
        entry = self._entries.get(sig)
        return entry is not None and entry[0] >= self.threshold

    def clear(self) -> None:
        self._entries.clear()
