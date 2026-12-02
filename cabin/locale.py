"""Where the car is: time zone, units and currency.

The time zone comes from the GPS position through the same lookup the clock tool uses. Without a fix it is
``TIMEZONE`` from the settings, else the system zone.
"""
from __future__ import annotations

import datetime as dt
import logging
from dataclasses import dataclass
from zoneinfo import ZoneInfo

log = logging.getLogger("locale")

_US_ZONES = {
    "America/New_York", "America/Detroit", "America/Chicago", "America/Denver", "America/Boise",
    "America/Phoenix", "America/Los_Angeles", "America/Anchorage", "America/Juneau", "America/Adak",
    "America/Indiana/Indianapolis", "America/Kentucky/Louisville", "Pacific/Honolulu",
}
_IN_ZONES = {"Asia/Kolkata", "Asia/Calcutta"}


@dataclass(frozen=True)
class Locale:
    tz: ZoneInfo
    imperial: bool
    currency: str

    def now(self) -> dt.datetime:
        return dt.datetime.now(self.tz)


def _fix(gps) -> tuple[float, float] | None:
    get = gps.get if isinstance(gps, dict) else lambda k, d=None: getattr(gps, k, d)
    if get("fix_state", "") not in ("fix", "last"):
        return None
    try:
        return float(get("lat")), float(get("lon"))
    except (TypeError, ValueError):
        return None


def _zone(cfg, gps) -> ZoneInfo:
    pos = _fix(gps) if gps is not None else None
    if pos is not None:
        try:
            from tzfpy import get_tz
            name = get_tz(pos[1], pos[0])
            if name:
                return ZoneInfo(name)
        except Exception as e:                                       # noqa: BLE001
            log.debug("time zone lookup failed: %s", type(e).__name__)
    name = cfg.get("TIMEZONE") if cfg is not None else ""
    if name:
        try:
            return ZoneInfo(name)
        except Exception:                                            # noqa: BLE001
            log.debug("TIMEZONE setting is not a known zone")
    local = dt.datetime.now().astimezone().tzinfo
    key = getattr(local, "key", "")
    try:
        return ZoneInfo(key) if key else ZoneInfo("UTC")
    except Exception:                                                # noqa: BLE001
        return ZoneInfo("UTC")


def locale_for(cfg, gps=None) -> Locale:
    tz = _zone(cfg, gps)
    us = tz.key in _US_ZONES
    currency = (cfg.get("CURRENCY") if cfg is not None else "") or ""
    if not currency:
        currency = "INR" if tz.key in _IN_ZONES else "USD"
    return Locale(tz=tz, imperial=us, currency=currency.upper())
