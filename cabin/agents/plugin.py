"""Plugin entry: builds the agent registry and registers the built-in agents."""
from __future__ import annotations

import asyncio
import datetime as dt
import importlib
import logging
import re

from .base import Agent, AgentRequest
from .jobs import AgentJobs
from .nav import NavigationAgent
from .registry import AgentRegistry
from .research import ResearchAgent
from .sales import SalesAgent
from .vehicle import VehicleAgent

OPEN_BRIEF_RE = re.compile(
    r"^(?:please )?(?:open|show|bring up)(?: me)?(?: the| my| that)?(?: last| latest)? "
    r"(?:brief|research|report)(?: please)?$")


class TimeAgent(Agent):
    description = "Current local date, time and timezone of the vehicle."

    def __init__(self, engine) -> None:
        super().__init__("time", engine)

    async def execute(self, request: AgentRequest) -> tuple[dict, str]:
        now = dt.datetime.now().astimezone()
        data = {"iso": now.isoformat(timespec="seconds"), "date": now.strftime("%A, %d %B %Y"),
                "time": now.strftime("%H:%M"), "timezone": now.tzname() or "", "utc_offset": now.strftime("%z")}
        return data, f"{data['date']}, {data['time']} {data['timezone']}"


def install(engine) -> None:
    registry = AgentRegistry(engine)
    engine.agents = registry
    jobs = AgentJobs(engine)
    engine.agent_jobs = jobs

    async def cancel_job(payload: dict) -> None:
        await jobs.cancel(str((payload or {}).get("job_id", "")))

    async def open_brief(payload: dict) -> None:
        if not jobs.open_brief(str((payload or {}).get("job_id") or "")):
            engine.emit("toast", "That brief isn't available")

    async def open_brief_intercept(text: str) -> bool:
        from ..payment import normalise
        if not OPEN_BRIEF_RE.fullmatch(normalise(text)) or not jobs.latest_brief_id():
            return False
        return jobs.open_brief()

    async def follow_up(_payload: dict) -> None:
        jobs.stop_speaking()
        listen = getattr(engine, "listen_now", None)
        if callable(listen):
            listen()
            return
        engine.emit("keyboard", True)

    handlers, closers = getattr(engine, "action_handlers", None), getattr(engine, "closers", None)
    if handlers is not None:
        handlers["job_cancel"] = cancel_job
        handlers["open_brief"] = open_brief
        handlers["follow_up"] = follow_up
    intercepts = getattr(engine, "intercepts", None)
    if intercepts is not None:
        intercepts.append(open_brief_intercept)
    if closers is not None:
        closers.append(jobs.close)
    from ..orchestration import install_orchestrator
    orch = install_orchestrator(engine)
    orch.bind_jobs(jobs)
    from . import steer
    steer.install(engine, jobs)
    from ..google import briefsave
    briefsave.install(engine, jobs, registry)
    registry.register(TimeAgent(engine))
    registry.register(NavigationAgent(engine))
    registry.register(SalesAgent(engine))
    registry.register(VehicleAgent(engine))
    research = ResearchAgent(engine)
    registry.register(research)
    if engine.cfg.get("AGENT_HARNESS", "legacy").strip().lower() == "deep":
        try:
            from .deep import available as deep_available
            if deep_available():
                from .deep.coordinator import DeepCoordinatorAgent
                deep_coord = DeepCoordinatorAgent(engine)
                registry.register(deep_coord)
                if handlers is not None:
                    async def approval_respond(payload: dict) -> None:
                        p = payload or {}
                        aid = str(p.get("id") or "")
                        dec = str(p.get("decision") or "reject")
                        if not await orch.broker.resolve_ui(aid, dec):
                            await deep_coord.submit_approval(aid, dec)
                    handlers["approval_respond"] = approval_respond
                    handlers["deep_cancel"] = cancel_job
        except Exception:
            logging.getLogger("agents.plugin").warning("deep coordinator unavailable", exc_info=True)
    if research._langchain():
        try:
            engine._research_warm = asyncio.get_running_loop().create_task(research.warm())
        except RuntimeError:
            logging.getLogger("agents.plugin").debug("no running loop; pipeline warm-up skipped")
    if research._langchain():
        try:
            loop = asyncio.get_running_loop()
            engine._research_housekeeping = loop.create_task(_housekeeping(engine))
        except RuntimeError:
            logging.getLogger("agents.plugin").debug("no running loop; checkpoint housekeeping skipped")


async def _housekeeping(engine) -> None:
    try:
        store = await asyncio.to_thread(importlib.import_module, "cabin.agents.lc.store")
        await store.housekeeping(engine.cfg.get("RESEARCH_CHECKPOINT_DB") or None)
    except ImportError:
        logging.getLogger("agents.plugin").warning("checkpoint housekeeping unavailable", exc_info=True)
    except Exception:
        logging.getLogger("agents.plugin").warning("checkpoint housekeeping failed", exc_info=True)
