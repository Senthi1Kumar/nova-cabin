"""Builds the audio front end: VAD (with optional Quail enhancement) and the wake gate.

    mic audio -> [VAD: Silero on a Quail-enhanced copy | ai-coustics VAD on raw audio] -> STT -> wake gate

The VAD processor goes before the recogniser and leaves audio untouched. The wake gate checks the
recogniser's transcript, so it goes after it.
"""
from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from pathlib import Path

from pipecat.audio.vad.vad_analyzer import VADAnalyzer, VADParams
from pipecat.processors.frame_processor import FrameProcessor

from ..config import Settings
from ..providers.wake import WakeMatcher, split_phrases
from .enhance import QUAIL_MODEL_ID, QuailEnhancer
from .vad import EnhancedVADAnalyzer, FrontendVADProcessor, SileroOnnxVADAnalyzer
from .wake_gate import WakeGate

log = logging.getLogger("pipeline.frontend")

AIC_VAD_MODEL_ID = "vad-vf-2.1-s-16khz"
WAKE_FOLLOWUP_S = 8.0
DEFAULT_MODEL_DIR = Path.home() / ".cache" / "CabinAssistant" / "aic-models"


@dataclass
class Frontend:
    before_stt: list[FrameProcessor] = field(default_factory=list)
    after_stt: list[FrameProcessor] = field(default_factory=list)


def vad_params(settings: Settings) -> VADParams:
    """The legacy front end's thresholds: Silero threshold from the sensitivity, 160 ms to start,
    the configured end silence to stop. Volume gating is off."""
    sensitivity = settings.num("VAD_SENSITIVITY", 0.6)
    return VADParams(confidence=0.55 - 0.15 * (sensitivity - 0.6),
                     start_secs=settings.num("VAD_START_MS", 160) / 1000,
                     stop_secs=settings.num("VAD_END_SILENCE_MS", 700) / 1000,
                     min_volume=0.0)


def build_vad_analyzer(settings: Settings) -> VADAnalyzer:
    params = vad_params(settings)
    engine = settings.get("VAD_ENGINE", "silero").lower()
    license_key = settings.get("AIC_SDK_LICENSE")
    model_dir = Path(settings.get("AIC_MODEL_DIR") or DEFAULT_MODEL_DIR).expanduser()
    if engine == "aic":
        if not license_key:
            raise ValueError("VAD_ENGINE=aic needs AIC_SDK_LICENSE")
        # The SDK reads this when the VAD is created; the analyzer exposes no per-instance telemetry option.
        os.environ.setdefault("AIC_SDK_OTEL_ENABLE", "0")
        from pipecat.audio.vad import aic_quail_vad
        return aic_quail_vad.AICQuailVADAnalyzer(license_key=license_key, model_id=AIC_VAD_MODEL_ID,
                                                 model_download_dir=model_dir, params=params)
    silero = SileroOnnxVADAnalyzer(params=params)
    if settings.get("VAD_ENHANCE", "off").lower() != "quail-vf-s":
        return silero
    if not license_key:
        log.warning("AIC_SDK_LICENSE is not set; the VAD runs on raw audio")
        return silero
    return EnhancedVADAnalyzer(silero, QuailEnhancer(license_key, model_dir, QUAIL_MODEL_ID), params=params)


def build_frontend(settings: Settings, *, wake_required=None) -> Frontend:
    """``wake_required`` is a callable for conditions outside the pipeline (tap to talk, open checkout)."""
    front = Frontend(before_stt=[FrontendVADProcessor(vad_analyzer=build_vad_analyzer(settings))])
    matcher = WakeMatcher(split_phrases(settings.get("WAKE_WORD")))
    if matcher:
        front.after_stt.append(WakeGate(matcher, required=wake_required, followup_s=WAKE_FOLLOWUP_S))
    return front
