"""Rank judged items into the order Nova speaks them."""
from __future__ import annotations

import dataclasses
from datetime import datetime

from .items import Item, Judgement

DEFAULT_WEIGHTS = (0.35, 0.30, 0.25, 0.10)   # urgency, importance, time pressure, needs_reply
HORIZON_MIN = 240.0
SLACK_MIN = 15.0
OVERDUE_URGENCY = 2


def parse_weights(raw: str | None) -> tuple[float, float, float, float]:
    try:
        w = tuple(float(x) for x in (raw or "").replace(";", ",").split(","))
    except ValueError:
        return DEFAULT_WEIGHTS
    return w if len(w) == 4 and all(x >= 0 for x in w) else DEFAULT_WEIGHTS


def is_overdue(item: Item, now: datetime) -> bool:
    """A task due before today. Google Tasks due dates carry no time, so only the date can be compared."""
    if item.source != "tasks" or item.when is None:
        return False
    due = item.when.astimezone(now.tzinfo) if item.when.tzinfo and now.tzinfo else item.when
    return due.date() < now.date()


def time_pressure(item: Item, now: datetime, eta_min: float | None) -> float:
    if is_overdue(item, now):
        return 1.0
    if item.when is None or item.all_day or item.source not in ("calendar", "tasks"):
        return 0.0
    if item.when < now:
        return 1.0 if item.end is not None and item.end > now else 0.0
    mins = (item.when - now).total_seconds() / 60
    edge = (eta_min or 0.0) + SLACK_MIN
    if mins <= edge:
        return 1.0
    if mins >= HORIZON_MIN:
        return 0.0
    return (HORIZON_MIN - mins) / (HORIZON_MIN - edge)


def priority(item: Item, j: Judgement, now: datetime, eta_min: float | None, weights) -> float:
    wu, wi, wt, wr = weights
    if is_overdue(item, now):
        j = dataclasses.replace(j, urgency=max(j.urgency, OVERDUE_URGENCY))
    return (wu * j.urgency / 3 + wi * j.importance / 3 + wt * time_pressure(item, now, eta_min)
            + wr * j.needs_reply)


def rank(items: list[Item], judgements: dict[str, Judgement], now: datetime, eta_min: float | None = None,
         weights=DEFAULT_WEIGHTS) -> list[Item]:
    """Best first. Flagged items collapse into one trailing warning item; sensitive ones keep their place."""
    flagged = [i for i in items if i.kind == "warning"]
    rest = [i for i in items if i.kind != "warning"]
    neutral = Judgement(1, 1, 0.0, 0.0)
    ordered = sorted(rest, key=lambda i: -priority(i, judgements.get(i.id, neutral), now, eta_min, weights))
    if flagged:
        worst = max(flagged, key=lambda i: max(i.flags.injection, i.flags.phishing))
        ordered.append(dataclasses.replace(worst, ref={
            **worst.ref,
            "warning_count": len(flagged),
            "warning_sources": sorted({i.source for i in flagged if i.source}),
            "warning_senders": list(dict.fromkeys(i.who for i in flagged if i.who))[:3],
        }))
    return ordered
