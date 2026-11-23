"""Shortened speech while the thermal ladder's ``short_tts`` step is engaged.

``short_tts_gate`` is the one rule both turn loops use: the spoken part of a reply ends at the sentence in which
the cumulative word count reaches the limit, and the first sentence is always spoken. Only the audio is cut; the
reply text on screen and in the history stays whole. ``ShortTTS`` keeps the count for one turn.
"""
from __future__ import annotations

import logging
import re

log = logging.getLogger("short_tts")

SHORT_TTS_CUT = "short_tts_cut"        # text type of a sentence that is shown and recorded but not spoken
_WORD = re.compile(r"\S*\w\S*")


def word_count(text: str) -> int:
    """Words in ``text``: whitespace-separated pieces that carry at least one letter or digit."""
    return len(_WORD.findall(text))


def short_tts_gate(sentence: str, spoken_words: int, max_words: int | None) -> tuple[bool, int]:
    """Whether ``sentence`` is spoken, and the cumulative spoken word count after it.

    With no limit every sentence is spoken. With one, a sentence is spoken while the words spoken so far are
    below it (so the sentence that reaches it is the last one), and always when nothing has been spoken yet."""
    words = word_count(sentence)
    if not max_words or spoken_words == 0 or spoken_words < max_words:
        return True, spoken_words + words
    return False, spoken_words


def active_limit(engine) -> int | None:
    """The engine's word limit while its thermal ladder has ``short_tts`` engaged, else None."""
    if not (getattr(engine, "thermal_flags", None) or {}).get("short_tts"):
        return None
    limit = getattr(engine, "short_tts_max_words", None)
    return int(limit) if limit else None


class ShortTTS:
    """Per-turn state of ``short_tts_gate``."""

    def __init__(self) -> None:
        self.words = 0
        self._logged = False

    def reset(self) -> None:
        self.words, self._logged = 0, False

    def admit(self, sentence: str, max_words: int | None) -> bool:
        """True when ``sentence`` is to be spoken; counts it when it is."""
        ok, self.words = short_tts_gate(sentence, self.words, max_words)
        if not ok and not self._logged:
            self._logged = True
            log.info("short_tts cut after %d words", self.words)
        return ok


__all__ = ["SHORT_TTS_CUT", "ShortTTS", "active_limit", "short_tts_gate", "word_count"]
