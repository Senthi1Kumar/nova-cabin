"""The flows layer on the brain worker.

``FlowManager`` shares the speaker pipeline's worker (``brain.speaker.worker``), the brain's ``CabinLLMService`` and
its context aggregator pair, so a node's context and tool frames travel through the same queue as the turn's own and
the flow reads and writes the one history the engine owns. The toolbox's tools are the manager's ``global_functions``
(each runs through the brain's ``CabinToolRunner``), so free-form tools stay available in every node.

Outside a flow the manager sits on the ``free`` node: no node functions, no model run on entry. A flow starts from a
tool (an edge function) or from an intercept / payment hook and ends by returning to ``free``.
"""
from __future__ import annotations

import asyncio
import logging

from pipecat.flows import NO_RESPONSE, FlowManager

from ..pipeline.tool_handlers import protected
from .adapters import StripeCapture, TwilioVerify, VerifyOtpService, build_stripe, build_verify
from . import order
from .base import Flow, function, node

log = logging.getLogger("flows")

FREE = "free"


def flows_enabled(cfg) -> bool:
    return cfg.flag("FLOWS_ENABLED", False) and cfg.get("LLM_PIPELINE", "engine").lower() == "pipecat"


class FlowRuntime:
    def __init__(self, engine, brain, *, worker=None, charger: StripeCapture | None = None,
                 verify: TwilioVerify | None = None) -> None:
        self.e = engine
        self.brain = brain
        self.worker = worker if worker is not None else brain.speaker.worker
        self.charger, self.verify = charger, verify
        self.manager: FlowManager | None = None
        self.flow: Flow | None = None
        self.trace: list[str] = []               # nodes entered, in order
        self._cfg = None
        self._started = False
        self._originals: dict = {}

    # ── lifecycle ────────────────────────────────────────────────
    async def start(self) -> None:
        self.manager = FlowManager(llm=self.brain.llm, context_aggregator=self.brain.pair, worker=self.worker,
                                   global_functions=self._globals())
        await self.manager.initialize(self._free())
        self._started = True
        self.trace.append(FREE)
        self.brain.flow_hint = self.hint
        order.follow_shop_tools(self)
        self.brain.after_bind = self.refresh_tools
        self._wire_engine()

    def _free(self):
        return node(FREE)

    def _globals(self) -> list:
        from .nav import entry_functions
        out = []
        for s in self.e.tools.schemas:
            fn = s.get("function") if isinstance(s, dict) else None
            if not (isinstance(fn, dict) and fn.get("name")):
                continue
            params = fn.get("parameters") or {}
            out.append(function(fn["name"], fn.get("description") or "", self._tool_handler(fn["name"]),
                                dict(params.get("properties") or {}), list(params.get("required") or []),
                                cancel_on_interruption=not protected(fn["name"])))
        return out + entry_functions(self)

    def _tool_handler(self, name: str):
        async def handler(args, flow_manager):
            result, quiet = await self.brain.runner.execute(name, dict(args))
            return (result, NO_RESPONSE) if quiet else result
        return handler

    def record(self, name: str, args: dict, result) -> None:
        """A flow function ran inside a turn: it counts as that turn's tool outcome."""
        from ..brain.compound import outcome_from
        self.brain.outcomes.append(outcome_from(name, args, result, bool(getattr(self.e.cfg, "metric", False))))

    def refresh_tools(self) -> None:
        """The engine's tool set changed; offer the new set again on the current node."""
        if not self._started or self.manager is None:
            return
        self.manager._global_functions = self._globals()          # no public way to replace the globals
        cfg = dict(self._cfg or self._free())
        cfg["respond_immediately"] = False
        asyncio.ensure_future(self._apply(cfg))

    async def _apply(self, cfg) -> None:
        try:
            await self.manager.set_node_from_config(cfg)
        except Exception:                                            # noqa: BLE001
            log.exception("could not re-offer the tools")

    # ── nodes ────────────────────────────────────────────────────
    async def goto(self, cfg) -> None:
        self.edge(cfg)
        await self.manager.set_node_from_config(cfg)

    def edge(self, cfg):
        """Note a node that a function's transition is about to enter; returns it for the function to return."""
        self.trace.append(cfg["name"])
        self._cfg = cfg
        if self.flow is not None:
            self.flow.node = cfg["name"]
        return cfg

    async def enter(self, flow: Flow, cfg) -> None:
        self.flow = flow
        await self.goto(cfg)

    async def leave(self) -> None:
        self.flow = None
        await self.goto(self._free())

    @property
    def node(self) -> str:
        return (self.manager.current_node if self.manager is not None else None) or ""

    def hint(self) -> str:
        return self.flow.hint() if self.flow is not None and self.flow.alive() else ""

    # ── speech ───────────────────────────────────────────────────
    async def say(self, text: str) -> None:
        eng = self.e
        eng.emit("reply", text)
        q: asyncio.Queue = asyncio.Queue()
        q.put_nowait(text)
        q.put_nowait(None)
        try:
            await eng._speak_loop(q)
        except Exception:                                            # noqa: BLE001
            log.exception("could not speak")
        finally:
            if getattr(eng, "state", "") == "speaking":
                eng._set_state("idle", "")

    # ── engine hooks ─────────────────────────────────────────────
    def _wire_engine(self) -> None:
        eng = self.e
        eng.intercepts.insert(0, self.intercept)
        for key in ("approve_voice", "approve_face", "swap_card", "cancel", "drive_there"):
            original = eng.action_handlers.get(key)
            self._originals[key] = original
            eng.action_handlers[key] = self._action(key, original)
        pay = getattr(eng, "payment", None)
        if pay is not None:
            from .pay import wire
            wire(self, pay)

    def _action(self, key, original):
        async def handler(payload: dict) -> None:
            flow = self.flow
            if flow is not None and flow.alive() and await flow.action(key):
                return
            if original is not None:
                await original(payload)
        return handler

    async def intercept(self, text: str) -> bool:
        flow = self.flow
        if flow is None:
            return False
        if not flow.alive():
            await self.leave()
            return False
        return await flow.intercept(text)


async def install(engine, brain) -> FlowRuntime | None:
    """Start the flows layer on ``brain``; on any failure the engine runs without it."""
    try:
        rt = FlowRuntime(engine, brain, charger=build_stripe(engine.cfg), verify=build_verify(engine.cfg))
        await rt.start()
    except Exception:                                                # noqa: BLE001
        log.exception("flows unavailable; the conversation runs without them")
        return None
    engine.flows = rt
    log.info("FLOWS_ENABLED: navigation confirm, ordering and payment run as flows")
    return rt


__all__ = ["FREE", "FlowRuntime", "VerifyOtpService", "flows_enabled", "install"]
