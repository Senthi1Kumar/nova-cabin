"""Typed environment event protocol connecting sensors, audio quality, nav, UI, and payments to LLM context."""
from __future__ import annotations

import logging
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Callable, Literal

log = logging.getLogger("orchestration.env_events")

EnvEventPolicy = Literal["silent_context", "schedule_speech", "interrupt"]

DEFAULT_POLICIES: dict[str, EnvEventPolicy] = {
    "audio.tyto_window": "silent_context",
    "nav.fix_state": "silent_context",
    "nav.route_updated": "silent_context",
    "nav.poi_selected": "silent_context",
    "workspace.connected": "silent_context",
    "payment.driveauth": "silent_context",
}


@dataclass(frozen=True)
class EnvEvent:
    """Typed environmental signal with explicit retention and dialogue response policy."""

    kind: str
    payload: dict[str, Any] = field(default_factory=dict)
    policy: EnvEventPolicy = "silent_context"
    ts: float = field(default_factory=time.monotonic)
    summary: str = ""


def _field(obj: Any, name: str, default: float = 0.0) -> float:
    if isinstance(obj, dict):
        return float(obj.get(name, default) or default)
    return float(getattr(obj, name, default) or default)


def _format_tyto(scores: Any, seconds: float) -> tuple[dict[str, Any], str]:
    risk = _field(scores, "risk_score", 0.0)
    noise = _field(scores, "noise", 0.0)
    reverb = _field(scores, "speaker_reverb", 0.0)
    interfering = _field(scores, "interfering_speech", 0.0)
    packet_loss = _field(scores, "packet_loss", 0.0)
    dims = {
        "noise": noise,
        "speaker_reverb": reverb,
        "interfering_speech": interfering,
        "packet_loss": packet_loss,
    }
    dominant = max(dims, key=lambda k: dims[k])
    payload = {
        "risk_score": round(risk, 3),
        "noise": round(noise, 3),
        "speaker_reverb": round(reverb, 3),
        "interfering_speech": round(interfering, 3),
        "packet_loss": round(packet_loss, 3),
        "dominant": dominant,
        "window_s": round(float(seconds or 0.0), 1),
    }
    summary = ""
    if risk >= 0.45:
        summary = (
            f"Cabin audio risk={risk:.2f} (dominant: {dominant}); "
            "keep spoken replies extra crisp and confirm ambiguous names briefly."
        )
    return payload, summary


class EnvironmentEventBus:
    """Single validated ingress for environment state changes with retention and policy routing."""

    def __init__(self, engine, *, retain_per_kind: int = 1, history_limit: int = 32) -> None:
        self.engine = engine
        self._retain_per_kind = max(1, retain_per_kind)
        self._policies: dict[str, EnvEventPolicy] = dict(DEFAULT_POLICIES)
        self._latest: dict[str, EnvEvent] = {}
        self._history: deque[EnvEvent] = deque(maxlen=history_limit)
        self._listeners: list[Callable[[EnvEvent], None]] = []
        self._context_block = ""

    def register_policy(self, kind: str, policy: EnvEventPolicy) -> None:
        self._policies[kind] = policy

    def subscribe(self, fn: Callable[[EnvEvent], None]) -> None:
        if fn not in self._listeners:
            self._listeners.append(fn)

    def latest(self, kind: str) -> EnvEvent | None:
        return self._latest.get(kind)

    def snapshot(self) -> dict[str, dict[str, Any]]:
        return {k: dict(ev.payload) for k, ev in self._latest.items()}

    def publish(
        self,
        kind: str,
        payload: dict[str, Any] | None = None,
        *,
        policy: EnvEventPolicy | None = None,
        summary: str = "",
    ) -> EnvEvent:
        pol = policy or self._policies.get(kind, "silent_context")
        ev = EnvEvent(kind=kind, payload=dict(payload or {}), policy=pol, summary=summary.strip())
        self._latest[kind] = ev
        self._history.append(ev)
        self._refresh_system_extra()
        emit = getattr(self.engine, "emit", None)
        if callable(emit):
            emit("env_event", {"kind": ev.kind, "policy": ev.policy, "payload": dict(ev.payload)})
        for fn in tuple(self._listeners):
            try:
                fn(ev)
            except Exception:  # noqa: BLE001
                log.debug("env_event listener failed for %s", kind, exc_info=True)
        return ev

    def publish_tyto(self, scores: Any, seconds: float = 5.0) -> EnvEvent:
        payload, summary = _format_tyto(scores, seconds)
        return self.publish("audio.tyto_window", payload, policy="silent_context", summary=summary)

    def publish_gps(self, fix: dict[str, Any]) -> EnvEvent | None:
        if not isinstance(fix, dict):
            return None
        state = str(fix.get("fix_state") or "unknown")
        prev = self.latest("nav.fix_state")
        if prev is not None and prev.payload.get("fix_state") == state:
            return None
        payload = {
            "fix_state": state,
            "lat": round(float(fix.get("lat") or 0.0), 5),
            "lon": round(float(fix.get("lon") or 0.0), 5),
            "accuracy_m": fix.get("accuracy_m"),
        }
        summary = (
            f"GPS fix state is '{state}' ({payload['lat']:.4f}, {payload['lon']:.4f}); "
            "mention fix quality if asked for exact location."
            if state in ("no_fix", "cached") else ""
        )
        return self.publish("nav.fix_state", payload, policy="silent_context", summary=summary)

    def _refresh_system_extra(self) -> None:
        extra = getattr(self.engine, "system_extra", None)
        if not isinstance(extra, list):
            return
        lines = [ev.summary for ev in self._latest.values() if ev.summary]
        block = "\n".join(lines[:4])
        if block == self._context_block:
            return
        if self._context_block and self._context_block in extra:
            extra.remove(self._context_block)
        self._context_block = block
        if block:
            extra.append(block)


__all__ = ["EnvEvent", "EnvEventPolicy", "EnvironmentEventBus"]
