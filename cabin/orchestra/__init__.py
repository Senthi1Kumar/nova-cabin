"""Runtime orchestration above the voice loop: child supervision, the systemd watchdog and the offline line."""
from __future__ import annotations

import asyncio

import httpx

from .supervisor import Supervisor

OFFLINE_LINE = "I can't reach the cloud right now. I can still do climate, seats, media and navigation."
OFFLINE_REPEAT_S = 60.0


def is_connection_error(error: BaseException | None) -> bool:
    """Whether ``error`` (or anything it was explicitly raised from) says the model endpoint could not be reached.
    Callers use it only on errors that came out of the model call."""
    seen = 0
    while error is not None and seen < 8:
        if isinstance(error, (httpx.ConnectError, httpx.ConnectTimeout, httpx.ReadTimeout, httpx.NetworkError,
                              httpx.TimeoutException, ConnectionError)):
            return True
        try:
            from openai import APIConnectionError
        except ImportError:                                          # pragma: no cover
            APIConnectionError = ()
        if APIConnectionError and isinstance(error, APIConnectionError):
            return True
        error = error.__cause__
        seen += 1
    return False


def is_ambiguous_failure(error: BaseException) -> bool:
    """A failure with no provider verdict (no HTTP status): worth a connectivity probe before blaming the cloud."""
    return getattr(error, "status_code", None) is None and isinstance(error, (OSError, asyncio.TimeoutError))


__all__ = ["OFFLINE_LINE", "OFFLINE_REPEAT_S", "Supervisor", "is_ambiguous_failure", "is_connection_error"]
