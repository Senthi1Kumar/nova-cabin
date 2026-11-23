"""One short spoken phrase when a tool call runs long and nothing has been said yet this turn.

Both turn loops time their tool calls in ``Engine._timed_tool``; ``Filler.watch`` starts a timer there. If the call
is still running after ``after_s`` seconds, nothing was spoken or queued for speech this turn, the tool is not a
payment or job tool, and no filler has played this turn, ``speak`` is awaited with one phrase picked by tool kind.
The timer is cancelled when the tool returns first. The phrase is played straight into the player (the engine keeps
the synthesised audio of every phrase, so it starts at once) and never enters the model's history or the turn's
spoken text.
"""
from __future__ import annotations

import asyncio
import logging
import random
import time
from collections.abc import Awaitable, Callable

log = logging.getLogger("filler")

DEFAULT_AFTER_MS = 600

_SEARCH = ("Let me look that up.", "Looking that up.")
_PLACES = ("Looking for that.", "Let me find that.")
_ROUTE = ("One moment.", "Working on the route.")
_DEFAULT = ("Let me check.", "One moment.")

# (tool name prefix, phrases); the first prefix that matches wins.
_BY_KIND: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("web_search", _SEARCH),
    ("search", _SEARCH),
    ("find_places", _PLACES),
    ("shop_find", _PLACES),
    ("navigate", _ROUTE),
    ("plan_trip", _ROUTE),
)

# Tools that must never be preceded by a filler: wallet and checkout, one-time codes, agent jobs.
_SILENT_PREFIXES = ("pay_", "agent_", "wallet_", "otp", "shop_request_checkout", "shop_checkout")
_SILENT_PARTS = ("otp", "payment", "checkout")


def all_phrases() -> tuple[str, ...]:
    """Every phrase ``pick`` can return, in a stable order, for pre-synthesis."""
    seen: dict[str, None] = {}
    for _, phrases in (*_BY_KIND, ("", _DEFAULT)):
        for p in phrases:
            seen.setdefault(p)
    return tuple(seen)


def allowed(tool: str) -> bool:
    name = (tool or "").lower()
    return not (name.startswith(_SILENT_PREFIXES) or any(p in name for p in _SILENT_PARTS))


def pick(tool: str, rng: random.Random | None = None) -> str:
    name = (tool or "").lower()
    for prefix, phrases in _BY_KIND:
        if name.startswith(prefix):
            return (rng or random).choice(phrases)
    return (rng or random).choice(_DEFAULT)


class Filler:
    """Per-turn state of the filler rule. ``active`` is on only while a turn is running."""

    def __init__(self, after_ms: float = DEFAULT_AFTER_MS, clock: Callable[[], float] = time.monotonic) -> None:
        self.after_s = max(0.0, float(after_ms)) / 1000.0
        self._clock = clock
        self.active = False
        self.fired = False

    def begin(self) -> None:
        self.active, self.fired = True, False

    def end(self) -> None:
        self.active = False

    def watch(self, tool: str, *, said: Callable[[], bool],
              speak: Callable[[str], Awaitable[bool]]) -> asyncio.Task | None:
        """Start the timer for one tool call; the caller cancels the returned task when the call ends."""
        if not self.active or self.fired or self.after_s <= 0 or not allowed(tool):
            return None
        return asyncio.ensure_future(self._run(tool, said, speak))

    async def _run(self, tool: str, said, speak) -> None:
        t0 = self._clock()
        await asyncio.sleep(self.after_s)
        if self.fired or not self.active or said():
            return
        self.fired = True
        try:
            ok = await speak(pick(tool))
        except asyncio.CancelledError:
            self.fired = False                    # the tool returned before the phrase was audible
            raise
        except Exception:                                            # noqa: BLE001
            self.fired = False
            log.exception("filler failed")
            return
        if not ok:
            self.fired = False
            return
        log.info("filler spoken after %d ms tool=%s", round((self._clock() - t0) * 1000), tool)


__all__ = ["DEFAULT_AFTER_MS", "Filler", "all_phrases", "allowed", "pick"]
