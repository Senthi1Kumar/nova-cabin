"""Wires the Day Brief into the engine: voice intercepts, screen actions and the supervised prefetch loop."""
from __future__ import annotations

import logging

from .day import DayBrief

log = logging.getLogger("brief")


def install(engine) -> None:
    if getattr(engine, "events", None) is None or getattr(engine, "supervisor", None) is None:
        log.info("brief needs the event bus and supervisor; skipped")
        return
    brief = DayBrief(engine)
    engine.day_brief = brief
    engine.action_handlers["day_brief_action"] = brief.on_action
    engine.action_handlers["day_brief_draft"] = brief.on_draft
    engine.action_handlers["day_brief_open"] = brief.on_open
    engine.intercepts.append(brief.intercept)

    original_emit = getattr(engine, "emit", None)
    if callable(original_emit):
        def emit(key, value=None):
            original_emit(key, value)
            if brief.closed or not getattr(brief, "_ui_state", ""):
                return
            if key == "card" and value is not None:
                brief.dismiss()
            elif key == "nav" and isinstance(value, dict) and value.get("active") is not False and value.get("name"):
                brief.dismiss()
            elif key == "state" and value in ("listening", "thinking") and brief._ui_state not in ("", "loading", "speaking"):
                gate = getattr(engine, "google_gate", None)
                pending = getattr(gate, "_pending", None) if gate is not None else None
                if pending is None or pending.done():
                    brief.dismiss()

        engine.emit = emit

    engine.supervisor.add("brief", brief.run, restart="transient")
    closers = getattr(engine, "closers", None)
    if closers is not None:
        closers.append(brief.close)
