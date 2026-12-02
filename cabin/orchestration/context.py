"""Canonical driver profile & turn context resolution across voice, presence, and agents."""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ..guard.classes import Guard
    from ..guard.policy import ResponseObligations, TurnOutcomes

log = logging.getLogger("orchestration.context")
DRIVING_SPEED_MPS = 0.56


def _sole_google_profile(engine) -> str | None:
    """Return the sole profile id with stored Google tokens when unambiguous (helps cold boot without camera)."""
    google = getattr(engine, "google", None)
    store = getattr(google, "store", None)
    home = getattr(store, "home", None)
    if home is None or not home.is_dir():
        return None
    pids: set[str] = set()
    for p in home.glob("*.tok"):
        if p.stem:
            pids.add(p.stem)
    for d in home.iterdir():
        if d.is_dir() and any(d.glob("*.tok")):
            pids.add(d.name)
    return next(iter(pids)) if len(pids) == 1 else None


def resolve_active_pid(engine, explicit_pid: str | None = None) -> str:
    """Resolve active driver profile id across explicit request, presence sensor, DayBrief, and sole Google token."""
    if isinstance(explicit_pid, str) and explicit_pid.strip():
        return explicit_pid.strip()

    presence = getattr(engine, "presence", None)
    if presence is not None:
        info_fn = getattr(presence, "info", None)
        if callable(info_fn):
            try:
                info = info_fn() or {}
                if isinstance(info, dict) and info.get("state") in ("driver", "someone") and info.get("pid"):
                    return str(info["pid"])
            except Exception as exc:  # noqa: BLE001
                log.debug("presence.info() lookup failed (%s)", type(exc).__name__)
        direct_pid = getattr(presence, "pid", None)
        if isinstance(direct_pid, str) and direct_pid.strip():
            return direct_pid.strip()

    brief_pid = getattr(getattr(engine, "day_brief", None), "pid", None)
    if isinstance(brief_pid, str) and brief_pid.strip():
        return brief_pid.strip()

    sole = _sole_google_profile(engine)
    if sole:
        return sole

    return "driver"


@dataclass
class TurnContext:
    """Turn-scoped runtime envelope shared across voice brain, Deep Agents, and MCP gates."""

    pid: str
    is_driving: bool = False
    guard: Guard | None = None
    obligations: ResponseObligations | None = None
    outcomes: TurnOutcomes | None = None
    job_id: str = ""


def turn_context(engine, *, pid: str | None = None, job_id: str = "") -> TurnContext:
    """Construct a fresh ``TurnContext`` from current engine state."""
    speed = float(getattr(getattr(engine, "vehicle", None), "speed_mps", 0.0) or 0.0)
    return TurnContext(
        pid=resolve_active_pid(engine, pid),
        is_driving=speed > DRIVING_SPEED_MPS,
        guard=getattr(engine, "guard", None),
        job_id=job_id,
    )
