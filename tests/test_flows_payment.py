"""Payment flow on the Pipecat brain: review -> method -> verify -> otp -> capture -> receipt | declined."""
import asyncio
import logging
import sys
import types
import uuid

import pytest
from flows_rig import FlowRig, until
from loguru import logger
from respond_rig import ScriptedLLM, call, run, said, text

from cabin.config import Settings
from cabin.flows import adapters
from cabin.flows.adapters import LiveKeyRefused, StripeTestCapture, TwilioVerifyService, VerifyOtpService, build_stripe
from cabin.flows.fakes import FakeStripe, FakeVerify
from cabin.payment import Payment


def cart(total: float = 8.5, place_id: str | None = None) -> dict:
    """A cart at a merchant no earlier checkout paid (the ledger is shared by the test session), so a code is asked."""
    return {"lines": [{"item_id": "i1", "name": "Latte", "qty": 2, "unit_price": total / 2, "options": {}}],
            "total": total, "currency": "USD",
            "place": {"id": place_id or f"p_{uuid.uuid4().hex[:8]}", "name": "Blue Bottle"}}


class Captured:
    """Everything the process logs while a test runs (stdlib logging and Pipecat's loguru)."""

    def __init__(self, caplog):
        caplog.set_level(logging.DEBUG)
        self.caplog, self.lines = caplog, []
        self.sink = logger.add(self.lines.append, level="DEBUG")

    def text(self) -> str:
        return " ".join(self.lines) + " " + self.caplog.text

    def close(self):
        logger.remove(self.sink)


def flow(llm=None, **kw):
    return FlowRig(llm or ScriptedLLM([text("The model must not be asked.")]), payment=True,
                   PAY_SIM_STEP_S="0.01", **kw)


def go(r, body):
    async def main():
        await r.ready()
        await body(r)
    run(main())


async def waiting_for_code(r):
    pay = r.pay
    await until(lambda: pay.co is not None and pay.co.stage == "otp" and pay.co.waiter is not None, 10)
    return pay.co.phone_note


def prompts(r) -> str:
    """Everything the model was sent, and the history it owns."""
    return str(r.llm.seen) + str(r.eng.messages)


# ── the path ─────────────────────────────────────────────────────
def test_review_to_receipt_with_a_code_and_the_code_never_reaches_the_model_or_the_logs(caplog):
    cap = Captured(caplog)
    r = flow()
    codes = []

    async def body(r):
        await r.pay.begin(cart())
        assert r.nodes() == ["free", "review"] and r.rt.node == "review"
        await r.say("approve")
        codes.append(await waiting_for_code(r))
        assert r.rt.node == "otp"
        await r.say("what's the weather")                           # swallowed while a code is awaited
        await r.say(" ".join(codes[0]))
        await r.say("yes")
        await until(lambda: r.pay.co is None, 10)
        await until(lambda: r.rt.flow is None, 5)
    try:
        go(r, body)
    finally:
        cap.close()
    n = r.nodes()
    assert n == ["free", "review", "method", "verify", "otp", "verify", "capture", "receipt", "free"]
    assert n.index("otp") < n.index("capture")                       # the code was asked before anything was captured
    code = codes[0]
    assert r.llm.seen == [] and r.eng.messages == []
    assert code not in prompts(r) and code not in cap.text()
    assert " ".join(code) not in cap.text()
    spoken = " ".join(said(r.rig))
    assert "I heard" in spoken and "Paid" in spoken
    assert any(k == "card" and v and v.get("kind") == "receipt" for k, v in r.rig.events)


def test_a_known_merchant_needs_no_code_and_the_flow_does_not_ask_for_one():
    r = flow()

    async def body(r):
        r.pay.known_merchant = lambda _id: True
        await r.pay.begin(cart(3.0))
        await r.say("approve")
        await until(lambda: r.pay.co is None, 10)
        await until(lambda: r.rt.flow is None, 5)
    go(r, body)
    assert r.nodes() == ["free", "review", "method", "verify", "capture", "receipt", "free"]


def test_driveauth_requires_a_code_for_a_new_merchant_and_the_flow_never_skips_it():
    r = flow()
    seen = {}

    async def body(r):
        await r.pay.begin(cart(250.0))
        await r.say("approve")
        await waiting_for_code(r)
        seen["trace"] = r.nodes()
        seen["stripe"] = len(r.charger.calls) if r.charger else 0
        await r.say("cancel")
        await until(lambda: r.rt.flow is None, 5)
    go(r, body)
    assert "otp" in seen["trace"] and "capture" not in seen["trace"] and "receipt" not in seen["trace"]


def test_declined_returns_to_review_and_nothing_is_captured():
    stripe = FakeStripe()
    r = flow(charger=stripe, PAY_SIM_VOICE="impostor", PAY_SIM_FACE="impostor")

    async def body(r):
        r.pay.known_merchant = lambda _id: True
        await r.pay.begin(cart(4.0))
        await r.say("approve")
        await until(lambda: r.nodes()[-3:] == ["verify", "declined", "review"], 10)
        assert r.pay.co is not None and r.pay.co.stage == "review" and r.pay.co.attempts == 1
        assert r.rt.flow is not None and r.rt.node == "review"
    go(r, body)
    assert stripe.calls == []
    assert "capture" not in r.nodes()


def test_cancel_in_review_closes_with_nothing_charged():
    stripe = FakeStripe()
    r = flow(charger=stripe)

    async def body(r):
        await r.pay.begin(cart())
        await r.say("never mind")
        assert r.pay.co is None and r.rt.flow is None
    go(r, body)
    assert r.nodes() == ["free", "review", "free"]
    assert any("Nothing was charged" in s for s in said(r.rig))
    assert stripe.calls == []


def test_cancel_while_a_code_is_awaited_closes_with_nothing_charged():
    stripe = FakeStripe()
    r = flow(charger=stripe)

    async def body(r):
        await r.pay.begin(cart())
        await r.say("approve")
        await waiting_for_code(r)
        await r.say("cancel")
        await until(lambda: r.pay.co is None and r.rt.flow is None, 5)
    go(r, body)
    assert r.nodes()[-1] == "free" and "capture" not in r.nodes()
    assert any("Nothing was charged" in s for s in said(r.rig))
    assert stripe.calls == []


def test_card_buttons_map_to_node_transitions():
    stripe = FakeStripe()
    r = flow(charger=stripe)

    async def body(r):
        eng, pay = r.eng, r.pay
        await pay.begin(cart())
        before = pay.co.card_token
        await eng.action_handlers["swap_card"]({})
        assert pay.co.card_token != before and r.rt.node == "review"
        await eng.action_handlers["approve_face"]({})
        await until(lambda: "verify" in r.nodes(), 5)
        assert r.nodes()[:4] == ["free", "review", "method", "verify"]
        await until(lambda: r.pay.co is None or r.pay.co.stage == "otp", 10)
        await eng.action_handlers["cancel"]({})
        await until(lambda: r.pay.co is None and r.rt.flow is None, 5)
    go(r, body)
    assert r.nodes()[-1] == "free" and stripe.calls == []


def test_the_model_can_approve_when_the_words_match_no_phrase():
    llm = ScriptedLLM([call("approve_payment", {"method": "voice"})], [text("Checking now.")])
    r = flow(llm)

    async def body(r):
        await r.pay.begin(cart())
        await r.say("alright, you may go ahead and take the money")
        await waiting_for_code(r)
        assert r.nodes()[:4] == ["free", "review", "method", "verify"]
        assert {"approve_payment", "change_card", "cancel_checkout", "get_weather"} <= set(r.tool_names(0))
        assert "Checkout for" in llm.systems[0]
        await r.say("cancel")
        await until(lambda: r.pay.co is None, 5)
    go(r, body)


def test_the_otp_node_offers_the_model_nothing():
    r = flow()

    async def body(r):
        await r.pay.begin(cart())
        await r.say("approve")
        await waiting_for_code(r)
        assert r.rt.node == "otp" and r.rt._cfg["functions"] == []
        await r.say("cancel")
        await until(lambda: r.pay.co is None, 5)
    go(r, body)


# ── the Stripe adapter ───────────────────────────────────────────
def test_stripe_gets_the_total_in_minor_units_and_the_receipt_follows():
    stripe = FakeStripe()
    r = flow(charger=stripe)

    async def body(r):
        r.pay.known_merchant = lambda _id: True
        await r.pay.begin(cart(19.99))
        await r.say("approve")
        await until(lambda: r.pay.co is None and r.rt.flow is None, 10)
    go(r, body)
    assert len(stripe.calls) == 1
    call_ = stripe.calls[0]
    assert call_["amount_minor"] == round(19.99 * 100) == 1999 and call_["currency"] == "USD"
    assert set(call_["card"]) == {"brand", "last4"} and len(call_["card"]["last4"]) == 4
    assert call_["metadata"]["checkout_id"].startswith("co_")
    assert r.nodes()[-3:] == ["capture", "receipt", "free"]


def test_a_declined_charge_returns_to_review_without_a_receipt():
    stripe = FakeStripe("declined")
    r = flow(charger=stripe)

    async def body(r):
        r.pay.known_merchant = lambda _id: True
        await r.pay.begin(cart(5.0))
        await r.say("approve")
        await until(lambda: r.nodes()[-3:] == ["capture", "declined", "review"], 10)
        assert r.pay.co is not None and r.pay.co.stage == "review"
    go(r, body)
    assert len(stripe.calls) == 1
    assert not any(k == "card" and v and v.get("kind") == "receipt" for k, v in r.rig.events)
    assert any("declined" in s for s in said(r.rig))


def test_a_live_stripe_key_is_refused():
    with pytest.raises(LiveKeyRefused):
        StripeTestCapture("sk_live_abc123", stripe_module=types.SimpleNamespace())
    with pytest.raises(LiveKeyRefused):
        StripeTestCapture("rk_live_abc123", stripe_module=types.SimpleNamespace())
    with pytest.raises(ValueError):
        StripeTestCapture("pk_test_abc", stripe_module=types.SimpleNamespace())
    assert StripeTestCapture("rk_test_abc", stripe_module=types.SimpleNamespace())._key == "rk_test_abc"
    assert build_stripe(Settings(raw={"STRIPE_SECRET_KEY": "sk_live_abc123"})) is None
    assert build_stripe(Settings(raw={})) is None


def test_stripe_without_the_sdk_stays_simulated(monkeypatch):
    monkeypatch.setitem(sys.modules, "stripe", None)                 # import raises ImportError
    assert build_stripe(Settings(raw={"STRIPE_SECRET_KEY": "sk_test_abc"})) is None


def test_the_real_stripe_adapter_charges_a_test_payment_method():
    sent = {}

    class Intent:
        id, status = "pi_1", "succeeded"

    def create(**params):
        sent.update(params)
        return Intent()

    module = types.SimpleNamespace(PaymentIntent=types.SimpleNamespace(create=create))
    cap = StripeTestCapture("sk_test_abc", stripe_module=module)
    res = asyncio.run(cap.create_and_capture(1999, "USD", {"brand": "Mastercard", "last4": "4444"},
                                             {"checkout_id": "co_1"}))
    assert res.ok and res.id == "pi_1"
    assert sent["amount"] == 1999 and sent["currency"] == "usd" and sent["payment_method"] == "pm_card_mastercard"
    assert sent["api_key"] == "sk_test_abc" and sent["idempotency_key"] == "co_1"


# ── the Twilio Verify adapter ────────────────────────────────────
def test_a_verify_code_is_checked_by_the_service_and_never_reaches_the_model_or_the_logs(caplog):
    cap = Captured(caplog)
    verify = FakeVerify(code="482917")
    r = flow(verify=verify)

    async def body(r):
        r.pay.phone = "+15550001111"
        await r.pay.begin(cart())
        await r.say("approve")
        await waiting_for_code(r)
        assert r.pay.co.phone_note == ""                             # no notice carries the code: it is a text message
        await r.say("four eight two nine one seven")
        await r.say("yes")
        await until(lambda: r.pay.co is None and r.rt.flow is None, 10)
    try:
        go(r, body)
    finally:
        cap.close()
    assert verify.started == ["+15550001111"] and verify.checked == [("+15550001111", "482917")]
    assert "capture" in r.nodes() and r.nodes()[-1] == "free"
    assert "482917" not in prompts(r) and "482917" not in cap.text()
    assert any("texted" in s for s in said(r.rig))


def test_verify_wrong_code_counts_down_then_locks():
    service = VerifyOtpService(FakeVerify(script=["denied"]), max_attempts=2)

    async def body():
        ch = await service.issue("+1555", "x")
        first = await service.verify(ch.challenge_id, "000000")
        second = await service.verify(ch.challenge_id, "000000")
        third = await service.verify(ch.challenge_id, "000000")
        return ch, first, second, third
    ch, first, second, third = asyncio.run(body())
    assert (first.success, first.detail) == (False, "mismatch:1")
    assert (second.success, second.detail) == (False, "locked") and ch.attempts_left == 0
    assert third.detail == "locked"


def test_verify_expired_and_approved_statuses():
    service = VerifyOtpService(FakeVerify(script=["expired"]))
    ok = VerifyOtpService(FakeVerify(code="123456"))

    async def body():
        a = await service.issue("+1555", "x")
        b = await ok.issue("+1555", "x")
        return await service.verify(a.challenge_id, "1"), await ok.verify(b.challenge_id, "123456")
    expired, good = asyncio.run(body())
    assert expired.detail == "expired" and good.success


def test_the_real_verify_service_maps_twilio_answers():
    calls = {}

    class Err(Exception):
        def __init__(self, code):
            self.code = code

    class Checks:
        def create(self, to, code):
            calls["check"] = (to, code)
            if code == "locked":
                raise Err(60202)
            if code == "gone":
                raise Err(20404)
            return types.SimpleNamespace(status="approved" if code == "111111" else "pending")

    class Verifications:
        def create(self, to, channel):
            calls["start"] = (to, channel)

    service = types.SimpleNamespace(verifications=Verifications(), verification_checks=Checks())
    client = types.SimpleNamespace(verify=types.SimpleNamespace(v2=types.SimpleNamespace(services=lambda sid: service)))
    svc = TwilioVerifyService("AC1", "tok", "VA1", client=client)

    async def body():
        return (await svc.start("+1555"), await svc.check("+1555", "111111"), await svc.check("+1555", "222222"),
                await svc.check("+1555", "locked"), await svc.check("+1555", "gone"))
    assert asyncio.run(body()) == (True, adapters.APPROVED, adapters.DENIED, adapters.LOCKED, adapters.EXPIRED)
    assert calls["start"] == ("+1555", "sms")


def test_verify_needs_every_key_and_a_phone_number():
    assert adapters.build_verify(Settings(raw={"TWILIO_ACCOUNT_SID": "AC1", "TWILIO_AUTH_TOKEN": "t"})) is None
    assert adapters.build_verify(Settings(raw={"TWILIO_ACCOUNT_SID": "AC1", "TWILIO_AUTH_TOKEN": "t",
                                               "TWILIO_VERIFY_SERVICE_SID": "VA1"})) is None


def _fake_twilio(monkeypatch):
    made = []

    class Client:
        def __init__(self, *args):
            made.append(args)
            self.verify = types.SimpleNamespace(v2=types.SimpleNamespace(services=lambda sid: sid))

    rest = types.ModuleType("twilio.rest")
    rest.Client = Client
    monkeypatch.setitem(sys.modules, "twilio", types.ModuleType("twilio"))
    monkeypatch.setitem(sys.modules, "twilio.rest", rest)
    return made


def test_verify_prefers_a_twilio_api_key_over_the_auth_token(monkeypatch):
    made = _fake_twilio(monkeypatch)
    base = {"TWILIO_ACCOUNT_SID": "AC1", "TWILIO_VERIFY_SERVICE_SID": "VA1", "DRIVER_PHONE": "+1555"}
    assert adapters.build_verify(Settings(raw={**base, "TWILIO_API_KEY_SID": "SK1",
                                               "TWILIO_API_KEY_SECRET": "s3"})) is not None
    assert made[-1] == ("SK1", "s3", "AC1")
    assert adapters.build_verify(Settings(raw={**base, "TWILIO_AUTH_TOKEN": "tok",
                                               "TWILIO_API_KEY_SID": "SK1", "TWILIO_API_KEY_SECRET": "s3"})) is not None
    assert made[-1] == ("SK1", "s3", "AC1")
    assert adapters.build_verify(Settings(raw={**base, "TWILIO_AUTH_TOKEN": "tok"})) is not None
    assert made[-1] == ("AC1", "tok")
    assert adapters.build_verify(Settings(raw={**base, "TWILIO_API_KEY_SID": "SK1"})) is None


# ── flag off ─────────────────────────────────────────────────────
def test_without_the_flows_layer_the_payment_has_no_hooks_and_the_old_intercepts_run():
    from respond_rig import make_rig
    rig = make_rig("pipecat", llm=ScriptedLLM([text("x")]))
    rig.eng.tools.extend = lambda *a, **k: None
    pay = Payment(rig.eng)
    pay.install()
    assert pay.charger is None and pay.on_begin is None and pay.drive_offer is None and pay.on_otp is None
    assert rig.eng.flows is None
    assert pay.intercept in rig.eng.intercepts and len(rig.eng.intercepts) == 1


def test_stripe_amount_too_small_is_not_called_a_decline():
    class TooSmall(Exception):
        code = "amount_too_small"

    def create(**_params):
        raise TooSmall("Amount must be at least ...")

    module = types.SimpleNamespace(PaymentIntent=types.SimpleNamespace(create=create))
    cap = StripeTestCapture("rk_test_abc", stripe_module=module)
    res = asyncio.run(cap.create_and_capture(3864, "INR", {"brand": "Visa"}, {"checkout_id": "co_2"}))
    assert not res.ok and res.status == "amount_too_small"
    assert "minimum" in res.detail and "declined" not in res.detail
