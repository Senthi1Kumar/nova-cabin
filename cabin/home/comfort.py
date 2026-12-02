"""Weather rule for the home screen and the comfort chip action."""
from __future__ import annotations

import logging
from datetime import datetime, timedelta

log = logging.getLogger("home.comfort")

SEAT_LEVEL = 2
RAIN_PCT = 50
_RAIN = ("rain", "drizzle", "shower", "thunder", "storm")
_SNOW = ("snow", "sleet", "flurr")


def precip_from_forecast(forecast: dict | None, now: datetime) -> dict | None:
    """Reduce a ``Weather.forecast`` result to ``{"precip", "at"}`` when rain or snow is due today."""
    days = (forecast or {}).get("days") or []
    if not days:
        return None
    today = days[0]
    cond = str(today.get("cond") or (forecast.get("now") or {}).get("cond") or "").lower()
    chance = today.get("rain")
    kind = None
    if any(w in cond for w in _SNOW):
        kind = "snow"
    elif any(w in cond for w in _RAIN) or (isinstance(chance, (int, float)) and chance >= RAIN_PCT):
        kind = "rain"
    if kind is None:
        return None
    at = (now + timedelta(hours=1)).replace(minute=0, second=0, microsecond=0)
    return {"precip": kind, "at": at}


async def warm_seat(engine) -> None:
    """Seat heater to level 2 through the climate tool. A tap on the chip is the consent."""
    await engine.tools.t_set_climate(seat_heat=SEAT_LEVEL)
    engine.emit("vehicle", engine.vehicle.snapshot())
    engine.emit("toast", "Warming your seat")
