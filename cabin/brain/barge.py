"""Pause, verify, then resume or cancel: what counts as a false interruption.

Speech that starts while the assistant is speaking pauses its playback. When the transcript of that speech arrives,
``is_false_interruption`` decides: a cough, a "hmm" or a sound too short to be a request resumes the reply from where
it stopped; anything else cancels it and the transcript becomes the next turn.
"""
from __future__ import annotations

import re

FALSE_MAX_AUDIO_S = 0.5        # speech shorter than this is a false interruption (unless it is a stop word)
VERIFY_TIMEOUT_S = 1.5         # no transcript this long after the speech ended: resume

# Said over a reply and meaning nothing for the turn.
FILLER_WORDS = frozenset({
    "hmm", "hm", "mm", "mmm", "mhm", "mm-hmm", "uh", "uhh", "uh-huh", "um", "umm", "er", "erm", "ah", "ahh", "oh",
    "huh", "eh", "yeah", "yep", "yes", "yup", "ok", "okay", "right", "sure", "cool", "alright", "i", "see", "got", "it",
    "thanks", "thank", "you", "the", "a", "and", "so", "well", "like"})

# Short words that are real requests even when the audio is under half a second.
STOP_WORDS = frozenset({"stop", "cancel", "wait", "no", "nope", "enough", "quiet", "pause", "shh", "hold", "back"})

_WORD = re.compile(r"[a-z0-9]+(?:[-'][a-z0-9]+)*")


def words_of(text: str) -> list[str]:
    return _WORD.findall((text or "").lower())


def is_false_interruption(text: str, audio_s: float | None = None) -> bool:
    """True when the speech that paused the reply is not a request.

    False interruptions: no letters or digits, a single letter or digit, only filler words (hmm, okay, uh-huh,
    yeah ...), or audio shorter than ``FALSE_MAX_AUDIO_S`` unless it is a stop word."""
    words = words_of(text)
    if not words:
        return True
    if len(words) == 1 and len(words[0]) == 1:
        return True
    if any(w in STOP_WORDS for w in words):
        return False
    if all(w in FILLER_WORDS for w in words):
        return True
    return audio_s is not None and audio_s < FALSE_MAX_AUDIO_S


__all__ = ["FALSE_MAX_AUDIO_S", "FILLER_WORDS", "STOP_WORDS", "VERIFY_TIMEOUT_S", "is_false_interruption", "words_of"]
