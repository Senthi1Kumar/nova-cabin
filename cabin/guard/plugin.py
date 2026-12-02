"""Installs the safety gateway: ``engine.guard``, the untrusted-text prompt line, the PII switch and the egress hook."""
from __future__ import annotations

from . import pii_enabled
from .classes import Guard
from .egress import install_egress
from .firewall import PROMPT_LINE


def install(engine) -> None:
    cfg = engine.cfg
    pii_enabled(cfg)
    engine.guard = Guard()
    if PROMPT_LINE not in engine.system_extra:
        engine.system_extra.append(PROMPT_LINE)
    extra = tuple((cfg.get("EGRESS_ALLOW_EXTRA", "") or "").split(","))
    install_egress(getattr(engine, "http", None), (cfg.get("EGRESS", "log") or "log").strip().lower(), extra)
