"""Unified runtime orchestrator connecting Pipecat turns, Deep Agents HITL, and Google MCP."""
from __future__ import annotations

import logging

from .a2a_mesh import A2AMesh, register_default_cards
from .context import TurnContext, resolve_active_pid, turn_context
from .elicitation import ElicitationBroker
from .env_events import EnvironmentEventBus
from .toolset_router import AutoToolsetCoordinator

log = logging.getLogger("orchestration.runtime")


class RuntimeOrchestrator:
    """Single coordination point installed at ``engine.orchestrator``."""

    def __init__(self, engine) -> None:
        self.engine = engine
        self.broker = ElicitationBroker(engine)
        self.events = EnvironmentEventBus(engine)
        self.a2a = A2AMesh()
        self.router = AutoToolsetCoordinator()
        self.tasks = None
        register_default_cards(self.a2a, engine)
        intercepts = getattr(engine, "intercepts", None)
        if isinstance(intercepts, list) and self.broker.intercept_voice not in intercepts:
            intercepts.insert(0, self.broker.intercept_voice)
        handlers = getattr(engine, "action_handlers", None)
        if isinstance(handlers, dict):
            handlers["open_apps"] = self._open_apps
            handlers.setdefault("approval_respond", self._approval_respond)

    def bind_jobs(self, jobs) -> None:
        from .gateway_tools import install_gateway_tools
        if self.tasks is None:
            self.tasks = install_gateway_tools(self.engine, jobs)

    def select_tools(self, schemas: list[dict], user_text: str = "") -> list[dict]:
        cfg = getattr(self.engine, "cfg", None)
        if cfg is not None and hasattr(cfg, "flag") and not cfg.flag("AUTO_TOOLSET_ROUTING", True):
            return schemas
        return self.router.select_schemas(schemas, user_text, engine=self.engine)

    def resolve_pid(self, explicit_pid: str | None = None) -> str:
        return resolve_active_pid(self.engine, explicit_pid)

    def begin_turn(self, *, pid: str | None = None, job_id: str = "") -> TurnContext:
        return turn_context(self.engine, pid=pid, job_id=job_id)

    def workspace_status(self, pid: str | None = None) -> dict:
        """Return non-secret per-app Google Workspace connector status for ``pid``."""
        active_pid = self.resolve_pid(pid)
        google = getattr(self.engine, "google", None)
        if google is None:
            return {"pid": active_pid, "available": False, "connected_apps": [], "services": {}}
        svcs = google.services(active_pid)
        connected = [s for s, st in svcs.items() if isinstance(st, dict) and st.get("granted") and st.get("enabled")]
        return {"pid": active_pid, "available": True, "connected_apps": connected, "services": svcs}

    async def _approval_respond(self, payload: dict) -> None:
        p = payload or {}
        await self.broker.resolve_ui(str(p.get("id") or ""), str(p.get("decision") or "reject"))

    async def _open_apps(self, _payload: dict | None = None) -> None:
        handlers = getattr(self.engine, "action_handlers", None) or {}
        if "driver_tab" in handlers:
            await handlers["driver_tab"]({"tab": "apps"})


def install_orchestrator(engine) -> RuntimeOrchestrator:
    """Install ``engine.orchestrator`` once and return it."""
    existing = getattr(engine, "orchestrator", None)
    if existing is not None:
        return existing
    orch = RuntimeOrchestrator(engine)
    engine.orchestrator = orch
    return orch
