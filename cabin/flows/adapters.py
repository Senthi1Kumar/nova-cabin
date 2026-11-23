"""Outside services of the payment flow, behind two small interfaces.

``StripeCapture.create_and_capture(amount_minor, currency, card, metadata)`` charges a card in Stripe test mode.
``TwilioVerify.start(phone)`` / ``check(phone, code)`` sends and checks a one-time code through Twilio Verify.

The real classes load their SDK only when it is installed and the keys are present (``build_stripe``,
``build_verify``); otherwise the factories return None and the payment keeps its simulated capture and code.
A live Stripe key (``sk_live_``) is refused everywhere. Nothing here logs a key, a phone number or a code.
"""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Protocol

log = logging.getLogger("flows.adapters")

TEST_KEY_PREFIX = ("sk_test_", "rk_test_")    # secret or restricted test-mode key
LIVE_KEY_PREFIX = ("sk_live_", "rk_live_")
APPROVED, DENIED, EXPIRED, LOCKED = "approved", "denied", "expired", "locked"
TEST_METHODS = {"visa": "pm_card_visa", "mastercard": "pm_card_mastercard", "amex": "pm_card_amex"}


class LiveKeyRefused(ValueError):
    """A live-mode Stripe key was offered; the demo only ever charges test cards."""


@dataclass(frozen=True)
class ChargeResult:
    ok: bool
    id: str = ""
    status: str = ""
    detail: str = ""


class StripeCapture(Protocol):
    async def create_and_capture(self, amount_minor: int, currency: str, card: dict, metadata: dict) -> ChargeResult: ...


class TwilioVerify(Protocol):
    async def start(self, phone: str) -> bool: ...
    async def check(self, phone: str, code: str) -> str: ...


def check_stripe_key(key: str) -> str:
    """``key`` when it is a test-mode secret or restricted key; ``LiveKeyRefused`` for a live one, else ValueError."""
    if key.startswith(LIVE_KEY_PREFIX):
        raise LiveKeyRefused("a live Stripe key is refused; use an sk_test_ or rk_test_ key")
    if not key.startswith(TEST_KEY_PREFIX):
        raise ValueError("STRIPE_SECRET_KEY must start with sk_test_ or rk_test_")
    return key


class StripeTestCapture:
    """A PaymentIntent confirmed with one of Stripe's test payment methods, captured at once."""

    def __init__(self, key: str, stripe_module=None) -> None:
        self._key = check_stripe_key(key)
        if stripe_module is None:
            import stripe as stripe_module                           # noqa: PLC0415 (optional dependency)
        self._stripe = stripe_module

    async def create_and_capture(self, amount_minor: int, currency: str, card: dict, metadata: dict) -> ChargeResult:
        method = TEST_METHODS.get(str(card.get("brand", "")).lower(), "pm_card_visa")
        params = {"amount": int(amount_minor), "currency": currency.lower(), "payment_method": method,
                  "confirm": True, "capture_method": "automatic", "metadata": {k: str(v) for k, v in metadata.items()},
                  "automatic_payment_methods": {"enabled": True, "allow_redirects": "never"}}
        key = str(metadata.get("checkout_id") or "") or None

        def call():
            return self._stripe.PaymentIntent.create(api_key=self._key, idempotency_key=key, **params)

        try:
            intent = await asyncio.to_thread(call)
        except Exception as e:                                       # noqa: BLE001
            code = str(getattr(e, "code", "") or "")
            log.warning("stripe charge failed: %s%s", type(e).__name__, f" ({code})" if code else "")
            if code == "amount_too_small":
                return ChargeResult(False, status=code, detail="The amount is below the minimum card payment")
            return ChargeResult(False, status=code, detail="The card was declined")
        status = str(getattr(intent, "status", "") or "")
        return ChargeResult(status == "succeeded", str(getattr(intent, "id", "") or ""), status,
                            "" if status == "succeeded" else "The card was declined")


class TwilioVerifyService:
    """Twilio Verify over SMS. ``check`` answers approved, denied, expired or locked."""

    def __init__(self, sid: str, token: str, service_sid: str, client=None, *,
                 api_key: str = "", api_secret: str = "") -> None:
        if client is None:
            from twilio.rest import Client                           # noqa: PLC0415 (optional dependency)
            # An API key can be revoked on its own and never grants account-admin rights, so it wins when set.
            client = Client(api_key, api_secret, sid) if api_key and api_secret else Client(sid, token)
        self._service = client.verify.v2.services(service_sid)

    async def start(self, phone: str) -> bool:
        try:
            await asyncio.to_thread(self._service.verifications.create, to=phone, channel="sms")
            return True
        except Exception as e:                                       # noqa: BLE001
            log.warning("verify start failed: %s", type(e).__name__)
            return False

    async def check(self, phone: str, code: str) -> str:
        try:
            res = await asyncio.to_thread(self._service.verification_checks.create, to=phone, code=code)
        except Exception as e:                                       # noqa: BLE001
            number = getattr(e, "code", None)
            log.info("verify check failed: %s", type(e).__name__)
            return LOCKED if number == 60202 else EXPIRED if number == 20404 else DENIED
        return APPROVED if getattr(res, "status", "") == "approved" else DENIED


@dataclass
class _Challenge:
    challenge_id: str
    attempts_left: int


@dataclass
class _Outcome:
    success: bool
    detail: str = ""


class VerifyOtpService:
    """``TwilioVerify`` in the shape ``Payment`` uses for codes: ``issue`` and ``verify`` (awaited by the payment)."""

    def __init__(self, verify: TwilioVerify, max_attempts: int = 3) -> None:
        self._verify = verify
        self._max = max_attempts
        self._phone: dict[str, str] = {}
        self._left: dict[str, _Challenge] = {}
        self._n = 0

    async def issue(self, phone: str, purpose: str) -> _Challenge:
        if not await self._verify.start(phone):
            raise RuntimeError("the code could not be sent")
        self._n += 1
        ch = _Challenge(f"verify-{self._n}", self._max)
        self._phone[ch.challenge_id], self._left[ch.challenge_id] = phone, ch
        return ch

    async def verify(self, challenge_id: str, code: str) -> _Outcome:
        ch = self._left.get(challenge_id)
        if ch is None:
            return _Outcome(False, "unknown-challenge")
        if ch.attempts_left <= 0:
            return _Outcome(False, "locked")
        status = await self._verify.check(self._phone[challenge_id], code)
        if status == APPROVED:
            self._left.pop(challenge_id, None)
            return _Outcome(True, "match")
        if status in (EXPIRED, LOCKED):
            return _Outcome(False, status)
        ch.attempts_left -= 1
        return _Outcome(False, "locked" if ch.attempts_left <= 0 else f"mismatch:{ch.attempts_left}")


def build_stripe(cfg) -> StripeCapture | None:
    """The Stripe test-mode adapter, or None (reason logged, never the key) when it cannot be used."""
    key = (cfg.get("STRIPE_SECRET_KEY") or "").strip()
    if not key:
        return None
    try:
        return StripeTestCapture(key)
    except LiveKeyRefused:
        log.error("STRIPE_SECRET_KEY is a live key; refused, the simulated capture stays")
    except ValueError:
        log.error("STRIPE_SECRET_KEY is not an sk_test_ key; the simulated capture stays")
    except ImportError:
        log.info("the stripe package is not installed; the simulated capture stays")
    return None


def build_verify(cfg) -> TwilioVerify | None:
    """The Twilio Verify adapter, or None when the SDK, the keys or the driver's phone number are missing."""
    sid, token = cfg.get("TWILIO_ACCOUNT_SID"), cfg.get("TWILIO_AUTH_TOKEN")
    key, secret = cfg.get("TWILIO_API_KEY_SID"), cfg.get("TWILIO_API_KEY_SECRET")
    service, phone = cfg.get("TWILIO_VERIFY_SERVICE_SID"), cfg.get("DRIVER_PHONE")
    if not (sid and (token or (key and secret)) and service and phone):
        return None
    try:
        return TwilioVerifyService(sid, token, service, api_key=key, api_secret=secret)
    except ImportError:
        log.info("the twilio package is not installed; the simulated code stays")
    except Exception as e:                                           # noqa: BLE001
        log.warning("twilio verify unavailable: %s", type(e).__name__)
    return None


__all__ = ["APPROVED", "DENIED", "EXPIRED", "LOCKED", "ChargeResult", "LiveKeyRefused", "StripeCapture",
           "StripeTestCapture", "TwilioVerify", "TwilioVerifyService", "VerifyOtpService", "build_stripe",
           "build_verify", "check_stripe_key"]
