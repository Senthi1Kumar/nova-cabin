"""The home greeting and prompt line, chosen from the local time, the weather and the day's brief."""
from __future__ import annotations

from datetime import datetime

LATE_DAYS = (0, 1, 2, 3)            # Monday to Thursday
WEEKEND_FROM_HOUR = 12              # Friday noon


def greeting(now: datetime, name: str | None) -> str:
    h = now.hour
    if 5 <= h <= 11:
        phrase = "Good morning"
    elif 12 <= h <= 16:
        phrase = "Good afternoon"
    elif 17 <= h <= 20:
        phrase = "Good evening"
    elif h >= 21:
        phrase = "Working late" if now.weekday() in LATE_DAYS else "Good evening"
    else:
        phrase = "Late night drive"
    return f"{phrase}, {name}" if name else phrase


def is_weekend(now: datetime) -> bool:
    """Friday from noon through Sunday."""
    return now.weekday() in (5, 6) or (now.weekday() == 4 and now.hour >= WEEKEND_FROM_HOUR)


def hour_label(at: datetime) -> str:
    return f"{at.hour % 12 or 12} {'am' if at.hour < 12 else 'pm'}"


def prompt_line(now: datetime, weather: dict | None, brief_count: int | None, weekend: bool,
                first_time: str | None = None) -> str:
    """``weather`` is ``{"precip": "rain"|"snow", "at": datetime}`` when precipitation is due in the next 6 h."""
    if weather and weather.get("precip") in ("rain", "snow"):
        kind = "Rain" if weather["precip"] == "rain" else "Snow"
        at = weather.get("at") or now
        return f"{kind} after {hour_label(at)} — warm the seat?"
    if brief_count:
        return f"{brief_count} things before {first_time}" if first_time else f"{brief_count} things today"
    if weekend:
        return "Weekend's here — want a plan?"
    h = now.hour
    if 5 <= h <= 11:
        return "Where to this morning?"
    if 12 <= h <= 16:
        return "Where should we begin?"
    return "Heading home?"
