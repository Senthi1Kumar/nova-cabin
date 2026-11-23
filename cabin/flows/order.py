"""Ordering flow: ``browse`` -> ``cart`` -> ``checkout``, then the payment flow.

The shop tools stay the toolbox's own (``cabin/commerce.py``). The brain's tool runner is wrapped (``follow_shop_tools``)
so a shop call also moves the node: finding or opening a place is ``browse``, anything that touches the cart is ``cart``,
and a request to pay goes through ``checkout`` where the cart and total are read back once. A yes at ``checkout`` runs
``shop_request_checkout``, whose ``Payment.begin`` starts the payment flow; from there DriveAuth and the payment flow own
the decision and the receipt. Ordering only reads and edits the cart; it never charges anything and never says an order
is placed (only the payment receipt does). A checkout with an empty cart says so and stays in ``cart``.

A misheard item (the shop's sound-alike hint) becomes a pending suggestion: the model asks "Did you mean X?" and a
plain yes adds X without the model. Cancel at any node leaves the flow with the cart kept.
"""
from __future__ import annotations

import logging
import re
import time

from ..payment import APPROVE_RE, normalise
from .base import Flow, function, node

log = logging.getLogger("flows.order")

BROWSE, CART, CHECKOUT = "browse", "cart", "checkout"
IDLE_TTL_S = 600.0
CHECKOUT_TTL_S = 60.0

CANCEL_RE = re.compile(r"^(?:cancel|cancel (?:it|that|checkout|the order|my order|order)|never ?mind|forget it|"
                       r"stop|stop the order|don'?t order|abort)$")
NO_RE = re.compile(r"^(?:no|nope|not yet|wait|hold on|go back|change (?:it|something|the order)|change|"
                   r"let me change (?:it|something))$")
SOUND_RE = re.compile(r"Closest by sound: (.+?)\. Ask the driver")

SHOP_NODES = {"shop_find_places": BROWSE, "shop_open_place": BROWSE, "shop_add_to_cart": CART,
              "shop_set_qty": CART, "shop_remove": CART, "shop_view_cart": CART, "shop_clear_cart": CART}
SHOP_TOOLS = frozenset(SHOP_NODES) | {"shop_request_checkout"}

NOT_PLACED = ("The order is not placed until the payment receipt; never say it is placed, confirmed or on its way.")


class OrderFlow(Flow):
    name = "ordering"

    def __init__(self, rt) -> None:
        self.rt = rt
        self.node = ""
        self.entered = time.monotonic()
        self.pending: dict | None = None         # a misheard item the driver was asked about

    @property
    def commerce(self):
        return self.rt.e.commerce

    @property
    def shop(self):
        return self.rt.e.shop

    # ── nodes ────────────────────────────────────────────────────
    # ``respond`` is True when a node function returns the node (the turn then needs a model run on it) and False
    # when the flow enters it itself while a tool runs or on the driver's words.
    def browse_node(self, respond: bool = True):
        return node(BROWSE, [self._cancel_fn()], respond=respond)

    def cart_node(self, respond: bool = True):
        return node(CART, [
            function("start_checkout", "The driver wants to pay or check out: read the cart back before paying.",
                     self._start_checkout, rt=self.rt),
            self._cancel_fn()], respond=respond)

    def checkout_node(self, respond: bool = True):
        return node(CHECKOUT, [
            function("back_to_cart", "The driver wants to change something in the cart before paying.",
                     self._back, rt=self.rt),
            self._cancel_fn()], respond=respond)

    def cfg(self, name: str, respond: bool):
        return {BROWSE: self.browse_node, CART: self.cart_node, CHECKOUT: self.checkout_node}[name](respond)

    def _cancel_fn(self):
        return function("cancel_order", "The driver drops the order. The cart is kept and nothing is charged.",
                        self._cancel_tool, rt=self.rt)

    def to(self, name: str):
        """The node a function's transition enters."""
        self._arrive(name)
        return self.rt.edge(self.cfg(name, True))

    async def go(self, name: str) -> None:
        """Enter a node outside a function's return."""
        self._arrive(name)
        await self.rt.goto(self.cfg(name, False))

    def _arrive(self, name: str) -> None:
        self.entered = time.monotonic()
        if name != CART:
            self.pending = None

    def _cart_text(self) -> str:
        res = self.commerce._cart_result()
        items = res.get("items") or []
        if not items:
            return "the cart is empty"
        lines = ", ".join(f"{i['qty']} x {i['name']} ({i['line_total']})" for i in items)
        return f"{lines}; subtotal {res['subtotal']}, tax {res['tax']}, total {res['total']}"

    def hint(self) -> str:
        if self.node == BROWSE:
            return ("Ordering: help the driver choose a place and read its menu in short, spoken sentences (at most "
                    "three options). When they name an item, call shop_add_to_cart. If they drop the idea, call "
                    "cancel_order.")
        if self.node == CART:
            return (f"Ordering, cart: {self._cart_text()}. Every item you say you are adding must be added with "
                    "shop_add_to_cart in this same turn; never say added, adding or I'll add for an item you did "
                    "not call it for. When the tool reports a name that is not on the menu and offers a "
                    "did_you_mean, ask \"Did you mean X?\" and add nothing until the driver says yes. Change "
                    "quantities with shop_set_qty and remove with shop_remove. When the driver wants to pay, call "
                    "start_checkout. If they drop the order, call cancel_order.")
        if self.node == CHECKOUT:
            return (f"Ordering, checkout: {self._cart_text()}. Read the items and the total back once, in one or two "
                    "short sentences, and ask whether to go ahead. Yes: call shop_request_checkout. A change: call "
                    f"back_to_cart. No or cancel: call cancel_order. {NOT_PLACED}")
        return ""

    def alive(self) -> bool:
        age = time.monotonic() - self.entered
        return age <= (CHECKOUT_TTL_S if self.node == CHECKOUT else IDLE_TTL_S)

    def has_items(self) -> bool:
        cart = self.shop.cart
        return bool(cart and cart.lines)

    # ── transitions ──────────────────────────────────────────────
    async def readback(self, execute, args: dict):
        """A request to pay: show the cart. Returns ``(result, quiet, node name or None)``: ``checkout`` to read the
        cart back, or ``cart`` (kept) when it is empty."""
        view, quiet = await execute("shop_view_cart", {})
        if quiet:
            return view, quiet, None
        if not self.has_items():
            return ({"error": "the cart is empty", "instruction":
                     "Tell the driver the cart is empty and ask what to add. Do not start checkout."},
                    False, CART if self.node != CART else None)
        result = {**view, "status": "confirm_cart", "instruction":
                  "Read the items and the total back once and ask whether to go ahead. " + NOT_PLACED}
        return result, False, CHECKOUT

    async def checkout(self, execute, args: dict):
        """The yes: ``shop_request_checkout``, whose payment starts the payment flow. Returns like ``readback``."""
        from .pay import PaymentFlow
        result, quiet = await execute("shop_request_checkout", args)
        if quiet:
            return result, quiet, None
        if isinstance(self.rt.flow, PaymentFlow):
            return {**result, "instruction": "A checkout card is on screen. Tell the driver the total and ask them "
                    "to say approve or use Face ID. " + NOT_PLACED}, False, None
        return result, False, CART if self.node != CART else None

    async def _start_checkout(self, args, flow_manager):
        result, _, nxt = await self.readback(self.rt.brain.runner.execute, args)
        return result, (self.to(nxt) if nxt else None)

    async def _back(self, args, flow_manager):
        return {"status": "cart", "cart": self._cart_text()}, self.to(CART)

    async def _cancel_tool(self, args, flow_manager):
        await self.cancel(speak=False)
        return {"status": "cancelled", "instruction":
                "The cart is kept and nothing was charged. Say that in a few words."}

    async def cancel(self, speak: bool = True) -> None:
        rt = self.rt
        if rt.flow is self:
            await rt.leave()
        if speak:
            await rt.say("Okay. Your cart is kept and nothing was charged." if self.has_items()
                         else "Okay. Nothing was ordered or charged.")

    # ── a misheard item ──────────────────────────────────────────
    def note_add(self, args: dict, result: dict) -> dict:
        """After ``shop_add_to_cart``: turn the shop's sound-alike hint into a question for the driver."""
        m = SOUND_RE.search(str(result.get("error") or ""))
        if not m:
            added = result.get("added")                  # calls of one round finish in any order: only the same
            if self.pending and isinstance(added, dict) and added.get("name") == self.pending["name"]:
                self.pending = None                      # item settles the question
            return result
        names = [n.strip() for n in m.group(1).split(",") if n.strip()]
        if not names:
            return result
        if len(names) == 1:
            self.pending = {"name": names[0], "qty": int(args.get("qty") or 1),
                            "options": args.get("options") if isinstance(args.get("options"), dict) else None}
        ask = " or ".join(names)
        return {**result, "did_you_mean": names,
                "instruction": f"Nothing was added. Ask the driver \"Did you mean {ask}?\" and add nothing until "
                               "they say yes."}

    async def _add_pending(self) -> None:
        item, self.pending = self.pending, None
        res, card, _ = await self.commerce.t_add(item_id=item["name"], qty=item["qty"], options=item["options"])
        rt = self.rt
        if res.get("error"):
            await rt.say("Sorry, I couldn't add that.")
            return
        self.commerce._show(card)
        await rt.say(f"Added {item['name']}. Anything else?")

    # ── driver's words ───────────────────────────────────────────
    async def intercept(self, text: str) -> bool:
        t = normalise(text)
        if not t:
            return False
        if CANCEL_RE.match(t):
            await self.cancel()
            return True
        if self.node == CHECKOUT:
            if APPROVE_RE.match(t):
                await self._pay()
                return True
            if NO_RE.match(t):
                await self.go(CART)
                await self.rt.say("Okay. What would you like to change?")
                return True
        elif self.node == CART and self.pending is not None:
            if APPROVE_RE.match(t):
                await self._add_pending()
                return True
            self.pending = None                                      # anything else answers or drops the question
        return False

    async def _pay(self) -> None:
        """The driver said yes at ``checkout``: the payment flow starts and speaks the total."""
        from .pay import PaymentFlow
        rt = self.rt
        res, _, _ = await self.commerce.t_checkout()
        if isinstance(rt.flow, PaymentFlow):
            return
        await self.go(CART)
        await rt.say(str(res.get("error") or "I couldn't start the payment."))


def follow_shop_tools(rt) -> None:
    """Make the brain's tool runner move the ordering flow along with the shop tools. The runner's handlers are
    registered before the flows layer starts and win over a same-named flow function, so the flow follows the
    call from here."""
    runner = rt.brain.runner
    plain = runner.execute

    async def execute(name: str, args: dict):
        if name not in SHOP_TOOLS:
            return await plain(name, args)
        flow = rt.flow
        if flow is not None and not isinstance(flow, OrderFlow):
            return await plain(name, args)                           # navigation / payment own the conversation
        if flow is None or not flow.alive():
            flow = OrderFlow(rt)
            rt.flow = flow
        if name == "shop_request_checkout":
            step = flow.checkout if flow.node == CHECKOUT else flow.readback
            result, quiet, nxt = await step(plain, dict(args))
        else:
            result, quiet = await plain(name, args)
            nxt = None
            if not quiet:
                if name == "shop_add_to_cart":
                    result = flow.note_add(dict(args), result)
                nxt = SHOP_NODES[name]
        if nxt and nxt != flow.node and rt.flow is flow:
            await flow.go(nxt)
        return result, quiet

    runner.execute = execute


__all__ = ["BROWSE", "CART", "CHECKOUT", "SHOP_TOOLS", "OrderFlow", "follow_shop_tools"]
