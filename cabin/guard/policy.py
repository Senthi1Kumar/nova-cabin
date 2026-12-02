"""Policy-as-Code reliability primitives (arXiv:2609.29251).

Deterministic runtime enforcement outside the LLM:
  - ``ResponseObligations``: guarantees policy-mandated disclosures are never omitted.
  - ``normalize_unknowns`` / ``contains_unknown``: flags blank/unknown data fields before calculation.
  - ``TurnOutcomes``: turn-scoped mutation success/failure memory.
"""
from __future__ import annotations

from typing import Any

UNKNOWN_SENTINEL = "<UNKNOWN>"
UNKNOWN_VALUES = frozenset({"unknown", "n/a", "na", "unavailable"})

DEFAULT_OBLIGATIONS: dict[str, tuple[str, tuple[str, ...]]] = {
    "draft_not_sent": ("Saved as a draft \u2014 not sent.", ("draft", "not sent")),
    "calendar_private": ("Added to your calendar only \u2014 no invites were sent.", ("no invite", "calendar only")),
    "toll_road": ("Note: this route includes tolls.", ("toll",)),
    "temp_split": ("Heads up: cabin zones differ by more than 3 degrees.", ("3 degree", "zone")),
    "unknown_data": ("I don't have a live reading for that right now.", ("don't have", "unavailable", "no reading")),
}


def normalize_unknowns(obj: Any) -> Any:
    """Recursively replace ambiguous 'unknown' / 'n/a' values with ``UNKNOWN_SENTINEL``."""
    if isinstance(obj, str):
        return UNKNOWN_SENTINEL if obj.strip().lower() in UNKNOWN_VALUES else obj
    if isinstance(obj, dict):
        return {k: normalize_unknowns(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [normalize_unknowns(v) for v in obj]
    if isinstance(obj, tuple):
        return tuple(normalize_unknowns(v) for v in obj)
    return obj


def contains_unknown(obj: Any) -> bool:
    """True when any nested value equals ``UNKNOWN_SENTINEL``."""
    if obj == UNKNOWN_SENTINEL:
        return True
    if isinstance(obj, dict):
        return any(contains_unknown(v) for v in obj.values())
    if isinstance(obj, (list, tuple)):
        return any(contains_unknown(v) for v in obj)
    return False


class ResponseObligations:
    """Tracks disclosures required before a turn reply is spoken and appends any missing ones."""

    def __init__(self, catalog: dict[str, tuple[str, tuple[str, ...]]] | None = None) -> None:
        self._catalog = catalog if catalog is not None else DEFAULT_OBLIGATIONS
        self._pending: list[str] = []

    def require(self, key: str) -> None:
        if key not in self._catalog:
            raise ValueError(f"unknown response obligation: {key!r}")
        if key not in self._pending:
            self._pending.append(key)

    def pending(self) -> tuple[str, ...]:
        return tuple(self._pending)

    def clear(self) -> None:
        self._pending.clear()

    def enforce(self, reply: str) -> str:
        """Append any unsatisfied obligation text to ``reply``, then clear pending obligations."""
        text = (reply or "").strip()
        lower = text.lower()
        extras: list[str] = []
        for key in self._pending:
            disclosure, keywords = self._catalog[key]
            if not any(kw in lower for kw in keywords):
                extras.append(disclosure)
                lower = f"{lower} {disclosure.lower()}"
        self._pending.clear()
        if not extras:
            return text
        if not text:
            return " ".join(extras)
        sep = " " if text.endswith((".", "!", "?")) else ". "
        return f"{text}{sep}{' '.join(extras)}"


class TurnOutcomes:
    """Turn-scoped mutation outcome ledger keyed by ``(tool, target)``."""

    def __init__(self) -> None:
        self._entries: dict[tuple[str, str], tuple[bool, str]] = {}

    def record(self, tool: str, target: str, ok: bool, detail: str = "") -> None:
        self._entries[(tool, target)] = (bool(ok), detail)

    def failed(self, tool: str, target: str) -> bool:
        entry = self._entries.get((tool, target))
        return entry is not None and not entry[0]

    def succeeded(self, tool: str, target: str) -> bool:
        entry = self._entries.get((tool, target))
        return entry is not None and entry[0]

    def detail(self, tool: str, target: str) -> str:
        entry = self._entries.get((tool, target))
        return "" if entry is None else entry[1]

    def summary(self) -> dict[tuple[str, str], tuple[bool, str]]:
        return dict(self._entries)

    def reset(self) -> None:
        self._entries.clear()
