"""Sensitive mail is named, never read out: a category from code-only rules, then a TypeSafe check of the subject."""
from __future__ import annotations

import asyncio
import logging
import re

from ..typesafe import TypeSafeError, noul
from . import get_redactor
from .firewall import FLAG_AT, _prob

log = logging.getLogger("guard.sensitive")

CATEGORIES = ("codes", "finance", "health", "legal", "hr", "tax_id")

_RULES: tuple[tuple[str, re.Pattern], ...] = (
    ("codes", re.compile(
        r"\b(?:otp|one[- ]time (?:code|password|passcode)|verification code|security code|sign[- ]?in alert|"
        r"new sign[- ]?in|password(?: reset)?|2fa|login code|confirm(?:ation)? code)\b", re.IGNORECASE)),
    ("tax_id", re.compile(r"\b(?:ssn|social security|pan\b|aadhaar|aadhar|passport|irs|tax id|itin)\b", re.IGNORECASE)),
    ("finance", re.compile(
        r"\b(?:bank|statement|invoice due|card ending|credit card|debit card|account balance|payment due|"
        r"loan|overdraft)\b", re.IGNORECASE)),
    ("health", re.compile(
        r"\b(?:diagnosis|lab results?|test results?|prescription|appointment (?:with|at) (?:the |a )?(?:clinic|hospital|"
        r"doctor|dr\.?)|clinic|medical|patient)\b", re.IGNORECASE)),
    ("legal", re.compile(r"\b(?:lawsuit|court|attorney|subpoena|legal notice|custody|plaintiff|settlement)\b", re.IGNORECASE)),
    ("hr", re.compile(r"\b(?:payroll|offer letter|termination|severance|performance review|salary|resignation)\b", re.IGNORECASE)),
)

_DESC = {
    "codes": "a one-time code, verification code, password or sign-in alert",
    "finance": "a bank, card, statement or invoice matter",
    "health": "a medical, lab or clinic matter",
    "legal": "a legal matter such as a lawsuit, court or attorney",
    "hr": "an employment matter such as payroll, an offer or a termination",
    "tax_id": "a tax or identity number such as SSN, PAN, Aadhaar or passport",
}


def local_category(sender: str, subject: str) -> str | None:
    """One of ``codes|finance|health|legal|hr|tax_id`` from keyword rules, else None."""
    hay = f"{subject or ''} {sender or ''}"
    for cat, pat in _RULES:
        if pat.search(hay):
            return cat
    return None


def _pair(item) -> tuple[str, str]:
    if isinstance(item, dict):
        return str(item.get("sender") or item.get("from") or ""), str(item.get("subject") or "")
    sender, subject = item
    return str(sender or ""), str(subject or "")


async def _ask(subject: str, ts) -> str | None:
    state = get_redactor().redact(subject)
    questions = {f"sensitive_{c}": noul(f"Is this email subject about {_DESC[c]}?") for c in CATEGORIES}
    try:
        answers = await ts.ask(state, questions)
    except TypeSafeError:
        return None
    except Exception:                                                # noqa: BLE001
        log.warning("sensitive check failed")
        return None
    best, top = None, FLAG_AT
    for cat in CATEGORIES:
        p = _prob(answers.get(f"sensitive_{cat}"))
        if p >= top:
            best, top = cat, p
    return best


async def sensitive(items, ts) -> list[str | None]:
    """A category per ``(sender, subject)`` item (or dict with those keys), or None when it is not sensitive.

    Local rules decide first. Only the subject of an item they leave open goes to TypeSafe, and only after the
    PII redactor has replaced addresses and numbers in it; the sender never leaves the device."""
    pairs = [_pair(i) for i in items]
    out: list[str | None] = [local_category(s, subj) for s, subj in pairs]
    if ts is None or not getattr(ts, "available", False):
        return out
    open_at = [i for i, cat in enumerate(out) if cat is None and pairs[i][1].strip()]
    if open_at:
        found = await asyncio.gather(*(_ask(pairs[i][1], ts) for i in open_at))
        for i, cat in zip(open_at, found, strict=True):
            out[i] = cat
    return out
