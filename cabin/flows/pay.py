"""Payment flow: ``review`` -> ``method`` -> ``verify`` -> ``otp`` -> ``capture`` -> ``receipt`` | ``declined``.

DriveAuth decides everything about the step-up: its ladder runs inside ``verify`` (``Payment._run_verifier``) and asks
for a one-time code through the host when its policy says so, which is when the flow enters ``otp``. The flow asks,
collects and checks: it never decides whether a code is needed and never skips the step once DriveAuth asks.

The driver's words and the card buttons map to node transitions without the model: approve / face -> ``method``,
cancel -> closed ("Nothing was charged"), a code or its confirmation -> ``Payment.intercept`` while on ``verify`` /
``otp``. The model only sees ``review`` (approve, change card, cancel) and only when the words matched nothing.
The ``otp`` node offers it nothing but cancel, and a spoken code never reaches it.
"""
from __future__ import annotations

import asyncio
import logging

from ..payment import APPROVE_RE, CANCEL_RE, FACE_RE, SWAP_RE, Checkout, Payment, normalise
from .base import Flow, function, node

log = logging.getLogger("flows.pay")

REVIEW, METHOD, VERIFY, OTP, CAPTURE, RECEIPT, DECLINED = (
    "review", "method", "verify", "otp", "capture", "receipt", "declined")


class PaymentFlow(Flow):
    name = "payment"

    def __init__(self, rt, pay: Payment, co: Checkout) -> None:
        self.rt, self.pay, self.co = rt, pay, co
        self.node = ""
        self.done = False

    # ── nodes ────────────────────────────────────────────────────
    def review_node(self):
        return node(REVIEW, [
            function("approve_payment", "The driver approves the payment. Use only when they clearly agree to pay.",
                     self._approve, {"method": {"type": "string", "enum": ["voice", "face"],
                                                "description": "Voice ID or Face ID; omit when not said"}}, rt=self.rt),
            function("change_card", "The driver wants to pay with another saved card.", self._change_card,
                     {"brand": {"type": "string", "description": "visa, mastercard, or empty for the other card"}}, rt=self.rt),
            function("cancel_checkout", "The driver cancels the checkout.", self._cancel_tool, rt=self.rt)])

    def hint(self) -> str:
        co = self.co
        if self.node == REVIEW:
            return (f"Checkout for {co.total:.2f} {co.currency} at {co.place_name} is waiting for the driver. Use "
                    "approve_payment, change_card or cancel_checkout only when they clearly ask. Never ask for or "
                    "repeat card numbers or codes.")
        if self.node in (METHOD, VERIFY, OTP, CAPTURE):
            return ("The payment is being verified. Say nothing about codes or card numbers. Only cancel_checkout "
                    "is possible now.")
        return ""

    def alive(self) -> bool:
        return self.pay.co is self.co and not self.co.closed

    # ── transitions ──────────────────────────────────────────────
    async def start(self) -> None:
        pay = self.pay
        pay.on_otp = self._otp_phase
        await self.rt.enter(self, self.review_node())

    def default_method(self) -> str:
        """Voice unless DriveAuth's verifiers on this device are face only."""
        real = self.pay.bridge.real_methods()
        return "face" if real == ["Face ID"] else "voice"

    async def choose(self, method: str) -> None:
        """Approval with ``method``: ``method`` node, then the verification runs in the background."""
        co = self.co
        if (co.approving or co.closed or (co.task is not None and not co.task.done())
                or co.stage in ("verifying", "capturing", "done")):
            await self.pay.say("I'm already checking. One moment.")
            return
        co.approving = True                    # taken before the first await: a second approval cannot pass the check
        try:
            await self.rt.goto(node(METHOD))
            co.task = asyncio.ensure_future(self._run(method))
        except BaseException:
            co.approving = False
            raise

    async def _run(self, method: str) -> None:
        try:
            await self._verify_and_capture(method)
        finally:
            self.co.approving = False

    async def _verify_and_capture(self, method: str) -> None:
        rt, pay, co = self.rt, self.pay, self.co
        await rt.goto(node(VERIFY))
        result, detail, counts = await pay._run_verifier(co, method)
        if co.closed or rt.flow is not self:
            return
        if result is not None and result.success:
            await rt.goto(node(CAPTURE))
            if await pay._capture(co, result):
                await self.receipt()
            else:
                await self._declined("", counts)                    # the capture declined itself and said why
            return
        await self._declined(detail or (result.detail if result is not None else "") or "Not verified", counts)

    async def _declined(self, detail: str, counts: bool) -> None:
        rt, pay, co = self.rt, self.pay, self.co
        await rt.goto(node(DECLINED))
        if detail:
            await pay._declined(co, detail, count=counts)
        await self._back()

    async def _back(self) -> None:
        """Back to ``review`` while the checkout is open (a failed attempt), else to free conversation."""
        rt = self.rt
        if rt.flow is not self:
            return
        if self.alive():
            await rt.goto(self.review_node())
        else:
            await rt.leave()

    async def receipt(self) -> None:
        if self.done:
            return
        self.done = True
        rt = self.rt
        if rt.flow is self:
            await rt.goto(node(RECEIPT))
            if rt.flow is self:
                await rt.leave()

    async def _otp_phase(self, phase: str) -> None:
        if self.rt.flow is not self or self.co.closed:
            return
        await self.rt.goto(node(OTP) if phase == "start" else node(VERIFY))

    async def cancel(self) -> None:
        co = self.co
        await self.pay._close(co)
        if self.rt.flow is self:
            await self.rt.leave()

    async def swap(self, brand: str | None) -> None:
        await self.pay.swap_card(brand)

    # ── model functions ──────────────────────────────────────────
    async def _approve(self, args, flow_manager):
        method = str(args.get("method") or "") or self.default_method()
        await self.choose("face" if method == "face" else "voice")
        return {"status": "verifying", "instruction": "Say in a few words that you are checking."}, None

    async def _change_card(self, args, flow_manager):
        await self.swap(str(args.get("brand") or "") or None)
        return {"status": "card_changed", "instruction": "The card change was announced. Say nothing more."}, None

    async def _cancel_tool(self, args, flow_manager):
        await self.cancel()
        return {"status": "cancelled", "instruction": "The cancellation was announced. Say nothing more."}, None

    # ── driver's words and card buttons ──────────────────────────
    async def intercept(self, text: str) -> bool:
        t = normalise(text)
        if not t:
            return False
        if self.node == REVIEW:
            if CANCEL_RE.match(t):
                await self.cancel()
                return True
            if FACE_RE.match(t):
                await self.choose("face")
                return True
            if APPROVE_RE.match(t):
                await self.choose("voice")
                return True
            m = SWAP_RE.search(t)
            if m:
                await self.swap(m.group(1) if m.group(1) else None)
                return True
            return False
        if self.node == VERIFY and CANCEL_RE.match(t):
            await self.cancel()
            return True
        # while a code is awaited the payment collects it, reads it back and checks it: nothing goes to the model
        taken = await self.pay.intercept(text)
        if not self.alive() and self.rt.flow is self:
            await self.rt.leave()
        return taken

    async def action(self, key: str) -> bool:
        if key == "approve_voice":
            await self.choose("voice")
        elif key == "approve_face":
            await self.choose("face")
        elif key == "swap_card":
            await self.swap(None)
        elif key == "cancel":
            await self.cancel()
        else:
            return False
        return True


def wire(rt, pay: Payment) -> None:
    """Connect ``pay`` to the runtime: a checkout starts the flow, the receipt hands the trip to the navigation flow,
    and the card / code adapters replace the simulated capture and code when they exist."""
    from .adapters import VerifyOtpService
    from .nav import NavFlow

    async def on_begin(co: Checkout) -> None:
        flow = PaymentFlow(rt, pay, co)
        await flow.start()

    async def drive_offer(place: dict) -> bool:
        flow = rt.flow
        if isinstance(flow, PaymentFlow):
            await flow.receipt()
        await NavFlow(rt, place, offer=True).start()
        return True

    pay.on_begin, pay.drive_offer = on_begin, drive_offer
    if rt.charger is not None:
        pay.charger = rt.charger
    if rt.verify is not None:
        pay.use_otp(VerifyOtpService(rt.verify, max_attempts=3))
        phone = rt.e.cfg.get("DRIVER_PHONE")
        if phone:
            pay.phone = phone
        pay.sms_code = True


__all__ = ["PaymentFlow", "wire"]
