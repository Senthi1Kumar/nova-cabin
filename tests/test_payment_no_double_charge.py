"""No double charge: cancel during a charge, one capture per checkout, idempotency key per attempt."""
from __future__ import annotations

import asyncio
import functools
import sys
import types
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from test_payment import FakeEngine, cart, seed_known

from cabin import payment as payment_mod
from cabin.flows.adapters import ChargeResult, StripeTestCapture
from cabin.payment import Payment


def arun(fn):
    @functools.wraps(fn)
    def wrapper(*a, **k):
        return asyncio.run(fn(*a, **k))
    return wrapper


class HeldCharger:
    """A charger whose result is released by the test, so the capture stays in flight."""

    def __init__(self, result: ChargeResult):
        self.result, self.calls = result, []
        self.entered, self.release = asyncio.Event(), asyncio.Event()

    async def create_and_capture(self, amount_minor, currency, card, metadata):
        self.calls.append(dict(metadata))
        self.entered.set()
        await self.release.wait()
        return self.result


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("NOVA_CABIN_DATA", str(tmp_path))
    return tmp_path


def make(charger):
    eng = FakeEngine()
    pay = Payment(eng)
    pay.install()
    pay.charger = charger
    seed_known(pay)
    return eng, pay


async def until(pred, timeout=5.0):
    async def wait():
        while not pred():
            await asyncio.sleep(0.01)
    await asyncio.wait_for(wait(), timeout)


@arun
async def test_cancel_during_capture_reports_charge_truthfully(home):
    charger = HeldCharger(ChargeResult(True, "pi_1", "succeeded"))
    eng, pay = make(charger)
    await pay.begin(cart(4.0))
    co = pay.co
    await pay.intercept("approve")
    await asyncio.wait_for(charger.entered.wait(), 5)
    cancel = asyncio.ensure_future(pay._close(co))
    await asyncio.sleep(0.05)
    assert not cancel.done()                                   # it waits for the card result
    assert not any("Nothing was charged" in s for s in eng.spoken)
    charger.release.set()
    await asyncio.wait_for(cancel, 5)
    await until(lambda: any("went through before the cancel" in s for s in eng.spoken))
    assert any("Blue Bottle" in s and "4" in s for s in eng.spoken)
    assert not any("Nothing was charged" in s for s in eng.spoken)
    assert eng.cards()[-1]["kind"] == "receipt"
    assert [e.kind for e in pay.ledger.entries()][-2:] == ["authorised", "captured"]
    assert len(charger.calls) == 1


@arun
async def test_cancel_during_capture_when_declined_says_nothing_charged(home):
    charger = HeldCharger(ChargeResult(False, "", "requires_payment_method", "The card was declined"))
    eng, pay = make(charger)
    await pay.begin(cart(4.0))
    co = pay.co
    await pay.intercept("approve")
    await asyncio.wait_for(charger.entered.wait(), 5)
    cancel = asyncio.ensure_future(pay._close(co))
    await asyncio.sleep(0.05)
    assert not eng.spoken or not any("Nothing was charged" in s for s in eng.spoken)
    charger.release.set()
    await asyncio.wait_for(cancel, 5)
    await until(lambda: any("Cancelled. Nothing was charged." in s for s in eng.spoken))
    assert co.closed and pay.co is None
    assert pay.ledger.entries() == []
    assert eng.cards()[-1]["title"] == "Checkout cancelled"


@arun
async def test_double_approve_runs_one_capture(home):
    charger = HeldCharger(ChargeResult(True, "pi_1", "succeeded"))
    eng, pay = make(charger)
    await pay.begin(cart(4.0))
    await pay.intercept("approve")
    await asyncio.wait_for(charger.entered.wait(), 5)
    await pay.intercept("approve")
    pay.start_approval("voice")
    # a direct second capture for the same checkout is refused as well
    assert await pay._capture(pay.co, types.SimpleNamespace(success=True, tier="T2", method="voice")) is False
    charger.release.set()
    await until(lambda: pay.co is None)
    assert len(charger.calls) == 1
    assert sum(1 for c in eng.cards() if c.get("kind") == "receipt") == 1
    assert [e.kind for e in pay.ledger.entries()].count("captured") == 1


@arun
async def test_approve_during_verifying_is_ignored(home):
    eng, pay = make(None)
    pay.charger = None
    await pay.begin(cart(4.0))
    co = pay.co
    started = []
    release = asyncio.Event()

    async def slow_run_verifier(c, method):
        started.append(method)
        c.stage = "verifying"
        await release.wait()
        return None, "no", False

    pay._run_verifier = slow_run_verifier
    await pay.intercept("approve")
    await until(lambda: started)
    await pay.intercept("approve")
    await pay.intercept("approve with face id")
    assert pay.start_approval("face") is True
    await asyncio.sleep(0.05)
    assert started == ["voice"]
    release.set()
    await asyncio.wait_for(asyncio.shield(co.task), 5)


def test_idempotency_key_is_checkout_and_attempt(home):
    seen = []

    class Intent:
        id, status = "pi_1", "succeeded"

    def create(**params):
        seen.append(params["idempotency_key"])
        return Intent()

    module = types.SimpleNamespace(PaymentIntent=types.SimpleNamespace(create=create))
    cap = StripeTestCapture("sk_test_abc", stripe_module=module)
    for attempt in (1, 2):
        asyncio.run(cap.create_and_capture(400, "USD", {"brand": "Visa"}, {"checkout_id": "co_9", "attempt": attempt}))
    assert seen == ["co_9:1", "co_9:2"]


@arun
async def test_retry_after_timeout_reuses_key(home):
    keys, outcomes = [], [TimeoutError("read timed out"), None]

    class Intent:
        id, status = "pi_1", "succeeded"

    def create(**params):
        keys.append(params["idempotency_key"])
        err = outcomes.pop(0)
        if err is not None:
            raise err
        return Intent()

    module = types.SimpleNamespace(PaymentIntent=types.SimpleNamespace(create=create))
    eng, pay = make(StripeTestCapture("sk_test_abc", stripe_module=module))
    await pay.begin(cart(4.0))
    co = pay.co
    await pay.intercept("approve")
    await asyncio.wait_for(asyncio.shield(co.task), 5)
    assert pay.co is co and co.stage == "review"               # outcome unknown: back to review, not captured
    await pay.intercept("approve")
    await until(lambda: pay.co is None)
    assert keys == [f"{co.id}:1", f"{co.id}:1"]
    assert payment_mod  # module imported for the settle constant used by cancel


@arun
async def test_new_attempt_after_decline_gets_new_key(home):
    keys = []

    class CardError(Exception):
        code = "card_declined"

    class Intent:
        id, status = "pi_2", "succeeded"

    def create(**params):
        keys.append(params["idempotency_key"])
        if len(keys) == 1:
            raise CardError()
        return Intent()

    module = types.SimpleNamespace(PaymentIntent=types.SimpleNamespace(create=create))
    eng, pay = make(StripeTestCapture("sk_test_abc", stripe_module=module))
    await pay.begin(cart(4.0))
    co = pay.co
    await pay.intercept("approve")
    await asyncio.wait_for(asyncio.shield(co.task), 5)
    await pay.intercept("approve")
    await until(lambda: pay.co is None)
    assert keys == [f"{co.id}:1", f"{co.id}:2"]
