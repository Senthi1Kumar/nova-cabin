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
from pipecat.observers.base_observer import BaseObserver
from pipecat.processors.frame_processor import FrameProcessor

from ..config import Settings
from ..providers.wake import WakeMatcher, split_phrases
from .enhance import DEFAULT_ENHANCE_MODEL_ID, QUAIL_MODEL_ID, AICEnhanceProcessor, QuailEnhancer
from .vad import EnhancedVADAnalyzer, FrontendVADProcessor, ResettableAICVADAnalyzer, SileroOnnxVADAnalyzer
from .wake_gate import WakeGate

log = logging.getLogger("pipeline.frontend")

AIC_VAD_MODEL_ID = "vad-vf-2.1-s-16khz"
AIC_TYTO_MODEL_ID = "tyto-1.2-l-16khz"
WAKE_FOLLOWUP_S = 8.0
DEFAULT_MODEL_DIR = Path.home() / ".cache" / "CabinAssistant" / "aic-models"


@dataclass
class Frontend:
    before_stt: list[FrameProcessor] = field(default_factory=list)
    pre_stt_enhance: list[FrameProcessor] = field(default_factory=list)
    after_stt: list[FrameProcessor] = field(default_factory=list)
    observers: list[BaseObserver] = field(default_factory=list)


def vad_params(settings: Settings) -> VADParams:
    """The legacy front end's thresholds: Silero threshold from the sensitivity, 160 ms to start,
    the configured end silence to stop. ``VAD_MIN_VOLUME`` suppresses quiet background chatter/fans."""
    sensitivity = settings.num("VAD_SENSITIVITY", 0.6)
    min_vol = max(0.0, min(1.0, settings.num("VAD_MIN_VOLUME", 0.0)))
    return VADParams(confidence=0.55 - 0.15 * (sensitivity - 0.6),
                     start_secs=settings.num("VAD_START_MS", 160) / 1000,
                     stop_secs=settings.num("VAD_END_SILENCE_MS", 700) / 1000,
                     min_volume=min_vol)


def _build_aic_vad(license_key: str, model_id: str, model_dir: Path, params: VADParams) -> VADAnalyzer:
    # The SDK reads this when the VAD is created; the analyzer exposes no per-instance telemetry option.
    os.environ.setdefault("AIC_SDK_OTEL_ENABLE", "0")
    from pipecat.audio.vad import aic_quail_vad

    inner = aic_quail_vad.AICQuailVADAnalyzer(
        license_key=license_key,
        model_id=model_id,
        model_download_dir=model_dir,
        params=params,
    )
    return ResettableAICVADAnalyzer(inner=inner) if isinstance(inner, VADAnalyzer) else inner


def build_vad_analyzer(settings: Settings) -> VADAnalyzer:
    params = vad_params(settings)
    engine = settings.get("VAD_ENGINE", "auto").lower()
    license_key = settings.get("AIC_SDK_LICENSE")
    model_dir = Path(settings.get("AIC_MODEL_DIR") or DEFAULT_MODEL_DIR).expanduser()
    aic_model = settings.get("AIC_VAD_MODEL") or AIC_VAD_MODEL_ID
    if engine == "aic":
        if not license_key:
            raise ValueError("VAD_ENGINE=aic needs AIC_SDK_LICENSE")
        return _build_aic_vad(license_key, aic_model, model_dir, params)
    if engine == "auto" and license_key:
        try:
            return _build_aic_vad(license_key, aic_model, model_dir, params)
        except Exception as exc:  # noqa: BLE001
            log.warning("ai-coustics VAD unavailable (%s); falling back to Silero", exc)
    silero = SileroOnnxVADAnalyzer(params=params)
    if settings.get("VAD_ENHANCE", "off").lower() != "quail-vf-s":
        return silero
    if not license_key:
        log.warning("AIC_SDK_LICENSE is not set; the VAD runs on raw audio")
        return silero
    return EnhancedVADAnalyzer(silero, QuailEnhancer(license_key, model_dir, QUAIL_MODEL_ID), params=params)


def _enhancement_level(settings: Settings, model_id: str = "") -> float | None:
    raw = settings.get("AIC_ENHANCEMENT_LEVEL", "").strip()
    if not raw:
        return 1.0 if "-vf-" in (model_id or "").lower() else None
    try:
        val = float(raw)
        return val if 0.0 <= val <= 1.0 else None
    except ValueError:
        return None


def build_frontend(
    settings: Settings,
    *,
    wake_required=None,
    on_tyto_window=None,
    thermal_flags: dict | None = None,
) -> Frontend:
    """``wake_required`` is a callable for conditions outside the pipeline (tap to talk, open checkout)."""
    vad = build_vad_analyzer(settings)
    front = Frontend(before_stt=[FrontendVADProcessor(vad_analyzer=vad)])
    license_key = settings.get("AIC_SDK_LICENSE")
    model_dir = Path(settings.get("AIC_MODEL_DIR") or DEFAULT_MODEL_DIR).expanduser()
    enhance_model = settings.get("AIC_ENHANCE_MODEL", DEFAULT_ENHANCE_MODEL_ID).strip()
    level = _enhancement_level(settings, enhance_model)
    if license_key and enhance_model and enhance_model.lower() != "off":
        front.pre_stt_enhance.append(
            AICEnhanceProcessor(
                license_key=license_key,
                model_id=enhance_model,
                model_download_dir=model_dir,
                enhancement_level=level,
            )
        )
    log.info(
        "frontend audio: vad=%s min_vol=%.2f enhance=%s level=%s",
        type(vad).__name__, getattr(getattr(vad, "_params", None), "min_volume", 0.0),
        enhance_model if (license_key and enhance_model and enhance_model.lower() != "off") else "off",
        level,
    )
    if license_key and on_tyto_window is not None and settings.flag("AIC_TYTO_ENABLED", True):
        try:
            os.environ.setdefault("AIC_SDK_OTEL_ENABLE", "0")
            from pipecat.observers.aic_tyto_observer import AICTytoObserver

            tyto = AICTytoObserver(
                license_key=license_key,
                model_id=AIC_TYTO_MODEL_ID,
                model_download_dir=model_dir,
            )

            @tyto.event_handler("on_analysis_result")
            async def _on_tyto(_observer, scores, seconds):
                if thermal_flags and thermal_flags.get("avatar_30fps"):
                    return
                res = on_tyto_window(scores, seconds)
                if hasattr(res, "__await__"):
                    await res

            front.observers.append(tyto)
        except Exception as exc:  # noqa: BLE001
            log.warning("AICTytoObserver unavailable (%s)", exc)
    matcher = WakeMatcher(split_phrases(settings.get("WAKE_WORD")))
    if matcher:
        front.after_stt.append(WakeGate(matcher, required=wake_required, followup_s=WAKE_FOLLOWUP_S))
    return front
