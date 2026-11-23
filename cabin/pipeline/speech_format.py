"""Reply text to speakable text, ahead of the TTS service.

    TTSSpeakFrame(text) -> SpeechFormat -> TTSSpeakFrame(speakable text)

``format_speech`` is a fixed list of ``Rule`` rows applied in order, so every spoken form is one table
entry: markdown and URLs, one-time codes and long digit strings (read digit by digit), rupee and other
currency amounts, dates, times, and unit abbreviations.
"""
from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass

from pipecat.frames.frames import AggregatedTextFrame, Frame, TTSSpeakFrame
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor

from ..engine import clean_for_speech

MONTHS = ("January", "February", "March", "April", "May", "June", "July", "August", "September",
          "October", "November", "December")

# symbol or code -> (singular, plural, minor unit)
CURRENCIES: dict[str, tuple[str, str, str]] = {
    "₹": ("rupee", "rupees", "paise"),
    "Rs": ("rupee", "rupees", "paise"),
    "INR": ("rupee", "rupees", "paise"),
    "$": ("dollar", "dollars", "cents"),
    "€": ("euro", "euros", "cents"),
    "£": ("pound", "pounds", "pence"),
}

# unit text as written -> (singular, plural); matched right after a number
UNITS: dict[str, tuple[str, str]] = {
    "km/h": ("kilometer per hour", "kilometers per hour"),
    "kmph": ("kilometer per hour", "kilometers per hour"),
    "mph": ("mile per hour", "miles per hour"),
    "kWh": ("kilowatt hour", "kilowatt hours"),
    "kW": ("kilowatt", "kilowatts"),
    "km": ("kilometer", "kilometers"),
    "kg": ("kilogram", "kilograms"),
    "mins": ("minute", "minutes"),
    "min": ("minute", "minutes"),
    "hrs": ("hour", "hours"),
    "hr": ("hour", "hours"),
    "°C": ("degree Celsius", "degrees Celsius"),
    "°F": ("degree Fahrenheit", "degrees Fahrenheit"),
    "°": ("degree", "degrees"),
    "%": ("percent", "percent"),
}

_CODE_WORDS = r"(?:otp|code|pin|passcode|password|verification|token)"
_NUM = r"\d{1,3}(?:,\d{2,3})+(?:\.\d+)?|\d+(?:\.\d+)?"


def _digits(s: str) -> str:
    return " ".join(s)


def _code(m: re.Match) -> str:
    return m.group(1) + _digits(m.group(2))


def _long_digits(m: re.Match) -> str:
    return _digits(m.group(0))


def _money(m: re.Match) -> str:
    sym = m.group("cur")
    one, many, minor = CURRENCIES["Rs" if sym.lower().startswith("rs") else sym.upper() if sym.isalpha() else sym]
    whole, _, frac = m.group("amt").partition(".")
    big = (m.group("mag") or "").strip()
    if big:                                                      # "2.5 lakh rupees"
        return f"{m.group('amt')} {big} {many}"
    noun = one if whole.replace(",", "") == "1" and not frac.strip("0") else many
    out = f"{whole} {noun}"
    if frac.strip("0"):
        out += f" {int(frac.ljust(2, '0')[:2])} {minor}"
    return out


def _iso_date(m: re.Match) -> str:
    y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
    return f"{d} {MONTHS[mo - 1]} {y}" if 1 <= mo <= 12 and 1 <= d <= 31 else m.group(0)


def _dmy_date(m: re.Match) -> str:
    d, mo, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
    return f"{d} {MONTHS[mo - 1]} {y}" if 1 <= mo <= 12 and 1 <= d <= 31 else m.group(0)


def _clock_ampm(m: re.Match) -> str:
    h, mi, ap = int(m.group(1)), int(m.group(2)), m.group(3).lower()
    if not (1 <= h <= 12 and mi < 60):
        return m.group(0)
    return f"{h} {ap} m" if mi == 0 else f"{h} {'oh ' if mi < 10 else ''}{mi} {ap} m"


def _clock_24h(m: re.Match) -> str:
    h, mi = int(m.group(1)), int(m.group(2))
    if h > 23 or mi > 59:
        return m.group(0)
    return f"{h} o'clock" if mi == 0 else f"{h} {'oh ' if mi < 10 else ''}{mi}"


def _unit(m: re.Match) -> str:
    one, many = UNITS[m.group("unit")]
    num = m.group("num")
    return f"{num} {one if num == '1' else many}"


@dataclass(frozen=True)
class Rule:
    name: str
    pattern: re.Pattern
    repl: str | Callable[[re.Match], str]


def _unit_pattern() -> str:
    names = sorted(UNITS, key=len, reverse=True)
    return "|".join(re.escape(u) for u in names)


RULES: tuple[Rule, ...] = (
    # a one-time code read out: "your code is 482913", "OTP: 4829"
    Rule("code", re.compile(rf"(?i)\b({_CODE_WORDS}\b[^\d\n]{{0,24}}?)(\d{{4,8}})\b"), _code),
    # nine or more digits in a row (phone, account, card tail) are never a quantity
    Rule("long_digits", re.compile(r"(?<![\d,.₹$€£])\d{9,}(?![\d.,]\d)"), _long_digits),
    Rule("money", re.compile(
        rf"(?P<cur>₹|\$|€|£|\bRs\.?|\bINR)\s?(?P<amt>{_NUM})(?:\s?(?P<mag>lakhs?|crores?|thousand|million|billion|k|Cr|L)\b)?"),
        _money),
    Rule("date_iso", re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b"), _iso_date),
    Rule("date_dmy", re.compile(r"\b(\d{1,2})[/-](\d{1,2})[/-](\d{4})\b"), _dmy_date),
    Rule("clock_ampm", re.compile(r"\b(\d{1,2}):(\d{2})\s?([AaPp])(?:\.[Mm]\.|[Mm]\b)"), _clock_ampm),
    Rule("clock_24h", re.compile(r"(?<![\d:])(\d{1,2}):(\d{2})(?![\d:])"), _clock_24h),
    Rule("unit", re.compile(rf"(?<![\w.,])(?P<num>{_NUM})\s?(?P<unit>{_unit_pattern()})(?![A-Za-z])"), _unit),
)


def format_speech(text: str) -> str:
    """Markdown stripped, then every rule applied in order; whitespace left single."""
    out = clean_for_speech(text)
    for rule in RULES:
        out = rule.pattern.sub(rule.repl, out)
    return re.sub(r"\s+", " ", out).strip()


class SpeechFormat(FrameProcessor):
    """Rewrites the text of every TTSSpeakFrame and aggregated LLM sentence passing through; the sentence's
    ``raw_text`` (what the context records) is left as the model wrote it. Other frames flow on untouched."""

    def __init__(self, fmt: Callable[[str], str] = format_speech, **kwargs) -> None:
        super().__init__(**kwargs)
        self._fmt = fmt

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        if isinstance(frame, (TTSSpeakFrame, AggregatedTextFrame)):
            frame.text = self._fmt(frame.text)
        await self.push_frame(frame, direction)


__all__ = ["CURRENCIES", "RULES", "Rule", "SpeechFormat", "UNITS", "format_speech"]
