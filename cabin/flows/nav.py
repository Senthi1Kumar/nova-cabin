"""Navigation confirm flow: ``ask_destination`` -> ``confirm_place`` -> ``route``.

It starts from the model (the ``confirm_navigation`` tool, which the model calls when the driver wants to be asked
before a route starts, or names a place that needs a check) or from the payment receipt, where it replaces the
yes / no "Drive there?" intercept. The destination comes from the toolbox's geocoder and the route from
``Toolbox.navigate_place`` (the ``navigate_to`` result: guidance, the nav panel and the map); this flow decides
nothing about the trip, it only asks and confirms.
"""
from __future__ import annotations

import logging
import time

from ..payment import CANCEL_RE, drive_reply, normalise
from ..services.maps import Place
from .base import Flow, function, node

log = logging.getLogger("flows.nav")

ASK, CONFIRM, ROUTE = "ask_destination", "confirm_place", "route"
CONFIRM_TTL_S = 30.0


class NavFlow(Flow):
    name = "navigation"

    def __init__(self, rt, place: dict | None = None, *, llm_speaks: bool = False, offer: bool = False) -> None:
        self.rt = rt
        self.place = place                       # name, lat, lon, address of the place being confirmed
        self.llm_speaks = llm_speaks             # the model asks the question (entered from a tool call)
        self.offer = offer                       # entered from the receipt: show the ask chip
        self.entered = time.monotonic()
        self.node = ""

    # ── nodes ────────────────────────────────────────────────────
    def ask_node(self):
        return node(ASK, [
            function("set_destination", "Set where the driver wants to go, as they said it.", self._set_destination,
                     {"destination": {"type": "string", "description": "Place name or address"}}, ["destination"],
                     rt=self.rt),
            function("cancel_navigation", "The driver does not want to navigate after all.", self._cancel, rt=self.rt)],
            respond=True)

    def confirm_node(self):
        return node(CONFIRM, [
            function("confirm_destination", "The driver said yes: start navigation to the place being confirmed.",
                     self._confirm, rt=self.rt),
            function("change_destination", "The driver wants a different place.", self._change, rt=self.rt),
            function("cancel_navigation", "The driver said no and wants no navigation.", self._cancel, rt=self.rt)],
            respond=self.llm_speaks)

    def route_node(self):
        return node(ROUTE)

    def hint(self) -> str:
        name = (self.place or {}).get("name", "the place")
        if self.node == ASK:
            return ("Navigation: ask the driver where they want to go, in one short question. When they name a place "
                    "call set_destination. If they change their mind call cancel_navigation.")
        if self.node == CONFIRM:
            return (f"Navigation: ask the driver in one short sentence whether to navigate to {name}. Yes: call "
                    "confirm_destination. A different place: call change_destination. No: call cancel_navigation.")
        return ""

    def alive(self) -> bool:
        if self.node == CONFIRM and time.monotonic() - self.entered > CONFIRM_TTL_S:
            return False
        return True

    # ── transitions ──────────────────────────────────────────────
    async def start(self) -> None:
        """Enter at ``confirm_place`` (a place is known) or ``ask_destination``."""
        rt = self.rt
        if self.place:
            await rt.enter(self, self.confirm_node())
            if self.offer:
                rt.e.emit("ask", {"text": "Drive there?", "kind": "drive_there", "place": self.place.get("name")})
            if not self.llm_speaks:
                await rt.say(f"Do you want me to drive to {self.place.get('name', 'the place')}?")
        else:
            await rt.enter(self, self.ask_node())

    async def _set_destination(self, args, flow_manager):
        text = str(args.get("destination") or "").strip()
        if not text:
            return {"error": "no destination given"}, None
        try:
            found = await self.rt.e.tools._resolve(text)
        except Exception as e:                                       # noqa: BLE001
            return {"error": f"could not find '{text}'"[:200], "kind": type(e).__name__}, None
        self.place = {"name": found.name, "lat": found.lat, "lon": found.lon, "address": getattr(found, "address", "")}
        self.entered = time.monotonic()
        self.llm_speaks = True
        return {"status": "confirm", "place": found.name, "address": self.place["address"]}, self.rt.edge(self.confirm_node())

    async def _change(self, args, flow_manager):
        self.place = None
        return {"status": "asking"}, self.rt.edge(self.ask_node())

    async def _confirm(self, args, flow_manager):
        return await self.route()

    async def _cancel(self, args, flow_manager):
        await self.cancel(speak=False)
        return {"status": "cancelled", "instruction": "Navigation was not started. Say okay, in a few words."}

    async def route(self) -> dict:
        """Start guidance to the confirmed place and return the ``navigate_to`` result."""
        rt = self.rt
        await rt.goto(self.route_node())
        p = self.place or {}
        dest = Place(name=str(p.get("name") or "destination"), lat=float(p["lat"]), lon=float(p["lon"]),
                     address=str(p.get("address") or ""))
        try:
            result, _card, nav = await rt.e.tools.navigate_place(dest)
        except Exception as e:                                       # noqa: BLE001
            log.warning("route failed: %s", type(e).__name__)
            await rt.leave()
            return {"error": "could not start navigation"}
        if nav:
            rt.e.nav_open = True
            await rt.brain.ui("nav", nav)
        await rt.leave()
        return result if isinstance(result, dict) else {"ok": True}

    async def cancel(self, speak: bool = True) -> None:
        await self.rt.leave()
        if speak:
            await self.rt.say("Okay.")

    # ── driver's words and card buttons ──────────────────────────
    async def intercept(self, text: str) -> bool:
        t = normalise(text)
        if self.node == CONFIRM:
            reply = drive_reply(t)
            if reply == "yes":
                await self._go()
                return True
            if reply == "no" or CANCEL_RE.match(t):
                await self.cancel()
                return True
        elif self.node == ASK and CANCEL_RE.match(t):
            await self.cancel()
            return True
        return False

    async def action(self, key: str) -> bool:
        if key != "drive_there" or self.node != CONFIRM:             # the receipt's button is a yes
            return False
        await self._go()
        return True

    async def _go(self) -> None:
        result = await self.route()
        if result.get("error"):
            await self.rt.say("I couldn't start navigation.")
        else:
            await self.rt.say(f"Starting navigation to {result.get('navigating_to', 'your destination')}.")


def entry_functions(rt) -> list:
    """Global functions that start the flow from the model."""

    async def confirm_navigation(args, flow_manager):
        dest = str(args.get("destination") or "").strip()
        flow = NavFlow(rt, llm_speaks=True)
        rt.flow = flow
        if not dest:
            return {"status": "need_destination"}, rt.edge(flow.ask_node())
        try:
            found = await rt.e.tools._resolve(dest)
        except Exception:                                            # noqa: BLE001
            rt.flow = None
            return {"error": f"could not find '{dest}'"[:200]}, None
        flow.place = {"name": found.name, "lat": found.lat, "lon": found.lon,
                      "address": getattr(found, "address", "")}
        return {"status": "confirm", "place": found.name}, rt.edge(flow.confirm_node())

    return [function(
        "confirm_navigation",
        "Ask the driver to confirm before starting navigation: when they want to be asked first, or the place is "
        "ambiguous. For a clear 'take me to X' use navigate_to instead.",
        confirm_navigation, {"destination": {"type": "string", "description": "Place name, if the driver said one"}},
        rt=rt)]


__all__ = ["ASK", "CONFIRM", "ROUTE", "NavFlow", "entry_functions"]
