"""Fakes of the payment flow's outside services, for tests and offline runs."""
from __future__ import annotations

from .adapters import APPROVED, DENIED, ChargeResult


class FakeStripe:
    """Records every charge; ``outcome`` is ``ok`` or ``declined``."""

    def __init__(self, outcome: str = "ok") -> None:
        self.outcome = outcome
        self.calls: list[dict] = []

    async def create_and_capture(self, amount_minor: int, currency: str, card: dict, metadata: dict) -> ChargeResult:
        self.calls.append({"amount_minor": amount_minor, "currency": currency, "card": dict(card),
                           "metadata": dict(metadata)})
        if self.outcome == "ok":
            return ChargeResult(True, f"pi_fake_{len(self.calls)}", "succeeded")
        return ChargeResult(False, "", "requires_payment_method", "The card was declined")


class FakeVerify:
    """Starts always succeed unless ``start_ok`` is False; ``check`` answers the scripted statuses, then the last.

    ``code`` is the one code that is approved when no script is given."""

    def __init__(self, code: str = "482917", script: list[str] | None = None, start_ok: bool = True) -> None:
        self.code, self.script, self.start_ok = code, list(script or []), start_ok
        self.started: list[str] = []
        self.checked: list[tuple[str, str]] = []

    async def start(self, phone: str) -> bool:
        self.started.append(phone)
        return self.start_ok

    async def check(self, phone: str, code: str) -> str:
        self.checked.append((phone, code))
        if self.script:
            return self.script.pop(0) if len(self.script) > 1 else self.script[0]
        return APPROVED if code == self.code else DENIED
