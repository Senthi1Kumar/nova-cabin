"""Who is speaking, as one line of context for the model.

A scorer turns a turn's audio into a voice-match score against the enrolled driver. The tag
(driver / passenger / unknown) goes into the system prompt as context only: it never gates an action,
and payment approval stays with DriveAuth.
"""
from __future__ import annotations

import asyncio
import logging
import threading
import time
from collections.abc import Callable
from typing import Protocol

import numpy as np

log = logging.getLogger("brain.speaker_tag")

SAMPLE_RATE = 16000
MIN_AUDIO_S = 1.0           # embeddings of shorter speech are too noisy to tag
TTL_S = 30.0                # a tag older than this belongs to an earlier turn


class SpeakerScorer(Protocol):
    def score(self, pcm16: bytes) -> float | None:
        """Cosine similarity to the enrolled driver, or None when it cannot be computed."""


def tag_for(score: float | None, *, driver_min: float, passenger_max: float) -> str:
    if score is None:
        return "unknown"
    if score >= driver_min:
        return "driver"
    if score <= passenger_max:
        return "passenger"
    return "unknown"


class SpeakerTagger:
    def __init__(self, scorer: SpeakerScorer | None, *, driver_min: float = 0.5, passenger_max: float = 0.3,
                 min_audio_s: float = MIN_AUDIO_S, ttl_s: float = TTL_S, now: Callable[[], float] = time.monotonic):
        self._scorer = scorer
        self._driver_min, self._passenger_max = driver_min, passenger_max
        self._min_bytes = int(min_audio_s * SAMPLE_RATE) * 2
        self._ttl_s, self._now = ttl_s, now
        self._tag, self._at = "unknown", 0.0
        self.last_score: float | None = None

    @property
    def tag(self) -> str:
        if self._tag != "unknown" and self._now() - self._at > self._ttl_s:
            return "unknown"
        return self._tag

    def reset(self) -> None:
        self._tag, self.last_score = "unknown", None

    def line(self) -> str:
        if self._scorer is None:
            return ""
        return f"Speaker of this request: {self.tag} (voice match; context only)."

    async def score(self, pcm16: bytes) -> None:
        """Score one turn's audio off the event loop; any failure leaves the tag unknown."""
        if self._scorer is None or len(pcm16) < self._min_bytes:
            return
        try:
            value = await asyncio.to_thread(self._scorer.score, pcm16)
        except Exception as e:                                       # noqa: BLE001
            log.warning("speaker score failed: %s", e)
            return
        self.last_score = value
        self._tag = tag_for(value, driver_min=self._driver_min, passenger_max=self._passenger_max)
        self._at = self._now()
        log.info("speaker_tag=%s score=%s", self._tag, "-" if value is None else f"{value:.2f}")


class FakeScorer:
    """Returns a fixed score; records calls and the thread they ran on."""

    def __init__(self, value: float | None = None, raises: bool = False) -> None:
        self.value, self.raises, self.calls, self.threads = value, raises, 0, []

    def score(self, pcm16: bytes) -> float | None:
        self.calls += 1
        self.threads.append(threading.current_thread().name)
        if self.raises:
            raise RuntimeError("scorer failed")
        return self.value


class DriveOSScorer:
    """Cosine of the turn's embedding against the enrolled driver template (DriveOS speaker model).

    Loads lazily on the first call; returns None when there is no speaker model or no enrolled template."""

    def __init__(self, home, driver_id: str | None = None) -> None:
        self._home, self._driver_id = home, driver_id
        self._embedder = self._template = None
        self._loaded = False
        self._lock = threading.Lock()

    def _load(self) -> None:
        self._loaded = True
        from driveos.biometrics.store import TemplateStore
        from driveos.biometrics.sv import build_embedder

        from ..driver.paths import biometrics_config, model_config
        cfg = biometrics_config(self._home)
        driver_id = self._driver_id or cfg.driver_id
        store = TemplateStore(self._home)
        self._template = store.load(driver_id) if store.exists(driver_id) else None
        if self._template is not None:
            self._embedder = build_embedder(model_config(self._home), threads=1)

    def score(self, pcm16: bytes) -> float | None:
        with self._lock:
            if not self._loaded:
                self._load()
            if self._embedder is None or self._template is None:
                return None
            from driveos.biometrics.sv import cosine
            audio = np.frombuffer(pcm16, dtype=np.int16).astype(np.float32) / 32768.0
            return cosine(self._embedder.embed(audio), self._template.template)
